"""Offline selection comparison. Run with pytest -q -s -k refinement_selection."""
from __future__ import annotations

import json
from dataclasses import replace
from itertools import product

import pytest

from backend.app.services import evidence_ranker
from backend.app.services.retrieval_deduper import merge_search_results
from backend.app.services.retrieval_models import RetrievalQuerySpec
from backend.tests.test_enrichment_and_refine import _bundle, _claim, _reasoner, _refine_context, _search_result


def _crossed():
    claim = "北岭站周日停运"
    for early, shared, label, unrelated in product((False, True), (False, True), ("公告", "回应"), (False, True)):
        title = "北岭站" + label
        text = "售票窗口开放时间调整" if unrelated else "列车照常开行"
        yield (claim, "北岭 站" if shared else "北岭站", title, text, "", shared,
               "周日列车照常开行" if early else "", unrelated)


# The focused query hint is deliberately identical for both relevant and
# unrelated results. It records the search intent, not what the page proves.
_HOLDOUT = [
    ("岚沙剧院取消演出", "岚沙剧院", "岚沙剧院公告", "周六照旧登台", "", False, "", False),
    ("岚沙剧院取消演出", "岚沙剧院", "岚沙剧院回应", "停车场收费调整", "", True, "演出按原计划举行", True),
    ("折溪医院夜间停诊", "折溪医院", "折溪医院回应", "急诊夜间照常接诊", "", False, "", False),
    ("折溪医院夜间停诊", "折溪医院", "折溪医院公告", "夜间停车场开放", "", True, "夜间正常接诊", True),
    ("南塔商场暂停营业", "南塔商场", "南塔商场公告", "", "商场营业时间维持不变", False, "", False),
    ("南塔商场暂停营业", "南塔商场", "南塔商场回应", "", "卫生间维修通知", True, "营业如常", True),
    ("春岸学校明天停课", "春岸学校", "春岸学校公告", "明天按课表上课", "", False, "", False),
    ("春岸学校明天停课", "春岸学校", "春岸学校回应", "明天操场维修", "", True, "明天照常上课", True),
    ("云泉园区门票涨价", "云泉园区门票", "云泉园区公告", "门票价格维持不变", "", False, "", False),
    ("远山工厂裁员三百人", "远山工厂", "远山工厂回应", "不存在裁员计划", "", True, "", False),
    ("青禾公交票价上涨", "青禾公交", "青禾公交通报", "票价维持原价", "", False, "", False),
    ("青禾公交票价上涨", "青禾公交", "青禾公交通报", "车库施工", "", True, "票价未变", True),
]


def _run(monkeypatch, claims, bundle, bodies, attempts, *, layered=True, expected_by_claim=None, expected_window=None):
    prompts = []
    reasoner = _reasoner()
    reasoner.settings = replace(reasoner.settings, agent_layered_context_enabled=layered)

    def complete(*, user_prompt, **kwargs):
        prompts.append(user_prompt)
        return json.dumps({"refined_claims": [{
            "index": index, "verdict": "refuted", "confidence": "high",
            "evidence": [{"result_id": hit.result_id, "stance": "refutes",
                          "quote": hit.snippet or bodies.get(hit.result_id, "")} for hit in attempts],
        } for index in range(len(claims))]})

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    results = reasoner._refine_after_critic(
        [_claim(claim, "insufficient") for claim in claims], downgraded_indices=set(range(len(claims))),
        retrieval_bundle=bundle, fetched_bodies=bodies,
    )
    prompt, = prompts
    context = _refine_context(prompt)
    ids = [row["result_id"] for row in context["retrieval_hits"]]
    assert len(ids) == 8
    assert tuple(ids) == prompt.visible_result_ids
    if expected_window is not None:
        assert ids == expected_window
    for result_id in prompt.citable_result_ids:
        excerpts = tuple(
            row[key] for layer, key in (("evidence_summaries", "snippet"), ("fetched_full_text", "full_text"))
            for row in context[layer] if row["result_id"] == result_id
        )
        assert excerpts == prompt.retained_excerpts[result_id]
    bindings = [{item.url.rsplit("/", 1)[-1] for item in result.evidence} for result in results]
    bound = set().union(*bindings)
    assert bound == {hit.result_id for hit in attempts} & set(prompt.citable_result_ids)
    if expected_by_claim is not None:
        assert bindings == expected_by_claim
    return tuple(prompt.citable_result_ids), bound


