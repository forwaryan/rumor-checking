from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from typing import Any

import httpx

from backend.app.core.config import Settings, get_settings
from backend.app.models.schemas import MockFetchResult
from backend.app.services.contract_utils import looks_like_url, source_name_from_url
from backend.app.services.http_reliability import reliable_get
from backend.app.services.url_validator import is_safe_url

logger = logging.getLogger(__name__)

USER_AGENT = "rumor-checking-url-fetcher/0.1"
TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", flags=re.IGNORECASE | re.DOTALL)
H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", flags=re.IGNORECASE | re.DOTALL)
ARTICLE_RE = re.compile(r"<article\b[^>]*>(.*?)</article>", flags=re.IGNORECASE | re.DOTALL)
MAIN_RE = re.compile(r"<main\b[^>]*>(.*?)</main>", flags=re.IGNORECASE | re.DOTALL)
BODY_BLOCK_RE = re.compile(r"<(?:p|h2|h3|li)\b[^>]*>(.*?)</(?:p|h2|h3|li)>", flags=re.IGNORECASE | re.DOTALL)
COMMENT_RE = re.compile(r"<!--.*?-->", flags=re.DOTALL)
UNWANTED_BLOCK_RE = re.compile(
    r"<(script|style|noscript|svg|iframe|footer|nav|aside|form)\b.*?</\1>",
    flags=re.IGNORECASE | re.DOTALL,
)
BLOCK_BREAK_RE = re.compile(r"</?(?:p|div|article|section|main|li|ul|ol|h[1-6]|br)\b[^>]*>", flags=re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]+>")
UNWANTED_TEXT_RE = re.compile(
    r"(相关阅读|相关推荐|上一篇|下一篇|分享到|扫码|广告|版权声明|责任编辑|点击展开|返回顶部)",
    flags=re.IGNORECASE,
)
PUBLICATION_META_KEYS = ("article:published_time", "publishdate", "pubdate", "datepublished")
PUBLICATION_TIME_PROPERTIES = {"datePublished", "schema:datePublished", "http://schema.org/datePublished", "https://schema.org/datePublished"}
DATE_RE = re.compile(
    r"(?:(?i:published)\s*:\s*)?"
    r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日)?"
    r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2})(\.\d+)?)?(?:\s*(Z|[+-]\d{2}:?[0-5]\d))?)?"
)


class _PageMetadataParser(HTMLParser):
    """Read active metadata without treating comments or templates as page markup."""

    def __init__(self) -> None:
        super().__init__()
        self.meta_tags: list[dict[str, str | None]] = []
        self.json_ld_payloads: list[str] = []
        self.publication_times: list[str] = []
        self._template_depth = 0
        self._script_text: list[str] | None = None
        self._time_text: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "template":
            self._template_depth += 1
        if self._template_depth or tag not in {"meta", "script", "time"}:
            return
        attributes = dict(attrs)
        if tag == "meta":
            self.meta_tags.append(attributes)
        elif tag == "script":
            if (attributes.get("type") or "").strip().lower() == "application/ld+json":
                self._script_text = []
        else:
            properties = (attributes.get("itemprop") or "").split() + (attributes.get("property") or "").split()
            if "pubdate" in attributes or not PUBLICATION_TIME_PROPERTIES.isdisjoint(properties):
                if value := attributes.get("datetime"):
                    self.publication_times.append(value)
                else:
                    self._time_text = []

    def handle_endtag(self, tag: str) -> None:
        if self._template_depth:
            if tag == "template":
                self._template_depth -= 1
            return
        if tag == "script" and self._script_text is not None:
            self.json_ld_payloads.append("".join(self._script_text))
            self._script_text = None
        elif tag == "time" and self._time_text is not None:
            self.publication_times.append("".join(self._time_text))
            self._time_text = None

    def handle_data(self, data: str) -> None:
        if self._template_depth:
            return
        if self._script_text is not None:
            self._script_text.append(data)
        elif self._time_text is not None:
            self._time_text.append(data)


