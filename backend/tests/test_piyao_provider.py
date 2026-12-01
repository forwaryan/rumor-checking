from dataclasses import replace

import httpx
import pytest

from backend.app.core.config import get_settings
from backend.app.models.schemas import NormalizedEvent
from backend.app.services.piyao_provider import PiyaoSearchProvider
from backend.app.services.retrieval_service import RetrievalService

QUERY = "地铁 + 临时停运"


def mock_search_response(monkeypatch, html, *, query=QUERY):
    def get(url, **kwargs):
        assert url.partition("?")[0] == "https://www.piyao.org.cn/s"
        assert httpx.URL(url).params["wd"] == query
        return httpx.Response(200, text=html)

    monkeypatch.setattr(httpx, "get", get)


def search_html(monkeypatch, html, *, max_results=5):
    mock_search_response(monkeypatch, html)
    provider = PiyaoSearchProvider(settings=replace(get_settings(), piyao_search_enabled=True))
    return provider.search(QUERY, max_results=max_results)


def test_search_returns_official_article_metadata(monkeypatch):
    html = """
    <html><body><main><div class="result-list">
      <div class="result">
        <div class="result-title">
          <a href="/2023/12/01/notice%252Fitem.htm?tag=a%2Bb&amp;label=x&amp;amp;y#article">
            2023年12月1日<em>地铁</em>停运旧闻澄清
          </a>
        </div>
        <p class="summary">核查发现，<em>相关通知</em>已过期。</p>
        <span class="section"><span class="date">2023年12月2日</span>事件专题</span>
        <span class="date">2024年2月28日</span>
        <time class="muted publish-date" datetime="2024-02-29">发布日期</time>
      </div>
      <div class="search-result">
        <a href="http://piyao.org.cn/notice/Other.htm">地铁运营说明</a>
        <span class="date">2024.03.01</span>
      </div>
      <div class="result">
        <a href="https://www.piyao.org.cn/notice/Update.htm">地铁更新说明</a>
        <span class="event-date">2024年3月2日事件专题</span>
      </div>
    </div></main><footer><span class="date">2024年5月1日</span></footer></body></html>
    """
    results = search_html(monkeypatch, html)

    assert [result.url for result in results] == [
        "https://www.piyao.org.cn/2023/12/01/notice%252Fitem.htm?tag=a%2Bb&label=x&amp;y#article",
        "http://piyao.org.cn/notice/Other.htm",
        "https://www.piyao.org.cn/notice/Update.htm",
    ]
    assert [result.published_at for result in results] == [
        "2024-02-29T00:00:00+00:00", "2024-03-01T00:00:00+00:00", "",
    ]
    assert results[0].title == "2023年12月1日地铁停运旧闻澄清"
    assert results[0].snippet == "核查发现，相关通知已过期。"
    assert [result.authority_score for result in results] == [63.0, 59.0, 63.0]
    for result in results:
        assert result.query == result.query_label == QUERY
        assert result.source_name == "中国互联网联合辟谣平台"
        assert result.source_tier == "S"
        assert result.source_category == "official_debunking"


def test_search_keeps_missing_and_invalid_publication_dates_unknown(monkeypatch):
    html = """
    <ul>
      <li>
        <a href="notice/2024/01/31/missing.htm">地铁<span class="date">2024年2月1日</span>停运传闻</a>
        <p class="resultcontent">传闻称线路在<span class="date">2024年2月2日</span>停运。</p>
        <span class="topic date">2023年1月3日专题</span>
        <!-- <time class="publish-date">2024年2月3日</time> -->
      </li>
      <li>
        <a href="//www.piyao.org.cn/notice/invalid.htm">地铁辟谣</a>
        <span class="date">2023-02-28</span>
        <time class="publish-date">2023-02-29</time>
      </li>
    </ul>
    """
    results = search_html(monkeypatch, html)

    assert [result.url for result in results] == [
        "https://www.piyao.org.cn/notice/2024/01/31/missing.htm",
        "https://www.piyao.org.cn/notice/invalid.htm",
    ]
    assert results[0].snippet == "传闻称线路在2024年2月2日停运。"
    assert all(result.published_at == "" and result.published_dt is None for result in results)


@pytest.mark.parametrize(("scheme", "port"), [("https", 443), ("http", 80)])
def test_default_port_does_not_add_independent_evidence(monkeypatch, scheme, port):
    host = "www.piyao.org.cn"
    query = "地铁 停运"
    mock_search_response(monkeypatch, f"""
    <ul>
      <li><a href="{scheme}://{host}/notice/original.htm">地铁停运说明</a></li>
      <li><a href="{scheme}://{host}:8443/notice/nonstandard.htm">地铁停运传闻</a></li>
      <li><a href="{scheme}://{host}:{port}/notice/next%252Fitem.htm?a=%2B&amp;b=2#note">地铁停运更新</a></li>
    </ul>
    """, query=query)
    service = RetrievalService(settings=replace(
        get_settings(), retrieval_provider="off", retrieval_cache_enabled=False,
        piyao_search_enabled=True, evidence_rerank_enabled=False,
    ))
    event = NormalizedEvent(summary="地铁停运传闻", raw_input="地铁停运传闻", input_type="text_news", keywords=[])
    bundle = service.retrieve_for_event(event, request_context={
        "search_sources": ["piyao"], "force_retrieval_query": query,
    })

    assert [result.url for result in bundle.canonical_results] == [
        f"{scheme}://{host}/notice/original.htm",
        f"{scheme}://{host}/notice/next%252Fitem.htm?a=%2B&b=2#note",
    ]
    assert {result.independence_key for result in bundle.canonical_results} == {"piyao.org.cn"}
    assert bundle.high_trust_result_count == 2
    assert bundle.independent_high_trust_source_count == 1
    assert bundle.evidence_grade == "B"


@pytest.mark.parametrize("href", [
    "https://external.example/notice.htm",
    "https://www.piyao.org.cn.external.example/notice.htm",
    "https://fakepiyao.org.cn/notice.htm",
    "https://unverified.piyao.org.cn/notice.htm",
    "https://external.example/piyao.org.cn/notice.htm?origin=www.piyao.org.cn",
    "https://www.piyao.org.cn@external.example/notice.htm",
    "https://external.example@www.piyao.org.cn/notice.htm",
    r"https://external.example\@www.piyao.org.cn/notice.htm",
    "https://[invalid/notice.htm",
    "https://www.piyao.org.cn:external.example/notice.htm",
    "https:///external.example/notice.htm",
    "//external.example/notice.htm",
    "///external.example/notice.htm",
])
def test_search_filters_untrusted_links_before_counting_official_results(monkeypatch, href):
    html = f"""
    <ul>
      <li><a href="{href}" data-href="/fake.htm">冒充官方</a></li>
      <li><a href="/notice/real.htm">地铁官方通告</a></li>
    </ul>
    """
    results = search_html(monkeypatch, html, max_results=1)

    assert [result.url for result in results] == ["https://www.piyao.org.cn/notice/real.htm"]
