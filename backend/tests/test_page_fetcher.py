from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from backend.app.core.config import get_settings
from backend.app.models.schemas import AnalyzeRequest, MockFetchResult
from backend.app.services import analyze_pipeline, http_reliability, page_fetcher
from backend.app.services.analyze_pipeline import AnalyzePipeline
from backend.app.services.cache_policy import evidence_cache_policy
from backend.app.services.page_fetcher import _strip_tags, fetch_page_snippets, page_fetch_scope
from backend.app.services.retrieval_models import SearchResult
from backend.app.services.run_control import RunControl, RunStopped, reset_run_control, set_run_control
from backend.app.services.url_fetch_cache import UrlFetchCache


def _result(result_id: str, url: str) -> SearchResult:
    return SearchResult(
        case_id="real_search",
        query="q",
        result_id=result_id,
        title=f"title-{result_id}",
        url=url,
        source_name="src",
        published_at="2026-07-01",
        snippet="s",
        source_tier="B",
    )


def test_strip_tags_drops_style_and_script_contents():
    # Regression: naive tag-stripping left <style>/<script> INNER text behind,
    # leaking CSS like ".g-layout-wrap{height:2.7rem}" into the "body".
    html = (
        "<html><head><style>.g-layout-wrap{height:2.7rem;position:relative;}</style>"
        "<script>var a=1;function f(){return 2;}</script></head>"
        "<body><p>王励勤表示回归仍在联系过程中。</p></body></html>"
    )
    out = _strip_tags(html)
    assert "王励勤表示回归仍在联系过程中。" in out
    assert "g-layout-wrap" not in out
    assert "height" not in out
    assert "function" not in out


def test_page_fetcher_decodes_legacy_chinese_news_page(monkeypatch, tmp_path: Path):
    html = '<html><head><meta charset="gb2312"></head><body>京东回应裁员传闻</body></html>'
    response = httpx.Response(200, content=html.encode("gb18030"), request=httpx.Request("GET", "https://example.org/news"))
    monkeypatch.setattr(page_fetcher, "is_safe_url", lambda url: True)
    monkeypatch.setattr(page_fetcher, "reliable_get", lambda *args, **kwargs: response)
    monkeypatch.setattr(page_fetcher, "_cache", UrlFetchCache(cache_root=tmp_path, ttl_seconds=3600))
    assert "京东回应裁员传闻" in page_fetcher._fetch_single_page("https://example.org/news")
    assert "京东回应裁员传闻" in page_fetcher._fetch_single_page("https://example.org/news")


def test_fetch_page_snippets_keyed_by_url(monkeypatch):
    # The sole consumer (claim_correction) looks bodies up by evidence url, so the
    # returned dict must be keyed by url — not result_id.
    r = _result("q0-pw-3", "https://www.163.com/dy/article/KN6KST440529EJSU.html")
    monkeypatch.setattr(
        page_fetcher, "_fetch_single_page",
        lambda url: "王励勤回应樊振东回归国家队情况，表示已经在联系过程中。" * 3,
    )
    bodies = fetch_page_snippets([r])
    assert set(bodies.keys()) == {r.url}
    assert r.result_id not in bodies


def test_cache_namespace_isolates_raw_html_from_extracted_text(tmp_path: Path):
    # Bug 1 core: page_fetcher stores RAW html in body; UrlContentExtractor stores
    # already-extracted article text in the same field. They share one cache keyed
    # by url — a namespace must keep the two formats in disjoint keyspaces so a raw
    # write can never be served to the extractor path (and vice versa).
    cache = UrlFetchCache(cache_root=tmp_path, ttl_seconds=3600)
    url = "https://m.gmw.cn/2026-03/04/content_1304364760.htm"

    cache.write(url=url, result=MockFetchResult(status="ok", body="<html>raw</html>"), namespace="raw_html")
    cache.write(url=url, result=MockFetchResult(status="ok", body="clean article text"))

    assert cache.read(url=url, namespace="raw_html").body == "<html>raw</html>"
    assert cache.read(url=url).body == "clean article text"
    # Distinct on-disk keys — no collision.
    assert cache.build_cache_key(url=url, namespace="raw_html") != cache.build_cache_key(url=url)


