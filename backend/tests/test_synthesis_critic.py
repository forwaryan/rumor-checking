from __future__ import annotations

import json
from dataclasses import replace

from backend.app.core.config import get_settings
from backend.app.models.schemas import ClaimResult, EvidenceItem, NormalizedEvent
from backend.app.services.agent_reasoner import LlmAgentReasoner
from backend.app.services.evidence_context import build_evidence_prompt
from backend.app.services.progress import reset_progress_callback, set_progress_callback
from backend.app.services.retrieval_models import SearchResult


def _reasoner(critic_enabled: bool = True) -> LlmAgentReasoner:
    return LlmAgentReasoner(
        settings=replace(
            get_settings(),
            analysis_provider="kimi",
            llm_api_key="k",
            agent_synthesis_critic_enabled=critic_enabled,
        )
    )


def _ev(snippet: str = "证据片段") -> EvidenceItem:
    return EvidenceItem(
        title="t", url="https://example.com/a", source_name="新华社",
        published_at="2026-07-01", snippet=snippet, relevance_reason="r", source_tier="A",
    )


def _claim(claim, verdict, *, evidence=None, confidence="high") -> ClaimResult:
    return ClaimResult(
        claim=claim, claim_type="fact", verdict=verdict, confidence=confidence,
        evidence=evidence or [], notes="原始说明",
    )


def _patch(reasoner, response: str, monkeypatch):
    def fake(**kwargs):
        fake.calls += 1
        fake.last = kwargs
        return response
    fake.calls = 0
    fake.last = None
    monkeypatch.setattr(reasoner, "_request_completion", fake)
    return fake


def test_critic_downgrades_unfaithful_supported_claim(monkeypatch):
    r = _reasoner()
    claims = [
        _claim("拼多多在雄安买了5栋楼。", "supported", evidence=[_ev()]),
        _claim("拼多多在雄安招了6000人。", "supported", evidence=[_ev()]),
    ]
    # Critic flags index 1 (keep:false) as unsupported by its own evidence.
    resp = json.dumps({"revisions": [{"index": 1, "keep": False, "reason": "证据只提到员工超600人"}]})
    _patch(r, resp, monkeypatch)

    out, downgraded_indices = r._critique_claim_results(claims)
    assert out[0].verdict == "supported"  # untouched
    assert out[1].verdict == "insufficient"  # downgraded
    assert out[1].confidence == "low"
    assert "核查复检" in out[1].notes
    assert "证据只提到员工超600人" in out[1].notes
    assert 1 in downgraded_indices


def test_critic_is_monotonic_ignores_keep_true_and_bad_upgrades(monkeypatch):
    r = _reasoner()
    claims = [_claim("某事属实。", "insufficient", evidence=[_ev()])]
    # Even if the critic tries to "keep" or upgrade, an insufficient claim with
    # evidence is not in the checkable set (only decisive verdicts are), and
    # keep:true is a no-op regardless.
    resp = json.dumps({"revisions": [{"index": 0, "keep": True, "reason": "looks fine"}]})
    fake = _patch(r, resp, monkeypatch)

    out, downgraded_indices = r._critique_claim_results(claims)
    assert out[0].verdict == "insufficient"
    assert len(downgraded_indices) == 0
    # An insufficient-only claim set has nothing decisive to check -> no LLM call.
    assert fake.calls == 0


def test_shared_critic_only_forwards_stance_for_quotes_in_packed_text_at_the_cited_url(monkeypatch):
    reasoner = _reasoner()
    page = "书面更正：渡口检修停航。"
    page_quote = "渡口检修停航。"
    snippet = "调度通知：备用渡口照常开放。"
    snippet_quote = "备用渡口照常开放。"
    a = SearchResult("real_search", "渡口", "a", "检修通知", "https://example.com/a", "合成来源 A", "", "", "A")
    b = replace(a, result_id="b", url="https://example.com/b", title="调度通知", snippet=snippet)
    prompt = build_evidence_prompt(
        context={}, hits=[reasoner._serialize_result(result) for result in (a, b)],
        fetched_bodies={"a": page}, query="渡口", system_prompt="test", context_limit=2000,
        output_reserve=100, playbooks=[],
    )
    valid_page = _ev("").model_copy(update={"stance": "refutes", "stance_quote": page_quote})
    valid_snippet = _ev(snippet).model_copy(update={"url": b.url, "stance": "supports", "stance_quote": snippet_quote})
    wrong_source = valid_page.model_copy(update={"url": b.url})
    invisible = valid_page.model_copy(update={"stance_quote": "未进入提示的正文"})
    claims = [_claim("渡口照常开放。", "conflicting", evidence=[valid_page, valid_snippet, wrong_source, invisible])]
    grounded = reasoner._match_packed_quotes(claims, prompt, {"a": a, "b": b})
    assert reasoner._has_grounded_verdict(claims, grounded)
    assert not reasoner._has_grounded_verdict(claims, set())
    fake = _patch(reasoner, '{"revisions": [{"index": 0, "keep": true}]}', monkeypatch)

    reasoner.critique_claims(claims, lens_instruction="Check whether sources address the same route.", grounded_quotes=grounded)
    payload = json.loads(fake.last["user_prompt"].split("Judged claims JSON:\n", 1)[1])
    valid_l2, valid_l1, mismatched, omitted = payload[0]["evidence"]
    assert (valid_l2["quote"], valid_l2["stance"]) == (page_quote, "refutes")
    assert (valid_l1["quote"], valid_l1["stance"]) == (snippet_quote, "supports")
    for unverified in (mismatched, omitted):
        assert "quote" not in unverified and "stance" not in unverified


