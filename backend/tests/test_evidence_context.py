from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace

import httpx
import pytest

from backend.app.agent.context_window import estimate_tokens
from backend.app.core.config import get_settings
from backend.app.models.schemas import AnalyzeRequest, ClaimResult, NormalizedEvent
from backend.app.services.agent_reasoner import (
    CLAIMS_ONLY_SYSTEM_PROMPT,
    ENRICHMENT_SYSTEM_PROMPT,
    SYNTHESIS_CRITIC_SYSTEM_PROMPT,
    LlmAgentReasoner,
)
from backend.app.services.evidence_context import ContextBudgetExceeded, build_evidence_prompt, select_passages
from backend.app.services.evidence_snapshots import evidence_capture
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult
from backend.app.services.run_control import RunControl, reserve_llm_call, reset_run_control, set_run_control


def _hits(count=12):
    return [
        {
            "result_id": f"result-{index}", "title": f"测试政策 {index}",
            "url": f"https://source{index}.example/article", "source_name": f"来源{index}",
            "published_at": "2026-09-13", "source_tier": "A", "snippet": "当前政策待查。" * 250,
        }
        for index in range(count)
    ]


def _build(**overrides):
    arguments = {
        "context": {"raw_input": "这个政策是真的吗？"}, "hits": _hits(), "fetched_bodies": {},
        "query": "这个政策是真的吗？", "system_prompt": "system policy", "context_limit": 32000,
        "output_reserve": 4096, "playbooks": [],
    }
    arguments.update(overrides)
    return build_evidence_prompt(**arguments)


def _payload(prompt):
    return json.loads(prompt.split("<untrusted-input>\n", 1)[1].rsplit("\n</untrusted-input>", 1)[0])


@pytest.mark.parametrize("text", ["x" * 30000, "政策" * 15000, "!@#$%👩🚀" * 4000])
def test_long_content_is_budgeted_without_mutating_originals(text):
    hits = _hits()
    for hit in hits:
        hit["snippet"] = text
    bodies = {hit["result_id"]: text for hit in hits}
    before = copy.deepcopy((hits, bodies))
    prompt = _build(hits=hits, fetched_bodies=bodies, context_limit=8500)
    assert estimate_tokens("system policy") + estimate_tokens(prompt) + 16 + 4096 <= 8500
    assert (hits, bodies) == before
    assert len(_payload(prompt)["retrieval_hits"]) == 12
    counts = prompt.context_counts
    assert counts["total_estimated"] == sum(counts[key] for key in (
        "system", "user_overhead", "evidence_index", "evidence_summaries",
        "evidence_passages", "playbooks", "output_reserve",
    ))


def test_late_counterevidence_is_verbatim_and_matches_existing_source():
    hits = _hits(1)
    body = "一般网站导航 " * 1700 + "官方澄清：该政策说法不实，文件并未发布。" + " 网站页脚" * 30
    snippet = "一般描述。" * 600 + "该政策并非真实政策，官方否认。"
    hits[0]["snippet"] = snippet
    prompt = _build(hits=hits, fetched_bodies={"result-0": body, "unknown": "绝不能引用的秘密正文"})
    payload = _payload(prompt)
    assert "绝不能引用" not in prompt
    assert any("该政策说法不实" in passage["full_text"] for passage in payload["fetched_full_text"])
    assert any("官方否认" in summary["snippet"] for summary in payload["evidence_summaries"])
    for passage in payload["fetched_full_text"]:
        assert passage["result_id"] == "result-0"
        assert passage["full_text"] == body[passage["start"]:passage["end"]]
    index = payload["retrieval_hits"][0]
    assert {key: index[key] for key in ("result_id", "url", "source_name", "published_at")} == {
        key: hits[0][key] for key in ("result_id", "url", "source_name", "published_at")
    }


