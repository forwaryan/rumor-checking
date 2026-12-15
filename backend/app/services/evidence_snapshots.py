from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from hashlib import sha256
from ipaddress import ip_address
from threading import Lock
from urllib.parse import urlsplit

from backend.app.models.schemas import ClaimResult, EvidenceItem, EvidenceSnapshot, Report
from backend.app.services.evidence_context import PackedBody

_MAX_TEXT = 24000
_MAX_CAPTURE_CHARS = 1000000
_MAX_REPORT_CHARS = 120000
_CAPTURE: ContextVar[EvidenceCapture | None] = ContextVar("evidence_capture", default=None)


def _public_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in {"https", "http"} or not host or parsed.username or parsed.password:
            return False
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            return False
        try:
            address = ip_address(host)
        except ValueError:
            return "." in host
        return address.is_global and not address.is_multicast
    except ValueError:
        return False


class EvidenceCapture:
    def __init__(self) -> None:
        self._snapshots: dict[str, EvidenceSnapshot] = {}
        self._verbatim: dict[int, tuple[EvidenceItem, str, PackedBody]] = {}
        self._chars = 0
        self._lock = Lock()

    def restore(self, report: Report) -> None:
        with self._lock:
            for snapshot in report.evidence_snapshots:
                if snapshot.snapshot_id in self._snapshots:
                    continue
                if not _public_url(snapshot.url) or (snapshot.final_url and not _public_url(snapshot.final_url)):
                    continue
                if len(self._snapshots) >= 128 or self._chars + len(snapshot.text) > _MAX_CAPTURE_CHARS:
                    break
                self._snapshots[snapshot.snapshot_id] = snapshot
                self._chars += len(snapshot.text)

    def record(self, *, url: str, text: str, kind: str, acquisition: str, extractor: str,
               final_url: str | None = None, truncated: bool = False, only_if_missing: bool = False) -> None:
        url = url.strip()
        if not text.strip() or not _public_url(url) or (final_url and not _public_url(final_url)):
            return
        retained = text[:_MAX_TEXT]
        truncated = truncated or len(text) > len(retained)
        digest = sha256(retained.encode()).hexdigest()
        identity = json.dumps([url, final_url, kind, extractor, digest, truncated], separators=(",", ":"))
        snapshot_id = sha256(identity.encode()).hexdigest()
        with self._lock:
            if snapshot_id in self._snapshots:
                return
            if only_if_missing and any(snapshot.url == url and snapshot.kind == kind for snapshot in self._snapshots.values()):
                return
            if len(self._snapshots) >= 128 or self._chars + len(retained) > _MAX_CAPTURE_CHARS:
                return
            self._snapshots[snapshot_id] = EvidenceSnapshot(
                snapshot_id=snapshot_id, url=url, final_url=final_url, kind=kind, text=retained,
                text_sha256=digest, captured_at=datetime.now(UTC).isoformat(), acquisition=acquisition,
                extractor=extractor, truncated=truncated,
            )
            self._chars += len(retained)

    def remember_quote(self, item: EvidenceItem, raw: str, body: PackedBody) -> None:
        with self._lock:
            self._verbatim[id(item)] = (item, raw, body)

    def bind_report(self, report: Report) -> Report:
        cited = [item for claim in report.claim_results for item in claim.evidence] + list(report.sources)
        if not cited and not report.retrieval_hits and not report.evidence_snapshots:
            return report
        bindings, hits, selected = self._bind_evidence(cited, report.retrieval_hits)

        def bind(item: EvidenceItem) -> EvidenceItem:
            # Restore only the literal model response, after verdicts and snapshot selection.
            bound = _apply_binding(item, bindings)
            saved = self._verbatim.get(id(item))
            if bound.quote_status != "unmatched" or not saved or saved[0] is not item:
                return bound
            _, raw, body = saved
            for snapshot in selected:
                if (snapshot.snapshot_id != bound.snapshot_id or snapshot.kind != "page_text"
                        or snapshot.url != item.url or snapshot.text_sha256 != body.text_sha256):
                    continue
                start = snapshot.text.find(raw)
                if start >= 0 and snapshot.text.find(raw, start + 1) < 0 and body.covers(start, start + len(raw)):
                    return bound.model_copy(update={
                        "stance_quote": raw, "quote_status": "matched", "quote_start": start,
                        "quote_end": start + len(raw),
                    })
            return bound

        return report.model_copy(update={
            "claim_results": [claim.model_copy(update={"evidence": [bind(item) for item in claim.evidence]})
                              for claim in report.claim_results],
            "sources": [bind(item) for item in report.sources],
            "retrieval_hits": hits,
            "evidence_snapshots": selected,
        })

    def _bind_evidence(
        self, cited: list[EvidenceItem], retrieval_hits: list[EvidenceItem],
    ) -> tuple[dict[tuple[str, str | None], EvidenceItem], list[EvidenceItem], list[EvidenceSnapshot]]:
        with self._lock:
            captured = list(self._snapshots.values())
        selected: dict[str, EvidenceSnapshot] = {}
        chars = 0

        def retain(snapshot: EvidenceSnapshot | None) -> bool:
            nonlocal chars
            if snapshot is None:
                return False
            if snapshot.snapshot_id in selected:
                return True
            if len(selected) >= 24 or chars + len(snapshot.text) > _MAX_REPORT_CHARS:
                return False
            selected[snapshot.snapshot_id] = snapshot
            chars += len(snapshot.text)
            return True

        candidates_by_url = {
            url: sorted((snapshot for snapshot in reversed(captured) if snapshot.url == url),
                        key=lambda snapshot: snapshot.kind != "page_text")
            for url in dict.fromkeys(item.url for item in cited)
        }
        bindings: dict[tuple[str, str | None], EvidenceItem] = {}
        for item in cited:
            candidates = candidates_by_url[item.url]
            quote = item.stance_quote
            matched = next((snapshot for snapshot in candidates if quote and quote in snapshot.text), None)
            preferred = matched or next(iter(candidates), None)
            retained = retain(preferred)
            updates = {"snapshot_id": preferred.snapshot_id if retained else None,
                       "quote_status": "not_provided" if not quote else "unavailable",
                       "quote_start": None, "quote_end": None}
            if quote and retained:
                updates["quote_status"] = "matched" if matched else "unmatched"
                if matched:
                    updates["quote_start"] = matched.text.index(quote)
                    updates["quote_end"] = updates["quote_start"] + len(quote)
            bindings[item.url, quote] = item.model_copy(update=updates)
        for candidates in candidates_by_url.values():
            for snapshot in candidates:
                if snapshot.kind == "page_text":
                    retain(snapshot)

        # Candidate text is for manual review. Spend only the capacity left
        # after retaining the existing citation snapshots and their page bodies.
        page_by_url = {snapshot.url: snapshot for snapshot in captured if snapshot.kind == "page_text"}

        def bind_hit(item: EvidenceItem) -> EvidenceItem:
            if item.url in candidates_by_url:
                return _apply_binding(item, bindings)
            snapshot = page_by_url.get(item.url)
            if snapshot is None or not retain(snapshot):
                return _apply_binding(item, bindings)
            return item.model_copy(update={
                "snapshot_id": snapshot.snapshot_id, "stance": None, "stance_quote": None,
                "quote_status": "not_provided", "quote_start": None, "quote_end": None,
            })

        return bindings, [bind_hit(item) for item in retrieval_hits], list(selected.values())


