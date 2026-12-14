from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.agent_tools.tools import fetch_url
from backend.app.main import create_app
from backend.app.models.schemas import AnalyzeRequest, MockFetchResult, NormalizedEvent
from backend.app.services.analysis_runs import AnalysisRunManager, get_analysis_run_manager
from backend.app.services.evidence_trace import EvidenceTrace
from backend.app.services.retrieval_observer import observe_retrieval
from backend.app.services.run_control import get_run_control, reserve_llm_call
from backend.app.services.supplemental_evidence import SupplementalUrlExtractor, merge_supplemental_evidence
from backend.tests.test_agent_fetch_url import _branch_state, _Ctx, _FakeExtractor, _result
from backend.tests.test_analysis_runs import sample_report, wait_for_terminal
from backend.tests.test_evidence_context import _reasoner
from backend.tests.test_report_revisions import claim, recheck_request, report_with_claims

PATH = "/api/v1/analysis-runs"


def test_private_diagnostics_follow_run_lifetime(tmp_path):
    def analyze(request):
        if request.request_context.get("force_error"):
            raise ValueError("private exception")
        reserve_llm_call(system_prompt="synthetic", user_prompt="private", max_output_tokens=12)
        return sample_report()

    manager = AnalysisRunManager(tmp_path, pipeline_factory=lambda: SimpleNamespace(analyze=analyze))
    app = create_app()
    app.dependency_overrides[get_analysis_run_manager] = lambda: manager
    with TestClient(app) as client:
        def start(fail=False):
            response = client.post(PATH, json={"raw_input": "private", "request_context": {"force_error": fail}})
            assert response.status_code == 202
            run_id = response.json()["run_id"]
            wait_for_terminal(manager, run_id)
            return run_id

        first, second = start(), start(True)
        assert first != second
        missing = client.get(f"{PATH}/{uuid4()}/diagnostics", headers={"X-Request-ID": "private"})
        assert missing.status_code == 404 and missing.json() == {"code": "run_not_found"}
        invalid = client.get(f"{PATH}/private/diagnostics")
        assert invalid.status_code == 422 and invalid.json() == {"code": "invalid_run_id"}
        response = client.get(f"{PATH}/{first}/diagnostics")
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        assert response.json()["llm_calls"] == 1
        assert "private" not in response.text and first not in response.text
        failure = client.get(f"{PATH}/{second}/diagnostics").json()
        assert failure["status"] == "failed" and failure["llm_calls"] == 0
        assert failure["observation"]["first_issue"] == "run_failed"
        assert "private" not in json.dumps(failure)
        assert AnalysisRunManager(tmp_path).diagnostics(first).model_dump() == response.json()
        saved = response.json()["observation"]
        for extra, expected in [({}, None), ({"diagnostics": {**saved, "first_issue": "private"}}, None),
                                ({"diagnostics": {**saved, "junk": "private"}}, saved),
                                ({"diagnostics": saved, "run_id": second}, None)]:
            with manager._transaction() as connection:
                connection.execute("UPDATE events SET event_json=? WHERE run_id=? AND event_id=(SELECT last_event_id FROM runs WHERE run_id=?)",
                                   (json.dumps({"type": "complete", "run_id": first, **extra}), first, first))
            assert client.get(f"{PATH}/{first}/diagnostics").json()["observation"] == expected
        app.dependency_overrides[get_analysis_run_manager] = lambda: AnalysisRunManager(tmp_path / "other")
        assert client.get(f"{PATH}/{first}/diagnostics").status_code == 404