def test_quote_less_citations_forward_only_their_packed_l1(monkeypatch):
    reasoner = _reasoner()
    source = SearchResult("real_search", "展馆", "a", "公告", "https://example.com/a", "合成来源", "",
                          "omitted prefix " + "。" * 420 + "展馆免费开放。" * 70, "A")
    body_only = replace(source, result_id="b", url="https://example.com/b", snippet="")
    result_map = {item.result_id: item for item in (source, body_only)}
    prompt = build_evidence_prompt(
        context={}, hits=[reasoner._serialize_result(item) for item in result_map.values()],
        fetched_bodies={"b": "另一个场馆。"}, query="展馆免费开放", system_prompt="test", context_limit=6000,
        output_reserve=100, playbooks=[],
    )
    packed = prompt.retained_summaries["a"]
    assert packed in source.snippet and "omitted prefix" not in prompt
    assert "b" in prompt.citable_result_ids and "b" not in prompt.retained_summaries
    event = NormalizedEvent(title="展馆开放", summary="展馆开放", raw_input="展馆开放", input_type="text_news")
    claims = reasoner._build_claim_results(event=event, result_map=result_map, claims_payload=[
        {"claim": "旧格式", "verdict": "supported", "evidence_result_ids": ["a", "b"]},
        {"claim": "结构化格式", "verdict": "supported", "evidence": [
            {"result_id": "a", "stance": "supports"}, {"result_id": "b", "stance": "supports"},
        ]},
    ])
    records = reasoner._record_packed_summaries(claims, prompt, result_map)
    rows = reasoner._packed_summary_rows(claims, records)
    fake = _patch(reasoner, '{"revisions": [{"index": 0, "keep": true}]}', monkeypatch)

    reasoner.critique_claims(claims, packed_summaries=rows)
    payload = json.loads(fake.last["user_prompt"].split("Judged claims JSON:\n", 1)[1])
    assert len(payload) == 2
    for row in payload:
        with_snippet, metadata = row["evidence"]
        assert with_snippet["snippet"] == packed and "stance" not in with_snippet
        assert set(metadata) == {"title", "source_name"}

    # A re-judged citation can contain the same provider text without having
    # been judged on the previously packed window.
    replaced = claims[0].model_copy(update={"evidence": [item.model_copy() for item in claims[0].evidence]})
    assert reasoner._packed_summary_rows([replaced], records) == ((None, None),)
    reasoner.critique_claims([replaced])
    payload = json.loads(fake.last["user_prompt"].split("Judged claims JSON:\n", 1)[1])
    assert all(set(item) == {"title", "source_name"} for item in payload[0]["evidence"])


def test_critic_disabled_flag_short_circuits(monkeypatch):
    r = _reasoner(critic_enabled=False)
    claims = [_claim("某事属实。", "supported", evidence=[_ev()])]
    fake = _patch(r, json.dumps({"revisions": [{"index": 0, "keep": False}]}), monkeypatch)

    out, downgraded_indices = r._critique_claim_results(claims)
    assert out[0].verdict == "supported"  # unchanged
    assert len(downgraded_indices) == 0
    assert fake.calls == 0  # never called when disabled


def test_critic_unparseable_response_keeps_original(monkeypatch):
    r = _reasoner()
    claims = [_claim("某事属实。", "supported", evidence=[_ev()])]
    _patch(r, "not json at all", monkeypatch)

    out, downgraded_indices = r._critique_claim_results(claims)
    assert out[0].verdict == "supported"  # preserved on parse failure
    assert len(downgraded_indices) == 0


def test_critic_skips_when_no_evidence(monkeypatch):
    r = _reasoner()
    # supported but with NO cited evidence -> not checkable, no LLM call.
    claims = [_claim("某事属实。", "supported", evidence=[])]
    fake = _patch(r, json.dumps({"revisions": []}), monkeypatch)

    out, downgraded_indices = r._critique_claim_results(claims)
    assert out[0].verdict == "supported"
    assert len(downgraded_indices) == 0
    assert fake.calls == 0


def test_critic_emits_completion_log_even_when_nothing_downgraded(monkeypatch):
    # Observability: a critic that ran and found everything faithful must still
    # leave a trace event, otherwise the verify layer is invisible when it agrees.
    r = _reasoner()
    claims = [_claim("拼多多在雄安买楼。", "supported", evidence=[_ev()])]
    _patch(r, json.dumps({"revisions": [{"index": 0, "keep": True}]}), monkeypatch)

    events: list[dict] = []
    token = set_progress_callback(lambda ev: events.append(ev))
    try:
        out, downgraded_indices = r._critique_claim_results(claims)
    finally:
        reset_progress_callback(token)

    assert out[0].verdict == "supported"  # unchanged (monotonic)
    assert len(downgraded_indices) == 0
    completions = [e for e in events if e.get("title") == "Synthesis critic 完成"]
    assert len(completions) == 1
    assert "全部与所引证据一致" in completions[0].get("summary", "")
