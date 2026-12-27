"""Tests for the evidence ranker."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from backend.app.services import embedding_ranker, evidence_ranker
from backend.app.services.evidence_ranker import rank_results, score_result, select_refinement_hits
from backend.app.services.retrieval_deduper import merge_search_results
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult


def _hit(result_id: str, title: str, snippet: str, tier: str = "B") -> SearchResult:
    return SearchResult(
        case_id="real_search",
        query="q",
        result_id=result_id,
        title=title,
        url=f"https://example.com/{result_id}",
        source_name="example.com",
        published_at="2026-07-01",
        snippet=snippet,
        source_tier=tier,
    )


def test_refinement_preserves_single_route_order_even_over_budget():
    hits = tuple(_hit(str(i), "北岭站", "消息") for i in range(8))
    notice = _hit("late", "北岭站停运公告", "停运通知", tier="A")
    bundle = RetrievalBundle(query="q", canonical_results=(*hits, notice))
    assert select_refinement_hits(bundle, ["北岭站停运"], {}, limit=8) == list(hits)


def test_refinement_fuses_distinct_queries_once_per_page_and_keeps_stable_ties():
    first = _hit("a", "北岭站", "站台调整")
    shared = _hit("b", "北岭站", "站台调整")
    other = replace(_hit("c", "北岭站", "站台调整"), query="北岭站")
    copies = [replace(first, result_id=f"copy{i}", url=f"{first.url}?utm_source={i}") for i in range(3)]
    second_route = replace(shared, result_id="b2", query=other.query)
    raw = (first, shared, other, *copies, second_route)
    bundle = RetrievalBundle(query="q", raw_results=raw, canonical_results=merge_search_results(raw))
    hits = select_refinement_hits(bundle, ["北岭站"], {}, limit=2)
    assert [hit.result_id for hit in hits] == ["b", "a"]
    assert select_refinement_hits(bundle, ["北岭站"], {}, limit=2) == hits


def test_refinement_ignores_reposts_and_ambiguous_raw_ids_as_extra_routes():
    original = _hit("a", "北岭站", "车站信息")
    copy = replace(original, result_id="b", query="另一查询", relation_type="repost")
    collision = replace(copy, relation_type=None)
    later = _hit("c", "北岭站回应", "列车正常到发")
    bundle = RetrievalBundle(
        query="q", raw_results=(original, copy, later),
        canonical_results=(replace(original, merged_result_ids=("b",)), later),
    )
    for raw in (bundle.raw_results, (*bundle.raw_results, collision)):
        hits = select_refinement_hits(replace(bundle, raw_results=raw), ["北岭站"], {}, limit=1)
        assert hits == [bundle.canonical_results[0]]


def test_refinement_prefers_independent_text_and_reserves_one_response():
    original = _hit("a", "北岭站停运", "北岭站停运")
    repost = replace(original, result_id="b", query="转发", relation_type="repost", independence_key="mirror")
    empty = replace(_hit("c", "北岭站停运", ""), independence_key="index")
    body = replace(_hit("d", "北岭站", ""), independence_key="rail", query="铁路")
    response = _hit("e", "北岭站回应", "列车正常到发")
    bundle = RetrievalBundle(query="q", canonical_results=(original, repost, empty, body, response))
    hits = select_refinement_hits(bundle, [original.title], {body.result_id: "列车已到站"}, limit=3)
    assert [hit.result_id for hit in hits] == ["a", "d", "e"]
    assert bundle.canonical_results == (original, repost, empty, body, response)


def test_score_higher_for_matching_content():
    query = "樊振东 国家队 回归"
    relevant = _hit("r1", "樊振东正式回归国家队", "中国乒乓球队宣布樊振东重返国家队备战", "A")
    irrelevant = _hit("r2", "天气预报", "明天北京多云转晴温度适宜", "B")
    assert score_result(relevant, query) > score_result(irrelevant, query)


def test_score_number_bonus():
    query = "拼多多 雄安 5000人"
    with_number = _hit("r1", "拼多多雄安招聘5000人", "拼多多计划在雄安新区招聘5000名员工", "B")
    without_number = _hit("r2", "拼多多雄安办公室", "拼多多在雄安设立了新的办公区域", "B")
    assert score_result(with_number, query) > score_result(without_number, query)


def test_rank_results_orders_by_relevance():
    query = "樊振东 国家队"
    r1 = _hit("r1", "樊振东回归国家队", "樊振东重返国家队训练基地", "B")
    r2 = _hit("r2", "今日新闻汇总", "各类体育新闻", "B")
    r3 = _hit("r3", "国家队名单公布", "最新国家队大名单包括樊振东", "A")

    ranked = rank_results([r2, r1, r3], query_text=query, event_title="樊振东回归")
    ids = [r.result_id for r in ranked]
    # r1 and r3 both highly relevant, r2 should be last
    assert ids[-1] == "r2"


def test_rank_results_respects_limit():
    results = [_hit(f"r{i}", f"title{i}", f"snippet{i}") for i in range(10)]
    ranked = rank_results(results, query_text="test", limit=5)
    assert len(ranked) == 5


def test_score_empty_query():
    r = _hit("r1", "test", "content")
    assert score_result(r, "") == 0.0


@pytest.mark.parametrize("embedding_ready", [False, True], ids=["lexical", "embedding-fallback"])
def test_rank_results_parses_reference_once(monkeypatch, embedding_ready):
    query = "北湾 图书馆 12.5"
    event_title = "春季 亲子活动"
    results = [
        _hit(f"{kind}-{i}", title, snippet)
        for i in range(10)
        for kind, title, snippet in (
            ("other", "城市天气", "今日降雨"),
            ("different-number", "北湾图书馆", "春季亲子活动 12.7"),
            ("partial", "北湾简报", "图书馆公告"),
            ("exact-number", "北湾图书馆", "春季亲子活动 12.5"),
        )
    ]
    monkeypatch.setattr(
        evidence_ranker, "get_settings", lambda: SimpleNamespace(evidence_rerank_ready=embedding_ready)
    )
    embed = Mock(side_effect=RuntimeError("embedding unavailable"))
    tokenize = Mock(wraps=evidence_ranker._tokenize_chinese)
    numbers = Mock(wraps=evidence_ranker._extract_numbers)
    monkeypatch.setattr(embedding_ranker, "rank_by_embedding", embed)
    monkeypatch.setattr(evidence_ranker, "_tokenize_chinese", tokenize)
    monkeypatch.setattr(evidence_ranker, "_extract_numbers", numbers)

    ranked = rank_results(results, query_text=query, event_title=event_title, limit=len(results))

    assert [r.result_id for r in ranked] == [
        f"{kind}-{i}"
        for kind in ("exact-number", "different-number", "partial", "other")
        for i in range(10)
    ]
    assert embed.call_count == int(embedding_ready)
    reference = call(f"{query} {event_title}")
    assert tokenize.call_args_list.count(reference) == 1
    assert numbers.call_args_list.count(reference) == 1
    assert tokenize.call_count == numbers.call_count == len(results) + 1
