"""Bounded evidence observations for the current durable worker's completion event."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime
from threading import Lock, local

from backend.app.models.schemas import EvidenceObservation, Report
from backend.app.services.contract_utils import ensure_datetime_string_or_empty
from backend.app.services.progress import get_progress_callback, stage_elapsed_ms, timing_stage_key


def _hit_key(item) -> int:
    # Match only fields carried unchanged by SearchResult.to_evidence, including
    # its date normalization. Never persist this process-local hash or its inputs.
    return hash((item.url, item.title, item.snippet, item.source_name, item.source_tier,
                 ensure_datetime_string_or_empty(item.published_at)))


class EvidenceTrace:
    def __init__(self):
        self.lock = Lock()
        self.batch = local()
        self.first_issue = None
        self.rounds = set()
        self.raw = self.canonical = 0
        self.fetches = self.failures = 0
        self.packs = self.blocked = self.rejected = 0
        self.fetch = {}
        self.result_ids = defaultdict(set)
        self.packing = defaultdict(set)
        self.accepted_ids = Counter()
        self.rejected_ids = Counter()
        self.starts = {}
        self.durations = {}
        self.failed = False

    def issue(self, reason):
        self.first_issue = self.first_issue or reason

    def retrieval(self, counts):
        status = {"ok": "completed", "empty": "empty", "error": "failed", "partial": "partial"}.get(counts["status"], "unknown")
        self.rounds.add(status)
        if status in {"failed", "partial", "empty"}:
            self.issue("retrieval_" + status)
        if status != "failed":
            self.raw += counts["raw_result_count"]
            self.canonical += counts["canonical_result_count"]

    def stage(self, event):
        key = timing_stage_key(event.get("stage_key", ""))
        if event.get("type") != "stage" or key not in {"retrieval_initial", "investigation_fetch", "agent_synthesis"}:
            return
        status = event["status"]
        timestamp = datetime.fromisoformat(event["emitted_at"])
        if status == "running":
            self.starts.setdefault(key, timestamp)
        elif status in {"completed", "error", "warning"} and key in self.starts:
            elapsed = stage_elapsed_ms(self.starts[key], timestamp)
            if elapsed is not None:
                self.durations[key] = elapsed
        if key == "agent_synthesis" and status in {"warning", "error"}:
            self.issue("synthesis_warning")

    def fetched(self, target, success):
        self.fetches += 1
        key = _hit_key(target)
        self.result_ids[key].add(hash(target.result_id))
        self.fetch[key] = "completed" if success else "failed"
        if not success:
            self.failures += 1
            self.issue("fetch_failed")

    def blocked_pack(self):
        self.blocked += 1
        self.issue("pack_over_budget")

    def packed(self, candidates, prompt):
        self.packs += 1
        # Process-local join keys only. Never persist result IDs, URLs or hashes.
        # Each batch resolves duplicate IDs in its own ranked order before this call.
        self.batch.keys = {}
        visible = set(prompt.visible_result_ids)
        for rid, item in candidates.items():
            key = _hit_key(item)
            self.result_ids[key].add(hash(rid))
            self.batch.keys[hash(rid)] = key
            if rid in prompt.retained_excerpts:
                # L1 contributes at most one excerpt. Remaining excerpts are L2.
                state = "body"
                if rid in prompt.retained_summaries:
                    state = "both" if len(prompt.retained_excerpts[rid]) > 1 else "summary"
            elif rid in prompt.budget_omissions:
                state = "over_budget"
                self.issue("pack_over_budget")
            elif rid in visible:
                state = "index_only"
            else:
                state = "unknown"
            self.packing[key].add(state)

    def lookup(self, result_id, accepted):
        key = getattr(self.batch, "keys", {}).get(hash(result_id))
        if key is not None:
            (self.accepted_ids if accepted else self.rejected_ids)[key] += 1
        if not accepted:
            self.rejected += 1
            self.issue("id_rejected")

    def finish(self, report: Report | None, stopped: str | None):
        rounds = self.rounds
        retrieval = next(iter(rounds), "not_run") if len(rounds) <= 1 else "partial"
        quotes = Counter()
        hits = None
        if report is not None:
            cited = set()
            for claim in report.claim_results:
                for item in claim.evidence:
                    cited.add(_hit_key(item))
                    quotes[item.quote_status] += 1
                    if item.quote_status in {"unmatched", "unavailable"}:
                        self.issue("quote_" + item.quote_status)
            hits = []
            keys = [_hit_key(item) for item in report.retrieval_hits]
            occurrences = Counter(keys)
            for i, key in enumerate(keys[:8], 1):
                # The report drops result IDs. Repeated rows, including candidates
                # outside its display limit, cannot inherit one another's counts.
                if occurrences[key] > 1 or len(self.result_ids[key]) > 1:
                    hits.append(dict(index=i, fetch="unknown", packing="unknown",
                                     accepted=None, rejected=None, citation="unknown"))
                    continue
                states = self.packing[key]
                packing = "unknown" if self.packs or self.blocked else "not_run"
                if states:
                    packing = next(iter(states)) if len(states) == 1 else "mixed"
                hits.append(dict(index=i, fetch=self.fetch.get(key, "not_run"), packing=packing,
                                 accepted=self.accepted_ids[key], rejected=self.rejected_ids[key],
                                 citation="cited" if key in cited else "not_cited"))
        elif stopped in {"agent_timeout", "deadline_exceeded"}:
            self.issue(stopped)
        elif stopped in {"call_budget_exhausted", "token_budget_exhausted"}:
            self.issue("budget_exhausted")
        elif not stopped:
            self.issue("run_failed")
        return EvidenceObservation(
            first_issue=self.first_issue, retrieval=retrieval,
            raw_results=self.raw if rounds - {"failed"} else None,
            canonical_results=self.canonical if rounds - {"failed"} else None,
            initial_retrieval_ms=self.durations.get("retrieval_initial"),
            fetch_ms=self.durations.get("investigation_fetch"), synthesis_ms=self.durations.get("agent_synthesis"),
            fetches=self.fetches, fetch_failures=self.failures, packs=self.packs, blocked_packs=self.blocked,
            rejected_ids=self.rejected, matched_quotes=quotes["matched"] if report else None,
            unmatched_quotes=quotes["unmatched"] if report else None, unavailable_quotes=quotes["unavailable"] if report else None,
            verdicts=[claim.verdict for claim in report.claim_results] if report else None, hits=hits,
        ).model_dump(mode="json")


def observe(method, *args):
    """Never dispatch, retry or log on diagnostic failure. Drop incomplete observations."""
    trace = getattr(get_progress_callback(), "evidence_trace", None)
    if not isinstance(trace, EvidenceTrace):
        return None
    with trace.lock:
        if not trace.failed:
            try:
                return method(trace, *args)
            except Exception:
                trace.failed = True
    return None


def completion_fields(run_id: str, report=None, *, stopped=None) -> dict:
    # A cancellation may come from a different HTTP request with no worker context.
    if getattr(get_progress_callback(), "run_id", None) != run_id:
        return {}
    data = observe(EvidenceTrace.finish, report, stopped)
    return {"diagnostics": data} if data is not None else {}


def read_observation(raw: str | None, run_id: str) -> EvidenceObservation | None:
    if raw:
        try:
            event = json.loads(raw)
            if isinstance(event, dict) and event.get("type") == "complete" and event.get("run_id") == run_id:
                return EvidenceObservation.model_validate(event.get("diagnostics"), strict=True)
        except (ValueError, TypeError, RecursionError):
            pass
    return None