class UrlContentExtractor:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def extract(self, url: str) -> MockFetchResult:
        normalized_url = url.strip()
        source_name = source_name_from_url(normalized_url)
        if not looks_like_url(normalized_url):
            return MockFetchResult(
                status="error",
                source_name=source_name,
                final_url=normalized_url,
                fallback_reason="url_invalid",
                error_message="invalid_url",
            )
        if not is_safe_url(normalized_url):
            return MockFetchResult(
                status="error",
                source_name=source_name,
                final_url=normalized_url,
                fallback_reason="url_blocked_ssrf",
                error_message="blocked_internal_url",
            )

        try:
            response = self._fetch(normalized_url)
        except httpx.TimeoutException:
            logger.warning("url_fetch_timeout url=%s", normalized_url)
            return MockFetchResult(
                status="timeout",
                source_name=source_name,
                final_url=normalized_url,
                fallback_reason="url_fetch_timeout",
                error_message="timeout",
            )
        except httpx.HTTPError as exc:
            logger.warning("url_fetch_failed url=%s error_type=%s", normalized_url, exc.__class__.__name__)
            return MockFetchResult(
                status="error",
                source_name=source_name,
                final_url=normalized_url,
                fallback_reason="url_fetch_failed",
                error_message=exc.__class__.__name__,
            )
        except Exception as exc:
            logger.warning("url_extract_unexpected_error url=%s error_type=%s", normalized_url, exc.__class__.__name__)
            return MockFetchResult(
                status="error",
                source_name=source_name,
                final_url=normalized_url,
                fallback_reason="url_fetch_failed",
                error_message=exc.__class__.__name__,
            )

        final_url = str(response.url)
        source_name = source_name_from_url(final_url) or source_name
        content_type = response.headers.get("content-type", "").lower()
        html = self._decode_response(response)[: self.settings.url_fetch_max_chars]

        if not self._looks_like_html(content_type, html):
            return MockFetchResult(
                status="unsupported",
                source_name=source_name,
                final_url=final_url,
                content_type=content_type or None,
                fallback_reason="url_content_unsupported",
                error_message="unsupported_content_type",
            )

        return self._extract_from_html(
            html=html,
            final_url=final_url,
            content_type=content_type,
            fallback_source_name=source_name,
        )

    def _fetch(self, url: str) -> httpx.Response:
        response = reliable_get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
            },
            follow_redirects=True,
            timeout=self.settings.url_fetch_timeout_seconds,
            max_retries=self.settings.url_fetch_max_retries,
        )
        response.raise_for_status()
        return response

    def _decode_response(self, response: httpx.Response) -> str:
        """Decode the response body honoring the page's declared charset.

        Chinese news sites (chinanews, sina, sohu, ...) frequently serve GBK /
        GB2312 / GB18030 content but declare it only in an HTML <meta charset>
        tag, not the HTTP Content-Type header. httpx's ``.text`` then defaults to
        UTF-8 and produces mojibake. We prefer the HTTP-header charset, fall back
        to the <meta> charset sniffed from the raw bytes, then GB18030 (a superset
        of GBK that also decodes UTF-8-incompatible legacy pages), and finally
        httpx's own best guess."""
        raw = response.content
        # 1. Explicit charset in the HTTP header wins.
        header_charset = response.charset_encoding
        if header_charset:
            try:
                return raw.decode(header_charset, errors="replace")
            except (LookupError, UnicodeDecodeError):
                pass
        # 2. Sniff <meta charset=...> / <meta http-equiv content="...charset=..."> from bytes.
        meta_charset = self._sniff_meta_charset(raw)
        if meta_charset:
            try:
                return raw.decode(meta_charset, errors="replace")
            except (LookupError, UnicodeDecodeError):
                pass
        # 3. Try UTF-8 strictly; if it fails, the page is very likely a GB-family
        #    legacy encoding, so decode as GB18030 (superset of GBK/GB2312).
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            try:
                return raw.decode("gb18030", errors="replace")
            except (LookupError, UnicodeDecodeError):
                pass
        # 4. Last resort: httpx's own detection.
        return response.text

    @staticmethod
    def _sniff_meta_charset(raw: bytes) -> str | None:
        # Only the first ~2KB carries the <head> charset declaration.
        head = raw[:2048].decode("ascii", errors="ignore").lower()
        match = re.search(r'charset\s*=\s*["\']?\s*([a-z0-9_\-]+)', head)
        if not match:
            return None
        charset = match.group(1).strip()
        # Normalize common aliases that Python's codec registry doesn't know.
        aliases = {"gb2312": "gb18030", "gbk": "gb18030", "utf8": "utf-8"}
        return aliases.get(charset, charset)

    def _extract_from_html(
        self,
        *,
        html: str,
        final_url: str,
        content_type: str,
        fallback_source_name: str | None,
    ) -> MockFetchResult:
        metadata = _PageMetadataParser()
        metadata.feed(html)
        metadata.close()
        meta = self._extract_meta_map(metadata.meta_tags)
        json_ld_nodes = self._extract_json_ld_nodes(metadata.json_ld_payloads)

        title = self._pick_first(
            meta.get("og:title"),
            meta.get("twitter:title"),
            meta.get("title"),
            *(self._clean_optional_string(node.get("headline")) for node in json_ld_nodes if isinstance(node, dict)),
            *(self._clean_optional_string(node.get("name")) for node in json_ld_nodes if isinstance(node, dict)),
            self._extract_tag_text(TITLE_RE, html),
            self._extract_tag_text(H1_RE, html),
        )
        source_name = self._pick_first(
            meta.get("og:site_name"),
            meta.get("application-name"),
            meta.get("al:android:app_name"),
            *(self._extract_name_field(node.get("publisher")) for node in json_ld_nodes if isinstance(node, dict)),
            *(self._extract_name_field(node.get("author")) for node in json_ld_nodes if isinstance(node, dict)),
            fallback_source_name,
        )
        # Publication is a distinct role from creation, modification, and unlabeled dates.
        published_at = self._pick_first(
            *(meta.get(key) for key in PUBLICATION_META_KEYS),
            *(self._normalize_date_candidate(node.get("datePublished")) for node in json_ld_nodes),
            *(self._normalize_date_candidate(value) for value in metadata.publication_times),
        )
        description = self._pick_first(
            meta.get("description"),
            meta.get("og:description"),
            meta.get("twitter:description"),
        )
        json_ld_body = self._pick_first(
            *(self._clean_optional_string(node.get("articleBody")) for node in json_ld_nodes if isinstance(node, dict)),
        )
        body = self._extract_body_text(html, json_ld_body=json_ld_body)
        snippet = self._build_snippet(description=description, body=body)
        status = self._determine_status(title=title, body=body, snippet=snippet)
        fallback_reason = None if status == "ok" else self._fallback_reason_for_status(status)

        return MockFetchResult(
            status=status,
            title=title,
            body=body,
            snippet=snippet,
            source_name=source_name,
            published_at=published_at,
            final_url=final_url,
            content_type=content_type or None,
            fallback_reason=fallback_reason,
        )

    def _looks_like_html(self, content_type: str, html: str) -> bool:
        if "html" in content_type or "xhtml" in content_type:
            return True
        sample = html[:500].lower()
        return "<html" in sample or "<article" in sample or "<body" in sample

    def _extract_meta_map(self, meta_tags: list[dict[str, str | None]]) -> dict[str, str]:
        values: dict[str, str] = {}
        for attrs in meta_tags:
            content = self._clean_optional_string(attrs.get("content") or attrs.get("value"))
            if not content:
                continue
            for key in (attrs.get("property"), attrs.get("name"), attrs.get("itemprop")):
                normalized_key = self._clean_optional_string(key)
                if normalized_key:
                    normalized_key = normalized_key.lower()
                    value = self._normalize_date_candidate(content) if normalized_key in PUBLICATION_META_KEYS else content
                    if value:
                        values[normalized_key] = value
        return values

    def _extract_json_ld_nodes(self, payloads: list[str]) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        for raw_payload in payloads:
            payload = raw_payload.strip()
            if not payload:
                continue
            payload = payload.removeprefix("<!--").removesuffix("-->").strip()
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                continue
            for item in self._walk_json_ld(parsed):
                if isinstance(item, dict):
                    nodes.append(item)
        return nodes

    def _walk_json_ld(self, value: Any) -> list[Any]:
        items: list[Any] = []
        if isinstance(value, dict):
            items.append(value)
            for nested in value.values():
                items.extend(self._walk_json_ld(nested))
        elif isinstance(value, list):
            for nested in value:
                items.extend(self._walk_json_ld(nested))
        return items

    def _extract_body_text(self, html: str, *, json_ld_body: str | None) -> str | None:
        candidates = [self._extract_blocks(fragment) for fragment in ARTICLE_RE.findall(html)]
        candidates.extend(self._extract_blocks(fragment) for fragment in MAIN_RE.findall(html))
        candidates.append(self._extract_blocks(html))

        best_blocks = max(candidates, key=self._score_blocks, default=[])
        body = self._join_blocks(best_blocks)
        if body:
            return body
        return self._truncate(json_ld_body, 4000)

    def _extract_blocks(self, fragment: str) -> list[str]:
        cleaned_fragment = COMMENT_RE.sub(" ", fragment)
        cleaned_fragment = UNWANTED_BLOCK_RE.sub(" ", cleaned_fragment)

        blocks: list[str] = []
        for match in BODY_BLOCK_RE.finditer(cleaned_fragment):
            text = self._clean_html_text(match.group(1))
            if self._is_body_block(text):
                blocks.append(text)

        if not blocks:
            fallback_text = self._clean_html_text(cleaned_fragment)
            for segment in re.split(r"\n{2,}", fallback_text):
                text = self._clean_optional_string(segment)
                if self._is_body_block(text):
                    blocks.append(text)

        return self._dedupe_blocks(blocks)

    def _score_blocks(self, blocks: list[str]) -> int:
        return sum(len(item) for item in blocks) + len(blocks) * 40

    def _join_blocks(self, blocks: list[str]) -> str | None:
        if not blocks:
            return None

        joined: list[str] = []
        total_length = 0
        max_length = min(self.settings.url_fetch_max_chars, 4000)
        for block in blocks:
            compact = self._clean_optional_string(block)
            if not compact:
                continue
            remaining = max_length - total_length
            if remaining <= 0:
                break
            clipped = compact[:remaining].rstrip()
            if not clipped:
                break
            joined.append(clipped)
            total_length += len(clipped)

        if not joined:
            return None
        return "\n\n".join(joined)

    def _build_snippet(self, *, description: str | None, body: str | None) -> str | None:
        if description:
            return self._truncate(description, 180)
        if not body:
            return None

        sentences = [item.strip() for item in re.split(r"(?<=[。！？.!?])\s*", body) if item.strip()]
        preview = " ".join(sentences[:2]) if sentences else body
        return self._truncate(preview, 180)

    def _determine_status(self, *, title: str | None, body: str | None, snippet: str | None) -> str:
        body_length = len(body or "")
        if (title and body_length >= 140) or body_length >= 280:
            return "ok"
        if title or snippet or body_length >= 40:
            return "partial"
        return "empty"

    def _fallback_reason_for_status(self, status: str) -> str:
        mapping = {
            "partial": "url_content_incomplete",
            "empty": "url_content_missing",
        }
        return mapping.get(status, "url_content_missing")

    def _extract_tag_text(self, pattern: re.Pattern[str], html: str) -> str | None:
        match = pattern.search(html)
        if not match:
            return None
        return self._clean_html_text(match.group(1))

    def _extract_name_field(self, value: Any) -> str | None:
        if isinstance(value, str):
            return self._clean_optional_string(value)
        if isinstance(value, dict):
            return self._clean_optional_string(value.get("name"))
        if isinstance(value, list):
            for item in value:
                candidate = self._extract_name_field(item)
                if candidate:
                    return candidate
        return None

    def _normalize_date_candidate(self, value: Any) -> str | None:
        cleaned = self._clean_optional_string(value)
        if not cleaned:
            return None

        match = DATE_RE.fullmatch(cleaned)
        if not match:
            return None

        year, month, day, hour, minute, second, fraction, tz = match.groups()
        normalized = f"{year}-{int(month):02d}-{int(day):02d}"
        if hour is not None:
            normalized += f"T{int(hour):02d}:{minute}:{second or '00'}{fraction or ''}"
            if tz:
                if tz != "Z" and ":" not in tz:
                    tz = f"{tz[:3]}:{tz[3:]}"
                normalized += tz
        try:
            datetime.fromisoformat(normalized)
        except ValueError:
            return None
        return normalized

    def _clean_html_text(self, raw_html: str) -> str | None:
        compact = COMMENT_RE.sub(" ", raw_html)
        compact = BLOCK_BREAK_RE.sub("\n", compact)
        compact = TAG_RE.sub(" ", compact)
        compact = unescape(compact)
        lines = [re.sub(r"\s+", " ", line).strip() for line in compact.splitlines()]
        merged = "\n".join(line for line in lines if line)
        return self._clean_optional_string(merged)

    def _clean_optional_string(self, value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        compact = re.sub(r"\s+", " ", value).strip()
        return compact or None

    def _pick_first(self, *values: str | None) -> str | None:
        for value in values:
            cleaned = self._clean_optional_string(value)
            if cleaned:
                return cleaned
        return None

    def _dedupe_blocks(self, blocks: list[str]) -> list[str]:
        seen = set()
        ordered: list[str] = []
        for block in blocks:
            cleaned = self._clean_optional_string(block)
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            ordered.append(cleaned)
        return ordered

    def _is_body_block(self, text: str | None) -> bool:
        if not text:
            return False
        if UNWANTED_TEXT_RE.search(text):
            return False
        if self._looks_like_nav_chrome(text):
            return False
        if len(text) >= 30:
            return True
        return len(text) >= 18 and any(marker in text for marker in "。！？.!?")

    @staticmethod
    def _looks_like_nav_chrome(text: str) -> bool:
        """Reject site navigation/menu chrome masquerading as article body.

        Pages that render their body client-side (e.g. 163.com) leave only the nav
        menu in the static HTML; block extraction then picks it up and a length
        check labels it a valid body. Nav menus are many short space-separated
        tokens with NO sentence terminators, whereas prose (Chinese especially) has
        almost no spaces and always carries 。/！/？. Requiring ALL THREE — many
        tokens, mostly short, zero terminators — keeps real prose and headlines."""
        if any(marker in text for marker in "。！？"):
            return False
        tokens = text.split()
        if len(tokens) < 8:
            return False
        short = sum(1 for t in tokens if len(t) <= 4)
        return short / len(tokens) >= 0.6

    def _truncate(self, text: str | None, limit: int) -> str | None:
        cleaned = self._clean_optional_string(text)
        if not cleaned:
            return None
        if len(cleaned) <= limit:
            return cleaned
        return cleaned[: limit - 3].rstrip() + "..."
