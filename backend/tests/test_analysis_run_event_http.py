from __future__ import annotations

import json
import socket
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import uvicorn

from backend.app.main import create_app
from backend.app.models.schemas import AnalyzeRequest, Report
from backend.app.services import analysis_runs
from backend.app.services.analysis_runs import AnalysisRunManager, get_analysis_run_manager
from backend.tests.test_analysis_runs import sample_report


@pytest.fixture
def event_http(tmp_path, monkeypatch):
    manager = AnalysisRunManager(tmp_path, clock=lambda: 1000.0)
    owners = {}

    def capture_launch(run_id, owner, execution_lock):
        owners[run_id] = owner
        execution_lock.close()

    monkeypatch.setattr(manager, "_launch", capture_launch)
    app = create_app()
    app.dependency_overrides[get_analysis_run_manager] = lambda: manager
    server = uvicorn.Server(uvicorn.Config(app, loop="asyncio", ws="none", log_level="warning"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            with httpx.Client(base_url=f"http://127.0.0.1:{port}/api/v1", timeout=5, trust_env=False) as client:
                yield client, manager, owners
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def seed_progress(manager, raw_input, count):
    run_id = manager.create(AnalyzeRequest(raw_input=raw_input)).run_id
    emitted_at = datetime.fromtimestamp(manager.clock(), UTC).isoformat()
    events = []
    with manager._transaction() as connection:
        for event_id in range(1, count + 1):
            event = {"type": "log", "run_id": run_id, "summary": f"{raw_input} {event_id}"}
            manager._append(connection, run_id, event)
            events.append({"event_id": event_id, "event": {**event, "emitted_at": emitted_at}})
    return run_id, events


def terminal_events(run_id, report, progress):
    emitted_at = progress[-1]["event"]["emitted_at"]
    return [
        {"event_id": len(progress) + offset, "event": {"run_id": run_id, "emitted_at": emitted_at, **event}}
        for offset, event in enumerate([
            {"type": "report", "report": report.model_dump(mode="json")},
            {"type": "complete", "success": True},
        ], start=1)
    ]


def test_event_http_pagination_does_not_decode_stored_report(event_http, monkeypatch):
    client, manager, owners = event_http
    run_id, progress = seed_progress(manager, "合成分页", 405)
    report = sample_report()
    manager._finish(run_id, owners[run_id], report=report)
    expected = progress + terminal_events(run_id, report, progress)
    validate_json = Report.model_validate_json
    report_decodes = []
    run_reads = set()
    open_connection = manager._connection

    def count_report_decode(*args, **kwargs):
        report_decodes.append(1)
        return validate_json(*args, **kwargs)

    def observe_read(action, table, column, *_):
        if action == sqlite3.SQLITE_READ and table == "runs":
            run_reads.add(column)
        return sqlite3.SQLITE_OK

    @contextmanager
    def tracked_connection():
        with open_connection() as connection:
            connection.set_authorizer(observe_read)
            yield connection

    def read_events(after):
        with client.stream("GET", f"/analysis-runs/{run_id}/events", params={"after": after}) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("application/x-ndjson")
            assert response.headers["cache-control"] == "no-cache"
            assert response.headers["x-accel-buffering"] == "no"
            return [json.loads(line) for line in response.iter_lines()]

    monkeypatch.setattr(Report, "model_validate_json", count_report_decode)
    monkeypatch.setattr(manager, "_connection", tracked_connection)
    first_read = read_events(0)
    assert first_read == expected
    first_decodes = len(report_decodes)
    report_decodes.clear()
    after = first_read[4]["event_id"]
    assert read_events(after) == expected[after:]
    assert (first_decodes, len(report_decodes)) == (0, 0)

    tail = client.get(f"/analysis-runs/{run_id}/events", params={"after": 407})
    assert tail.status_code == 200
    assert tail.content == b""
    ahead = client.get(f"/analysis-runs/{run_id}/events", params={"after": 408})
    assert ahead.status_code == 422
    assert ahead.json()["error"]["code"] == "invalid_event_cursor"
    assert len(report_decodes) == 0
    assert {"status", "last_event_id"} <= run_reads
    assert run_reads.isdisjoint({"request_json", "report_json"})

    status = client.get(f"/analysis-runs/{run_id}")
    assert status.status_code == 200
    assert status.json()["status"] == "completed"
    assert status.json()["last_event_id"] == 407
    assert status.json()["raw_input"] == "合成分页"
    assert status.json()["report"] == report.model_dump(mode="json")
    assert len(report_decodes) == 1


def test_event_http_heartbeat_and_concurrent_runs_stay_isolated(event_http, monkeypatch):
    client, manager, owners = event_http
    first_id, first = seed_progress(manager, "合成活跃 run", 1)
    second_id, second = seed_progress(manager, "合成并发 run", 2)
    first_report = sample_report()
    second_report = first_report.model_copy(update={"final_summary": "另一份合成报告"})
    manager._finish(second_id, owners[second_id], report=second_report)
    # Advance only the event service's heartbeat clock while the stream is open.
    now = [0.0]
    monkeypatch.setattr(analysis_runs, "time", SimpleNamespace(monotonic=lambda: now[0]))

    with client.stream("GET", f"/analysis-runs/{first_id}/events") as active:
        assert active.status_code == 200
        lines = active.iter_lines()
        assert json.loads(next(lines)) == first[0]
        now[0] = 10.0
        assert json.loads(next(lines)) == {"type": "heartbeat", "run_id": first_id}
        with client.stream("GET", f"/analysis-runs/{second_id}/events", params={"after": 1}) as concurrent:
            assert concurrent.status_code == 200
            assert [json.loads(line) for line in concurrent.iter_lines()] == (
                second[1:] + terminal_events(second_id, second_report, second)
            )
        manager._finish(first_id, owners[first_id], report=first_report)
        assert [json.loads(line) for line in lines] == terminal_events(first_id, first_report, first)


def test_event_http_rejects_expired_and_unknown_runs(event_http, monkeypatch):
    client, manager, owners = event_http
    run_id, _ = seed_progress(manager, "合成过期 run", 1)
    manager._finish(run_id, owners[run_id], report=sample_report())
    monkeypatch.setattr(manager, "clock", lambda: 1001.0 + manager.retention_seconds)
    for missing_id in (run_id, uuid4().hex):
        response = client.get(f"/analysis-runs/{missing_id}/events")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "run_not_found"
