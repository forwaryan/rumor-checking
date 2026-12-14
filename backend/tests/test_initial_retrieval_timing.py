from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.app.core.config import get_settings
from backend.app.main import create_app
from backend.app.models.schemas import AnalyzeRequest, PipelineTrace, PipelineTraceStep, Report
from backend.app.services import progress
from backend.app.services.analysis_runs import AnalysisRunManager, get_analysis_run_manager
from backend.app.services.analyze_pipeline import AnalyzePipeline
from backend.app.services.pipeline_trace_builder import _apply_stage_timing
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult
from backend.app.services.run_control import get_run_control
from backend.tests.test_analysis_runs import sample_report, wait_for_terminal

START = datetime(2026, 1, 1, tzinfo=UTC)
PATH = "/api/v1/analysis-runs"


def stamp(ms):
    return (START + timedelta(milliseconds=ms)).isoformat()


def initial(report):
    return next(s for s in report["pipeline_trace"]["steps"] if s["stage_key"] == "initial_retrieval")


@pytest.mark.parametrize("mode", ["fast", "deep"])
@pytest.mark.parametrize(("elapsed", "status"), [(40, "completed"), (40, "warning"), (0, "completed")])
def test_first_search_matches_events_diagnostics_storage_and_reopen(tmp_path, monkeypatch, mode, elapsed, status):
    monkeypatch.setenv("AGENT_ORCHESTRATOR_ENABLED", "true" if mode == "deep" else "false")
    get_settings.cache_clear()
    pipeline = AnalyzePipeline()
    normalize = pipeline.input_normalizer.normalize
    clock = SimpleNamespace(ms=0)
    monkeypatch.setattr(progress, "datetime", SimpleNamespace(now=lambda tz: START + timedelta(milliseconds=clock.ms)))

    def timed_normalize(request):
        clock.ms += 13
        return normalize(request)

    calls = []

    def retrieve(event, *, request_context):
        clock.ms += 97 if calls else elapsed
        calls.append(event)
        hits = (SearchResult("test", "q", "r1", "开放公告", "https://example.org/test", "图书馆", "2026-01-01",
                             "图书馆周末开放。", "A"),) if status == "completed" else ()
        return RetrievalBundle(query="q", raw_results=hits, canonical_results=hits)

    monkeypatch.setattr(pipeline.input_normalizer, "normalize", timed_normalize)
    monkeypatch.setattr(pipeline.retriever, "retrieve_for_event", retrieve)
    manager = AnalysisRunManager(tmp_path, pipeline_factory=lambda: pipeline)
    app = create_app()
    app.dependency_overrides[get_analysis_run_manager] = lambda: manager
    with TestClient(app) as client:
        run = client.post(PATH, json={"raw_input": "合成测试，图书馆周末开放吗？", "request_context": {"mode": mode}}).json()
        run_id = run["run_id"]
        assert wait_for_terminal(manager, run_id).status == "completed"
        url = f"{PATH}/{run_id}"
        events = [json.loads(line)["event"] for line in client.get(url + "/events").text.splitlines()]
        start, end = [e for e in events if e["type"] == "stage" and e["stage_key"] == "retrieval_initial"]
        assert (start["status"], end["status"]) == ("running", status)
        assert (start["emitted_at"], end["emitted_at"]) == (stamp(13), stamp(13 + elapsed))
        with manager._connection() as db:
            saved = json.loads(db.execute("SELECT report_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0])
        streamed = next(e["report"] for e in events if e["type"] == "report")
        manager = AnalysisRunManager(tmp_path)
        assert client.get(url + "/diagnostics").json()["observation"]["initial_retrieval_ms"] == elapsed
        assert client.get(url).json()["report"] == saved == streamed
        step = initial(saved)
        assert (step["started_at"], step["ended_at"]) == (start["emitted_at"], end["emitted_at"])
        assert (step["duration_ms"], step["offset_ms"]) == (elapsed, 13)


@pytest.mark.parametrize(("events", "expected"), [
    ([], None), ([("completed", 50)], None), ([("running", 10)], None),
    ([("running", 10), ("skipped", 50)], None), ([("running", 50), ("warning", 10)], None),
    ([("running", 10), ("error", 10)], 0), ([("running", 10), ("completed", 1011)], 1001),
    ([("running", 10), ("running", 15), ("warning", 30), ("completed", 50), ("completed", 50)], 40),
])
@pytest.mark.parametrize("key", ["retrieval_initial", "initial_retrieval"])
def test_initial_timing_requires_its_own_stage_pair(key, events, expected):
    collector = progress.StageTimingCollector()
    collector.record(stage_key="normalize_input", status="running", timestamp="2026-01-01T00:00:00Z")
    for status, ms in events:
        collector.record(stage_key=key, status=status, timestamp=stamp(ms))
    for other in ("retrieval_follow_up", "investigation_retrieval", "per_claim_retrieval", "agent_retrieval"):
        collector.record(stage_key=other, status="running", timestamp=stamp(80))
        collector.record(stage_key=other, status="completed", timestamp=stamp(400))
    step = PipelineTraceStep(stage_key="initial_retrieval", title="初次检索", summary="合成")
    _apply_stage_timing([step], collector)
    assert step.duration_ms == expected
    if expected is not None:
        assert step.offset_ms == 10


def test_stage_timestamp_is_shared_with_the_stream(monkeypatch):
    clock = iter(START + timedelta(milliseconds=ms) for ms in (0, 1, 40, 43))
    monkeypatch.setattr(progress, "datetime", SimpleNamespace(now=lambda tz: next(clock)))
    events = []
    collector = progress.StageTimingCollector()
    token = progress.set_stage_timing_collector(collector)
    callback = progress.set_progress_callback(events.append)
    try:
        for status in ("running", "completed"):
            progress.emit_stage(stage_key="retrieval_initial", status=status, title="首轮检索", summary="")
    finally:
        progress.reset_progress_callback(callback)
        progress.reset_stage_timing_collector(token)
    entry = collector.get("retrieval_initial")
    assert [entry.started_at, entry.ended_at] == [e["emitted_at"] for e in events]


@pytest.mark.parametrize("case", ["placeholder", "missing", "incomplete", "measured", "zero", "resumed", "diagnostics"])
def test_old_report_recovery_is_read_only_and_scoped_to_last_session(tmp_path, case):
    def analyze(request):
        def stage(key, status, ms):
            progress.emit_progress("stage", stage_key=key, status=status, emitted_at=stamp(ms))

        stage("normalize_input", "running", 0)
        stage("retrieval_initial", "running", 13)
        if case != "incomplete":
            stage("retrieval_initial", "completed", 53)
        stage("retrieval_follow_up", "running", 54)
        stage("retrieval_follow_up", "completed", 333)
        report = sample_report()
        marker = PipelineTraceStep(stage_key="input_received", title="输入", summary="合成", started_at=stamp(0),
                                   ended_at=stamp(0), offset_ms=0, duration_ms=0)
        step = marker.model_copy(update={"stage_key": "initial_retrieval", "title": "初次检索"})
        if case == "missing":
            step.started_at = step.ended_at = step.duration_ms = step.offset_ms = None
        if case in {"measured", "zero"}:
            step.duration_ms = 17 if case == "measured" else 0
            step.offset_ms = 11
            step.started_at, step.ended_at = stamp(11), stamp(11 + step.duration_ms)
        report.pipeline_trace = PipelineTrace(steps=[marker, step])
        return report

    manager = AnalysisRunManager(tmp_path, pipeline_factory=lambda: SimpleNamespace(analyze=analyze))
    rid = manager.create(AnalyzeRequest(raw_input="合成测试")).run_id
    assert wait_for_terminal(manager, rid).status == "completed"
    with manager._transaction() as db:
        if case != "diagnostics":  # Older runs have no complete.diagnostics.
            db.execute("UPDATE events SET event_json=? WHERE event_id=(SELECT last_event_id FROM runs WHERE run_id=?)",
                       (json.dumps({"type": "complete", "run_id": rid}), rid))
        else:
            db.execute("UPDATE events SET event_json=? WHERE event_id IN (3,4)", (json.dumps({"type": "log"}),))
        if case == "resumed":
            db.execute("UPDATE events SET event_json=? WHERE event_id=5", (json.dumps({"type": "session", "run_id": rid}),))

    def stored():
        with manager._connection() as db:
            return (db.execute("SELECT report_json FROM runs").fetchone()[0],
                    [r[0] for r in db.execute("SELECT event_json FROM events ORDER BY event_id")])

    before = stored()
    manager = AnalysisRunManager(tmp_path)
    app = create_app()
    app.dependency_overrides[get_analysis_run_manager] = lambda: manager
    with TestClient(app) as client:
        url = f"{PATH}/{rid}"
        step = initial(client.get(url).json()["report"])
        events = [json.loads(line)["event"] for line in client.get(url + "/events?after=2").text.splitlines()]
        assert initial(next(e["report"] for e in events if e["type"] == "report")) == step
    assert before == stored()
    if case in {"measured", "zero"}:
        assert step == initial(json.loads(before[0]))
    elif case in {"incomplete", "resumed"}:
        assert step["duration_ms"] is None
    elif case == "diagnostics":
        assert step["duration_ms"] == 40 and step["started_at"] is None and step["offset_ms"] is None
    else:
        assert (step["started_at"], step["ended_at"], step["duration_ms"], step["offset_ms"]) == (stamp(13), stamp(53), 40, 13)


def search_report(**timing):
    report = sample_report()
    report.pipeline_trace = PipelineTrace(steps=[
        PipelineTraceStep(stage_key="input_received", title="输入", summary="", started_at=stamp(0),
                          ended_at=stamp(0), offset_ms=0, duration_ms=0),
        PipelineTraceStep(stage_key="initial_retrieval", title="初次检索", summary="", **timing),
    ])
    return report


def search_events():
    return [
        {"type": "stage", "stage_key": key, "status": status, "emitted_at": stamp(ms)}
        for key, status, ms in [("normalize_input", "running", 0), ("retrieval_initial", "running", 35),
                                ("retrieval_initial", "completed", 117)]
    ]


@pytest.mark.parametrize("case", [
    "zone", "no-anchor", "known-end", "skew", "conflict", "naive", "mixed", "backwards", "resume-gap", "offset-conflict",
])
def test_sparse_history_on_reopen_and_suffix_replay(tmp_path, case):
    events = search_events()
    timing = {}
    if case == "zone":
        events[0]["emitted_at"] = "2026-01-01T05:30:00+05:30"
    elif case == "no-anchor":
        events.pop(0)
        timing = dict(started_at=stamp(35), offset_ms=35)
    elif case == "known-end":
        timing = dict(ended_at=events.pop()["emitted_at"])
    elif case == "skew":
        events.append({**events[-1], "emitted_at": stamp(1)})
    elif case == "conflict":
        timing = dict(ended_at=stamp(142))
    elif case in {"mixed", "naive"}:
        for event in events[-2 if case == "naive" else -1:]:
            event["emitted_at"] = event["emitted_at"].removesuffix("+00:00")
    elif case == "backwards":
        timing = dict(started_at=stamp(35), ended_at=stamp(3))
    elif case == "resume-gap":
        events.insert(1, {"type": "session"})
    elif case == "offset-conflict":
        timing = dict(offset_ms=49)

    def analyze(request):
        for event in events:
            progress.emit_progress(event["type"], **{k: v for k, v in event.items() if k != "type"})
        return search_report(**timing)

    manager = AnalysisRunManager(tmp_path, pipeline_factory=lambda: SimpleNamespace(analyze=analyze))
    rid = manager.create(AnalyzeRequest(raw_input="历史窗口测试")).run_id
    run = wait_for_terminal(manager, rid)
    assert run.status == "completed"
    fresh = AnalysisRunManager(tmp_path)
    page, reopened = fresh.event_page(rid, run.last_event_id - 2)
    step = initial(page[0]["event"]["report"])
    assert step == initial(reopened.report.model_dump()) == initial(fresh.get(rid).report.model_dump())
    if case == "resume-gap":
        assert (step["offset_ms"], step["duration_ms"]) == (None, 82)
    elif case in {"naive", "mixed", "conflict", "backwards", "offset-conflict"}:
        assert step["duration_ms"] is None
        assert all(step[k] == v for k, v in timing.items())
    else:
        assert (step["started_at"], step["ended_at"], step["offset_ms"], step["duration_ms"]) == (
            stamp(35), stamp(117), 35, 82,
        )


@pytest.mark.parametrize("count", [4, 199, 200])
@pytest.mark.parametrize("legacy", [True, False])
def test_finish_between_state_and_page_reads(tmp_path, monkeypatch, count, legacy):
    writer, reader = AnalysisRunManager(tmp_path), AnalysisRunManager(tmp_path)
    monkeypatch.setattr(writer, "_launch", lambda rid, owner, lock: lock.close())
    rid = writer.create(AnalyzeRequest(raw_input="分页测试")).run_id
    with writer._transaction() as db:
        owner = writer._row(db, rid)["owner"]
        db.execute("UPDATE runs SET status='running' WHERE run_id=?", (rid,))
        writer._append(db, rid, {"type": "session", "run_id": rid})
        for event in search_events():
            writer._append(db, rid, event)
        for _ in range(count - 4):
            writer._append(db, rid, {"type": "log"})
    start, end = (0, 0) if legacy else (35, 117)
    report = search_report(started_at=stamp(start), ended_at=stamp(end), offset_ms=start, duration_ms=end - start)
    original_row = reader._row
    snapshots = []

    def interleave(db, key, *, event_state_only=False):
        row = original_row(db, key, event_state_only=event_state_only)
        if event_state_only:
            snapshots.append(row["last_event_id"])
            if len(snapshots) == 1:
                # The other connection must be able to commit before this page is read.
                writer._finish(key, owner, report=report)
        return row

    monkeypatch.setattr(reader, "_row", interleave)

    async def replay(after):
        rows = []
        async for line in reader.events(rid, after):
            item = json.loads(line)
            rows.append((item["event_id"], snapshots[-1], item["event"]))
        assert [i for i, _, _ in rows] == list(range(after + 1, count + 3))
        assert rows[-1][2]["type"] == "complete"
        return initial(rows[-2][2]["report"])["duration_ms"], all(i <= limit for i, limit, _ in rows)

    with patch.object(Report, "model_validate_json", wraps=Report.model_validate_json) as decode:
        first, coherent = asyncio.run(replay(0))
        decode.assert_not_called()
        reopened = initial(reader.get(rid).report.model_dump())["duration_ms"]
        later, suffix_coherent = asyncio.run(replay(count))
        assert decode.call_count == 1
    assert snapshots[0] == count
    assert (first, reopened, later, coherent, suffix_coherent) == (82, 82, 82, True, True)


@pytest.mark.parametrize(("offset", "elapsed"), [(None, None), (91, None), (91, 0), (91, 33), (0, 0)])
def test_expired_worker_resume_only_uses_new_session(tmp_path, monkeypatch, offset, elapsed):
    clock = SimpleNamespace(now=START.timestamp())
    attempts = []

    def analyze(request):
        attempts.append(True)
        get_run_control().reserve(17)
        if len(attempts) == 1:
            for event in search_events():
                progress.emit_progress("stage", **{k: v for k, v in event.items() if k != "type"})
            clock.now += 60  # Lose the lease after the previous search but before committing a report.
            return sample_report()
        progress.emit_progress("stage", stage_key="normalize_input", status="running", emitted_at=stamp(60000))
        if offset is not None:
            progress.emit_progress("stage", stage_key="retrieval_initial", status="running", emitted_at=stamp(60000 + offset))
        if elapsed is not None:
            progress.emit_progress("stage", stage_key="initial_retrieval", status="warning", emitted_at=stamp(60000 + offset + elapsed))
        report = search_report()
        if offset == elapsed == 0:  # A measured zero can have the exact shape of a legacy marker.
            for step in report.pipeline_trace.steps:
                step.started_at = step.ended_at = stamp(60000)
                step.duration_ms = step.offset_ms = 0
        return report

    manager = AnalysisRunManager(tmp_path, clock=lambda: clock.now, pipeline_factory=lambda: SimpleNamespace(analyze=analyze))
    monkeypatch.setattr(manager, "_launch", manager._worker)  # Run both workers synchronously, including lock release.
    rid = manager.create(AnalyzeRequest(raw_input="恢复测试")).run_id
    assert manager.get(rid).status == "interrupted"
    manager.resume(rid)
    page, view = manager.event_page(rid, 0)
    assert view.status == manager.resume(rid).status == "completed"
    assert [item["event_id"] for item in page if item["event"]["type"] == "session"] == [1, 5]
    assert len(attempts) == 2
    diag = manager.diagnostics(rid)
    assert (diag.llm_calls, diag.reserved_tokens) == (2, 34)
    step = initial(view.report.model_dump())
    assert step == initial(page[-2]["event"]["report"])
    assert step["duration_ms"] == diag.observation.initial_retrieval_ms == elapsed
    assert step["offset_ms"] == offset
    with manager._connection() as db:
        raw = json.loads(manager._row(db, rid)["report_json"])
        if offset == 0:
            assert initial(raw) == step
        else:
            assert initial(raw)["duration_ms"] is None
