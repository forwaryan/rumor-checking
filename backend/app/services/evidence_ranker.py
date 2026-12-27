"""Lightweight evidence reranker for synthesis prompt ordering.

Scores each SearchResult's relevance to the claim/query by combining:
- Chinese character n-gram overlap (unigram + bigram)
- Keyword / entity overlap
- Source tier weight bonus

No external model needed — pure token arithmetic. The synthesis LLM reads
evidence top-to-bottom, so higher-ranked hits get more attention.

When EVIDENCE_RERANK is configured, rank_results instead orders by embedding
cosine similarity (see embedding_ranker) — semantic-dominant, which fixes
shared-word false matches. That path is best-effort: any failure falls back to
the token scorer below, so this module's behavior is never worse than baseline.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Sequence

from backend.app.core.config import get_settings
from backend.app.services.entity_anchor import extract_subject_anchors
from backend.app.services.evidence_goals import _attribute_action
from backend.app.services.retrieval_models import TIER_WEIGHTS, RetrievalBundle, SearchResult, compact_retrieval_text
from backend.app.services.retrieval_url import retrieval_url_identity

logger = logging.getLogger(__name__)

_CJK_RE = re.compile(r"[一-鿿]+")
_WORD_RE = re.compile(r"[\w一-鿿]{2,}")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


def _tokenize_chinese(text: str) -> list[str]:
    """Extract overlapping bigrams from CJK runs + Latin/number words."""
    tokens: list[str] = []
    for segment in _CJK_RE.findall(text):
        for i in range(len(segment)):
            tokens.append(segment[i])
            if i + 1 < len(segment):
                tokens.append(segment[i : i + 2])
    tokens.extend(_WORD_RE.findall(text))
    return tokens


def _extract_numbers(text: str) -> set[str]:
    return set(_NUMBER_RE.findall(text))


def score_result(result: SearchResult, query_text: str, event_title: str = "") -> float:
    """Score a single result's relevance to the query/event context.

    Returns a float ≥ 0; higher = more relevant.
    """
    return _score_result(result, *_reference_features(query_text, event_title))


def _reference_features(query_text: str, event_title: str) -> tuple[Counter[str], set[str]]:
    reference = f"{query_text} {event_title}"
    return Counter(_tokenize_chinese(reference)), _extract_numbers(reference)


def _score_result(result: SearchResult, ref_tokens: Counter[str], ref_numbers: set[str]) -> float:
    hit_text = f"{result.title} {result.snippet}"
    hit_tokens = Counter(_tokenize_chinese(hit_text))
    hit_numbers = _extract_numbers(hit_text)

    if not ref_tokens:
        return 0.0

    # Token overlap (Jaccard-like, weighted by frequency in reference)
    overlap = sum(min(ref_tokens[t], hit_tokens[t]) for t in ref_tokens if t in hit_tokens)
    token_score = overlap / max(sum(ref_tokens.values()), 1)

    # Number match bonus (exact match on key figures is strong signal)
    number_bonus = 0.0
    if ref_numbers:
        matched = ref_numbers & hit_numbers
        number_bonus = len(matched) / len(ref_numbers) * 0.3

    # Authority signal. Prefer the continuous 0–100 authority_score when the
    # provider computed one (0.5 max nudge); fall back to the coarse tier
    # weight so fixtures / historical replays that never set the field still
    # get the traditional tier bump.
    if result.authority_score > 0:
        authority_bonus = result.authority_score * 0.005
    else:
        authority_bonus = TIER_WEIGHTS.get(result.source_tier, 0) * 0.05

    return token_score + number_bonus + authority_bonus


def _rank_by_tokens(
    results: list[SearchResult],
    query_text: str,
    event_title: str,
    limit: int,
) -> list[SearchResult]:
    if not results:
        return []
    ref_tokens, ref_numbers = _reference_features(query_text, event_title)
    scored = [(_score_result(result, ref_tokens, ref_numbers), result) for result in results]
    scored.sort(key=lambda x: x[0], reverse=True)
    return [r for _, r in scored[:limit]]


def matches_refinement_claim(claim: str, excerpts: Sequence[str]) -> bool:
    """Require the subject and action in one clause of one independent excerpt."""
    anchors = extract_subject_anchors(claim)
    action = _attribute_action(claim)
    if len(anchors) != 1 or action is None:
        return False
    return any(
        action.search(part) and extract_subject_anchors(part) == anchors
        for excerpt in excerpts
        for part in re.split(r"[，,。！？；;\n]", excerpt)
    )


def select_refinement_hits(
    bundle: RetrievalBundle, claims: Sequence[str], bodies: dict[str, str], limit: int,
    *, selected_for: dict[str, str] | None = None,
) -> list[SearchResult]:
    """Fill empty slots and optionally record which claim justified each addition."""
    hits = bundle.canonical_results
    selected = list(hits[:max(limit, 0)])
    if len(hits) <= limit or limit <= 0 or len({hit.result_id for hit in hits}) != len(hits):
        return selected

    def route(hit: SearchResult) -> tuple[str, str]:
        return hit.provider_name, compact_retrieval_text(hit.query)

    # A merged ID alone can denote a repost. Verify the same page and count
    # each provider/query pair only once, excluding ambiguous raw IDs.
    counts = Counter(item.result_id for item in bundle.raw_results)
    raw = {item.result_id: item for item in bundle.raw_results if counts[item.result_id] == 1}
    routes = {route(hit) for hit in hits}
    shared: dict[str, int] = {}
    for hit in hits:
        if not hit.merged_result_ids or hit.is_repost_like:
            continue
        page = retrieval_url_identity(hit.url)
        if not page:
            continue
        matches = {route(hit)}
        for merged_id in hit.merged_result_ids:
            other = raw.get(merged_id)
            if other and not other.is_repost_like and retrieval_url_identity(other.url) == page:
                matches.add(route(other))
        routes.update(matches)
        if len(matches) > 1:
            shared[hit.result_id] = len(matches)
    if len(routes) < 2:
        return selected

    # A repeated hit can change order within the window, never its membership.
    # Keep ties in input order and exclude reposts and non-citable entries.
    def has_text(hit: SearchResult) -> bool:
        return bool(hit.snippet.strip() or bodies.get(hit.result_id, "").strip())

    if shared:
        selected.sort(key=lambda hit: shared.get(hit.result_id, 0) if has_text(hit) else 0, reverse=True)

    # Never evict a source with citable text. A label, query or title alone
    # cannot establish that an excerpt concerns the same event as a claim.
    slots = [i for i, hit in enumerate(selected) if not has_text(hit)]
    if not slots:
        return selected
    ids = {hit.result_id for hit in selected}
    pool = [hit for hit in hits[limit:] if hit.result_id not in ids and not hit.is_repost_like]
    pool.sort(key=lambda hit: shared.get(hit.result_id, 0), reverse=True)
    for claim in dict.fromkeys(claims):
        if not slots:
            break
        for hit in pool:
            if hit.result_id in ids:
                continue
            if not matches_refinement_claim(claim, (hit.snippet, bodies.get(hit.result_id, ""))):
                continue
            selected[slots.pop()] = hit
            ids.add(hit.result_id)
            if selected_for is not None:
                selected_for[hit.result_id] = claim
            break
    return selected


def rank_results(
    results: list[SearchResult],
    query_text: str,
    event_title: str = "",
    limit: int = 8,
) -> list[SearchResult]:
    """Return results sorted by relevance score, limited to top N.

    Uses semantic embedding reranking when configured (EVIDENCE_RERANK_ENABLED +
    model + key), else the token-overlap scorer. The semantic path is best-effort:
    any failure logs a warning and falls back to tokens, so output is never worse
    than the token baseline."""
    if get_settings().evidence_rerank_ready:
        try:
            from backend.app.services.embedding_ranker import rank_by_embedding

            return rank_by_embedding(
                results, query_text=query_text, event_title=event_title, limit=limit
            )
        except Exception as exc:  # noqa: BLE001 — any failure must fall back, never raise
            logger.warning(
                "semantic rerank failed (%s: %s); falling back to token scorer",
                type(exc).__name__,
                exc,
            )
    return _rank_by_tokens(results, query_text, event_title, limit)
