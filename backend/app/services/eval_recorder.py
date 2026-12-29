"""Live replay evaluation framework.

Records real pipeline runs (input + retrieval snapshot + output) and replays
them deterministically by injecting the saved retrieval results. Supports
URL-group scoring: a claim passes only when its label and a complete evidence
group match. The legacy fever_score field is not official sentence-level FEVER.

Usage:
  # Record a run:
    from backend.app.services.eval_recorder import record_run
    snapshot = record_run(request, retrieval_bundle, claim_results)
    # Saves to evals/live_replay/<date>/<case_id>.json

  # Replay + score:
    pytest backend/tests/test_live_replay.py
"""
from __future__ import annotations

import json
import logging
import unicodedata
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from backend.app.services.eval_snapshot_validation import validate_snapshot
from backend.app.services.retrieval_url import retrieval_url_identity

logger = logging.getLogger(__name__)

SCORING_VERSION = "url-evidence-groups-v2"
EVIDENCE_GRANULARITY = "url"
EVALUATION_PROTOCOL = "gold_claims_supplied_evidence"
SOURCE_INDEPENDENCE_BASIS = "retrieval_origin_id_else_source_name"

DECISIVE_VERDICTS = frozenset({"supported", "refuted", "conflicting"})
SOURCE_TIER_LIMITED_INSUFFICIENT = "source_tier_limited_insufficient"
NON_SCORING_DIAGNOSTIC_REASONS = frozenset({"no_high_trust_evidence", "undated_evidence", "stale_evidence"})

COMPARABLE_METRICS = (
    "label_accuracy",
    "evidence_accuracy",
    "fever_score",
    "confidence_accuracy",
    "citation_precision",
    "source_independence_score",
    "high_trust_evidence_rate",
    "dated_evidence_rate",
    "fresh_evidence_rate",
)
CATEGORY_COMPARABLE_METRICS = (
    "label_accuracy",
    "evidence_accuracy",
    "fever_score",
)


@dataclass
class EvalSnapshot:
    """A recorded pipeline run for replay evaluation."""

    case_id: str
    recorded_at: str
    raw_input: str
    retrieval_results: list[dict]
    expected_claims: list[dict]
    metadata: dict


@dataclass
class FeverScore:
    """Label-and-URL-group result with legacy FEVER-compatible field names."""

    claim: str
    label_correct: bool
    evidence_correct: bool
    fever_pass: bool  # True only when BOTH label AND evidence are correct