def _compare(monkeypatch, group, cases):
    for claim, query, title, text, body, shared, early, unrelated in cases:
        hits = [replace(_search_result(f"r{i}", claim, "传言待核" if group == "crossed" else "消息待核"),
                        query=claim, independence_key=str(i)) for i in range(1, 9)]
        if early:
            heading = "北岭站正常运营" if group == "crossed" else query + "运营安排"
            hits[7] = replace(hits[7], title=heading, snippet=early)
        hits.append(replace(_search_result("r9", title, text), query=query, independence_key="1" if shared else "9",
                            query_label="focused"))
        bundle = replace(_bundle(*hits), raw_results=tuple(hits), canonical_results=merge_search_results(hits),
                         query_groups=(RetrievalQuerySpec("focused", query, "核查", claim_hint=claim),))
        bodies = {"r9": body} if body else {}
        ids, bound = _run(monkeypatch, [claim], bundle, bodies, hits[7:])
        targets = ({"r8"} if early else set()) | (set() if unrelated else {"r9"})
        yield ids, bound, targets, unrelated


@pytest.mark.parametrize("group,cases", [("crossed", list(_crossed())), ("holdout", _HOLDOUT)])
def test_refinement_selection_preserves_original_targets(monkeypatch, group, cases):
    for ids, bound, targets, unrelated in _compare(monkeypatch, group, cases):
        assert ids == tuple(f"r{i}" for i in range(1, 9))
        assert bound == {"r8"}
        assert not unrelated or "r9" not in bound
        assert targets & {"r8"} <= bound


def report_selection():
    """Run the same fixtures under the checked-out selector and the original cutoff."""
    for mode in ("first-eight", "checkout"):
        with pytest.MonkeyPatch.context() as patch:
            if mode == "first-eight":
                patch.setattr(evidence_ranker, "select_refinement_hits",
                              lambda bundle, claims, bodies, limit, **kwargs: bundle.canonical_results[:limit])
            for group, cases in (("crossed", list(_crossed())), ("holdout", _HOLDOUT)):
                for index, (ids, bound, targets, unrelated) in enumerate(_compare(patch, group, cases), 1):
                    print(mode, group, index, "targets", sorted(targets), "visible", sorted(targets & bound),
                          "unrelated", bool(unrelated and "r9" in bound), "ids", ids)
            for index, (claim, text, body, expected) in enumerate(_EMPTY_SLOTS, 1):
                ids, bound = _empty_slot(patch, claim, text, body)
                print(mode, "empty-slot", index, "target", expected, "bound", sorted(bound), "ids", ids)


_EMPTY_SLOTS = [
    ("澄湾公司裁员", "澄湾公司否认裁员", "", True),
    ("青桥学校停课", "", "青桥学校正常上课", True),
    ("松岭医院停业", "松岭医院照常营业", "", True),
    ("绿洲集团召回", "绿洲集团召回传闻不实", "", True),
    ("澄湾公司裁员", "松林公司否认裁员", "", False),
    ("青桥学校停课", "青桥学校调整校车路线", "", False),
    ("松岭医院停业", "松岭医院回应，另一家医院停业", "", False),
    ("绿洲集团召回", "绿洲集团公告", "产品信息待确认", False),
]


def _empty_slot(monkeypatch, claim, text, body):
    hits = [replace(_search_result(f"r{i}", claim, "消息待核"), query=claim) for i in range(1, 8)]
    hits.append(_search_result("r8", "目录", ""))
    hits.append(replace(_search_result("r9", claim + "公告", text), query=claim + "核查"))
    bodies = {"r9": body} if body else {}
    return _run(monkeypatch, [claim], _bundle(*hits), bodies, hits[7:])


@pytest.mark.parametrize("claim,text,body,expected", _EMPTY_SLOTS,
                         ids=["denial", "body", "business", "recall", "other-subject", "other-event", "split", "unknown"])
def test_refinement_selection_fills_only_empty_slots(monkeypatch, claim, text, body, expected):
    ids, bound = _empty_slot(monkeypatch, claim, text, body)
    assert ids[:7] == tuple(f"r{i}" for i in range(1, 8))
    assert bound == ({"r9"} if expected else set())
    assert len(ids) == (8 if expected else 7)


