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
from urllib.parse import quote_plus, urljoin, urlsplit

from backend.app.core.config import Settings, get_settings
from backend.app.services.progress import emit_api_call, get_retrieval_stage_key
from backend.app.services.retrieval_models import SearchResult
from backend.app.services.retrieval_provider import _authority_score

logger = logging.getLogger(__name__)

_PIYAO_ORIGIN = "https://www.piyao.org.cn"
_PIYAO_SEARCH_URL = f"{_PIYAO_ORIGIN}/s?wd={{query}}"
_PIYAO_HOSTS = {"piyao.org.cn", "www.piyao.org.cn"}
_RESULT_CLASSES = {"result", "search-result", "result-item"}
_NON_METADATA_TAGS = {"a", "h1", "h2", "h3", "h4", "h5", "h6", "script", "style", "template"}
_NON_METADATA_CLASSES = {"title", "headline", "summary", "desc", "description", "section", "tag", "tags", "topic", "label", "badge"}
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

_TITLE_LINK_RE = re.compile(r'<a\b[^>]*?\shref="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
_SNIPPET_CLASSES = re.compile(r"content|desc|summary")
_SNIPPET_RE = re.compile(
    rf'<(p|span)[^>]*class="[^"]*(?:{_SNIPPET_CLASSES.pattern})[^"]*"[^>]*>(.*?)</\1>', re.DOTALL,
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
            classes = (dict(attrs).get("class") or "").split()
            is_card = tag == "li" or not _RESULT_CLASSES.isdisjoint(classes)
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


class _PublicationDateParser(HTMLParser):
    """Read publication fields outside the headline, snippet and topic labels."""

    def __init__(self) -> None:
        super().__init__()
        self._scopes: list[tuple[str, bool, list[str] | None]] = []
        self._fields: dict[str, list[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _VOID_TAGS:
            return
        attributes = dict(attrs)
        class_attribute = attributes.get("class") or ""
        classes = set(class_attribute.split())
        class_parts = {part for name in classes for part in name.split("-")}
        _, excluded, field = self._scopes[-1] if self._scopes else ("", False, None)
        excluded = (
            excluded
            or tag in _NON_METADATA_TAGS
            or not _NON_METADATA_CLASSES.isdisjoint(class_parts)
            or (tag in {"p", "span"} and _SNIPPET_CLASSES.search(class_attribute) is not None)
        )
        if not excluded and field is None and tag in {"time", "span", "p"}:
            kind = "publish-date" if "publish-date" in classes else "date"
            if kind in classes and kind not in self._fields:
                machine_date = attributes.get("datetime") if tag == "time" else None
                self._fields[kind] = [machine_date] if machine_date else []
                if not machine_date:
                    field = self._fields[kind]
        self._scopes.append((tag, excluded, field))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._scopes) - 1, -1, -1):
            if self._scopes[index][0] == tag:
                del self._scopes[index:]
                break

    def handle_data(self, data: str) -> None:
        if self._scopes:
            _, excluded, field = self._scopes[-1]
            if not excluded and field is not None:
                field.append(data)

    def parse(self, item_html: str) -> str:
        self.feed(item_html)
        self.close()
        # Prefer an explicitly labeled publication field over the legacy date class.
        parts = self._fields.get("publish-date", self._fields.get("date", []))
        match = _DATE_RE.search("".join(parts))
        if match:
            try:
                year, month, day = map(int, match.groups())
                return datetime(year, month, day, tzinfo=UTC).isoformat()
            except ValueError:
                pass
        return ""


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
        host = parts.hostname
        if parts.scheme not in {"http", "https"} or host not in _PIYAO_HOSTS or parts.username is not None:
            return None
        default_port = 443 if parts.scheme == "https" else 80
        if parts.port not in {None, default_port} or parts.netloc.endswith(":"):
            return None
    except ValueError:
        return None
    if parts.netloc.lower() != host:
        # Remove only the explicit default port before evidence grouping uses netloc.
        start = href.index("://") + 3
        return f"{href[:start]}{host}{href[start + len(parts.netloc):]}"
    return href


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
            snippet = _TAG_RE.sub("", snippet_match.group(2)).strip() if snippet_match else ""

            published_at = _PublicationDateParser().parse(item_html)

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