def record_snapshot(
    *,
    case_id: str,
    raw_input: str,
    retrieval_results: list[dict],
    claim_results: list[dict],
    output_dir: Path | None = None,
    metadata: dict | None = None,
) -> Path:
    """Record a pipeline run as a replay-able eval snapshot.

    Returns the path to the saved JSON file.
    """
    if output_dir is None:
        from backend.app.core.config import get_settings
        settings = get_settings()
        output_dir = settings.project_root / "evals" / "live_replay" / datetime.now(UTC).strftime("%Y-%m-%d")

    output_dir.mkdir(parents=True, exist_ok=True)

    snapshot = EvalSnapshot(
        case_id=case_id,
        recorded_at=datetime.now(UTC).isoformat(),
        raw_input=raw_input,
        retrieval_results=retrieval_results,
        expected_claims=claim_results,
        metadata={
            **(metadata or {}),
            "review_status": "quarantined",
            "review_reason": "unreviewed_model_output",
        },
    )

    path = output_dir / f"{case_id}.json"
    validate_snapshot(asdict(snapshot), path=path)
    path.write_text(json.dumps(asdict(snapshot), ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("eval_snapshot_recorded case_id=%s path=%s", case_id, path)
    return path


def load_snapshot(path: Path) -> EvalSnapshot:
    """Load a previously recorded eval snapshot."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path}: invalid snapshot JSON: {exc}") from exc
    validate_snapshot(data, path=path)
    return EvalSnapshot(**data)


def iter_snapshots(directory: Path, *, include_quarantined: bool = False) -> list[EvalSnapshot]:
    """Load every *.json snapshot in a directory (skips aggregate cases.json).

    Validate the full corpus before excluding quarantined examples. Invalid or
    duplicate snapshots are errors, never silently removed from the denominator.
    Ordered by filename so replay runs are deterministic across machines."""
    if not directory.is_dir():
        raise ValueError(f"{directory}: snapshot directory does not exist or is not a directory")
    paths = sorted(p for p in directory.glob("*.json") if p.name != "cases.json")
    snapshots: list[EvalSnapshot] = []
    paths_by_case: dict[str, Path] = {}
    for path in paths:
        snapshot = load_snapshot(path)
        if snapshot.case_id in paths_by_case:
            raise ValueError(f"{path}: duplicate case_id {snapshot.case_id!r}; first in {paths_by_case[snapshot.case_id]}")
        paths_by_case[snapshot.case_id] = path
        snapshots.append(snapshot)
    return [snapshot for snapshot in snapshots if include_quarantined or not is_quarantined(snapshot)]


def is_quarantined(snapshot: EvalSnapshot) -> bool:
    return snapshot.metadata.get("review_status") == "quarantined"


def corpus_summary(snapshots: list[EvalSnapshot]) -> dict:
    excluded = [
        {"case_id": snapshot.case_id, "reason": snapshot.metadata["review_reason"]}
        for snapshot in snapshots if is_quarantined(snapshot)
    ]
    return {
        "total_snapshot_count": len(snapshots),
        "scored_snapshot_count": len(snapshots) - len(excluded),
        "excluded_snapshots": excluded,
    }


def bundle_from_snapshot(snapshot: EvalSnapshot):
    """Rehydrate stored retrieval_results into a RetrievalBundle for replay.

    Imported lazily so the module has no runtime dependency on retrieval_models
    when only scoring is used (e.g. in a CI job that reads pre-computed outputs).
    """
    from backend.app.services.retrieval_models import RetrievalBundle, SearchResult

    results = []
    for i, r in enumerate(snapshot.retrieval_results):
        results.append(
            SearchResult(
                case_id="replay",
                query=snapshot.raw_input,
                result_id=r.get("result_id", f"r{i}"),
                title=r.get("title", ""),
                url=r.get("url", ""),
                source_name=r.get("source_name", ""),
                published_at=r.get("published_at", ""),
                snippet=r.get("snippet", ""),
                source_tier=r.get("source_tier", "C"),
                independence_key=(r.get("origin_id") or "").strip() or None,
                duplicate_of=r.get("duplicate_of"),
                provider_name="replay",
            )
        )
    return RetrievalBundle(
        query=snapshot.raw_input,
        matched_case_id="replay",
        canonical_results=tuple(results),
        raw_results=tuple(results),
        provider_name="replay",
    )


def fever_score_claim(
    *,
    expected_verdict: str,
    actual_verdict: str,
    expected_evidence_urls: set[str],
    actual_evidence_urls: set[str],
    expected_evidence_sets: list[set[str]] | None = None,
) -> FeverScore:
    """Score label plus one complete gold URL group (not sentence-level FEVER)."""
    label_correct = actual_verdict == expected_verdict
    groups = expected_evidence_sets if expected_evidence_sets is not None else [expected_evidence_urls]
    if expected_verdict == "insufficient" and expected_evidence_urls and not any(groups):
        groups = [expected_evidence_urls]
    evidence_correct = any(bool(group) and group <= actual_evidence_urls for group in groups)
    if expected_verdict == "insufficient" and not any(groups):
        evidence_correct = True

    return FeverScore(
        claim="",
        label_correct=label_correct,
        evidence_correct=evidence_correct,
        fever_pass=label_correct and evidence_correct,
    )


@dataclass
class EvalReport:
    """Aggregate evaluation metrics across a batch of snapshots."""

    total_claims: int
    label_accuracy: float
    evidence_accuracy: float
    fever_score: float  # strict: both label AND evidence correct
    confidence_accuracy: float
    citation_precision: float
    source_independence_score: float
    high_trust_evidence_rate: float
    dated_evidence_rate: float
    fresh_evidence_rate: float
    category_metrics: dict[str, dict]
    per_case: list[dict]
    scoring_version: str = SCORING_VERSION
    evidence_granularity: str = EVIDENCE_GRANULARITY
    evaluation_protocol: str = EVALUATION_PROTOCOL
    source_independence_basis: str = SOURCE_INDEPENDENCE_BASIS
    total_snapshot_count: int = 0
    scored_snapshot_count: int = 0
    excluded_snapshots: list[dict] = field(default_factory=list)
    confidence_scored_claims: int = 0
    source_independence_scored_claims: int = 0
    freshness_scored_evidence: int = 0
    unexpected_claim_count: int = 0
    source_tier_limited_insufficient_count: int = 0


def _ratio(values: list[bool | float]) -> float:
    return sum(float(value) for value in values) / len(values) if values else 0.0


def metric_deltas(current: dict, baseline: dict) -> dict[str, float]:
    """Return comparable metric deltas between two serialized eval reports."""
    return {
        metric: float(current.get(metric, 0.0)) - float(baseline.get(metric, 0.0))
        for metric in COMPARABLE_METRICS
    }


def category_metric_deltas(
    current: dict[str, dict],
    baseline: dict[str, dict],
) -> dict[str, dict[str, float | int]]:
    """Return per-category deltas, including categories absent from one run."""
    deltas: dict[str, dict[str, float | int]] = {}
    for category in sorted(set(current) | set(baseline)):
        current_metrics = current.get(category, {})
        baseline_metrics = baseline.get(category, {})
        deltas[category] = {
            "total_claims": int(current_metrics.get("total_claims", 0))
            - int(baseline_metrics.get("total_claims", 0)),
            **{
                metric: float(current_metrics.get(metric, 0.0))
                - float(baseline_metrics.get(metric, 0.0))
                for metric in CATEGORY_COMPARABLE_METRICS
            },
        }
    return deltas


def _categories(snapshot: EvalSnapshot) -> list[str]:
    categories = snapshot.metadata.get("categories")
    if isinstance(categories, list):
        normalized = [str(category).strip() for category in categories if str(category).strip()]
        if normalized:
            return normalized
    category = str(snapshot.metadata.get("category", "")).strip()
    return [category] if category else ["uncategorized"]


def _parse_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _evidence_details(snapshot: EvalSnapshot, actual: dict) -> list[dict]:
    by_url = defaultdict(list)
    for row in snapshot.retrieval_results:
        if row.get("url"):
            by_url[row["url"]].append(row)

    details = []
    for item in actual.get("evidence", []):
        candidates = by_url.get(item.get("url", ""), [])
        if len(candidates) > 1:
            # A citation can omit fields, but every supplied identifier must agree.
            fields = [key for key in ("source_name", "title", "snippet") if item.get(key)]
            candidates = [row for row in candidates if all(row.get(key) == item[key] for key in fields)]
        recorded = candidates[0] if len(candidates) == 1 else {}
        detail = {**item, **recorded}
        detail["origin_id"] = recorded.get("origin_id", "")
        detail["source_name"] = recorded.get("source_name", "")
        # Only an explicit, uniquely matched tier can support the policy diagnostic.
        detail["recorded_source_tier"] = recorded.get("source_tier")
        detail["source_tier"] = recorded.get("source_tier", "C")
        detail["published_at"] = recorded.get("published_at", "")
        details.append(detail)
    return details


def _claim_key(claim: dict) -> tuple[str, str]:
    text = unicodedata.normalize("NFKC", str(claim.get("claim", "")))
    return " ".join(text.split()), claim.get("claim_type", "fact")


def _category_report(scores: list[FeverScore]) -> dict[str, float | int]:
    return {
        "total_claims": len(scores),
        "label_accuracy": _ratio([score.label_correct for score in scores]),
        "evidence_accuracy": _ratio([score.evidence_correct for score in scores]),
        "fever_score": _ratio([score.fever_pass for score in scores]),
    }


def _is_source_tier_limited_insufficient(
    *,
    expected_verdict: str,
    actual_verdict: str,
    actual_confidence: object,
    evidence_details: list[dict],
) -> bool:
    """Flag a policy-compatible miss without inferring its sole cause."""
    return (
        expected_verdict in DECISIVE_VERDICTS
        and actual_verdict != expected_verdict
        and actual_verdict in {"insufficient", "conflicting"}
        and actual_confidence == "low"
        and bool(evidence_details)
        and all(item["recorded_source_tier"] in ("B", "C") for item in evidence_details)
    )


def evaluate_batch(snapshots: list[EvalSnapshot], actual_results: list[list[dict]]) -> EvalReport:
    """Evaluate a batch of replayed snapshots against their expected outputs.

    Parameters
    ----------
    snapshots: List of recorded snapshots (ground truth)
    actual_results: List of claim_results from replaying each snapshot
    """
    all_scores: list[FeverScore] = []
    per_case: list[dict] = []
    confidence_scores: list[bool] = []
    citation_precisions: list[float] = []
    source_independence_scores: list[float] = []
    high_trust_scores: list[bool] = []
    dated_scores: list[bool] = []
    fresh_scores: list[bool] = []
    scores_by_category: dict[str, list[FeverScore]] = {}
    unexpected_claim_count = 0
    source_tier_limited_count = 0

    for snapshot_index, snapshot in enumerate(snapshots):
        if is_quarantined(snapshot):
            continue
        actuals = actual_results[snapshot_index] if snapshot_index < len(actual_results) else []
        actuals_by_claim = defaultdict(deque)
        for actual in actuals:
            actuals_by_claim[_claim_key(actual)].append(actual)
        case_scores: list[FeverScore] = []
        failure_reasons: list[str] = []
        claim_diagnostics: list[str] = []
        for expected in snapshot.expected_claims:
            matching_actuals = actuals_by_claim[_claim_key(expected)]
            if not matching_actuals:
                score = FeverScore(
                    claim=expected.get("claim", ""),
                    label_correct=False,
                    evidence_correct=False,
                    fever_pass=False,
                )
                case_scores.append(score)
                all_scores.append(score)
                failure_reasons.append("missing_claim")
                for category in _categories(snapshot):
                    scores_by_category.setdefault(category, []).append(score)
                continue

            actual = matching_actuals.popleft()
            evidence_groups = expected.get("evidence_sets", [expected.get("evidence", [])])
            if expected.get("verdict") == "insufficient" and not any(evidence_groups):
                evidence_groups = [expected.get("evidence", [])]
            expected_sets = [{item["url"] for item in group if item.get("url")} for group in evidence_groups]
            expected_urls = set().union(*expected_sets)
            actual_urls = {e.get("url", "") for e in actual.get("evidence", []) if e.get("url")}

            score = fever_score_claim(
                expected_verdict=expected.get("verdict", ""),
                actual_verdict=actual.get("verdict", ""),
                expected_evidence_urls=expected_urls,
                actual_evidence_urls=actual_urls,
                expected_evidence_sets=expected_sets,
            )
            score = FeverScore(
                claim=expected.get("claim", ""),
                label_correct=score.label_correct,
                evidence_correct=score.evidence_correct,
                fever_pass=score.fever_pass,
            )
            case_scores.append(score)
            all_scores.append(score)

            for category in _categories(snapshot):
                scores_by_category.setdefault(category, []).append(score)

            if not score.label_correct:
                failure_reasons.append("wrong_label")
            if not score.evidence_correct:
                failure_reasons.append("missing_expected_evidence")

            expected_confidence = str(expected.get("confidence", "")).strip()
            evaluation = expected.get("evaluation", {})
            if forbidden_urls := evaluation.get("forbidden_evidence_urls"):
                forbidden_identities = {retrieval_url_identity(url) for url in forbidden_urls}
                if any(retrieval_url_identity(url) in forbidden_identities for url in actual_urls):
                    failure_reasons.append("forbidden_citation")
            if expected_confidence and evaluation.get("score_confidence", True):
                confidence_correct = str(actual.get("confidence", "")).strip() == expected_confidence
                confidence_scores.append(confidence_correct)
                if not confidence_correct:
                    failure_reasons.append("confidence_mismatch")

            if actual_urls:
                citation_precisions.append(len(expected_urls & actual_urls) / len(actual_urls))
            else:
                citation_precisions.append(1.0 if not expected_urls else 0.0)

            evidence_details = _evidence_details(snapshot, actual)
            if _is_source_tier_limited_insufficient(
                expected_verdict=expected.get("verdict", ""),
                actual_verdict=actual.get("verdict", ""),
                actual_confidence=actual.get("confidence", ""),
                evidence_details=evidence_details,
            ):
                claim_diagnostics.append(SOURCE_TIER_LIMITED_INSUFFICIENT)
                source_tier_limited_count += 1
            minimum_sources = int(evaluation.get("min_independent_sources", 0) or 0)
            if minimum_sources:
                source_ids = set()
                for item in evidence_details:
                    origin = str(item.get("origin_id", "")).strip()
                    source = str(item.get("source_name", "")).strip().casefold()
                    if origin:
                        source_ids.add(("origin", origin))
                    elif source:
                        source_ids.add(("source", source))
                independence = min(len(source_ids) / minimum_sources, 1.0)
                source_independence_scores.append(independence)
                if independence < 1.0:
                    failure_reasons.append("low_source_diversity")

            for item in evidence_details:
                high_trust_scores.append(str(item.get("source_tier", "")).upper() in {"S", "A"})
                dated_scores.append(_parse_date(item.get("published_at")) is not None)

            if evaluation.get("require_high_trust") and not any(
                str(item.get("source_tier", "")).upper() in {"S", "A"}
                for item in evidence_details
            ):
                failure_reasons.append("no_high_trust_evidence")
            if evaluation.get("require_dated_evidence") and any(
                _parse_date(item.get("published_at")) is None for item in evidence_details
            ):
                failure_reasons.append("undated_evidence")

            fresh_after = _parse_date(evaluation.get("fresh_after"))
            if fresh_after and evidence_details:
                claim_fresh_scores = [
                    bool(published_at and published_at >= fresh_after)
                    for item in evidence_details
                    if (published_at := _parse_date(item.get("published_at"))) is not None
                ]
                claim_fresh_scores.extend(
                    False
                    for item in evidence_details
                    if _parse_date(item.get("published_at")) is None
                )
                fresh_scores.extend(claim_fresh_scores)
                if not claim_fresh_scores or not all(claim_fresh_scores):
                    failure_reasons.append("stale_evidence")

        unexpected_claims = [
            {"claim": actual.get("claim", ""), "claim_type": actual.get("claim_type", "fact")}
            for remaining in actuals_by_claim.values() for actual in remaining
        ]
        unexpected_claim_count += len(unexpected_claims)
        if unexpected_claims:
            failure_reasons.append("unexpected_claim")
        deduped_failure_reasons = list(dict.fromkeys(failure_reasons))
        diagnostics = [
            reason for reason in deduped_failure_reasons if reason in NON_SCORING_DIAGNOSTIC_REASONS
        ]
        per_case.append({
            "case_id": snapshot.case_id,
            "categories": _categories(snapshot),
            "claims": len(case_scores),
            "fever_pass": sum(1 for s in case_scores if s.fever_pass),
            "label_correct": sum(1 for s in case_scores if s.label_correct),
            "failure_reasons": deduped_failure_reasons,
            "scoring_failure_reasons": [
                reason for reason in deduped_failure_reasons
                if reason not in NON_SCORING_DIAGNOSTIC_REASONS
            ],
            "diagnostics": list(dict.fromkeys(diagnostics + claim_diagnostics)),
            "unexpected_claims": unexpected_claims,
        })

    total = len(all_scores)
    if total == 0:
        return EvalReport(
            total_claims=0,
            label_accuracy=0,
            evidence_accuracy=0,
            fever_score=0,
            confidence_accuracy=0,
            citation_precision=0,
            source_independence_score=0,
            high_trust_evidence_rate=0,
            dated_evidence_rate=0,
            fresh_evidence_rate=0,
            category_metrics={},
            per_case=[],
            **corpus_summary(snapshots),
        )

    return EvalReport(
        total_claims=total,
        label_accuracy=sum(1 for s in all_scores if s.label_correct) / total,
        evidence_accuracy=sum(1 for s in all_scores if s.evidence_correct) / total,
        fever_score=sum(1 for s in all_scores if s.fever_pass) / total,
        confidence_accuracy=_ratio(confidence_scores),
        citation_precision=_ratio(citation_precisions),
        source_independence_score=_ratio(source_independence_scores),
        high_trust_evidence_rate=_ratio(high_trust_scores),
        dated_evidence_rate=_ratio(dated_scores),
        fresh_evidence_rate=_ratio(fresh_scores),
        category_metrics={
            category: _category_report(scores)
            for category, scores in sorted(scores_by_category.items())
        },
        per_case=per_case,
        confidence_scored_claims=len(confidence_scores),
        source_independence_scored_claims=len(source_independence_scores),
        freshness_scored_evidence=len(fresh_scores),
        unexpected_claim_count=unexpected_claim_count,
        source_tier_limited_insufficient_count=source_tier_limited_count,
        **corpus_summary(snapshots),
    )
