"""Fetch page content for top search results to provide richer grounding
for claim correction. Never crashes the pipeline — returns {} on any failure."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import TYPE_CHECKING

from backend.app.services.cache_policy import requires_fresh_evidence
from backend.app.services.evidence_snapshots import capture_evidence_text
from backend.app.services.http_reliability import reliable_get
from backend.app.services.retrieval_models import TIER_WEIGHTS, SearchResult
from backend.app.services.run_control import check_run_control
from backend.app.services.url_validator import is_safe_url

if TYPE_CHECKING:
    from backend.app.services.url_fetch_cache import UrlFetchCache

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style|noscript)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WHITESPACE_RE = re.compile(r"\s+")
_DIGIT_RE = re.compile(r"\d")
_CHINESE_SEG_RE = re.compile(r"[一-鿿]{20,}")

# Cache namespace for this module's entries. page_fetcher stores RAW html in
# MockFetchResult.body and tag-strips it on read; UrlContentExtractor (the
# fetch_url tool) stores already-extracted article text in the same field. They
# share one UrlFetchCache keyed by URL, so without a namespace a raw-HTML write
# here would be served verbatim to the extractor path (and vice versa). Keep the
# two formats in disjoint keyspaces.
_CACHE_NAMESPACE = "raw_html"

_cache: UrlFetchCache | None = None
_MAX_RESULTS = 5
_PageRequest = tuple[str, float, int, bool]


@dataclass
class _PageReads:
    cache: UrlFetchCache | None
    snippets: dict[_PageRequest, str] = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)


_page_reads: ContextVar[_PageReads | None] = ContextVar("page_reads", default=None)


@contextmanager
def page_fetch_scope() -> Iterator[None]:
    token = _page_reads.set(_PageReads(cache=_cache))
    try:
        yield
    finally:
        _page_reads.reset(token)


def set_page_fetch_cache(cache: UrlFetchCache | None) -> None:
    """Inject the existing on-disk cache for page fetches."""
    global _cache
    _cache = cache


def _strip_tags(html: str) -> str:
    """Remove HTML tags and collapse whitespace.

    Drops <script>/<style>/<noscript> blocks *before* tag removal — otherwise
    their inner text (CSS rules, JS) would survive stripping and pollute the
    body with noise like ``.g-layout-wrap{height:2.7rem}``."""
    text = _SCRIPT_STYLE_RE.sub(" ", html)
    text = _TAG_RE.sub(" ", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def _extract_key_paragraphs(text: str, max_chars: int = 800) -> str:
    """Extract the most relevant paragraphs from page text.

    Strategy:
    - Split into paragraphs (segments > 40 chars separated by newlines/double-spaces)
    - Score by: contains digits, contains substantial Chinese text, not too short
    - Return top-2 paragraphs up to max_chars total
    """
    raw_segments = re.split(r"\n\n+|\n", text)
    paragraphs = [seg.strip() for seg in raw_segments if len(seg.strip()) > 40]

    if not paragraphs:
        raw_segments = re.split(r"\s{3,}", text)
        paragraphs = [seg.strip() for seg in raw_segments if len(seg.strip()) > 40]

    if not paragraphs:
        return text[:max_chars]

    def _score(para: str) -> float:
        score = 0.0
        if _DIGIT_RE.search(para):
            score += 3.0
        if _CHINESE_SEG_RE.search(para):
            score += 2.0
        score += min(len(para) / 200.0, 2.0)
        if len(para) < 60:
            score -= 1.0
        return score

    scored = sorted(paragraphs, key=_score, reverse=True)

    selected: list[str] = []
    total = 0
    for para in scored[:2]:
        if total + len(para) > max_chars:
            remaining = max_chars - total
            if remaining > 40:
                selected.append(para[:remaining])
            break
        selected.append(para)
        total += len(para)

    return "\n\n".join(selected) if selected else text[:max_chars]


def _fetch_single_page(url: str) -> str | None:
    """Return key paragraphs from one public page."""
    check_run_control()
    if not is_safe_url(url):
        return None
    from backend.app.core.config import get_settings
    settings = get_settings()
    cache = _cache if settings.url_fetch_cache_enabled else None
    fresh = requires_fresh_evidence()
    reads = _page_reads.get()
    key = None
    if cache is not None and reads is not None and reads.cache is cache:
        # This reader always uses the same public GET, header, redirect and byte limits.
        key = (url, settings.url_fetch_timeout_seconds, settings.url_fetch_max_retries, fresh)
        with reads.lock:
            snippet = reads.snippets.get(key)
        if snippet is not None:
            check_run_control()
            return snippet

    if cache is not None and not fresh:
        try:
            cached = cache.read(url=url, namespace=_CACHE_NAMESPACE)
            if cached is not None and cached.body:
                text = _strip_tags(cached.body)
                capture_evidence_text(url=url, final_url=cached.final_url, text=text, kind="page_text",
                                      acquisition="cached", extractor="tag-strip-v1")
                return _extract_key_paragraphs(text)
        except Exception:
            pass

    # Live fetch — retry transient faults (timeout / connection / 5xx) with
    # backoff so a momentary blip does not silently drop this evidence page.
    resp = reliable_get(
        url,
        timeout=settings.url_fetch_timeout_seconds,
        max_retries=settings.url_fetch_max_retries,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (compatible; RumorCheck/1.0)"},
    )
    if resp.status_code != 200:
        return None
    from backend.app.services.url_content_extractor import UrlContentExtractor

    decoded_html = (
        UrlContentExtractor(settings=settings)._decode_response(resp)
        if hasattr(resp, "content") else resp.text
    )
    text = _strip_tags(decoded_html)
    capture_evidence_text(url=url, final_url=str(resp.url), text=text, kind="page_text",
                          acquisition="fetched", extractor="tag-strip-v1")

    if not text:
        return None
    if cache is not None:
        try:
            from backend.app.models.schemas import MockFetchResult
            cache.write(url=url, result=MockFetchResult(status="ok", body=decoded_html, final_url=str(resp.url)), namespace=_CACHE_NAMESPACE)
        except Exception:
            pass

    snippet = _extract_key_paragraphs(text)
    if reads is not None and key is not None and snippet:
        # Keep only completed live reads, bounded by the usual top-page limit.
        with reads.lock:
            if len(reads.snippets) < _MAX_RESULTS:
                reads.snippets.setdefault(key, snippet)
    return snippet


def fetch_page_snippets(
    results: list[SearchResult],
    max_results: int = _MAX_RESULTS,
) -> dict[str, str]:
    """Fetch page body text for the top search results sorted by source tier.

    Returns a dict of {url: key_paragraphs} with up to 800 chars per page.
    Keyed by URL because the sole consumer (claim_correction) looks bodies up by
    each evidence item's ``url``. Silently returns empty dict on any failure
    (never crashes the pipeline)."""
    if not results:
        return {}
    real_results = [
        r for r in results
        if r.url
        and r.url.startswith(("http://", "https://"))
        and r.case_id == "real_search"
    ]
    if not real_results:
        return {}

    try:
        sorted_results = sorted(
            real_results,
            key=lambda r: TIER_WEIGHTS.get(r.source_tier, 0),
            reverse=True,
        )
        top = sorted_results[:max_results]

        bodies: dict[str, str] = {}
        for result in top:
            try:
                snippet = _fetch_single_page(result.url)
                if snippet:
                    bodies[result.url] = snippet
            except Exception:
                continue

        return bodies

    except Exception as exc:
        logger.debug("fetch_page_snippets failed: %s", exc)
        return {}