def _apply_binding(item: EvidenceItem, bindings: dict[tuple[str, str | None], EvidenceItem]) -> EvidenceItem:
    reference = bindings.get((item.url, item.stance_quote))
    if reference is None:
        return item.model_copy(update={"snapshot_id": None, "quote_status": "unavailable" if item.stance_quote else "not_provided",
                                       "quote_start": None, "quote_end": None})
    return item.model_copy(update={key: getattr(reference, key) for key in
                                   ("snapshot_id", "quote_status", "quote_start", "quote_end")})


@contextmanager
def evidence_capture():
    capture = EvidenceCapture()
    token = _CAPTURE.set(capture)
    try:
        yield capture
    finally:
        _CAPTURE.reset(token)


def capture_evidence_text(**kwargs) -> None:
    capture = _CAPTURE.get()
    if capture is not None:
        from backend.app.services.run_control import check_run_control
        check_run_control()
        capture.record(**kwargs)


def remember_page_quote(item: EvidenceItem, raw: str, body: PackedBody | None) -> None:
    capture = _CAPTURE.get()
    if capture is not None and body is not None and len(raw) <= 400:
        capture.remember_quote(item, raw, body)


def bind_captured_report(report: Report) -> Report:
    capture = _CAPTURE.get()
    return capture.bind_report(report) if capture is not None else report


def anchorable_claim_quotes(claims: list[ClaimResult]) -> set[tuple[str, str]]:
    """Check claim citations in report order against the report snapshot limits."""
    capture = _CAPTURE.get()
    if capture is None:
        return set()
    bindings, _, _ = capture._bind_evidence([item for claim in claims for item in claim.evidence], [])
    return {
        (item.url, item.stance_quote) for item in bindings.values()
        if item.stance_quote and item.quote_status == "matched"
    }


def capture_retrieval_bundle(bundle) -> None:
    if _CAPTURE.get() is None or bundle is None:
        return
    for result in bundle.canonical_results:
        if result.case_id == "real_search":
            capture_evidence_text(url=result.url, text=result.snippet, kind="search_snippet",
                                  acquisition="retrieved", extractor="search-snippet-v1")


def restore_captured_evidence(bundle, bodies: dict[str, str], report: Report | None = None) -> None:
    capture = _CAPTURE.get()
    if capture is None:
        return
    if report is not None:
        capture.restore(report)
    capture_retrieval_bundle(bundle)
    if bundle is None:
        return
    for result in bundle.canonical_results:
        body = result.snippet if result.case_id == "supplemental" else bodies.get(result.result_id)
        if body and result.case_id in {"real_search", "supplemental"}:
            capture_evidence_text(url=result.url, text=body, kind="page_text", acquisition="restored",
                                  extractor="article-v1" if result.case_id == "supplemental" else "checkpoint-text-v1",
                                  truncated=result.case_id != "supplemental", only_if_missing=True)