@pytest.mark.parametrize("layered", [True, False], ids=["layered", "flat"])
@pytest.mark.parametrize("case", ["hidden", "visible", "split", "other-claim"])
def test_refinement_selection_requires_displayed_match(monkeypatch, layered, case):
    claim = "澄湾公司裁员"
    claims = [claim]
    hits = [replace(_search_result(f"r{i}", claim, "消息待核"), query=claim) for i in range(1, 8)]
    hits.append(_search_result("r8", "目录", ""))
    summary = "停车场改造"
    match = "澄湾公司否认裁员。"
    body = "澄湾公司停车场改造传言不实。" * 100 + "停车场改造传言不实。" * 100 + match
    if case == "visible":
        body = match + body
    elif case == "split":
        summary = "澄湾公司"
        body = "否认裁员。" * 500 + "停车场改造。" * 300 + match
    elif case == "other-claim":
        claims.append("青桥学校停课")
        summary = "青桥学校正常上课"
    late = replace(_search_result("r9", "澄湾公司公告", summary), query="澄湾公司")
    bundle = _bundle(*hits, late)
    bodies = {"r9": body}
    assert evidence_ranker.select_refinement_hits(bundle, claims, bodies, limit=8)[-1] == late
    attempt = replace(late, snippet=match) if case == "visible" else late
    window = [hit.result_id for hit in hits[:7]] + ["r9" if case == "visible" else "r8"]
    ids, bound = _run(monkeypatch, claims, bundle, bodies, [attempt], layered=layered, expected_window=window)
    assert ids[:7] == tuple(hit.result_id for hit in hits[:7])
    if case == "visible":
        assert ids[-1] == "r9"
        assert bound == {"r9"}
    else:
        assert len(ids) == 7
        assert not bound


@pytest.mark.parametrize("layered", [True, False], ids=["layered", "flat"])
def test_refinement_selection_preserves_tight_budget_excerpts(monkeypatch, layered):
    claim = "青桥学校停课"
    hits = [replace(_search_result(f"r{i}", claim, "核查材料"), query=claim) for i in range(1, 8)]
    hits.append(_search_result("r8", "目录", ""))
    bundle = _bundle(*hits)
    reasoner = _reasoner()
    reasoner.settings = replace(reasoner.settings, agent_layered_context_enabled=layered)
    prompts = []

    def complete(*, user_prompt, **kwargs):
        prompts.append(user_prompt)
        return "{}"

    monkeypatch.setattr(reasoner, "_request_completion", complete)

    def refine(input_bundle):
        reasoner._refine_after_critic(
            [_claim(claim, "insufficient")], downgraded_indices={0},
            retrieval_bundle=input_bundle, fetched_bodies=None,
        )
        return prompts.pop()

    baseline = refine(bundle)
    reasoner.settings = replace(reasoner.settings, agent_context_max_tokens=baseline.context_counts["total_estimated"])
    late = replace(_search_result("r9", "课程表" * 60, "青桥学校正常上课"), query="校务")
    revised = refine(_bundle(*hits, late))
    assert revised.retained_excerpts == baseline.retained_excerpts
    assert revised.visible_result_ids == baseline.visible_result_ids
    assert not prompts


@pytest.mark.parametrize("layered", [True, False], ids=["layered", "flat"])
def test_refinement_selection_prefers_verified_page_and_covers_each_claim(monkeypatch, layered):
    claims = ["海岸学校停课", "白沙医院停业"]
    hits = [replace(_search_result(f"r{i}", claims[0], "待核"), query=claims[0]) for i in range(1, 7)]
    hits.extend([_search_result("r7", "目录", ""), _search_result("r8", "列表", "")])
    first = replace(_search_result("r9", "课程表", "海岸学校正常上课"), query=claims[0])
    confirmed = replace(first, result_id="r10", url="https://example.com/r10")
    second = replace(_search_result("r11", "门诊", "白沙医院照常营业"), query=claims[1])
    twin = replace(confirmed, result_id="copy", query="海岸学校上课", url=confirmed.url + "?utm_source=search")
    raw = tuple(replace(hit, published_at=f"2026-07-{i:02d}")
                for i, hit in enumerate((*hits, first, confirmed, second, twin), 1))
    bundle = replace(_bundle(*raw), raw_results=raw, canonical_results=merge_search_results(raw))
    ids, bound = _run(
        monkeypatch, claims, bundle, {}, [first, confirmed, second],
        layered=layered, expected_by_claim=[{"r10"}, {"r11"}],
    )
    assert ids[:6] == tuple(hit.result_id for hit in hits[:6])
    assert bound == {"r10", "r11"}
