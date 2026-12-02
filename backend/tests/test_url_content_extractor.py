from __future__ import annotations

import httpx
import pytest

from backend.app.models.schemas import AnalyzeRequest
from backend.app.services.input_normalizer import InputNormalizer
from backend.app.services.timeline_builder import TimelineBuilder
from backend.app.services.url_content_extractor import UrlContentExtractor

ex = UrlContentExtractor()


def _extract(html: str):
    return ex._extract_from_html(
        html=html, final_url="https://example.com/a", content_type="text/html",
        fallback_source_name="example.com",
    )


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        pytest.param(
            '<meta property="article:modified_time" content="2026-04-30">'
            '<script type="application/ld+json">{"datePublished":"2025-01-05"}</script>',
            "2025-01-05", id="published-with-later-modification",
        ),
        pytest.param('<meta property="article:modified_time" content="2026-04-30">', None, id="modified-meta"),
        pytest.param(
            '<script type="application/ld+json">{"dateModified":"2026-04-30"}</script>',
            None, id="modified-json-ld",
        ),
        pytest.param(
            '<script type="application/ld+json">{"dateCreated":"2026-04-30"}</script>',
            None, id="created-json-ld",
        ),
        pytest.param('<meta name="date" content="2026-04-30">', None, id="unqualified-meta-date"),
        pytest.param('<time datetime="2026-04-30">2026年4月30日</time>', None, id="unqualified-time"),
        pytest.param('<time itemprop="dateModified" datetime="2026-04-30"></time>', None, id="modified-time"),
        pytest.param(
            '<meta property="article:published_time" content="2025-01-05T09:30:00+0800">'
            '<script type="application/ld+json">{"datePublished":"2025-01-06"}</script>',
            "2025-01-05T09:30:00+08:00", id="explicit-open-graph-precedence",
        ),
        pytest.param('<meta itemprop="datePublished" content="2025-01-05">', "2025-01-05", id="published-meta"),
        pytest.param('<meta name="publishdate" content="2025/1/5">', "2025-01-05", id="publishdate-meta"),
        pytest.param('<meta name="pubdate" content="2025年1月5日">', "2025-01-05", id="pubdate-meta"),
        pytest.param('<meta name="pubdate" content="Published: 2025-01-05">', "2025-01-05", id="labeled-pubdate-value"),
        pytest.param(
            '<time itemprop="datePublished" title="A > B" datetime="2025-06-23T08:40:07Z">2025年6月23日</time>',
            "2025-06-23T08:40:07Z", id="quoted-comparison-before-datetime",
        ),
        pytest.param(
            '<time pubdate datetime="2025-01-05T09:30:00+08:00"></time>',
            "2025-01-05T09:30:00+08:00", id="legacy-time-pubdate",
        ),
        pytest.param(
            '<time property="schema:datePublished" datetime="2025-01-05"></time>',
            "2025-01-05", id="rdfa-publication-time",
        ),
        pytest.param(
            '<time itemprop="datePublished"><span>2025年1月5日</span></time>',
            "2025-01-05", id="explicit-time-visible-value",
        ),
        pytest.param(
            '<meta property="article:modified_time" content="2026-10-17T10:20:30+08:00">'
            '<!--<time itemprop="datePublished" datetime="2025-06-24"></time>-->',
            None, id="ignore-commented-publication-time",
        ),
        pytest.param(
            '<template><meta property="article:published_time" content="2025-06-24">'
            '<template><script type="application/ld+json">{"datePublished":"2025-06-24"}</script></template>'
            '<time itemprop="datePublished" datetime="2025-06-24"></time></template>',
            None, id="ignore-nested-template-metadata",
        ),
        pytest.param(
            '<!--<meta property="article:published_time" content="2025-06-24">'
            '<script type="application/ld+json">{"datePublished":"2025-06-24"}</script>-->'
            '<template><meta property="article:published_time" content="2025-06-25"></template>'
            '<script type="application/ld+json"><!--{"datePublished":"2025-01-05"}--></script>',
            "2025-01-05", id="active-json-ld-after-inactive-meta",
        ),
        pytest.param(
            '<time datetime="2026-04-30"></time>'
            '<time itemprop="datePublished" datetime="2025-02-30"></time>'
            '<time itemprop="datePublished" datetime="2025-01-05T09:30:00.125Z"></time>',
            "2025-01-05T09:30:00.125Z", id="explicit-time-after-invalid-candidate",
        ),
        pytest.param(
            '<meta property="article:published_time" content="2025-02-30">'
            '<script type="application/ld+json">'
            '[{"datePublished":42},{"datePublished":"2025-01-05T25:00"},{"datePublished":"2025-01-05"}]'
            '</script>',
            "2025-01-05", id="fall-through-invalid-publication-candidates",
        ),
        pytest.param(
            '<meta property="article:published_time" content="2025-01-05">'
            '<meta property="article:published_time" content="not a date">',
            "2025-01-05", id="invalid-duplicate-meta",
        ),
        pytest.param(
            '<meta property="article:published_time" content="2025-01-05T09:30:00+00:60">'
            '<script type="application/ld+json">{"datePublished":"2025-01-05T9:0"}</script>'
            '<meta property="article:modified_time" content="2026-04-30">',
            None, id="no-valid-publication-date",
        ),
    ],
)
def test_selects_only_valid_publication_metadata(metadata, expected):
    html = f"<html>{metadata}<body><p>这是一份用于核查发布时间字段的合成场馆开放公告，测试正文可正常读取。</p></body></html>"
    assert _extract(html).published_at == expected


