"""Chinese Internet Joint Rumor Debunking Platform (中国互联网联合辟谣平台) provider.

Queries piyao.org.cn for official debunking articles. This is THE authoritative
rumor-debunking source in mainland China — articles here represent formal
government/media verdicts on specific rumors. A hit from this source should
receive S-tier weighting in the verdict engine.

Uses the site's search endpoint with plain httpx. No authentication required.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from html import unescape
from html.parser import HTMLParser
from urllib.parse import quote_plus, urljoin, urlsplit, urlunsplit

from backend.app.core.config import Settings, get_settings
from backend.app.services.progress import emit_api_call, get_retrieval_stage_key
from backend.app.services.retrieval_models import SearchResult
from backend.app.services.retrieval_provider import _authority_score

logger = logging.getLogger(__name__)

_PIYAO_ORIGIN = "https://www.piyao.org.cn"
_PIYAO_SEARCH_URL = f"{_PIYAO_ORIGIN}/s?wd={{query}}"
_PIYAO_HOSTS = {"piyao.org.cn", "www.piyao.org.cn"}

_TITLE_LINK_RE = re.compile(r'<a\b[^>]*?\shref="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
_SNIPPET_RE = re.compile(r'<(?:p|span)[^>]*class="[^"]*(?:content|desc|summary)[^"]*"[^>]*>(.*?)</(?:p|span)>', re.DOTALL)
_PUBLICATION_FIELD_RE = re.compile(
    r"""<(?P<tag>time|span|p)\b[^>]*\sclass=(?P<quote>["'])(?:[^"']*\s)?(?:date|publish-date)"""
    r"""(?:\s[^"']*)?(?P=quote)[^>]*>(?P<text>.*?)</(?P=tag)>""",
    re.DOTALL,
)
_DATE_RE = re.compile(r'(?<!\d)(\d{4})[-.年/](\d{1,2})[-.月/](\d{1,2})(?!\d)')
_TAG_RE = re.compile(r"<[^>]+>")


class _ResultCardParser(HTMLParser):
    """Keep each result's original markup within its own container."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self._html = html
        self._line_offsets = [0, *(match.end() for match in re.finditer("\n", html))]
        self._starts: dict[str, list[int | None]] = {"div": [], "li": []}
        self._cards: dict[str, list[tuple[int, str]]] = {"div": [], "li": []}
        self.feed(html)
        self.close()

    def _offset(self) -> int:
        line, column = self.getpos()
        return self._line_offsets[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._starts:
            is_card = tag == "li" or "result" in (dict(attrs).get("class") or "")
            start = self._offset() + len(self.get_starttag_text()) if is_card else None
            self._starts[tag].append(start)

    def handle_endtag(self, tag: str) -> None:
        if not self._starts.get(tag):
            return
        start = self._starts[tag].pop()
        if start is None:
            return
        cards = self._cards[tag]
        # A result-like wrapper can contain actual cards of the same kind.
        if cards and cards[-1][0] > start:
            return
        item = self._html[start:self._offset()]
        if _TITLE_LINK_RE.search(item):
            cards.append((start, item))

    def items(self) -> list[str]:
        return [item for _, item in self._cards["div"] or self._cards["li"]]


def _official_article_url(href: str) -> str | None:
    href = unescape(href).strip()
    # Browsers can reinterpret backslashes or discard control characters.
    if not href or re.search(r"[\x00-\x20\x7f\\]", href):
        return None
    try:
        if href.startswith("//"):
            href = f"https:{href}"
        parts = urlsplit(href)
        if not parts.scheme:
            href = urljoin(_PIYAO_ORIGIN, href)
            parts = urlsplit(href)
        port = parts.port  # Reject malformed ports in the URL authority.
        if parts.scheme in {"http", "https"} and parts.hostname in _PIYAO_HOSTS and parts.username is None:
            # The evidence grouping uses netloc. Collapse only the default port.
            if port == (443 if parts.scheme == "https" else 80):
                return urlunsplit((parts.scheme, parts.hostname, parts.path, parts.query, parts.fragment))
            return href
    except ValueError:
        pass
    return None


class PiyaoSearchProvider:
    name = "piyao"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    @property
    def enabled(self) -> bool:
        return getattr(self.settings, "piyao_search_enabled", True)

    def search(self, query_text: str, *, max_results: int = 5) -> list[SearchResult]:
        if not self.enabled:
            return []

        stage_key = get_retrieval_stage_key() or "retrieval_initial"
        url = _PIYAO_SEARCH_URL.format(query=quote_plus(query_text))

        emit_api_call(
            stage_key=stage_key,
            call_type="http",
            status="running",
            title="辟谣平台检索",
            summary=f"正在通过中国互联网联合辟谣平台搜索「{query_text[:20]}」。",
            details=[f"query={query_text}"],
        )

        t0 = time.monotonic()
        try:
            import httpx

            read_timeout = max(float(self.settings.retrieval_timeout_seconds), 1.0)
            response = httpx.get(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                },
                timeout=read_timeout,
                follow_redirects=True,
            )
            elapsed_ms = int((time.monotonic() - t0) * 1000)

            if response.status_code != 200:
                emit_api_call(
                    stage_key=stage_key,
                    call_type="http",
                    status="warning",
                    title="辟谣平台检索失败",
                    summary=f"HTTP {response.status_code}，耗时 {elapsed_ms}ms。",
                    details=[f"status_code={response.status_code}"],
                )
                return []

            html = response.text
            results = self._parse_results(html, query_text, max_results)

            emit_api_call(
                stage_key=stage_key,
                call_type="http",
                status="completed",
                title="辟谣平台检索完成",
                summary=f"获取 {len(results)} 条辟谣平台结果，耗时 {elapsed_ms}ms。",
                details=[f"results={len(results)}", f"elapsed_ms={elapsed_ms}"],
            )
            return results

        except Exception as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            logger.warning("piyao_search_failed error=%s elapsed_ms=%d", exc, elapsed_ms)
            emit_api_call(
                stage_key=stage_key,
                call_type="http",
                status="warning",
                title="辟谣平台检索异常",
                summary=f"{exc.__class__.__name__}，耗时 {elapsed_ms}ms。",
                details=[f"error={exc.__class__.__name__}"],
            )
            return []

    def _parse_results(self, html: str, query_text: str, max_results: int) -> list[SearchResult]:
        results: list[SearchResult] = []

        for i, item_html in enumerate(_ResultCardParser(html).items()):
            if len(results) >= max_results:
                break
            link_match = _TITLE_LINK_RE.search(item_html)
            if not link_match:
                continue

            href = _official_article_url(link_match.group(1))
            title = _TAG_RE.sub("", link_match.group(2)).strip()
            if not href or not title:
                continue

            snippet_match = _SNIPPET_RE.search(item_html)
            snippet = _TAG_RE.sub("", snippet_match.group(1)).strip() if snippet_match else ""

            field = _PUBLICATION_FIELD_RE.search(item_html)
            date_match = _DATE_RE.search(_TAG_RE.sub("", field.group("text"))) if field else None
            published_at = ""
            if date_match:
                try:
                    y, m, d = int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3))
                    published_at = datetime(y, m, d, tzinfo=UTC).isoformat()
                except (ValueError, OverflowError):
                    pass

            results.append(SearchResult(
                result_id=f"piyao_{i}",
                case_id="real_search",
                query=query_text,
                title=title,
                url=href,
                snippet=snippet[:300],
                source_name="中国互联网联合辟谣平台",
                source_tier="S",
                authority_score=_authority_score(href, "中国互联网联合辟谣平台", "S", title),
                source_category="official_debunking",
                published_at=published_at,
                query_label=query_text,
            ))

        return results
