"""Supplementary searches overlap without changing evidence selection or context."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from backend.app.agent.trace import TraceExporter, get_current_parent, get_current_trace
from backend.app.core.config import get_settings
from backend.app.models.schemas import AnalyzeRequest, ClaimItem, ClaimResult, EvidenceGap, NormalizedEvent
from backend.app.services import supplementary_search
from backend.app.services.analysis_runs import AnalysisRunManager, get_analysis_run_manager
from backend.app.services.analyze_pipeline import AnalyzePipeline
from backend.app.services.claim_extractor import ClaimExtraction
from backend.app.services.progress import (
    emit_api_call,
    get_progress_callback,
    get_retrieval_stage_key,
    reset_progress_callback,
    reset_retrieval_stage_key,
    set_progress_callback,
    set_retrieval_stage_key,
)
from backend.app.services.question_resolver import QuestionResolution
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult
from backend.app.services.retrieval_service import RetrievalService
from backend.app.services.run_control import (
    RunControl,
    RunStopped,
    get_run_control,
    reset_run_control,
    set_run_control,
)

SOURCES = ("xiaohongshu", "toutiao", "sogou_weixin", "piyao")
PROVIDERS = ("xhs_provider", "toutiao_provider", "sogou_weixin_provider", "piyao_provider")
EVENT = NormalizedEvent(summary="城市交通公告", raw_input="城市交通公告", input_type="text_news", keywords=[])


def hit(result_id, host, *, tier="C"):
    return SearchResult(
        case_id="test", query="城市交通公告", result_id=result_id, title="城市交通公告",
        snippet="城市交通公告回应网传消息。", url=f"https://{host}/{result_id}",
        source_name=host, published_at="", source_tier=tier,
    )


def setup_service(monkeypatch):
    primary_hit = replace(hit("primary", "primary.test"), independence_key="primary.test")
    bundle = RetrievalBundle(
        query="城市交通公告", raw_results=(primary_hit,), canonical_results=(primary_hit,),
        provider_name="gdelt", matched_case_id="original", cache_status="hit", cache_key="cached-key",
        fallback_used=True, fallback_reason="original reason", query_failures=("original failure",),
        retrieved_at="2026-01-01T00:00:00+00:00", expected_origin_result_id="primary",
    )
    service = RetrievalService(settings=replace(get_settings(), retrieval_provider="mock"))
    service.provider = SimpleNamespace(
        enabled=True, name="gdelt", search=lambda *a, **kw: pytest.fail("unexpected official search"),
    )
    monkeypatch.setattr(service, "_retrieve_for_event", lambda *a, **kw: bundle)
    return service, bundle


def test_supplementary_sources_overlap_and_preserve_order_context_and_metadata(monkeypatch):
    service, primary = setup_service(monkeypatch)
    barrier = Barrier(4)
    release = [Event() for _ in SOURCES]
    release[-1].set()
    completed = []
    hits = [
        [hit("xhs", "shared.test"), hit("xhs-second", "shared.test")],
        [hit("toutiao-duplicate", "shared.test"), hit("toutiao", "toutiao.test")],
        [hit("sogou-duplicate", "primary.test"), hit("sogou", "sogou.test")],
        [hit("piyao", "piyao.test", tier="A")],
    ]
    exporter = TraceExporter("parallel-supplements")
    progress = []
    callback = progress.append

    def search(index, query, *, max_results):
        assert query == primary.query and max_results == 5
        assert get_progress_callback() is callback
        assert get_retrieval_stage_key() == "retrieval_follow_up"
        assert get_current_trace() is exporter
        assert get_current_parent().metadata["operation"] == "supplement"
        barrier.wait(timeout=5)
        assert release[index].wait(timeout=5)
        completed.append(index)
        if index:
            release[index - 1].set()
        emit_api_call(stage_key=get_retrieval_stage_key(), call_type="http", status="completed",
                      title=SOURCES[index], summary="done", details=[])
        return hits[index]

    for index, name in enumerate(PROVIDERS):
        def search_source(query, *, max_results, index=index):
            return search(index, query, max_results=max_results)
        setattr(service, name, SimpleNamespace(enabled=True, search=search_source))

    seen_at_boost = []
    original_boost = service._append_official_source_results

    def boost(bundle, query, *, stage_key):
        seen_at_boost.extend(item.result_id for item in bundle.canonical_results)
        return original_boost(bundle, query, stage_key=stage_key)

    monkeypatch.setattr(service, "_append_official_source_results", boost)
    callback_token = set_progress_callback(callback)
    stage_token = set_retrieval_stage_key("outer-stage")
    try:
        with exporter.activate(), supplementary_search.supplementary_search_scope(enabled=True):
            result = service.retrieve_for_event(EVENT, request_context={"retrieval_stage_key": "retrieval_follow_up"})
        assert get_retrieval_stage_key() == "outer-stage"
        assert get_progress_callback() is callback
    finally:
        reset_retrieval_stage_key(stage_token)
        reset_progress_callback(callback_token)

    expected_ids = ["primary", "xhs", "xhs-second", "toutiao", "sogou", "piyao"]
    assert completed == [3, 2, 1, 0]
    assert [r.result_id for r in result.canonical_results] == expected_ids
    assert [r.result_id for r in result.raw_results] == expected_ids
    assert seen_at_boost == expected_ids
    assert replace(result, raw_results=primary.raw_results, canonical_results=primary.canonical_results) == primary
    assert result.canonical_results[-1].source_category == "official_debunking"
    assert all(r.independence_key and r.retrieved_at and r.signal_tags for r in result.canonical_results[1:])
    assert len(progress) == 4
    assert all(item["stage_key"] == "retrieval_follow_up" for item in progress)
    root = next(s for s in exporter.record.spans if s.metadata.get("operation") == "round")
    supplements = [s for s in exporter.record.spans if s.metadata.get("operation") == "supplement"]
    assert len(supplements) == 4
    assert all(s.parent_span_id == root.span_id for s in supplements)
    selections = {s.metadata["provider"]: s.metadata for s in exporter.record.spans
                  if s.metadata.get("operation") == "selection"}
    assert selections["toutiao"]["duplicate_count"] == selections["sogou_weixin"]["duplicate_count"] == 1
    assert root.metadata["failure_count"] == 0
    assert get_current_parent() is None and get_current_trace() is None


def test_failed_supplement_does_not_discard_other_sources(monkeypatch):
    service, primary = setup_service(monkeypatch)
    barrier = Barrier(4)

    def search(index, query, **kwargs):
        barrier.wait(timeout=5)
        if index == 1:
            raise TimeoutError("provider failed")
        return [hit(SOURCES[index], f"source{index}.test")]

    for index, name in enumerate(PROVIDERS):
        def search_source(query, *, index=index, **kwargs):
            return search(index, query, **kwargs)
        setattr(service, name, SimpleNamespace(enabled=True, search=search_source))
    exporter = TraceExporter("partial-supplements")
    with exporter.activate():
        result = service.retrieve_for_event(EVENT, request_context={"disable_official_boost": True})
    assert [r.result_id for r in result.canonical_results] == ["primary", "xiaohongshu", "sogou_weixin", "piyao"]
    assert result.cache_key == primary.cache_key
    root = next(s for s in exporter.record.spans if s.metadata.get("operation") == "round")
    assert root.metadata["failure_count"] == 1
    assert root.metadata["status"] == "partial"


@pytest.mark.parametrize("stop_reason", ["user_cancelled", "call_budget_exhausted", "token_budget_exhausted"])
def test_supplementary_workers_share_control_and_propagate_stop(monkeypatch, stop_reason):
    service, _ = setup_service(monkeypatch)
    barrier = Barrier(4)
    control = RunControl(
        cancelled=lambda: stop_reason == "user_cancelled",
        max_llm_calls=1,
        llm_calls=1 if stop_reason == "call_budget_exhausted" else 0,
        max_tokens=1,
    )
    inherited = {}
    signals = []

    def search(index, query, **kwargs):
        inherited[index] = get_run_control()
        barrier.wait(timeout=5)
        if index == 1:
            try:
                inherited[index].reserve(2)
            except RunStopped as stopped:
                signals.append(stopped)
                raise
        return [hit(SOURCES[index], f"source{index}.test")]

    for index, name in enumerate(PROVIDERS):
        def search_source(query, *, index=index, **kwargs):
            return search(index, query, **kwargs)
        setattr(service, name, SimpleNamespace(enabled=True, search=search_source))
    monkeypatch.setattr(service, "_append_official_source_results",
                        lambda *a, **kw: pytest.fail("boost must not run after RunStopped"))
    exporter = TraceExporter("stopped-supplements")
    control_token = set_run_control(control)
    stage_token = set_retrieval_stage_key("outer-stage")
    try:
        with exporter.activate(), pytest.raises(RunStopped) as stopped:
            service.retrieve_for_event(EVENT)
        assert stopped.value is signals[0]
        assert stopped.value.reason == stop_reason
        assert get_run_control() is control
        assert get_retrieval_stage_key() == "outer-stage"
    finally:
        reset_retrieval_stage_key(stage_token)
        reset_run_control(control_token)

    assert set(inherited) == {0, 1, 2, 3}
    assert all(value is control for value in inherited.values())
    root = next(s for s in exporter.record.spans if s.metadata.get("operation") == "round")
    assert root.metadata["status"] == "error"
    assert root.error_type == "RunStopped"
    assert get_run_control() is None
    assert get_current_parent() is None and get_current_trace() is None


@pytest.mark.parametrize("sources,enabled,expected", [
    (["baidu"], True, []),
    (["baidu", "toutiao"], True, ["toutiao"]),
    (["baidu", "toutiao"], False, []),
])
def test_supplementary_source_filter_and_enabled_flag(monkeypatch, sources, enabled, expected):
    service, primary = setup_service(monkeypatch)
    calls = []
    for source, name in zip(SOURCES, PROVIDERS, strict=True):
        def search(query, *, max_results, source=source):
            calls.append(source)
            return []
        setattr(service, name, SimpleNamespace(enabled=enabled, search=search))
    result = service.retrieve_for_event(EVENT, request_context={"search_sources": sources})
    assert calls == expected
    assert result is primary


FIRST_QUERY = "裁员 公告 美团"
SECOND_QUERY = "裁员 公告 京东"
SHORT_QUERY = "裁员 公告"


def layoff_hit(result_id, host, subjects="美团 京东"):
    return replace(hit(result_id, host), title=f"{subjects} 裁员 公告")


@pytest.mark.parametrize("parallel", [False, True], ids=["sequential", "parallel"])
def test_analyze_reuses_exact_supplementary_queries(client, monkeypatch, tmp_path, parallel):
    pipeline = AnalyzePipeline()
    pipeline.settings = replace(pipeline.settings, agent_trace_enabled=True, agent_verdict_cache_enabled=False)
    manager = AnalysisRunManager(tmp_path / "dedupe-runs", pipeline_factory=lambda: pipeline)
    client.app.dependency_overrides[get_analysis_run_manager] = lambda: manager
    retriever = pipeline.retriever
    barrier = Barrier(2) if parallel else None
    calls = []
    bundles = {}
    traces = []
    monkeypatch.setattr(pipeline, "_export_trace", lambda exporter: traces.append(exporter.record))

    def primary(event, *, request_context, stage_key):
        plan = retriever._build_query_plan(event, request_context=request_context)
        query = plan[0].query
        if barrier is not None and query in (FIRST_QUERY, SECOND_QUERY):
            barrier.wait(timeout=5)
        host = "sogou.test" if query == FIRST_QUERY else "primary.test"
        seed = replace(layoff_hit("primary", host), independence_key=host)
        return replace(retriever._empty_bundle(query, provider_name="mock", query_plan=plan),
                       raw_results=(seed,), canonical_results=(seed,))

    monkeypatch.setattr(retriever, "_retrieve_for_event", primary)
    retrieve = retriever.retrieve_for_event

    def observe_bundle(event, *, request_context):
        bundle = retrieve(event, request_context=request_context)
        bundles[bundle.query] = bundle
        return bundle

    monkeypatch.setattr(retriever, "retrieve_for_event", observe_bundle)
    monkeypatch.setattr(pipeline, "_resolve_question", lambda *, event, **_: QuestionResolution(
        event=event, follow_up_query=None if parallel else SECOND_QUERY, selected_result=None,
    ))
    if parallel:
        from backend.app.services.verdict_engine import VerdictEvaluation

        claims = [ClaimItem(claim=query, claim_type="fact") for query in (FIRST_QUERY, SECOND_QUERY)]
        monkeypatch.setattr(pipeline.claim_extractor, "extract_with_source", lambda *a, **kw: ClaimExtraction(claims, "rule"))

        def evaluate(*, retrieval_bundle, **kwargs):
            initial = all(not item.retrieved_at for item in retrieval_bundle.canonical_results)
            return VerdictEvaluation([
                ClaimResult(claim=claim.claim, claim_type="fact", confidence="low", notes="",
                            verdict="insufficient" if initial else "supported", evidence_gaps=[
                                EvidenceGap(dimension="general", description="fixture", suggested_queries=[claim.claim]),
                            ] if initial else [])
                for claim in claims
            ], [], "D", "none")

        monkeypatch.setattr(pipeline.verdict_engine, "evaluate_with_source", evaluate)

    hits = [
        [layoff_hit("xhs-mt", "mt.test", "美团"), layoff_hit("xhs-jd", "jd.test", "京东")],
        [layoff_hit("toutiao-duplicate", "mt.test", "美团"), layoff_hit("toutiao", "toutiao.test")],
        [layoff_hit("sogou", "sogou.test")],
        [layoff_hit("piyao", "piyao.test")],
    ]
    for index, attr in enumerate(PROVIDERS):
        def search(query, *, max_results, index=index):
            assert max_results == 5
            if query != SHORT_QUERY:
                return []
            calls.append(index)
            return hits[index]
        setattr(retriever, attr, SimpleNamespace(enabled=True, search=search))

    response = client.post("/api/v1/analyze", json={"raw_input": "一条合成核查请求。", "request_context": {
        "mode": "deep" if parallel else "fast", "force_retrieval_query": "城市 公告" if parallel else FIRST_QUERY,
        "disable_official_boost": True,
    }})
    assert response.status_code == 200, response.json()
    first, second = (bundles[query] for query in (FIRST_QUERY, SECOND_QUERY))
    assert [r.result_id for r in first.canonical_results] == ["primary", "xhs-mt", "toutiao", "piyao"]
    assert [r.result_id for r in second.canonical_results] == ["primary", "xhs-jd", "toutiao", "sogou", "piyao"]
    assert first.raw_results == first.canonical_results
    assert second.raw_results == second.canonical_results
    assert Counter(calls) == dict.fromkeys(range(4), 1)
    for item_id in ("toutiao", "piyao"):
        assert (retrieved_at := next(r.retrieved_at for r in first.canonical_results if r.result_id == item_id))
        assert next(r.retrieved_at for r in second.canonical_results if r.result_id == item_id) == retrieved_at
    supplements = [span.metadata for span in traces[0].spans if span.metadata.get("operation") == "supplement"]
    assert Counter(span["cache_status"] for span in supplements if span["raw_result_count"]) == {"hit": 4, "miss": 4}
    assert all("query" not in span for span in supplements)


def test_supplementary_reuse_keys_and_capacity(monkeypatch):
    searches = supplementary_search.SupplementarySearches()
    provider = SimpleNamespace(settings=object())
    other_provider = SimpleNamespace(settings=provider.settings)
    batch = ((hit("xhs", "xhs.test"),), "2026-01-01T00:00:00+00:00")

    def fetch(source=provider, query=SHORT_QUERY, limit=5):
        return searches.fetch(source, query, limit, lambda: batch)

    assert fetch() == (batch, False)
    assert fetch(other_provider) == (batch, False)
    assert fetch(query="裁员  公告") == (batch, False)
    assert fetch(limit=6) == (batch, False)
    provider.settings = object()
    assert fetch() == (batch, False)
    assert fetch() == (batch, True)

    monkeypatch.setattr(supplementary_search, "_MAX_SEARCHES", 5)
    assert fetch(query="another key") == (batch, False)
    assert fetch(query="another key") == (batch, False)
    assert fetch() == (batch, True)


POLICIES = [
    {"review_claim_texts": ["待复核的合成声明"]},
    {"skip_retrieval_cache": True},
    {"bypass_retrieval_cache": "yes"},
    {"retrieval_cache_only": True},
]


@pytest.mark.parametrize("policy", [{}, *POLICIES])
def test_supplementary_scope_is_new_at_each_execution_and_respects_root_policy(monkeypatch, policy):
    from backend.tests.test_analysis_runs import sample_report

    service, _ = setup_service(monkeypatch)
    calls = []

    def search(query, *, max_results):
        calls.append(query)
        return [hit("xhs", "xhs.test")]

    service.xhs_provider = SimpleNamespace(enabled=True, search=search)
    pipeline = AnalyzePipeline()
    pipeline.settings = replace(pipeline.settings, agent_verdict_cache_enabled=False, agent_trace_enabled=False)

    def analyze_uncached(request):
        context = {"search_sources": ["baidu", "xiaohongshu"]}
        service.retrieve_for_event(EVENT, request_context=context)
        service.retrieve_for_event(EVENT, request_context=context)
        return sample_report()

    monkeypatch.setattr(pipeline, "_analyze_uncached", analyze_uncached)
    request = AnalyzeRequest(raw_input="合成声明", request_context={"run_id": "same_run_attempt", **policy})
    pipeline.analyze(request)
    pipeline.analyze(request)
    assert len(calls) == (4 if policy else 2)
    assert supplementary_search.get_supplementary_searches() is None


@pytest.mark.parametrize("policy", POLICIES)
def test_special_policy_does_not_read_or_replace_reused_supplements(monkeypatch, policy):
    service, _ = setup_service(monkeypatch)
    calls = []

    def search(query, *, max_results):
        calls.append(query)
        return [hit(f"xhs-{len(calls)}", "xhs.test")]

    service.xhs_provider = SimpleNamespace(enabled=True, search=search)
    context = {"search_sources": ["baidu", "xiaohongshu"]}

    def retrieve_id(**extra):
        bundle = service.retrieve_for_event(EVENT, request_context={**context, **extra})
        return bundle.canonical_results[-1].result_id

    with supplementary_search.supplementary_search_scope(enabled=True):
        assert retrieve_id() == "xhs-1"
        assert retrieve_id(**policy) == "xhs-2"
        assert retrieve_id(**policy) == "xhs-3"
        assert retrieve_id() == "xhs-1"


@pytest.mark.parametrize("outcome", ["success", "empty", "exception", "user_cancelled", "call_budget_exhausted"])
def test_waiting_supplement_shares_success_retries_failures_and_observes_stop(monkeypatch, outcome):
    service, _ = setup_service(monkeypatch)
    entered, waiting, release, cancelled = Event(), Event(), Event(), Event()
    control = RunControl(cancelled=cancelled.is_set, max_llm_calls=1, llm_calls=1)
    calls = []
    real_wait = supplementary_search.wait

    def record_wait(*args, **kwargs):
        waiting.set()
        return real_wait(*args, **kwargs)

    def search(query, *, max_results):
        calls.append(query)
        if len(calls) == 1:
            entered.set()
            assert release.wait(timeout=5)
            if outcome == "empty":
                return []
            if outcome == "exception":
                raise TimeoutError("synthetic provider timeout")
            if outcome == "call_budget_exhausted":
                control.reserve(1)
        return [hit(f"xhs-{len(calls)}", "xhs.test")]

    service.xhs_provider = SimpleNamespace(enabled=True, search=search)
    monkeypatch.setattr(supplementary_search, "wait", record_wait)

    def retrieve():
        bundle = service.retrieve_for_event(EVENT, request_context={"search_sources": ["baidu", "xiaohongshu"]})
        return bundle.canonical_results[-1].result_id

    with supplementary_search.supplementary_search_scope(enabled=True):
        token = set_run_control(control)
        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                owner = executor.submit(copy_context().run, retrieve)
                try:
                    assert entered.wait(timeout=5)
                    waiter = executor.submit(copy_context().run, retrieve)
                    assert waiting.wait(timeout=5)
                    if outcome == "user_cancelled":
                        cancelled.set()
                        with pytest.raises(RunStopped, match=outcome):
                            waiter.result(timeout=5)
                finally:
                    release.set()

                if outcome in {"user_cancelled", "call_budget_exhausted"}:
                    for task in (owner, waiter):
                        with pytest.raises(RunStopped, match=outcome):
                            task.result(timeout=5)
                else:
                    owner_id, waiter_id = ("xhs-1", "xhs-1") if outcome == "success" else ("primary", "xhs-2")
                    assert owner.result(timeout=5) == owner_id
                    assert waiter.result(timeout=5) == waiter_id
                    assert retrieve() == waiter_id
        finally:
            reset_run_control(token)
        if outcome in {"user_cancelled", "call_budget_exhausted"}:
            assert len(calls) == 1
            assert retrieve() == "xhs-2"
