import ssl
from ipaddress import ip_address

import httpcore
import httpx
import pytest

from backend.app.models.schemas import AnalyzeRequest, MockFetchResult
from backend.app.services.analyze_pipeline import AnalyzePipeline
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult
from backend.app.services.supplemental_evidence import (
    SupplementalUrlExtractor,
    _source_tier,
    load_supplemental_evidence,
    merge_supplemental_evidence,
    supplemental_evidence_scope,
)


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    def resolve(host, *args, **kwargs):
        try:
            address = str(ip_address(host))
        except ValueError:
            address = "93.184.216.34"
        return [(2, 1, 6, "", (address, 443))]

    monkeypatch.setattr("backend.app.services.url_validator.socket.getaddrinfo", resolve)


@pytest.mark.parametrize("url", ["http://127.0.0.1/data", "http://10.0.0.1/data", "file:///etc/passwd", "http://[::1]/", "http://user:pass@example.org/"])
def test_blocks_unsafe_supplement_without_request(monkeypatch, url):
    def unexpected(*args, **kwargs):
        pytest.fail("unsafe URL must not reach HTTP transport")
    monkeypatch.setattr(httpx.Client, "send", unexpected)
    request = AnalyzeRequest(raw_input="复核", request_context={"supplemental_urls": [url]})
    results, failures = load_supplemental_evidence(request)
    assert not results
    assert len(failures) == 1


def test_blocks_private_redirect_before_following(monkeypatch):
    requested = []

    def get(self, request, **kwargs):
        requested.append(str(request.url))
        assert self.follow_redirects is False
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"}, request=request)

    monkeypatch.setattr(httpx.Client, "send", get)
    fetched = SupplementalUrlExtractor().extract("https://example.org/article")
    assert fetched.status != "ok"
    assert requested == ["https://93.184.216.34/article"]


def test_public_hostname_resolving_to_private_network_is_blocked(monkeypatch):
    monkeypatch.setattr("backend.app.services.url_validator.socket.getaddrinfo",
                        lambda *args, **kwargs: [(2, 1, 6, "", ("10.0.0.5", 443))])
    monkeypatch.setattr(httpx.Client, "send",
                        lambda *args, **kwargs: pytest.fail("private address reached transport"))
    assert SupplementalUrlExtractor().extract("https://example.org/article").status != "ok"


def test_reads_once_keeps_result_grounding_and_ignores_user_note(monkeypatch):
    calls = []

    def extract(self, url):
        calls.append(url)
        return MockFetchResult(status="ok", title="参观公告", body="周三免费开放。", final_url=url, source_name="官方政府")

    monkeypatch.setattr(SupplementalUrlExtractor, "extract", extract)
    request = AnalyzeRequest(raw_input="免费吗", request_context={
        "supplemental_urls": ["https://example.org/article", "https://example.org/article"],
        "review_note": "据我了解票价100元", "source_tier": "S",
    })
    with supplemental_evidence_scope():
        bundle = merge_supplemental_evidence(request, None)
        assert merge_supplemental_evidence(request, bundle) is bundle
        assert calls == ["https://example.org/article"]
    evidence = bundle.canonical_results[0]
    assert evidence.result_id.startswith("supp-")
    assert evidence.source_tier == "C"
    assert evidence.source_name == "example.org"
    assert "100元" not in evidence.snippet
    # The cache belongs to the request scope, never to the request itself: nothing is
    # stashed on the model that could be persisted with it, and a later scope re-reads.
    assert "_supplemental_evidence" not in request.model_dump()
    with supplemental_evidence_scope():
        merge_supplemental_evidence(request, None)
    assert calls == ["https://example.org/article"] * 2


@pytest.mark.parametrize("host,tier", [("news.gov.cn", "S"), ("news.gov.cn.evil.org", "C"), ("fakegov.cn", "C"), ("www.news.cn", "A"), ("news.cn.evil.org", "C")])
def test_source_tier_uses_domain_boundaries(host, tier):
    assert _source_tier(host) == tier


def test_supplement_limits_and_failed_body(monkeypatch):
    calls = []

    def extract(self, url):
        calls.append(url)
        return MockFetchResult(status="ok", body="", final_url=url)

    monkeypatch.setattr(SupplementalUrlExtractor, "extract", extract)
    request = AnalyzeRequest(raw_input="复核", request_context={"supplemental_urls": [f"https://example.org/{index}" for index in range(8)]})
    results, failures = load_supplemental_evidence(request)
    assert len(calls) == 5
    assert not results
    assert len(failures) == 6


def test_pinned_connection_ignores_rebound_dns_and_environment_proxies(monkeypatch):
    lookups = []
    connections = []
    tls_names = []
    writes = []

    def changing_dns(host, port):
        lookups.append(host)
        address = "93.184.216.34" if len(lookups) == 1 else "10.0.0.9"
        return [(2, 1, 6, "", (address, port))]

    class Stream:
        def read(self, max_bytes, timeout=None):
            return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"

        def write(self, buffer, timeout=None):
            writes.append(buffer)

        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            assert ssl_context.check_hostname
            assert ssl_context.verify_mode == ssl.CERT_REQUIRED
            tls_names.append(server_hostname)
            return self

        def get_extra_info(self, info):
            return None

        def close(self):
            pass

    def connect(self, host, port, **kwargs):
        connections.append((host, port))
        assert changing_dns("example.org", port)[0][4][0] == "10.0.0.9"
        assert host == "93.184.216.34"
        return Stream()

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8123")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:8124")
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/environment-ca.pem")
    monkeypatch.setattr("backend.app.services.url_validator.socket.getaddrinfo", changing_dns)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    response = SupplementalUrlExtractor()._fetch("https://example.org:8443/article")
    assert connections == [("93.184.216.34", 8443)]
    assert tls_names == ["example.org"]
    assert b"Host: example.org:8443\r\n" in b"".join(writes)
    assert str(response.url) == "https://example.org:8443/article"
    assert response.text == "ok"