@pytest.mark.parametrize("mode", ["body", "index", "not_requested", "budget", "failed_fetch", "blocked"])
def test_explain_a_hit_without_changing_grounding_or_budget(tmp_path, monkeypatch, mode):
    request = AnalyzeRequest(raw_input="合成测试，图书馆周日开放吗？", request_context={"mode": "deep"})
    event = NormalizedEvent(raw_input=request.raw_input, input_type="question_only", summary="private")
    target = replace(_result("private-id", "S", "private source", "https://example.org/private"), snippet="")
    state = _branch_state(max_fetches=1, results=[target])
    bundle = state.retrieval_bundle
    reasoner = _reasoner(agent_synthesis_critic_enabled=False, agent_playbooks_enabled=False)
    if mode in {"budget", "blocked"}:
        prompt, _ = reasoner._build_synthesis_prompt(request=request, event=event, retrieval_bundle=bundle)
        limit = 1 if mode == "blocked" else prompt.context_counts["total_estimated"]
        monkeypatch.setattr(reasoner, "_context_limit", lambda _: limit)
        bundle = replace(bundle, canonical_results=(replace(target, snippet="private snippet" * 40),))
    extractor = _FakeExtractor(MockFetchResult(status="ok", body="private body") if mode == "body" else None)
    calls = []

    def answer(**kwargs):
        calls.append(1)
        reserve_llm_call(system_prompt=kwargs["system_prompt"], user_prompt=kwargs["user_prompt"], max_output_tokens=100)
        claim = {"claim": "周日开放", "verdict": "supported"}
        if mode == "index":
            claim["evidence_result_ids"] = [target.result_id]
        elif mode != "not_requested":
            claim["evidence"] = [{"result_id": target.result_id, "quote": "private body"}]
        return json.dumps({"claims": [claim]})

    monkeypatch.setattr(reasoner, "_request_completion", answer)

    def analyze(payload):
        with observe_retrieval("round") as counts:
            counts.update(raw_result_count=2, canonical_result_count=1)
        if mode in {"body", "failed_fetch"}:
            fetch_url(_Ctx(extractor), state)
        result = reasoner._synthesize_claim_batch(request=payload, event=event, retrieval_bundle=bundle,
                                                  fetched_bodies=state.fetched_bodies)
        report = sample_report()
        report.claim_results = result[1] if result else []
        report.retrieval_hits = bundle.to_retrieval_hit_items()
        return report

    manager = AnalysisRunManager(tmp_path, pipeline_factory=lambda: SimpleNamespace(analyze=analyze))
    first = wait_for_terminal(manager, manager.create(request).run_id)
    assert first.status == "completed"
    d = manager.diagnostics(first.run_id)
    o = d.observation
    assert "private" not in d.model_dump_json() and "example.org" not in d.model_dump_json()
    assert o.retrieval == "completed" and (o.raw_results, o.canonical_results) == (2, 1)
    assert o.fetches == extractor.calls == int(mode in {"body", "failed_fetch"})
    assert len(calls) == d.llm_calls == int(mode != "blocked")
    hit, = o.hits
    assert hit.fetch == {"body": "completed", "failed_fetch": "failed"}.get(mode, "not_run")
    assert hit.packing == {"body": "body", "budget": "over_budget", "blocked": "unknown"}.get(mode, "index_only")
    assert hit.rejected == o.rejected_ids == int(mode in {"budget", "index", "failed_fetch"})
    assert hit.citation == ("cited" if mode == "body" else "not_cited")
    assert o.verdicts == ([] if mode == "blocked" else ["supported" if mode == "body" else "insufficient"])
    assert o.first_issue == {"index": "id_rejected", "budget": "pack_over_budget", "blocked": "pack_over_budget",
                             "failed_fetch": "fetch_failed"}.get(mode)
    if mode == "index":
        def broken(*args):
            raise ValueError("private failure")
        monkeypatch.setattr(EvidenceTrace, "packed", broken)
        second = wait_for_terminal(manager, manager.create(request).run_id)
        failed = manager.diagnostics(second.run_id)
        assert second.run_id != first.run_id and second.report == first.report
        assert failed.observation is None and (failed.llm_calls, failed.reserved_tokens) == (1, d.reserved_tokens)
        assert manager.diagnostics(first.run_id) == d


@pytest.mark.parametrize("variant", ["same_url", "same_text", "date_only", "different_url", "none_cited", "duplicate"])
def test_same_url_hits_do_not_share_observations(variant):
    first = replace(_result("first", "A", "private", "https://example.org/one"), published_at="2026-09-04")
    changes = {
        "same_url": {"snippet": ""}, "same_text": {"title": "other"}, "date_only": {"published_at": "2026-09-03"},
        "different_url": {"url": "https://example.org/two"}, "none_cited": {"snippet": ""}, "duplicate": {},
    }
    second = replace(first, result_id="second", **changes[variant])
    trace = EvidenceTrace()
    trace.fetched(first, True)
    trace.packed({"first": first, "second": second}, SimpleNamespace(
        visible_result_ids=("first", "second"), budget_omissions=set(),
        retained_excerpts={r.result_id: [r.snippet] for r in (first, second) if r.snippet},
        retained_summaries={r.result_id for r in (first, second) if r.snippet},
    ))
    cited = variant != "none_cited"
    if cited:
        trace.lookup("first", True)
    report = sample_report()
    # Reverse the display order. Hit rows have no snapshot IDs; the citation does.
    report.retrieval_hits = [r.to_evidence(relevance_reason="hit") for r in (second, first)]
    claim_ref = first.to_evidence(relevance_reason="claim").model_copy(update={"snapshot_id": "a" * 64})
    report.claim_results = [claim(verdict="supported").model_copy(update={"evidence": [claim_ref] if cited else []})]
    data = trace.finish(report, None)
    assert "private" not in json.dumps(data) and "example.org" not in json.dumps(data)
    b, a = data["hits"]
    if variant == "duplicate":
        for h in (a, b):
            assert h["citation"] == h["fetch"] == h["packing"] == "unknown"
            assert h["accepted"] is h["rejected"] is None
        report.retrieval_hits = report.retrieval_hits[:1]
        assert trace.finish(report, None)["hits"][0]["citation"] == "unknown"
        return
    assert a["citation"] == ("cited" if cited else "not_cited") and a["accepted"] == int(cited)
    assert a["fetch"] == "completed" and b["fetch"] == "not_run"
    assert b["citation"] == "not_cited" and b["accepted"] == b["rejected"] == 0
    assert b["packing"] == ("summary" if second.snippet else "index_only")
    trace.lookup("second", False)
    assert [h["rejected"] for h in trace.finish(report, None)["hits"]] == [1, 0]