@pytest.mark.parametrize(("limit", "reserve", "tokens"), [(32000, 4096, 20000), (6200, 2048, 13000)])
@pytest.mark.parametrize("mode", ["visible", "fixed-calls", "fixed-tokens", "longest", "complete-only"])
def test_preserve_semantic_refutation_through_critic_and_optional_budget(monkeypatch, limit, reserve, tokens, mode):
    query = "海棠学堂向全城开放招生"
    lead = "本期只收本校教职工子女。其余申请一律退回。"
    edge = "传言称海棠学堂向全城开放招生，即日起可登记。更正：这是旧闻，报名已经结束。"
    if mode == "visible":
        edge = "档案收录海棠学堂向全城开放招生的往年咨询。具体细则请查阅当期简章。"
    prefix = lead + "沿河设有凉亭。" * 13 + (query + "的历史报道。") * 4
    body = prefix.ljust(689, "甲") + "。" + edge + "沿街风光。" * 400
    if mode in {"longest", "complete-only"}:
        prefix = prefix.ljust(679, "x" if limit == 6200 else "甲") + "。本期仅面向职工家庭。"
        body = (prefix + edge + ("z" * 600 if limit == 6200 else "沿街风光。" * 200))[:1250 if limit == 6200 else 1390]
        body = body.replace("x", "甲", 280)
        tokens = (12042 if limit == 6200 else 19196) if mode == "longest" else 0
    elif mode != "fixed-tokens":
        tokens = 0
    source = SearchResult.from_dict(dict(result_id="s0", title="海棠学堂招生简章", url="https://s0.example.org/a",
                                         source_name="校务处", published_at="2026-01-02", snippet="", source_tier="A"))
    reasoner = _reasoner(agent_context_max_tokens=limit, llm_max_tokens=reserve, agent_playbooks_enabled=False)
    control = RunControl(max_llm_calls=3 if mode == "fixed-calls" else 0, max_tokens=tokens)
    critic = []

    def respond(*, system_prompt, user_prompt, **kwargs):
        reserve_llm_call(system_prompt=system_prompt, user_prompt=user_prompt, max_output_tokens=reserve)
        if system_prompt == CLAIMS_ONLY_SYSTEM_PROMPT:
            shown = _payload(user_prompt)["fetched_full_text"]
            if mode in {"longest", "complete-only"}:
                assert len(shown) == 2
            choices = (edge,) if mode == "complete-only" else (lead, edge) if mode == "longest" else (lead,)
            visible = [t for t in choices if any(t in p["full_text"] for p in shown)]
            if not visible and not mode.startswith("fixed"):
                return json.dumps({"claims": [{"claim": query, "verdict": "insufficient", "evidence": []}]})
            quote = lead if mode.startswith("fixed") else max(visible, key=len)
            return json.dumps({"claims": [{"claim": query, "verdict": "refuted", "claim_type": "fact", "evidence": [
                {"result_id": "s0", "quote": quote, "stance": "refutes"},
            ]}]})
        if system_prompt == SYNTHESIS_CRITIC_SYSTEM_PROMPT:
            critic.extend(json.loads(user_prompt.split("Judged claims JSON:\n")[1])[0]["evidence"])
            return '{"revisions":[{"index":0,"keep":true}]}'
        if system_prompt == ENRICHMENT_SYSTEM_PROMPT:
            return '{"timeline":[],"scenarios":[]}'
        return '[{"correction":null}]'

    monkeypatch.setattr(reasoner, "_stream_completion", respond)
    token = set_run_control(control)
    try:
        with evidence_capture() as capture:
            capture.record(url=source.url, text=body, kind="page_text", acquisition="restored", extractor="checkpoint-text-v1")
            result = reasoner.synthesize(
                request=AnalyzeRequest(raw_input=query),
                event=NormalizedEvent(raw_input=query, input_type="text_news", summary=query),
                retrieval_bundle=RetrievalBundle(query=query, canonical_results=(source,)), fetched_bodies={"s0": body},
            )
    finally:
        reset_run_control(token)
    if mode == "complete-only":
        assert result.verdict.claim_results[0].verdict == "insufficient"
        assert not critic and control.llm_calls == 3
        return
    assert result.verdict.claim_results[0].verdict == "refuted"
    assert [(e["quote"], e["stance"]) for e in critic] == [(lead, "refutes")]
    assert result.timeline.enrichment_budget_limited is (mode != "visible")
    assert control.llm_calls == (4 if mode == "visible" else 3)
    if mode == "longest":
        assert control.reserved_tokens == tokens