def test_deep_review_reuses_body_across_search_queries(monkeypatch):
    monkeypatch.setenv("URL_FETCH_CACHE_ENABLED", "true")
    museum = "市立博物馆"
    hours_claim = f"{museum}周三9点开放"
    price_claim = f"{museum}周三免费参观"
    initial_query = f"{museum} 周三开放安排"
    url = "https://museum.example.org/opening"
    first_hit = replace(
        _result("opening", url), title=f"{museum}周三开放安排", source_name=museum,
        source_tier="A", snippet=f"{museum}确认周三9点开放，参观者应从正门入馆。",
    )
    admission_hit = replace(
        _result("admission", "https://city.example.org/admission"),
        title=f"{museum}门票公告", source_name="市文化局", source_tier="S",
        snippet=f"市文化局确认{museum}周三免费参观，门票无需付费。",
    )
    searches = []

    class SearchFixture:
        name = "synthetic"
        enabled = True

        def search(self, query):
            searches.append(query)
            if query == initial_query:
                return [first_hit]
            if query.endswith("免费条件"):
                return [first_hit, admission_hit]
            return []

    reads = []

    def serve(request):
        reads.append(request.url.path)
        body = first_hit.snippet if request.url.path == "/opening" else admission_hit.snippet
        return httpx.Response(200, text=f"<p>{body}</p>")

    transport = httpx.MockTransport(serve)
    httpx_client = httpx.Client
    monkeypatch.setattr(http_reliability.httpx, "Client", lambda **kwargs: httpx_client(transport=transport, **kwargs))
    pipeline = AnalyzePipeline()
    monkeypatch.setattr(pipeline.retriever, "provider", SearchFixture())
    request = AnalyzeRequest(raw_input=f"{hours_claim}。{price_claim}。", input_type="text", request_context={
        "mode": "deep", "review_claim_texts": [hours_claim, price_claim], "search_sources": ["baidu"],
        "force_retrieval_query": initial_query,
    })
    with monkeypatch.context() as baseline_patch:
        baseline_patch.setattr(analyze_pipeline, "page_fetch_scope", nullcontext)
        baseline = pipeline.analyze(request)
    assert reads == ["/opening", "/admission", "/opening"]
    assert initial_query in searches
    assert f"{price_claim} 票价 收费标准 免费条件" in searches
    baseline_searches = sorted(searches)

    # Each review reads a fresh copy once even if the disk cache is now populated.
    for _ in range(2):
        reads.clear()
        searches.clear()
        report = pipeline.analyze(request)
        assert reads == ["/opening", "/admission"]
        assert sorted(searches) == baseline_searches
        assert [item.claim for item in report.claim_results] == [hours_claim, price_claim]
        assert any(item.url == url for item in report.claim_results[0].evidence)
        assert any(item.url == admission_hit.url for item in report.claim_results[1].evidence)
        assert report.claim_results == baseline.claim_results
        assert report.sources == baseline.sources
        assert report.final_summary == baseline.final_summary
        assert [item.model_dump(exclude={"captured_at"}) for item in report.evidence_snapshots] == [
            item.model_dump(exclude={"captured_at"}) for item in baseline.evidence_snapshots
        ]


@pytest.mark.parametrize("failed_read", [
    httpx.ConnectError("synthetic failure"),
    httpx.Response(403, text="unavailable"),
    httpx.Response(200, text="<p> </p>"),
])
def test_page_read_retries_errors_and_empty_bodies(monkeypatch, tmp_path, failed_read):
    monkeypatch.setenv("URL_FETCH_CACHE_ENABLED", "true")
    cache = UrlFetchCache(cache_root=tmp_path, ttl_seconds=3600)
    monkeypatch.setattr(page_fetcher, "_cache", cache)
    url = "https://example.org/article"
    result = _result("first", url)
    if isinstance(failed_read, httpx.Response):
        failed_read.request = httpx.Request("GET", url)
    success = httpx.Response(200, text="<p>evidence</p>", request=httpx.Request("GET", url))
    transport = Mock(side_effect=[failed_read, success])
    monkeypatch.setattr(page_fetcher, "reliable_get", transport)
    with page_fetch_scope(), evidence_cache_policy({"review_claim_texts": ["claim"]}):
        assert fetch_page_snippets([result]) == {}
        assert fetch_page_snippets([result]) == {url: "evidence"}
        assert fetch_page_snippets([result]) == {url: "evidence"}
    assert transport.call_count == 2


def test_page_read_keeps_safety_configuration_and_cancellation_checks(monkeypatch, tmp_path):
    monkeypatch.setenv("URL_FETCH_CACHE_ENABLED", "true")
    monkeypatch.setattr(page_fetcher, "_cache", UrlFetchCache(cache_root=tmp_path, ttl_seconds=3600))
    url = "https://example.org/article"
    result = _result("first", url)
    transport = Mock(return_value=httpx.Response(200, text="<p>evidence</p>", request=httpx.Request("GET", url)))
    monkeypatch.setattr(page_fetcher, "reliable_get", transport)
    with page_fetch_scope(), evidence_cache_policy({"review_claim_texts": ["claim"]}):
        assert fetch_page_snippets([result]) == {url: "evidence"}
        with monkeypatch.context() as blocked:
            blocked.setattr(page_fetcher, "is_safe_url", lambda url: False)
            assert fetch_page_snippets([result]) == {}
        assert transport.call_count == 1

        monkeypatch.setenv("URL_FETCH_TIMEOUT_SECONDS", "1.23")
        get_settings.cache_clear()
        assert fetch_page_snippets([result]) == {url: "evidence"}
        assert transport.call_count == 2
        assert transport.call_args.kwargs["timeout"] == 1.23

        token = set_run_control(RunControl(cancelled=lambda: True))
        try:
            with pytest.raises(RunStopped, match="user_cancelled"):
                fetch_page_snippets([result])
        finally:
            reset_run_control(token)
    assert transport.call_count == 2

