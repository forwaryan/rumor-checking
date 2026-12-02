from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from backend.app.core.config import get_settings
from backend.app.models.schemas import AnalyzeRequest, ClaimResult, MockFetchResult
from backend.app.services import analyze_pipeline, http_reliability, page_fetcher
from backend.app.services.analysis_runs import AnalysisRunManager, get_analysis_run_manager
from backend.app.services.analyze_pipeline import AnalyzePipeline
from backend.app.services.cache_policy import evidence_cache_policy
from backend.app.services.page_fetcher import _strip_tags, fetch_page_snippets, page_fetch_scope
from backend.app.services.retrieval_models import SearchResult
from backend.app.services.run_control import RunControl, RunStopped, reset_run_control, set_run_control
from backend.app.services.url_fetch_cache import UrlFetchCache
from backend.tests.test_analysis_runs import sample_report, wait_for_terminal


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
    monkeypatch.setenv("URL_FETCH_CACHE_ENABLED", "true")
    html = '<html><head><meta charset="gb2312"></head><body>京东回应裁员传闻</body></html>'
    response = httpx.Response(200, content=html.encode("gb18030"), request=httpx.Request("GET", "https://example.org/news"))
    monkeypatch.setattr(page_fetcher, "is_safe_url", lambda url: True)
    transport = Mock(return_value=response)
    monkeypatch.setattr(page_fetcher, "reliable_get", transport)
    cache = UrlFetchCache(cache_root=tmp_path, ttl_seconds=3600)
    for _ in range(2):
        with page_fetch_scope(cache):
            assert "京东回应裁员传闻" in page_fetcher._fetch_single_page("https://example.org/news")
    assert transport.call_count == 1  # The second ordinary execution still uses the existing disk cache.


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


_MUSEUM = "市立博物馆"
_HOURS_CLAIM = f"{_MUSEUM}周三9点开放"
_PRICE_CLAIM = f"{_MUSEUM}周三免费参观"
_INITIAL_QUERY = f"{_MUSEUM} 周三开放安排"
_FOCUSED_QUERY = f"{_PRICE_CLAIM} 票价 收费标准 免费条件"


class MuseumSearch:
    name = "synthetic"
    enabled = True

    def __init__(self, *, port=None, before_focused=lambda: None):
        def origin(host):
            return f"http://{host}.example.org:{port}" if port is not None else f"https://{host}.example.org"

        self.opening = replace(
            _result("opening", f"{origin('museum')}/opening"), title=f"{_MUSEUM}周三开放安排", source_name=_MUSEUM,
            source_tier="A", snippet=f"{_MUSEUM}确认周三9点开放，参观者应从正门入馆。",
        )
        self.admission = replace(
            _result("admission", f"{origin('city')}/admission"), title=f"{_MUSEUM}门票公告", source_name="市文化局",
            source_tier="S", snippet=f"市文化局确认{_MUSEUM}周三免费参观，门票无需付费。",
        )
        self.before_focused = before_focused
        self.searches = []

    def search(self, query):
        self.searches.append(query)
        if query == _INITIAL_QUERY:
            return [self.opening]
        if query == _FOCUSED_QUERY:
            self.before_focused()
            return [self.opening, self.admission]
        return []


def _museum_request():
    return AnalyzeRequest(raw_input=f"{_HOURS_CLAIM}。{_PRICE_CLAIM}。", input_type="text", request_context={
        "mode": "deep", "search_sources": ["baidu"], "force_retrieval_query": _INITIAL_QUERY,
    })


def test_deep_review_reuses_body_across_search_queries(monkeypatch):
    monkeypatch.setenv("URL_FETCH_CACHE_ENABLED", "true")
    provider = MuseumSearch()
    first_hit, admission_hit = provider.opening, provider.admission
    reads = []

    def serve(request):
        reads.append(request.url.path)
        body = first_hit.snippet if request.url.path == "/opening" else admission_hit.snippet
        return httpx.Response(200, text=f"<p>{body}</p>")

    transport = httpx.MockTransport(serve)
    httpx_client = httpx.Client
    monkeypatch.setattr(http_reliability.httpx, "Client", lambda **kwargs: httpx_client(transport=transport, **kwargs))
    pipeline = AnalyzePipeline()
    monkeypatch.setattr(pipeline.retriever, "provider", provider)
    request = _museum_request()
    request.request_context["review_claim_texts"] = [_HOURS_CLAIM, _PRICE_CLAIM]
    with monkeypatch.context() as baseline_patch:
        baseline_patch.setattr(analyze_pipeline, "page_fetch_scope", nullcontext)
        baseline = pipeline.analyze(request)
    assert reads == ["/opening", "/admission", "/opening"]
    assert {_INITIAL_QUERY, _FOCUSED_QUERY} <= set(provider.searches)
    baseline_searches = sorted(provider.searches)

    # Each review reads a fresh copy once even if the disk cache is now populated.
    for _ in range(2):
        reads.clear()
        provider.searches.clear()
        report = pipeline.analyze(request)
        assert reads == ["/opening", "/admission"]
        assert sorted(provider.searches) == baseline_searches
        assert [item.claim for item in report.claim_results] == [_HOURS_CLAIM, _PRICE_CLAIM]
        assert any(item.url == first_hit.url for item in report.claim_results[0].evidence)
        assert any(item.url == admission_hit.url for item in report.claim_results[1].evidence)
        assert report.claim_results == baseline.claim_results
        assert report.sources == baseline.sources
        assert report.final_summary == baseline.final_summary
        assert [item.model_dump(exclude={"captured_at"}) for item in report.evidence_snapshots] == [
            item.model_dump(exclude={"captured_at"}) for item in baseline.evidence_snapshots
        ]