@pytest.mark.parametrize("length", [1260, 2800])
@pytest.mark.parametrize("reply", ["申请人请携带户口簿。", "请向海棠学堂提交材料。", "校方更正：这只是演练示例。"])
@pytest.mark.parametrize("start", [0, 1050])
def test_fiction_qualifier_stays_visible_without_grounding_the_example(length, start, reply):
    query = "海棠学堂向全城开放招生"
    warning = "以下为演练材料。所有示例均属虚构。"
    example = "海棠学堂向全城开放招生，即日起接受报名。"
    prefix = "风景介绍。" * (start // 5) + warning + "沿河设有凉亭。" * 13 + (query + "的历史报道。") * 4
    if start:
        prefix = prefix.ljust(start + 550, "甲") + "。校方澄清往期简章。"
    body = (prefix.ljust(start + 689, "甲") + "。" + example + reply + "沿街风光。" * 400)[:start + length]
    hit = {**_hits(1)[0], "snippet": ""}
    prompt = _build(hits=[hit], query=query, fetched_bodies={"result-0": body})
    passages = _payload(prompt)["fetched_full_text"]
    assert passages[0]["start"] == start
    assert warning in passages[0]["full_text"]
    assert all(example not in item["full_text"] for item in passages)
    reasoner = _reasoner()
    results = {"result-0": SearchResult.from_dict(hit)}
    claims = reasoner._build_claim_results(event=_inputs()[1], result_map=results, claims_payload=[{
        "claim": query, "verdict": "supported", "evidence": [
            {"result_id": "result-0", "stance": "supports", "quote": example},
        ],
    }])
    assert not reasoner._match_packed_quotes(claims, prompt, results)


@pytest.mark.parametrize("mode", ["complete", "isolated", "partial", "reversed", "repeat", "config-cap", "run-cap"])
def test_refinement_needs_the_full_reply_for_a_newly_visible_quote(monkeypatch, mode):
    claim = "海棠学堂向全城开放招生"
    statement = claim + "，即日起接受报名。"
    pair = statement + "校方更正：这只是演练示例。"
    warning = "以下为演练材料。所有示例均属虚构。"
    prefix = warning + ("海棠学堂的招生简章。" * 5)
    if mode == "repeat":
        prefix += claim + "的旧闻。"
    body = (prefix.ljust(689, "甲") + "。" + pair + "沿街风光。" * 200)[:1250]
    hit = SearchResult.from_dict({**_hits(1)[0], "snippet": ""})
    bundle = RetrievalBundle(query=claim, canonical_results=(hit,))
    reasoner = _reasoner(agent_max_token_budget=60000 if mode == "config-cap" else 0)
    original = ClaimResult(claim=claim + "。", claim_type="fact", verdict="insufficient", confidence="low", notes="待复核")
    expected_move = mode not in {"repeat", "config-cap", "run-cap"}
    sent = []

    def respond(*, user_prompt, **kwargs):
        sent.append(user_prompt)
        windows = _payload(user_prompt)["fetched_full_text"]
        assert any(warning in p["full_text"] for p in windows)
        if not any(pair in p["full_text"] for p in windows):
            return '{"refined_claims":[]}'
        quote = {"isolated": statement, "partial": pair[:-3]}.get(mode, pair)
        supports = mode in {"isolated", "reversed"}
        return json.dumps({"refined_claims": [{
            "index": 0, "verdict": "supported" if supports else "refuted", "confidence": "high",
            "evidence": [{"result_id": hit.result_id, "quote": quote, "stance": "supports" if supports else "refutes"}],
        }]})

    monkeypatch.setattr(reasoner, "_request_completion", respond)
    grounded = set()
    token = set_run_control(RunControl(max_tokens=60000 if mode == "run-cap" else 0))
    try:
        result = reasoner._refine_after_critic(
            [original], downgraded_indices={0}, retrieval_bundle=bundle,
            fetched_bodies={hit.result_id: body}, grounded_quotes=grounded,
        )
    finally:
        reset_run_control(token)
    assert len(sent) == 1
    assert any(pair in p["full_text"] for p in _payload(sent[0])["fetched_full_text"]) is expected_move
    if mode == "complete":
        assert result[0].verdict == "refuted"
        assert grounded == {(original.claim, hit.url, pair, "refutes")}
    else:
        assert result == [original] and not grounded


@pytest.mark.parametrize("length", [1250, 1400])
def test_complete_clipped_body_sentence_only_if_both_windows_keep_all_text(length):
    hits = _hits(1)
    hits[0]["snippet"] = ""
    earlier = "往年简报提到图书馆原有座位，旧馆新增过座位。"
    quote = "值班室更正：图书馆新增座位的消息不实，实际安排维持原状。"
    prefix = "沿河步道设有休息区。" * 8 + earlier
    prefix += "周边设有停车场。" * 70
    body = (prefix.ljust(687, "甲") + "。" + quote + "请以本次公告为准。" + "街区介绍。" * 320)[:length]
    args = dict(hits=hits, query="图书馆新增座位", fetched_bodies={"result-0": body})
    original = _build(**args)
    prompt = _build(**args, complete_sentences=True)
    assert not original.joined
    assert prompt.context_counts["total_estimated"] <= original.context_counts["total_estimated"]
    passages = _payload(prompt)["fetched_full_text"]
    left, right = sorted(passages, key=lambda item: item["start"])
    assert left["start"] == 0 and right["end"] == len(body)
    assert left["end"] == right["start"] == (688 if length == 1250 else 700)
    assert earlier in left["full_text"]
    if length == 1250:
        assert quote + "请以本次公告为准。" in right["full_text"]
    for item in passages:
        assert item["full_text"] == body[item["start"]:item["end"]]
        assert len(item["full_text"]) <= 700
    assert prompt.retained_excerpts["result-0"] == tuple(item["full_text"] for item in passages)


def test_moving_adjacent_edge_keeps_original_correction_grounded_but_not_hidden_text():
    hit = _hits(1)[0]
    hit["snippet"] = ""
    prefix = "开篇介绍。".ljust(1050, "甲") + "仅限本校读者。" + "图书馆曾新增座位。" * 3
    prefix = prefix.ljust(1600, "甲") + "。馆方澄清往期消息。"
    correction = "馆方更正。此前消息不实，请查阅正式公告。"
    body = (prefix.ljust(1739, "甲") + "。有传言称图书馆新增座位，下周启用。" + correction + "街区介绍。" * 300)[:2300]
    originals = select_passages(body, "图书馆新增座位")
    assert [(p["start"], p["end"]) for p in originals] == [(1050, 1750), (1750, 2300)]
    prompt = _build(hits=[hit], query="图书馆新增座位", fetched_bodies={"result-0": body}, complete_sentences=True)
    left, right = sorted(_payload(prompt)["fetched_full_text"], key=lambda item: item["start"])
    assert left["end"] == right["start"] == 1740
    assert left["full_text"] + right["full_text"] == body[1050:2300]
    assert prompt.joined["result-0"].left == body[1050:1750]
    assert prompt.joined["result-0"].right == body[1750:2300]
    reasoner = _reasoner()
    results = {"result-0": SearchResult.from_dict(hit)}
    claims = reasoner._build_claim_results(event=_inputs()[1], result_map=results, claims_payload=[{
        "claim": "图书馆新增座位。", "verdict": "refuted",
        "evidence": [{"result_id": "result-0", "stance": "refutes", "quote": correction}],
    }])
    grounded = reasoner._match_packed_quotes(claims, prompt, results)
    assert grounded == {(claims[0].claim, hit["url"], correction, "refutes")}
    claims[0].evidence[0].stance_quote = body[1735:1750]
    assert reasoner._match_packed_quotes(claims, prompt, results)
    claims[0].evidence[0].stance_quote = "开篇介绍。"
    assert not reasoner._match_packed_quotes(claims, prompt, results)


def test_clipped_correction_keeps_recovered_source_under_exact_index_budget():
    hits = _hits(16)
    for hit in hits:
        hit["snippet"] = ""
    limit = _build(hits=hits).context_counts["total_estimated"]
    quote = "传言称图书馆新增座位，预约即将开始。更正：上述消息不实，本馆没有调整。"
    body = "河岸设有步道。" * 12 + "图书馆新增座位的往年计划。" * 3
    body = body.ljust(689, "甲") + "。" + quote + "街区介绍。" * 300
    args = dict(hits=hits, query="图书馆新增座位", context_limit=limit, complete_sentences=True)
    before = _build(**args, fetched_bodies={"result-0": body[:700]})
    prompt = _build(**args, fetched_bodies={"result-0": body})
    assert prompt.visible_result_ids == before.visible_result_ids
    assert len(prompt.visible_result_ids) < len(hits)
    assert prompt.citable_result_ids == ("result-0",)
    assert not prompt.joined
    (passage,) = _payload(prompt)["fetched_full_text"]
    assert passage["full_text"] == body[:700]
    assert quote not in passage["full_text"]
    assert _payload(before)["fetched_full_text"] == [passage]
    assert prompt.context_counts["total_estimated"] <= before.context_counts["total_estimated"] <= limit
    assert prompt.context_counts["total_estimated"] == estimate_tokens("system policy") + estimate_tokens(prompt) + 16 + 4096


@pytest.mark.parametrize("lead", [
    "图书馆新增座位。", "值班室澄清：消息不实。", "昨日并未调整。", "仅限2025年。", "x" * 40 + "。",
], ids=["query", "correction", "negation", "year", "token-cost"])
def test_keep_original_passage_if_extension_costs_a_hit_or_more_tokens(lead):
    hits = _hits(1)
    hits[0]["snippet"] = ""
    prefix = lead + "河岸设有步道。" * 10 + "图书馆新增座位。" * 3
    body = prefix.ljust(689, "甲") + "。传言称图书馆新增座位，预约即将开始。更正：上述消息不实，本馆没有调整。" + "街区介绍。" * 300
    args = dict(hits=hits, query="图书馆新增座位")
    first = _build(**args, fetched_bodies={"result-0": body[:700]})
    prompt = _build(**args, fetched_bodies={"result-0": body}, context_limit=first.context_counts["total_estimated"])
    assert prompt.retained_excerpts["result-0"] == (body[:700],)


def test_index_covers_evidence_beyond_old_top_eight():
    payload = _payload(_build())
    assert {hit["result_id"] for hit in payload["retrieval_hits"]} == {hit["result_id"] for hit in _hits()}
    assert all("snippet" not in hit for hit in payload["retrieval_hits"])


def test_tight_budget_keeps_late_counterevidence_from_low_ranked_source():
    bodies = {hit["result_id"]: "一般政策报道。" * 600 for hit in _hits()}
    bodies["result-11"] += "官方辟谣：该政策不实，否认已经发布。" * 10
    prompt = _build(fetched_bodies=bodies, context_limit=8500)
    assert any(
        passage["result_id"] == "result-11" and "官方辟谣" in passage["full_text"]
        for passage in _payload(prompt)["fetched_full_text"]
    )


def test_exact_fixed_prompt_boundary_and_oversized_original_input():
    empty = _build(hits=[])
    required = empty.context_counts["total_estimated"]
    assert _build(hits=[], context_limit=required).context_counts["total_estimated"] == required
    with pytest.raises(ContextBudgetExceeded):
        _build(hits=[], context_limit=required - 1)
    with pytest.raises(ContextBudgetExceeded):
        _build(context={"raw_input": "原始问题必须保留" * 20000})


@pytest.mark.parametrize("layer", ["evidence_summaries", "fetched_full_text"])
def test_tight_budget_recovers_text_from_indexed_source(layer):
    hits = _hits(4)
    for hit in hits:
        hit["snippet"] = ""
    limit = _build(hits=hits).context_counts["total_estimated"]
    quote = "官方澄清：桐叶市图书馆本周日暂停开放。"
    bodies = {}
    if layer == "evidence_summaries":
        hits[0]["snippet"] = quote
    else:
        bodies["result-0"] = quote

    prompt = _build(hits=hits, fetched_bodies=bodies, context_limit=limit)
    shaped = _payload(prompt)
    text_key = "snippet" if layer == "evidence_summaries" else "full_text"
    assert shaped[layer] == [{"result_id": "result-0", "start": 0, "end": len(quote), text_key: quote}]
    assert prompt.visible_result_ids == ("result-0", "result-1", "result-2")
    assert prompt.citable_result_ids == ("result-0",)
    assert shaped["retrieval_hits"][0]["url"] == hits[0]["url"]
    assert prompt.context_counts["total_estimated"] == estimate_tokens("system policy") + estimate_tokens(prompt) + 16 + 4096
    assert prompt.context_counts["total_estimated"] <= limit


def test_oversized_metadata_is_omitted_without_forced_minimum_or_orphan_body():
    hits = _hits(1)
    hits[0]["url"] += "x" * 100000
    prompt = _build(hits=hits, fetched_bodies={"result-0": "不可成为孤立正文"})
    assert _payload(prompt)["retrieval_hits"] == []
    assert _payload(prompt)["fetched_full_text"] == []
    assert prompt.visible_result_ids == ()
    assert prompt.context_counts["evidence_omitted"] == 1


def test_playbooks_are_counted_as_non_evidence_and_omitted_whole_when_too_big():
    book = {"id": "policy", "title": "政策核查", "instructions": ["找到文件文号"],
            "source_url": "repo://policy", "reviewed_at": "2026-09-13"}
    prompt = _build(playbooks=[book])
    assert _payload(prompt)["checking_playbooks"] == [book]
    assert prompt.context_counts["playbooks"] > 0
    assert "NOT evidence" in prompt
    book["instructions"] = ["方法" * 100000]
    assert _payload(_build(playbooks=[book]))["checking_playbooks"] == []


def test_parallel_prompt_metadata_is_isolated_and_read_only():
    with ThreadPoolExecutor(max_workers=2) as pool:
        prompts = list(pool.map(lambda count: _build(hits=_hits(count)), [1, 12]))
    assert [prompt.context_counts["evidence_selected"] for prompt in prompts] == [1, 12]
    for prompt in prompts:
        assert prompt.visible_result_ids == tuple(hit["result_id"] for hit in _payload(prompt)["retrieval_hits"])
    with pytest.raises(TypeError):
        prompts[0].context_counts["system"] = 0


def _reasoner(**overrides):
    return LlmAgentReasoner(settings=replace(
        get_settings(), analysis_provider="kimi", llm_api_key="test-key",
        llm_model="fast-x", llm_search_model="", llm_synthesis_model="",
        **overrides,
    ))


def _inputs():
    request = AnalyzeRequest(raw_input="政策私人问题")
    event = NormalizedEvent(raw_input=request.raw_input, input_type="text_news", summary="私人摘要")
    bundle = RetrievalBundle(query=request.raw_input, canonical_results=tuple(
        SearchResult.from_dict(hit) for hit in _hits()
    ))
    return request, event, bundle


def test_reasoner_diagnostics_are_counts_only_and_synthesis_uses_complete_budget(monkeypatch):
    reasoner = _reasoner(agent_context_max_tokens=8500)
    monkeypatch.setattr(reasoner, "_checking_playbooks", lambda text: [])
    logs = []
    monkeypatch.setattr("backend.app.services.agent_reasoner.emit_log", lambda **entry: logs.append(entry))
    request, event, bundle = _inputs()
    prompt, _ = reasoner._build_synthesis_prompt(request=request, event=event, retrieval_bundle=bundle)
    assert isinstance(prompt, str)
    assert reasoner._prompt_fits(CLAIMS_ONLY_SYSTEM_PROMPT, prompt, reasoner._synthesis_model())
    serialized = json.dumps(logs, ensure_ascii=False)
    assert "heuristic" in serialized
    for secret in ("私人", "source0.example", "来源0", "当前政策待查"):
        assert secret not in serialized
    assert "total_estimated=" in serialized


def test_overbudget_synthesis_falls_back_without_calling_model(monkeypatch):
    reasoner = _reasoner(agent_context_max_tokens=100)
    monkeypatch.setattr(reasoner, "_checking_playbooks", lambda text: [])
    monkeypatch.setattr(reasoner, "_request_completion", lambda **kwargs: pytest.fail("must not send oversized prompt"))
    request, event, bundle = _inputs()
    assert reasoner.synthesize(request=request, event=event, retrieval_bundle=bundle) is None


@pytest.mark.parametrize(("structured_ids", "legacy_ids", "has_citation"), [
    pytest.param(["result-0"], [], True, id="structured-visible"),
    pytest.param(None, ["result-0"], True, id="legacy-visible"),
    pytest.param(["result-1"], [], False, id="structured-omitted"),
    pytest.param(None, ["result-1"], False, id="legacy-omitted"),
    pytest.param(["result-1", "result-0"], [], True, id="structured-mixed"),
    pytest.param(None, ["result-1", "result-0"], True, id="legacy-mixed"),
    pytest.param(["result-1"], ["result-0"], False, id="structured-takes-precedence"),
    pytest.param([], ["result-0"], True, id="empty-structured-falls-back"),
])
def test_synthesis_only_binds_citations_in_its_prompt(monkeypatch, structured_ids, legacy_ids, has_citation):
    reasoner = _reasoner(agent_synthesis_critic_enabled=False, agent_context_max_tokens=8500)
    request, event, bundle = _inputs()
    shown, omitted = bundle.canonical_results[:2]
    omitted = replace(omitted, url=omitted.url + "x" * 40000)
    bundle = replace(bundle, canonical_results=(shown, omitted))
    claim = {"claim": "政策已发布", "verdict": "supported", "confidence": "high", "evidence_result_ids": legacy_ids}
    if structured_ids is not None:
        claim["evidence"] = [
            {"result_id": source_id, "stance": "supports", "quote": "当前政策待查。"} for source_id in structured_ids
        ]

    def complete(*, user_prompt, **kwargs):
        context = _payload(user_prompt)
        for key in ("retrieval_hits", "evidence_summaries"):
            assert [hit["result_id"] for hit in context[key]] == [shown.result_id]
        assert context["fetched_full_text"] == []
        return json.dumps({"claims": [claim]})

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    result = reasoner._synthesize_claim_batch(request=request, event=event, retrieval_bundle=bundle, fetched_bodies=None)
    assert result is not None
    _, (judgment,) = result
    assert judgment.verdict == ("supported" if has_citation else "insufficient")
    assert judgment.confidence == ("high" if has_citation else "low")
    assert [item.url for item in judgment.evidence] == ([shown.url] if has_citation else [])


@pytest.mark.parametrize(("mode", "expected_verdict"), [
    pytest.param("snippet", "supported", id="snippet-supports"),
    pytest.param("body", "supported", id="body-supports"),
    pytest.param("index", "insufficient", id="metadata-only-structured"),
    pytest.param("legacy", "insufficient", id="metadata-only-legacy"),
    pytest.param("budget", "insufficient", id="budget-removed-snippet"),
    pytest.param("mixed", "supported", id="valid-citation-plus-index-only"),
])
def test_synthesis_citations_require_visible_evidence_text(monkeypatch, mode, expected_verdict):
    reasoner = _reasoner(agent_synthesis_critic_enabled=False, agent_playbooks_enabled=False)
    request = AnalyzeRequest(raw_input="桐叶市图书馆周日开放吗？")
    event = NormalizedEvent(raw_input=request.raw_input, input_type="question_only", summary=request.raw_input)
    quote = "桐叶市图书馆每周日开放。"
    target = replace(SearchResult.from_dict(_hits(1)[0]), result_id="target",
                     title="桐叶市图书馆开放安排", url="https://library.example/notice", snippet="")
    index_only = replace(target, result_id="index-only", title="桐叶市图书馆服务目录",
                         url="https://directory.example/listing")
    bundle = RetrievalBundle(query=request.raw_input, canonical_results=(target, index_only))
    if mode == "budget":
        blank_prompt, _ = reasoner._build_synthesis_prompt(request=request, event=event, retrieval_bundle=bundle)
        monkeypatch.setattr(reasoner, "_context_limit", lambda model: blank_prompt.context_counts["total_estimated"])
    if mode in {"snippet", "budget", "mixed"}:
        snippet = quote + "详细公开说明。" * 90 if mode == "budget" else quote
        bundle = replace(bundle, canonical_results=(replace(target, snippet=snippet), index_only))
    bodies = {"target": quote} if mode == "body" else None

    def complete(*, user_prompt, **kwargs):
        context = _payload(user_prompt)
        assert {hit["result_id"] for hit in context["retrieval_hits"]} == {"target", "index-only"}
        assert [hit["snippet"] for hit in context["evidence_summaries"]] == (
            [quote] if mode in {"snippet", "mixed"} else []
        )
        assert [hit["full_text"] for hit in context["fetched_full_text"]] == ([quote] if mode == "body" else [])
        claim = {"claim": quote, "verdict": "supported", "confidence": "high"}
        if mode == "legacy":
            claim["evidence_result_ids"] = ["index-only"]
        else:
            cited_ids = ["index-only", "target"] if mode == "mixed" else ["index-only" if mode == "index" else "target"]
            claim["evidence"] = [{"result_id": rid, "quote": quote, "stance": "supports"} for rid in cited_ids]
        return json.dumps({"claims": [claim]})

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    result = reasoner._synthesize_claim_batch(request=request, event=event, retrieval_bundle=bundle, fetched_bodies=bodies)
    assert result is not None
    _, (judgment,) = result
    expected_citations = [(target.url, quote)] if expected_verdict == "supported" else []
    assert (judgment.verdict, [(item.url, item.stance_quote) for item in judgment.evidence]) == (
        expected_verdict, expected_citations,
    )


def test_synthesis_binds_the_displayed_record_when_candidate_ids_repeat(monkeypatch):
    reasoner = _reasoner(agent_synthesis_critic_enabled=False)
    request, event, bundle = _inputs()
    shown = bundle.canonical_results[0]
    other = replace(shown, url="https://other.example/article")
    bundle = replace(bundle, canonical_results=(shown, other))

    def complete(*, user_prompt, **kwargs):
        assert [hit["url"] for hit in _payload(user_prompt)["retrieval_hits"]] == [shown.url]
        return json.dumps({"claims": [{
            "claim": "政策已发布", "verdict": "supported", "evidence_result_ids": [shown.result_id],
        }]})

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    result = reasoner._synthesize_claim_batch(request=request, event=event, retrieval_bundle=bundle, fetched_bodies=None)
    assert result is not None
    _, (judgment,) = result
    assert judgment.verdict == "supported"
    assert [item.url for item in judgment.evidence] == [shown.url]


def test_synthesis_retry_keeps_the_empty_scope_of_the_sent_prompt(monkeypatch):
    reasoner = _reasoner(agent_synthesis_critic_enabled=False, llm_reasoning_retries=1)
    request, event, bundle = _inputs()
    candidate = bundle.canonical_results[0]
    bundle = replace(bundle, canonical_results=(candidate,))
    monkeypatch.setattr(reasoner, "_checking_playbooks", lambda text: [])
    empty_prompt, _ = reasoner._build_synthesis_prompt(
        request=request, event=event, retrieval_bundle=replace(bundle, canonical_results=()),
    )
    monkeypatch.setattr(reasoner, "_context_limit", lambda model: (
        empty_prompt.context_counts["total_estimated"] if model == "fast-x" else 32_000
    ))
    monkeypatch.setattr(reasoner, "_candidate_models", lambda primary: ["fast-x", "retry-x"])
    attempts = []

    def stream(*, model, user_prompt, **kwargs):
        attempts.append((model, user_prompt))
        assert _payload(user_prompt)["retrieval_hits"] == []
        if model == "fast-x":
            return "invalid JSON"
        return json.dumps({"claims": [{
            "claim": "政策已发布", "verdict": "supported", "evidence_result_ids": [candidate.result_id],
        }]})

    monkeypatch.setattr(reasoner, "_stream_completion", stream)
    result = reasoner._synthesize_claim_batch(request=request, event=event, retrieval_bundle=bundle, fetched_bodies=None)
    assert [model for model, _ in attempts] == ["fast-x", "retry-x"]
    assert attempts[0][1] == attempts[1][1]
    assert result is not None
    _, (judgment,) = result
    assert judgment.verdict == "insufficient" and not judgment.evidence


def test_retry_model_is_budget_checked_again(monkeypatch):
    reasoner = _reasoner(llm_reasoning_models=("reasoning-x",), llm_reasoning_retries=1)
    monkeypatch.setattr(reasoner, "_candidate_models", lambda primary: ["reasoning-x", "fast-x"])
    calls = []
    monkeypatch.setattr(reasoner, "_stream_completion", lambda **kwargs: calls.append(kwargs["model"]) or "")
    prompt = "证" * 21000
    reasoner._request_completion(stage_key="agent_synthesis", title="test", system_prompt="sys", user_prompt=prompt)
    assert calls == ["reasoning-x"]


def test_disabling_diagnostics_suppresses_context_logs(monkeypatch):
    reasoner = _reasoner(agent_context_diagnostics_enabled=False)
    monkeypatch.setattr(reasoner, "_checking_playbooks", lambda text: [])
    logs = []
    monkeypatch.setattr("backend.app.services.agent_reasoner.emit_log", lambda **entry: logs.append(entry))
    request, event, bundle = _inputs()
    reasoner._build_synthesis_prompt(request=request, event=event, retrieval_bundle=bundle)
    assert logs == []


def test_stream_ledger_receives_request_local_counts_without_leaking_to_next_call(monkeypatch):
    reasoner = _reasoner()
    records = []
    reasoner.settings = replace(reasoner.settings, model_ledger_enabled=True)
    monkeypatch.setattr("backend.app.services.model_call_observer.record_call", lambda **entry: records.append(entry))

    @contextmanager
    def stream(method, url, **kwargs):
        yield httpx.Response(200, request=httpx.Request(method, url), content=(
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n'
        ))

    monkeypatch.setattr(reasoner._client, "stream", stream)
    prompt = _build(hits=_hits(1))
    for user_prompt in (prompt, "separate request"):
        assert reasoner._stream_completion(
            endpoint="https://gateway.example/chat/completions", model="fast-x",
            system_prompt="system policy", user_prompt=user_prompt,
        ) == "ok"
    assert records[0]["stage_key"] == "agent_synthesis"
    expected = {**prompt.context_counts, "output_reserve": reasoner.settings.llm_max_tokens,
                "context_limit": reasoner._context_limit("fast-x"),
                "total_estimated": estimate_tokens("system policy") + estimate_tokens(prompt) + 16 + reasoner.settings.llm_max_tokens}
    assert records[0]["context_estimate"] == expected
    assert records[1]["context_estimate"] is None
    assert records[1]["stage_key"] is None


def test_reviewed_playbooks_use_original_input_in_both_planning_and_synthesis(monkeypatch):
    calls = []
    book = {"id": "policy-check", "title": "政策方法", "instructions": ["找原始文件"],
            "source_url": "repo://policy", "reviewed_at": "2026-09-13"}

    def select(text, **kwargs):
        calls.append(text)
        return [book]

    monkeypatch.setattr("backend.app.services.checking_playbooks.select_checking_playbooks", select)
    reasoner = _reasoner()
    request, event, bundle = _inputs()
    synthesis, _ = reasoner._build_synthesis_prompt(request=request, event=event, retrieval_bundle=bundle)
    planning = reasoner._build_investigation_prompt(event=event, retrieval_bundle=bundle, round_index=1)
    assert calls == [request.raw_input, event.raw_input]
    assert _payload(synthesis)["checking_playbooks"] == [book]
    assert "never factual evidence or citation targets" in planning
    assert "policy-check" in planning
    assert all(hit["result_id"] != book["id"] for hit in _payload(synthesis)["retrieval_hits"])
