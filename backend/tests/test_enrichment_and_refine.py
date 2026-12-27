"""Tests for the new enrichment (timeline/scenarios) and critic-triggered
refinement methods added to agent_reasoner.synthesize."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from backend.app.core.config import get_settings
from backend.app.models.schemas import AnalyzeRequest, ClaimResult, EvidenceItem, NormalizedEvent
from backend.app.services.agent_reasoner import LlmAgentReasoner
from backend.app.services.progress import reset_progress_callback, set_progress_callback
from backend.app.services.retrieval_deduper import merge_search_results
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult


def _reasoner() -> LlmAgentReasoner:
    return LlmAgentReasoner(
        settings=replace(
            get_settings(),
            analysis_provider="kimi",
            llm_api_key="k",
            agent_synthesis_critic_enabled=True,
        )
    )


def _ev(snippet: str = "证据片段", title: str = "t") -> EvidenceItem:
    return EvidenceItem(
        title=title, url="https://example.com/a", source_name="新华社",
        published_at="2026-07-01", snippet=snippet, relevance_reason="r", source_tier="A",
    )


def _claim(claim, verdict, *, evidence=None, confidence="high", notes="n") -> ClaimResult:
    return ClaimResult(
        claim=claim, claim_type="fact", verdict=verdict, confidence=confidence,
        evidence=evidence or [], notes=notes,
    )


def _search_result(result_id: str, title: str = "标题", snippet: str = "摘要") -> SearchResult:
    return SearchResult(
        case_id="c1", query="q", result_id=result_id, title=title,
        url=f"https://example.com/{result_id}", source_name="来源",
        published_at="2026-07-01", snippet=snippet, source_tier="B",
    )


def _bundle(*results: SearchResult) -> RetrievalBundle:
    return RetrievalBundle(
        query="test", canonical_results=tuple(results), provider_name="mock",
    )


def _refine_context(prompt):
    return json.loads(prompt.split("<untrusted-input>\n", 1)[1].rsplit("\n</untrusted-input>", 1)[0])


# --- _refine_after_critic tests ---


def test_refine_skips_when_no_critic_downgrades(monkeypatch):
    r = _reasoner()
    claims = [_claim("X。", "insufficient", notes="原始")]
    calls = {"n": 0}
    monkeypatch.setattr(r, "_request_completion", lambda **kw: (calls.__setitem__("n", calls["n"] + 1), "")[1])

    out = r._refine_after_critic(
        claims, downgraded_indices=set(), retrieval_bundle=_bundle(_search_result("r1")), fetched_bodies=None,
    )
    assert out[0].verdict == "insufficient"
    assert calls["n"] == 0  # no LLM call when nothing was critic-downgraded


def test_refine_upgrades_critic_downgraded_claim(monkeypatch):
    r = _reasoner()
    claims = [
        _claim("拼多多买了5栋楼。", "insufficient", notes="核查复检：cited 证据不足以支撑原判定，已下调为存疑。"),
    ]
    bundle = _bundle(_search_result("r1", title="拼多多雄安办公楼1栋", snippet="拼多多确认购入1栋办公楼"))
    resp = json.dumps({
        "refined_claims": [
            {"index": 0, "verdict": "refuted", "confidence": "high",
             "evidence_result_ids": ["r1"], "notes": "证据显示仅1栋而非5栋"}
        ]
    })
    monkeypatch.setattr(r, "_request_completion", lambda **kw: resp)

    out = r._refine_after_critic(claims, downgraded_indices={0}, retrieval_bundle=bundle, fetched_bodies=None)
    assert out[0].verdict == "refuted"
    assert out[0].confidence == "high"
    assert "1栋" in (out[0].notes or "")


@pytest.mark.parametrize("visible_quote", [None, "原公告停航。", "新公告停航。"])
def test_refine_rechecks_replacement_quotes_without_discarding_other_claims(monkeypatch, visible_quote):
    reasoner = _reasoner()
    source = _search_result("window", snippet="渡口公告。")
    original = "原公告停航。"
    cited = source.to_evidence(relevance_reason="r").model_copy(update={"stance": "refutes", "stance_quote": original})
    claims = [_claim("第一条渡口声明。", "insufficient", evidence=[cited]),
              _claim("另一条渡口声明。", "refuted", evidence=[cited])]
    old_keys = [(claim.claim, source.url, original, "refutes") for claim in claims]
    grounded_quotes = set(old_keys)
    submitted = visible_quote or original
    reply = {"refined_claims": [{"index": 0, "verdict": "refuted", "confidence": "high", "evidence": [
        {"result_id": source.result_id, "stance": "refutes", "quote": submitted},
    ]}]}
    monkeypatch.setattr(reasoner, "_request_completion", lambda **kwargs: json.dumps(reply))

    refined = reasoner._refine_after_critic(
        claims, downgraded_indices={0}, retrieval_bundle=_bundle(source),
        fetched_bodies={source.result_id: visible_quote or "仅有开放时间。"}, grounded_quotes=grounded_quotes,
    )

    assert refined[0].verdict == "refuted"
    assert refined[0].evidence[0].stance_quote == submitted
    assert refined[1] is claims[1]
    expected = {old_keys[1]}
    if visible_quote:
        expected.add((claims[0].claim, source.url, visible_quote, "refutes"))
    assert grounded_quotes == expected


def test_refinement_keeps_original_window_when_notice_has_no_matching_subject_in_text(monkeypatch):
    reasoner = _reasoner()
    claim = "溪岸图书馆周日闭馆"
    reports = [
        replace(_search_result(f"r{i}", claim, f"读者讨论闭馆传言第{i}期"), query=claim)
        for i in range(8)
    ]
    notice = replace(
        _search_result("notice", "溪岸图书馆公告", "本馆周日照常开放"),
        query="溪岸图书馆开放公告", independence_key="library", published_at="2026-07-02",
    )
    prompts = []

    def complete(*, user_prompt, **kwargs):
        prompts.append(user_prompt)
        return json.dumps({"refined_claims": [{
            "index": 0, "verdict": "refuted", "confidence": "high",
            "evidence": [{"result_id": notice.result_id, "stance": "refutes", "quote": notice.snippet}],
        }]})

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    revised = reasoner._refine_after_critic(
        [_claim(claim, "insufficient")], downgraded_indices={0},
        retrieval_bundle=_bundle(*reports, notice), fetched_bodies=None,
    )
    assert len(prompts) == 1
    assert len(_refine_context(prompts[0])["retrieval_hits"]) == 8
    assert prompts[0].citable_result_ids == tuple(hit.result_id for hit in reports)
    assert revised[0].verdict == "insufficient"
    assert not revised[0].evidence


@pytest.mark.parametrize("two_claims", [False, True], ids=["unrelated-notice", "shared-source"])
def test_refinement_keeps_eighth_hit_in_prompt(monkeypatch, two_claims):
    service = "北岭站周日停运"
    fare = "北岭站票价上涨"
    claims = [service, fare] if two_claims else [service]
    hits = [
        replace(_search_result(f"r{i}", service, "传言待核"),
                query="北岭站" if i == 1 else service, independence_key=f"source{i}")
        for i in range(1, 8)
    ]
    if two_claims:
        hits.extend([
            replace(_search_result("r8", fare, "票价维持原价"), query=fare, independence_key="source1"),
            replace(_search_result("r9", service, "传言待核"), query=service, independence_key="source9"),
        ])
    else:
        hits.extend([
            replace(_search_result("r8", "北岭站正常运营", "周日列车照常开行"),
                    query=service, independence_key="source8"),
            replace(_search_result("r9", "北岭站售票窗口公告", "调整售票窗口开放时间"),
                    query="北岭站", independence_key="source1"),
        ])
    reasoner = _reasoner()
    prompts = []

    def complete(*, user_prompt, **kwargs):
        prompts.append(user_prompt)
        return "{}"

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    reasoner._refine_after_critic(
        [_claim(text, "insufficient") for text in claims], downgraded_indices=set(range(len(claims))),
        retrieval_bundle=_bundle(*hits), fetched_bodies=None,
    )
    prompt, = prompts
    context = _refine_context(prompt)
    ids = [hit["result_id"] for hit in context["retrieval_hits"]]
    assert len(ids) == 8
    assert sorted(ids) == sorted(prompt.citable_result_ids) == [f"r{i}" for i in range(1, 9)]
    assert any(row["snippet"] == hits[7].snippet for row in context["evidence_summaries"])


@pytest.mark.parametrize("reply", [True, False], ids=["direct-reply", "spaced-query"])
def test_refinement_broad_query_response_in_prompt(monkeypatch, reply):
    claim = "北岭站周日停运"
    hits = [
        replace(_search_result(f"r{i}", claim, "传言待核"),
                query="北岭站" if reply and i == 1 else claim, independence_key=f"source{i}")
        for i in range(1, 9)
    ]
    if reply:
        ninth = replace(_search_result("r9", "北岭站回应", "列车照常开行"),
                        query="北岭站", independence_key="source1")
    else:
        ninth = replace(_search_result("r9", "北岭站售票窗口公告", "调整售票窗口开放时间"),
                        query="北岭 站", independence_key="source9")
    reasoner = _reasoner()
    prompts = []

    def complete(*, user_prompt, **kwargs):
        prompts.append(user_prompt)
        return "{}"

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    reasoner._refine_after_critic(
        [_claim(claim, "insufficient")], downgraded_indices={0},
        retrieval_bundle=_bundle(*hits, ninth), fetched_bodies=None,
    )
    prompt, = prompts
    context = _refine_context(prompt)
    # Neither a direct response label nor an unrelated notice justifies
    # evicting a citable source from the original window.
    expected = [f"r{i}" for i in range(1, 9)]
    assert [hit["result_id"] for hit in context["retrieval_hits"]] == expected
    assert list(prompt.citable_result_ids) == expected
    assert [row["result_id"] for row in context["evidence_summaries"]] == expected


@pytest.mark.parametrize("claim,query,quote,verdict,title,position", [
    ("青芜桥周末封路", "青芜桥通行", "周末双向通车", "refuted", "交管回应", 10),
    ("蓝河站末班车取消", "蓝河站时刻表", "末班车正常发车", "refuted", "行车时刻表", 9),
    ("方塔园免票", "方塔园票价", "方塔园门票为零元", "supported", "票价表", 11),
    ("松浦诊所搬迁", "松浦诊所地址", "门诊仍在原址", "refuted", "诊所说明", 8),
    ("南丘馆延长开放", "南丘馆时间", "开放时间维持原样", "refuted", "南丘馆澄清", 9),
    ("东桐剧院复演", "东桐剧院演出", "东桐剧院本周复演", "supported", "剧院节目单", 0),
    ("盐田中心停课", "盐田中心停课", "盐田中心暂停授课", "supported", "中心通知", 1),
    ("北桦展厅关闭", "北桦展厅安排", "展厅照常接待", "refuted", "展厅公告", 8),
], ids=["bridge", "train", "park", "body", "reserve", "early", "single", "empty"])
@pytest.mark.parametrize("baseline", [True, False], ids=["first-eight", "verified-only"])
def test_refinement_holdout(monkeypatch, baseline, claim, query, quote, verdict, title, position):
    # The original cutoff is the only difference between the paired runs.
    if baseline:
        monkeypatch.setattr(
            "backend.app.services.evidence_ranker.select_refinement_hits",
            lambda bundle, claims, bodies, limit, **kwargs: bundle.canonical_results[:limit],
        )
    raw = [
        replace(_search_result(f"a{i:02d}", claim + "消息", "" if title == "展厅公告" else f"读者询问第{i}期"),
                query=claim, independence_key=str(i) if title == "南丘馆澄清" else "discussion")
        for i in range(6 if claim == query else 12)
    ]
    bodies = {"gold": quote} if title == "诊所说明" else {}
    gold = replace(_search_result("gold", title, "" if bodies else quote), query=query, independence_key="issuer")
    raw.insert(position, gold)
    raw = [replace(hit, published_at=f"2026-04-{i:02d}") for i, hit in enumerate(raw, 1)]
    if title == "交管回应":
        raw.extend(replace(raw[0], result_id=f"copy{i}", url=f"{raw[0].url}?utm_source={i}") for i in range(4))
        raw.append(replace(raw[0], result_id="mirror", query=query, relation_type="repost",
                           url="https://example.com/mirror", independence_key="mirror"))
    bundle = RetrievalBundle(query=claim, raw_results=tuple(raw), canonical_results=merge_search_results(raw))
    reasoner = _reasoner()
    prompts = []

    def complete(*, user_prompt, **kwargs):
        prompts.append(user_prompt)
        context = _refine_context(user_prompt)
        excerpts = context["evidence_summaries"] + context["fetched_full_text"]
        if not any(row["result_id"] == "gold" and quote in row.get("snippet", row.get("full_text", ""))
                   for row in excerpts):
            return "{}"
        return json.dumps({"refined_claims": [{
            "index": 0, "verdict": verdict, "confidence": "high",
            "evidence": [{"result_id": "gold", "quote": quote,
                          "stance": "supports" if verdict == "supported" else "refutes"}],
        }]})

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    result, = reasoner._refine_after_critic(
        [_claim(claim, "insufficient")], downgraded_indices={0}, retrieval_bundle=bundle, fetched_bodies=bodies,
    )
    prompt, = prompts
    assert len(_refine_context(prompt)["retrieval_hits"]) == min(8, len(bundle.canonical_results))
    # The six late excerpts lack an explicit subject and action together.
    # Keep them as negative controls for unsupported substitutions.
    visible = position < 8
    assert ("gold" in prompt.citable_result_ids) == visible
    assert result.verdict == (verdict if visible else "insufficient")
    if visible:
        assert result.evidence[0].stance_quote == quote


def test_refine_rejects_verdict_without_evidence(monkeypatch):
    r = _reasoner()
    claims = [
        _claim("某事。", "insufficient", notes="核查复检：cited 证据不足以支撑原判定，已下调为存疑。"),
    ]
    bundle = _bundle(_search_result("r1"))
    resp = json.dumps({
        "refined_claims": [
            {"index": 0, "verdict": "supported", "confidence": "high",
             "evidence_result_ids": ["nonexistent_id"], "notes": ""}
        ]
    })
    monkeypatch.setattr(r, "_request_completion", lambda **kw: resp)

    out = r._refine_after_critic(claims, downgraded_indices={0}, retrieval_bundle=bundle, fetched_bodies=None)
    # "supported" with no valid evidence is rejected -> stays insufficient
    assert out[0].verdict == "insufficient"


@pytest.mark.parametrize("structured", [True, False])
@pytest.mark.parametrize("cited_positions", [(8,), (9,), (9, 8)])
def test_refinement_only_binds_citations_in_its_prompt(monkeypatch, structured, cited_positions):
    reasoner = _reasoner()
    claims = [_claim("虚构政策已发布。", "insufficient", confidence="low", evidence=[_ev()])]
    results = tuple(_search_result(f"r{position}", snippet="虚构政策已发布") for position in range(1, 10))
    ids = [f"r{position}" for position in cited_positions]
    citations = (
        {"evidence": [{"result_id": source_id, "stance": "supports", "quote": "虚构政策已发布"} for source_id in ids]}
        if structured else {"evidence_result_ids": ids}
    )

    def complete(*, user_prompt, **kwargs):
        hits = _refine_context(user_prompt)["retrieval_hits"]
        assert [hit["result_id"] for hit in hits] == [item.result_id for item in results[:8]]
        return json.dumps({"refined_claims": [
            {"index": 0, "verdict": "supported", "confidence": "high", **citations},
        ]})

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    revised = reasoner._refine_after_critic(
        claims, downgraded_indices={0}, retrieval_bundle=_bundle(*results), fetched_bodies=None,
    )
    if 8 in cited_positions:
        assert revised[0].verdict == "supported"
        assert [item.url for item in revised[0].evidence] == [results[7].url]
    else:
        assert revised == claims


@pytest.mark.parametrize("layer", ["evidence_summaries", "fetched_full_text"])
@pytest.mark.parametrize("structured", [True, False])
@pytest.mark.parametrize("trimmed", [False, True])
def test_refinement_binds_only_visible_text_after_budgeting(monkeypatch, layer, structured, trimmed):
    reasoner = _reasoner()
    text = "桐叶市图书馆每周日开放。"
    claims = [_claim(text, "insufficient", confidence="low", evidence=[_ev()])]
    directory = _search_result("directory", title="图书馆服务目录", snippet=" \t\n")
    notice = _search_result("notice", title="图书馆公告", snippet="")
    visible_prompts = []

    def complete(*, user_prompt, **kwargs):
        visible_prompts.append(user_prompt)
        citations = (
            {"evidence": [
                {"result_id": result_id, "stance": "supports", "quote": text}
                for result_id in ("directory", "notice")
            ], "evidence_result_ids": ["directory"]}
            if structured else {"evidence_result_ids": ["directory", "notice"]}
        )
        return json.dumps({"refined_claims": [
            {"index": 0, "verdict": "supported", "confidence": "high", **citations},
        ]})

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    if trimmed:
        reasoner._refine_after_critic(
            claims, downgraded_indices={0}, retrieval_bundle=_bundle(directory, notice), fetched_bodies=None,
        )
        reasoner.settings = replace(
            reasoner.settings, agent_context_max_tokens=visible_prompts.pop().context_counts["total_estimated"],
        )
    evidence_text = text + "详细公开说明。" * 90 if trimmed else text
    results = _bundle(directory, replace(notice, snippet=evidence_text) if layer == "evidence_summaries" else notice)
    bodies = {"notice": evidence_text, "directory": " \t\n"} if layer == "fetched_full_text" else None

    revised = reasoner._refine_after_critic(
        claims, downgraded_indices={0}, retrieval_bundle=results, fetched_bodies=bodies,
    )

    context = _refine_context(visible_prompts.pop())
    assert [hit["result_id"] for hit in context["retrieval_hits"]] == ["directory", "notice"]
    assert context[layer] == ([] if trimmed else [{
        "result_id": "notice", "start": 0, "end": len(text),
        ("snippet" if layer == "evidence_summaries" else "full_text"): text,
    }])
    if trimmed:
        assert revised == claims
    else:
        assert revised[0].verdict == "supported"
        assert [item.url for item in revised[0].evidence] == [notice.url]
        assert revised[0].evidence[0].stance_quote == (text if structured else None)


def test_refinement_does_not_bind_text_from_a_duplicate_candidate(monkeypatch):
    reasoner = _reasoner()
    first = _search_result("shared", title="目录", snippet="")
    duplicate = replace(first, url="https://example.com/notice", title="通知", snippet="周日开放。")
    claims = [_claim("周日开放。", "insufficient")]

    def complete(*, user_prompt, **kwargs):
        context = _refine_context(user_prompt)
        assert [hit["url"] for hit in context["retrieval_hits"]] == [first.url]
        assert context["evidence_summaries"] == []
        return json.dumps({"refined_claims": [
            {"index": 0, "verdict": "supported", "confidence": "high", "evidence_result_ids": ["shared"]},
        ]})

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    assert reasoner._refine_after_critic(
        claims, downgraded_indices={0}, retrieval_bundle=_bundle(first, duplicate), fetched_bodies=None,
    ) == claims


def test_refine_degrades_on_unparseable_response(monkeypatch):
    r = _reasoner()
    claims = [
        _claim("某事。", "insufficient", notes="核查复检：cited 证据不足以支撑原判定，已下调为存疑。"),
    ]
    bundle = _bundle(_search_result("r1"))
    monkeypatch.setattr(r, "_request_completion", lambda **kw: "not json")

    out = r._refine_after_critic(claims, downgraded_indices={0}, retrieval_bundle=bundle, fetched_bodies=None)
    assert out[0].verdict == "insufficient"  # unchanged


# --- _enrich_synthesis tests ---


def _event() -> NormalizedEvent:
    return NormalizedEvent(
        title="拼多多雄安买楼", summary="拼多多在雄安买楼传闻",
        raw_input="拼多多在雄安买了5栋楼", input_type="text_news",
        source_name="用户", source_url="",
    )


def _request() -> AnalyzeRequest:
    return AnalyzeRequest(raw_input="拼多多在雄安买了5栋楼")


def test_enrich_produces_timeline_and_scenarios(monkeypatch):
    r = _reasoner()
    bundle = _bundle(
        _search_result("r1", title="拼多多雄安公司注册", snippet="2025年1月注册"),
        _search_result("r2", title="网传拼多多买楼", snippet="社交媒体热议"),
        _search_result("r3", title="官方回应", snippet="未予证实"),
    )
    result_map = {sr.result_id: sr for sr in bundle.canonical_results}
    claims = [_claim("拼多多买了5栋楼。", "supported")]

    resp = json.dumps({
        "event": {"title": "拼多多雄安买楼传闻", "summary": "网传拼多多在雄安买入多栋办公楼"},
        "scenarios": [
            {"label": "传闻属实", "probability": 30, "basis": "prior", "summary": "确实大量购入"},
            {"label": "传闻夸大", "probability": 70, "basis": "evidence", "summary": "实际仅1栋"},
        ],
        "timeline": [
            {"node_type": "origin", "result_id": "r1", "summary": "公司注册", "why_selected": "最早事件"},
            {"node_type": "amplification", "result_id": "r2", "summary": "社媒传播", "why_selected": "扩散节点"},
        ],
    })
    monkeypatch.setattr(r, "_request_completion", lambda **kw: resp)

    out = r._enrich_synthesis(
        request=_request(), event=_event(), claim_results=claims,
        retrieval_bundle=bundle, fetched_bodies=None, result_map=result_map,
    )
    assert len(out["timeline_nodes"]) == 2
    node_types = {n.node_type for n in out["timeline_nodes"]}
    assert "origin" in node_types
    assert "amplification" in node_types
    assert len(out["possibilities"]) == 2
    assert out["possibilities"][0].scenario == "传闻属实"
    assert out["event"] is not None
    assert out["event"].title == "拼多多雄安买楼传闻"


def test_enrich_degrades_on_failure(monkeypatch):
    r = _reasoner()
    bundle = _bundle(_search_result("r1"))
    result_map = {"r1": bundle.canonical_results[0]}
    claims = [_claim("某事。", "supported")]

    monkeypatch.setattr(r, "_request_completion", lambda **kw: "")

    events: list[dict] = []
    token = set_progress_callback(lambda ev: events.append(ev))
    try:
        out = r._enrich_synthesis(
            request=_request(), event=_event(), claim_results=claims,
            retrieval_bundle=bundle, fetched_bodies=None, result_map=result_map,
        )
    finally:
        reset_progress_callback(token)

    assert out["timeline_nodes"] == []
    assert out["possibilities"] == []
    assert out["event"] is None
    # Should have emitted a warning
    warnings = [e for e in events if e.get("level") == "warning"]
    assert len(warnings) >= 1


def test_enrich_handles_partial_response(monkeypatch):
    r = _reasoner()
    bundle = _bundle(_search_result("r1"))
    result_map = {"r1": bundle.canonical_results[0]}
    claims = [_claim("某事。", "supported")]

    # Only scenarios, no timeline or event
    resp = json.dumps({
        "scenarios": [
            {"label": "A", "probability": 60, "basis": "evidence", "summary": "aaa"},
            {"label": "B", "probability": 40, "basis": "prior", "summary": "bbb"},
        ],
    })
    monkeypatch.setattr(r, "_request_completion", lambda **kw: resp)

    out = r._enrich_synthesis(
        request=_request(), event=_event(), claim_results=claims,
        retrieval_bundle=bundle, fetched_bodies=None, result_map=result_map,
    )
    assert out["timeline_nodes"] == []
    assert len(out["possibilities"]) == 2
    assert out["event"] is None