def test_public_redirect_revalidates_and_pins_each_destination(monkeypatch):
    lookups = []
    requests = []

    def dns(host, port):
        lookups.append(host)
        address = {"example.org": "93.184.216.34", "news.example.org": "93.184.216.35"}[host]
        return [(2, 1, 6, "", (address, port))]

    def send(self, request, **kwargs):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": "https://news.example.org/story"}, request=request)
        return httpx.Response(200, content="article", request=request)

    monkeypatch.setattr("backend.app.services.url_validator.socket.getaddrinfo", dns)
    monkeypatch.setattr(httpx.Client, "send", send)
    response = SupplementalUrlExtractor()._fetch("https://example.org/article")
    assert lookups == ["example.org", "news.example.org"]
    assert [request.url.host for request in requests] == ["93.184.216.34", "93.184.216.35"]
    assert [request.headers["host"] for request in requests] == lookups
    assert [request.extensions["sni_hostname"] for request in requests] == lookups
    assert str(response.url) == "https://news.example.org/story"


@pytest.mark.parametrize(
    ("metadata", "expected_date"),
    [
        pytest.param(
            '<script type="application/ld+json">{"datePublished":"2025-01-05"}</script>',
            "2025-01-05T00:00:00+08:00", id="publication-and-modification",
        ),
        pytest.param(
            '<time itemprop="datePublished" title="A > B" datetime="2025-06-23T08:40:07Z">2025年6月23日</time>',
            "2025-06-23T08:40:07+00:00", id="quoted-time-attributes",
        ),
        pytest.param(
            '<!--<time itemprop="datePublished" datetime="2025-06-24"></time>-->'
            '<template><script type="application/ld+json">{"datePublished":"2025-06-25"}</script></template>',
            "", id="modification-and-inactive-publication-only",
        ),
    ],
)
def test_supplement_publication_date_preserves_page_evidence(monkeypatch, metadata, expected_date):
    url = "https://example.org/notice"
    claim = "市立博物馆目前每周一闭馆"
    title = "市立博物馆开放公告"
    body = (
        "市立博物馆每周一闭馆，开放日的访客可以在入口服务台领取参观资料并进入馆内常设展厅。"
        "博物馆当天从上午九点开放到下午五点，在此期间提供现场咨询服务和无障碍通道。"
        "如需提前预约，访客可以在入口出示预约凭证，工作人员将核对当日开放名单并提供参观引导。"
        "本馆同时提供馆内路线指引和展览说明，访客可按照现场工作人员的安排依次进入各个展厅。"
    )
    html = (
        f'<html><head><title>{title}</title><meta property="article:modified_time" content="2026-04-30"></head>'
        f'<body>{metadata}<article><p>{body}</p></article></body></html>'
    )
    requests = []

    def send(self, request, **kwargs):
        requests.append((request.headers["host"], request.url.path))
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text=html, request=request)

    pipeline = AnalyzePipeline()
    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr(pipeline.retriever, "retrieve_for_event", lambda *args, **kwargs: RetrievalBundle(query=claim))
    request = AnalyzeRequest(raw_input=f"{claim}。", input_type="text", request_context={
        "mode": "fast", "review_claim_texts": [claim], "supplemental_urls": [url],
    })
    report = pipeline.analyze(request)

    assert requests == [("example.org", "/notice")]
    assert len(report.sources) == 1
    source = report.sources[0]
    assert (source.url, source.source_name, source.title) == (url, "example.org", title)
    assert source.snippet == body
    assert source.published_at == expected_date
    result = report.claim_results[0]
    evidence, = result.evidence
    assert (evidence.url, evidence.published_at) == (url, expected_date)
    assert [node.published_at for node in report.timeline if node.url == url] == [expected_date]
    assert any(gap.dimension == "time" for gap in result.evidence_gaps) is (not expected_date)
    if not expected_date:
        assert result.verdict == "insufficient"
    assert not any("未能安全读取" in risk for risk in report.risks)
    assert len(report.evidence_snapshots) == 1
    snapshot = report.evidence_snapshots[0]
    assert source.snapshot_id == snapshot.snapshot_id
    assert (snapshot.url, snapshot.text) == (url, body)
    assert (snapshot.kind, snapshot.acquisition, snapshot.extractor) == ("page_text", "fetched", "article-v1")
    assert snapshot.captured_at.endswith("+00:00")


def test_real_supplement_discards_mock_material_and_fixture_metadata(monkeypatch):
    monkeypatch.setattr(SupplementalUrlExtractor, "extract", lambda self, url: MockFetchResult(
        status="ok", title="真实公告", body="真实正文", final_url=url))
    mock_result = SearchResult(case_id="fixture", query="q", result_id="fake", title="合成内容",
                               url="https://fake.example.org", source_name="合成来源", source_tier="S",
                               published_at="", snippet="合成正文")
    bundle = RetrievalBundle(query="q", provider_name="mock", matched_case_id="fixture",
                             raw_results=(mock_result,), canonical_results=(mock_result,),
                             expected_origin_result_id="fake", cache_status="hit")
    request = AnalyzeRequest(raw_input="复核", request_context={"supplemental_urls": ["https://example.org/article"]})
    merged = merge_supplemental_evidence(request, bundle)
    assert merged.provider_name == "supplemental_url"
    assert [item.title for item in merged.canonical_results] == ["真实公告"]
    assert [item.title for item in merged.raw_results] == ["真实公告"]
    assert merged.matched_case_id is None
    assert merged.expected_origin_result_id is None
    assert merged.cache_status == "not_used"