def test_supplemental_body_is_independent_of_agent_fetches(tmp_path, monkeypatch):
    reads = []

    def extract(self, url):
        reads.append(1)
        return MockFetchResult(status="ok", title="合成链接", body="合成补证正文", final_url=url)

    monkeypatch.setattr(SupplementalUrlExtractor, "extract", extract)

    def analyze(request):
        if not request.request_context.get("parent_run_id"):
            return report_with_claims(claim())
        bundle = merge_supplemental_evidence(request, None)
        report = sample_report()
        report.retrieval_hits = bundle.to_retrieval_hit_items()
        return report

    manager = AnalysisRunManager(tmp_path, pipeline_factory=lambda: SimpleNamespace(analyze=analyze))
    parent = wait_for_terminal(manager, manager.create(AnalyzeRequest(raw_input="合成复核")).run_id)
    child = manager.recheck(parent.run_id, recheck_request(source_urls=["https://example.org/one"]))
    run = wait_for_terminal(manager, child.run_id)
    assert reads == [1] and run.report.retrieval_hits[0].snippet == "合成补证正文"
    observation = manager.diagnostics(run.run_id).observation
    assert observation.fetches == 0 and observation.hits[0].fetch == "not_run"
    assert "合成" not in observation.model_dump_json()


@pytest.mark.parametrize("failed", [False, True])
def test_empty_retrieval_is_distinct_from_failure(tmp_path, failed):
    def analyze(request):
        with observe_retrieval("round") as counts:
            if failed:
                raise RuntimeError("private")
            counts.update(status="empty", raw_result_count=0, canonical_result_count=0)
        return sample_report()

    manager = AnalysisRunManager(tmp_path, pipeline_factory=lambda: SimpleNamespace(analyze=analyze))
    run = wait_for_terminal(manager, manager.create(AnalyzeRequest(raw_input="合成检索测试")).run_id)
    o = manager.diagnostics(run.run_id).observation
    assert o.retrieval == ("failed" if failed else "empty")
    assert o.first_issue == ("retrieval_failed" if failed else "retrieval_empty")
    assert o.canonical_results == (None if failed else 0)


@pytest.mark.parametrize(("reason", "first_issue"), [
    ("agent_timeout", "retrieval_empty"), ("deadline_exceeded", "deadline_exceeded"),
    ("token_budget_exhausted", "budget_exhausted"), ("user_cancelled", None), ("private detail", None),
])
def test_diagnostics_keep_the_final_stop_separate_from_earlier_issues(tmp_path, reason, first_issue):
    def analyze(request):
        if reason == "agent_timeout":
            with observe_retrieval("round") as counts:
                counts.update(status="empty", raw_result_count=0, canonical_result_count=0)
        get_run_control().stop(reason)

    manager = AnalysisRunManager(tmp_path, pipeline_factory=lambda: SimpleNamespace(analyze=analyze))
    run = wait_for_terminal(manager, manager.create(AnalyzeRequest(raw_input="合成停止测试")).run_id)
    app = create_app()
    app.dependency_overrides[get_analysis_run_manager] = lambda: manager
    with TestClient(app) as client:
        path = f"{PATH}/{run.run_id}/diagnostics"
        data = client.get(path).json()
        assert data["status"] == "cancelled" and run.report is None
        assert data["stop_reason"] == ("unknown" if reason == "private detail" else reason)
        assert data["observation"]["first_issue"] == first_issue
        assert data["llm_calls"] == data["reserved_tokens"] == 0
        assert "private" not in json.dumps(data)
        # Old completions may have no observation. The task still knows why it stopped.
        with manager._transaction() as connection:
            connection.execute("UPDATE events SET event_json=? WHERE run_id=? AND event_id=?",
                               (json.dumps({"type": "complete", "run_id": run.run_id}), run.run_id, run.last_event_id))
        assert client.get(path).json() == {**data, "observation": None}


def test_budget_refusal_does_not_charge_an_extra_call(monkeypatch, tmp_path):
    monkeypatch.setenv("ANALYSIS_RUN_MAX_LLM_CALLS", "1")

    def analyze(request):
        for _ in range(2):
            reserve_llm_call(system_prompt="system", user_prompt="test", max_output_tokens=10)
        return sample_report()

    manager = AnalysisRunManager(tmp_path, pipeline_factory=lambda: SimpleNamespace(analyze=analyze))
    run = wait_for_terminal(manager, manager.create(AnalyzeRequest(raw_input="合成预算测试")).run_id)
    diagnostic = manager.diagnostics(run.run_id)
    assert diagnostic.status == "cancelled" and diagnostic.stop_reason == "call_budget_exhausted"
    assert diagnostic.llm_calls == 1 and diagnostic.observation.first_issue == "budget_exhausted"