@pytest.mark.parametrize(
    ("metadata", "raw_date", "normalized_date"),
    [
        pytest.param(
            '<script type="application/ld+json">{"datePublished":"2025-01-05"}</script>',
            "2025-01-05", "2025-01-05T00:00:00+08:00", id="publication-and-modification",
        ),
        pytest.param(
            '<time itemprop="datePublished" title="A > B" datetime="2025-06-23T08:40:07Z">2025年6月23日</time>',
            "2025-06-23T08:40:07Z", "2025-06-23T08:40:07+00:00", id="quoted-time-attributes",
        ),
        pytest.param(
            '<!--<time itemprop="datePublished" datetime="2025-06-24"></time>-->'
            '<template><meta property="article:published_time" content="2025-06-25"></template>',
            None, None, id="modification-and-inactive-publication-only",
        ),
    ],
)
def test_url_input_keeps_article_source_body_and_status(monkeypatch, metadata, raw_date, normalized_date):
    url = "https://example.com/notice"
    body = (
        "市立阅览室周三免费开放，访客可以在服务台领取当天的参观资料并查阅馆内公开文献。"
        "阅览室按既定安排从上午九点开放到下午五点，在此期间仍提供现场咨询和无障碍服务。"
        "如需使用自习区，访客可在入口出示预约凭证，工作人员将依次安排座位并说明注意事项。"
        "自习区允许携带纸质书籍，馆内还提供可以现场借用的阅读辅助工具以及配套的使用说明。"
    )
    html = (
        '<html><head><title>阅览室开放公告</title><meta property="og:site_name" content="市立阅览室">'
        '<meta property="article:modified_time" content="2026-04-30"></head>'
        f'<body>{metadata}<article><p>{body}</p></article></body></html>'
    )

    def send(self, request, **kwargs):
        assert request.headers["host"] == "example.com"
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text=html, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    extractor = UrlContentExtractor()
    fetched = extractor.extract(url)
    assert fetched.status == "ok"
    assert fetched.body == body
    assert fetched.published_at == raw_date

    event = InputNormalizer(extractor).normalize(AnalyzeRequest(raw_input=url, input_type="url"))
    assert event.title == "阅览室开放公告"
    assert event.summary.startswith("市立阅览室周三免费开放")
    assert event.source_url == url
    assert event.source_name == "市立阅览室"
    assert event.event_source == "url_extract"
    assert event.input_type == "url_news"
    assert not event.fallback_used
    assert event.published_at == normalized_date
    node, = TimelineBuilder().build(event)
    assert (node.url, node.published_at) == (url, normalized_date or "")


def test_nav_chrome_is_not_treated_as_article_body():
    # Regression: 163.com renders its body via JS, leaving only the nav menu in
    # static HTML. Block extraction picked up the menu and a length check labeled
    # it a valid body — polluting downstream synthesis/correction with chrome like
    # "网易首页 应用 网易新闻 … 体育 NBA CBA". Nav chrome must be rejected as body.
    html = (
        '<html><head><title>乒协主席王励勤回应樊振东回归国家队情况，表示已经在联系过程中</title>'
        '<meta name="description" content="乒协主席王励勤回应樊振东回归国家队情况，表示已经在联系过程中"/>'
        '</head><body>'
        '<div>网易首页 应用 网易新闻 网易公开课 网易红彩 网易严选 邮箱大师 网易云课堂 '
        '快速导航 新闻 国内 国际 王三三 体育 NBA CBA 综合 中超 国际足球 英超 西甲 意甲 '
        '娱乐 明星 电影 电视 音乐 财经 股票 汽车 购车 车型库</div>'
        '</body></html>'
    )
    result = _extract(html)
    assert "网易首页" not in (result.body or "")
    assert "NBA" not in (result.body or "")
    # Body-less page must not masquerade as a fully-extracted article.
    assert result.status != "ok"
    # The decisive sentence still survives via the meta description snippet.
    assert "在联系过程中" in (result.snippet or "")


def test_prose_body_with_sentence_punctuation_survives():
    # The guard keys off sentence terminators (。！？); real prose must pass through
    # extraction untouched (status depends only on length, not on the nav guard).
    html = (
        '<html><head><title>樊振东是否回归国家队？王励勤最新回应</title></head><body>'
        '<article><p>据白鹿视频，乒协主席王励勤回应樊振东回归国家队情况，称目前还在联系的过程当中。</p>'
        '<p>此前据四川观察消息，萨尔布吕肯俱乐部经理回应樊振东是否将续约，称一切都有可能。</p>'
        '</article></body></html>'
    )
    result = _extract(html)
    assert "还在联系的过程当中" in (result.body or "")
    assert "一切都有可能" in (result.body or "")


def test_looks_like_nav_chrome_thresholds():
    f = ex._looks_like_nav_chrome
    assert f("网易首页 应用 网易新闻 国内 国际 体育 娱乐 财经 汽车 科技") is True
    # Prose (has terminator, few spaces) is never nav.
    assert f("乒协主席王励勤回应樊振东回归国家队情况，称目前还在联系的过程当中。") is False
    # A short space-separated headline is not enough tokens to be nav.
    assert f("樊振东 回归 国家队") is False