def test_overlapping_rechecks_keep_their_own_page_reads(client, monkeypatch, tmp_path):
    monkeypatch.setenv("URL_FETCH_CACHE_ENABLED", "true")
    get_settings.cache_clear()
    parked, resume = Event(), Event()
    reads = {"A": [], "B": []}
    active = "A"

    def pause_after_first_read():
        parked.set()
        if not resume.wait(10):
            raise TimeoutError("waiting to resume review A")

    class ArticleHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            run = active
            source = articles.get(self.path)
            if source is None:
                self.send_error(404)
                return
            reads[run].append(self.path)
            body = f"<p>{source.snippet} 正文版本 {run}。</p>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    parent_report = sample_report().model_copy(update={"claim_results": [
        ClaimResult(claim=text, claim_type="fact", verdict="insufficient", confidence=0.5, notes="待复核")
        for text in (_HOURS_CLAIM, _PRICE_CLAIM)
    ]})
    manager = AnalysisRunManager(tmp_path / "runs", pipeline_factory=lambda: SimpleNamespace(analyze=lambda _: parent_report))
    parent = manager.create(_museum_request())
    assert wait_for_terminal(manager, parent.run_id).status == "completed"
    client.app.dependency_overrides[get_analysis_run_manager] = lambda: manager
    endpoint = f"/api/v1/analysis-runs/{parent.run_id}/recheck"

    with ThreadingHTTPServer(("127.0.0.1", 0), ArticleHandler) as server:
        port = server.server_port
        providers = {
            "A": MuseumSearch(port=port, before_focused=pause_after_first_read),
            "B": MuseumSearch(port=port),
        }
        articles = {"/opening": providers["A"].opening, "/admission": providers["A"].admission}
        allowed = {source.url for source in articles.values()}

        def fixture_destination(url):
            assert url in allowed
            return "127.0.0.1"

        def pipeline_factory():
            pipeline = AnalyzePipeline()
            pipeline.retriever.provider = providers[active]
            return pipeline

        # Logical URLs remain synthetic public sources; only the transport pin
        # is redirected to the fixture. All body GETs are real loopback requests.
        monkeypatch.setattr(http_reliability, "resolve_public_ip", fixture_destination)
        manager.pipeline_factory = pipeline_factory
        server_thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        server_thread.start()
        try:
            first = client.post(endpoint, json={"request_id": "review-a"})
            assert first.status_code == 202
            first_id = first.json()["run_id"]
            try:
                assert parked.wait(5)
                assert reads["A"] == ["/opening"]
                active = "B"
                second = client.post(endpoint, json={"request_id": "review-b"})
                assert second.status_code == 202
                second_id = second.json()["run_id"]
                assert wait_for_terminal(manager, second_id).status == "completed"
                assert manager.get(first_id).status == "running"
            finally:
                active = "A"
                resume.set()
                assert wait_for_terminal(manager, first_id).status == "completed"
        finally:
            server.shutdown()
            server_thread.join()

    for label, run_id in (("A", first_id), ("B", second_id)):
        result = client.get(f"/api/v1/analysis-runs/{run_id}")
        assert result.status_code == 200
        report = result.json()["report"]
        assert [claim["claim"] for claim in report["claim_results"]] == [_HOURS_CLAIM, _PRICE_CLAIM]
        snapshots = {item["snapshot_id"]: item for item in report["evidence_snapshots"]}
        for claim, path in zip(report["claim_results"], ("/opening", "/admission"), strict=True):
            citation = next(item for item in claim["evidence"] if item["url"] == articles[path].url)
            snapshot = snapshots[citation["snapshot_id"]]
            assert snapshot["kind"] == "page_text"
            assert snapshot["text"].endswith(f"正文版本 {label}。")
    assert reads == {"A": ["/opening", "/admission"], "B": ["/opening", "/admission"]}


@pytest.mark.parametrize("failed_read", [
    httpx.ConnectError("synthetic failure"),
    httpx.Response(403, text="unavailable"),
    httpx.Response(200, text="<p> </p>"),
])
def test_page_read_retries_errors_and_empty_bodies(monkeypatch, tmp_path, failed_read):
    monkeypatch.setenv("URL_FETCH_CACHE_ENABLED", "true")
    cache = UrlFetchCache(cache_root=tmp_path, ttl_seconds=3600)
    url = "https://example.org/article"
    result = _result("first", url)
    if isinstance(failed_read, httpx.Response):
        failed_read.request = httpx.Request("GET", url)
    success = httpx.Response(200, text="<p>evidence</p>", request=httpx.Request("GET", url))
    transport = Mock(side_effect=[failed_read, success])
    monkeypatch.setattr(page_fetcher, "reliable_get", transport)
    with page_fetch_scope(cache), evidence_cache_policy({"review_claim_texts": ["claim"]}):
        assert fetch_page_snippets([result]) == {}
        assert fetch_page_snippets([result]) == {url: "evidence"}
        assert fetch_page_snippets([result]) == {url: "evidence"}
    assert transport.call_count == 2


def test_page_read_keeps_safety_configuration_and_cancellation_checks(monkeypatch, tmp_path):
    monkeypatch.setenv("URL_FETCH_CACHE_ENABLED", "true")
    cache = UrlFetchCache(cache_root=tmp_path, ttl_seconds=3600)
    url = "https://example.org/article"
    result = _result("first", url)
    transport = Mock(return_value=httpx.Response(200, text="<p>evidence</p>", request=httpx.Request("GET", url)))
    monkeypatch.setattr(page_fetcher, "reliable_get", transport)
    with page_fetch_scope(cache), evidence_cache_policy({"review_claim_texts": ["claim"]}):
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

