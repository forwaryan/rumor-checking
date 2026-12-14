from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import sqlite3
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from threading import Event, Thread
from typing import Any, BinaryIO
from uuid import uuid4

from backend.app.core.config import get_settings
from backend.app.core.exceptions import AppError
from backend.app.models.schemas import (
    AnalysisRecheckRequest,
    AnalysisRun,
    AnalysisRunComparison,
    AnalysisRunDiagnostics,
    AnalysisRunHistory,
    AnalysisRunSummary,
    AnalyzeRequest,
    PipelineTrace,
    Report,
)
from backend.app.services.analyze_pipeline import AnalyzePipeline
from backend.app.services.checking_playbooks import record_checking_experience
from backend.app.services.evidence_trace import EvidenceTrace, completion_fields, observe, read_observation
from backend.app.services.pipeline_trace_builder import restore_initial_timing
from backend.app.services.progress import reset_progress_callback, set_progress_callback
from backend.app.services.report_revisions import compare_reports
from backend.app.services.run_control import (
    ModelBudgetExceeded,
    RunControl,
    RunStopped,
    reset_run_control,
    set_run_control,
)

logger = logging.getLogger(__name__)
_ACTIVE = {"queued", "running"}
_SCHEMA_LOCK_NAME = "__schema_initialization__"
_INITIALIZATION_TIMEOUT_SECONDS = 10.0


class AnalysisRunManager:
    """Durable runs for workers sharing one local SQLite database and checkpoint directory."""

    def __init__(
        self,
        directory: Path,
        *,
        retention_seconds: float = 86400,
        max_active: int = 4,
        lease_seconds: float = 30,
        clock: Callable[[], float] = time.time,
        pipeline_factory: Callable[[], AnalyzePipeline] = AnalyzePipeline,
    ) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        self.database = directory / "analysis-runs.sqlite3"
        self.database.touch(mode=0o600, exist_ok=True)
        self.database.chmod(0o600)
        self.lock_directory = directory / "execution-locks"
        self.lock_directory.mkdir(mode=0o700, exist_ok=True)
        self.retention_seconds = max(0, retention_seconds)
        self.max_active = max(1, max_active)
        self.lease_seconds = max(0.1, lease_seconds)
        self.clock = clock
        self.pipeline_factory = pipeline_factory
        # Status/event polling runs at a few hertz per connected client for the whole
        # length of an analysis. Sweeping expired leases on every one of those polls
        # would take a write lock (BEGIN IMMEDIATE) that many times a second and
        # contend with the worker appending progress events, so the read paths only
        # sweep once per interval and otherwise read without a write transaction.
        self.cleanup_interval_seconds = min(1.0, self.lease_seconds / 3)
        self._last_cleanup = float("-inf")
        with self._initialization_lock():
            self._initialize_schema()

    def _sweep_if_due(self) -> None:
        if self.clock() - self._last_cleanup < self.cleanup_interval_seconds:
            return
        with self._transaction() as connection:
            self._cleanup(connection)
            self._last_cleanup = self.clock()

    @contextmanager
    def _initialization_lock(self) -> Iterator[None]:
        """The reserved schema lock is never a run ID and is not removed by run TTL cleanup."""
        deadline = time.monotonic() + _INITIALIZATION_TIMEOUT_SECONDS
        while True:
            handle = self._try_execution_lock(_SCHEMA_LOCK_NAME)
            if handle is not None:
                break
            if time.monotonic() >= deadline:
                raise sqlite3.OperationalError("analysis schema initialization timed out")
            time.sleep(0.01)
        try:
            yield
        finally:
            handle.close()

    def _initialize_schema(self) -> None:
        with self._connection() as connection:
            if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                connection.execute("PRAGMA journal_mode=WAL")
        with self._transaction() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, status TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    request_json TEXT NOT NULL, mode TEXT NOT NULL, input_preview TEXT NOT NULL,
                    report_json TEXT, error TEXT, last_event_id INTEGER NOT NULL DEFAULT 0,
                    owner TEXT, lease_until REAL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                    event_id INTEGER NOT NULL, event_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, event_id)
                )
            """)
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(runs)")}
            additions = {
                "parent_run_id": "TEXT",
                "root_run_id": "TEXT",
                "revision": "INTEGER NOT NULL DEFAULT 1",
                "request_id": "TEXT",
                "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
                "stop_reason": "TEXT",
                "llm_call_count": "INTEGER NOT NULL DEFAULT 0",
                "reserved_tokens": "INTEGER NOT NULL DEFAULT 0",
            }
            for column, definition in additions.items():
                if column not in columns:
                    connection.execute(f"ALTER TABLE runs ADD COLUMN {column} {definition}")
            connection.execute("UPDATE runs SET root_run_id=run_id WHERE root_run_id IS NULL")
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS runs_root_revision ON runs(root_run_id, revision)")
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS runs_recheck_request ON runs(parent_run_id, request_id)")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except AppError:
                connection.commit()
                raise
            except BaseException:
                connection.rollback()
                raise

    def _cleanup(self, connection: sqlite3.Connection) -> None:
        now = self.clock()
        connection.execute(
            "UPDATE runs SET status='interrupted', error='run_interrupted', owner=NULL, lease_until=NULL "
            "WHERE status IN ('queued', 'running') AND lease_until <= ?",
            (now,),
        )
        expired = connection.execute(
            "SELECT root_run_id FROM runs GROUP BY root_run_id HAVING MAX(updated_at) < ? "
            "AND SUM(CASE WHEN status IN ('queued', 'running') THEN 1 ELSE 0 END)=0",
            (now - self.retention_seconds,),
        ).fetchall()
        for group in expired:
            rows = connection.execute("SELECT run_id FROM runs WHERE root_run_id=?", (group["root_run_id"],)).fetchall()
            execution_locks = []
            try:
                for row in rows:
                    execution_lock = self._try_execution_lock(row["run_id"])
                    if execution_lock is None:
                        break
                    execution_locks.append(execution_lock)
                if len(execution_locks) != len(rows):
                    continue
                connection.execute("DELETE FROM runs WHERE root_run_id=?", (group["root_run_id"],))
            finally:
                for execution_lock in execution_locks:
                    execution_lock.close()
            for row in rows:
                (self.lock_directory / f"{row['run_id']}.lock").unlink(missing_ok=True)

    def _try_execution_lock(self, run_id: str) -> BinaryIO | None:
        """Acquire run locks inside a transaction; acquire the reserved schema lock before connecting."""
        descriptor = os.open(self.lock_directory / f"{run_id}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        handle = os.fdopen(descriptor, "r+b")
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(descriptor).st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                return None
            raise
        return handle

    @staticmethod
    def _row(connection: sqlite3.Connection, run_id: str, *, event_state_only: bool = False) -> sqlite3.Row:
        query = (
            "SELECT status, last_event_id FROM runs WHERE run_id=?"
            if event_state_only else "SELECT * FROM runs WHERE run_id=?"
        )
        row = connection.execute(query, (run_id,)).fetchone()
        if row is None:
            raise AppError(status_code=404, code="run_not_found", message="Analysis run was not found or expired.")
        return row

    def _timing_events(self, run_id: str, last_event_id: int) -> Iterator[dict]:
        # Lazy: only legacy reports with a missing measurement need event history.
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT event_id, event_json FROM events WHERE run_id=? AND event_id<=? "
                "AND CASE WHEN json_valid(event_json) THEN json_extract(event_json, '$.type') END "
                "IN ('session', 'stage', 'complete') ORDER BY event_id", (run_id, last_event_id),
            )
            for row in rows:
                event = json.loads(row["event_json"])
                if event.get("run_id", run_id) != run_id:
                    continue
                if event["type"] == "complete":
                    if row["event_id"] == last_event_id:
                        observation = read_observation(row["event_json"], run_id)
                        if observation is not None:
                            yield {"type": "complete", "duration_ms": observation.initial_retrieval_ms}
                else:
                    yield event

    def _view(self, row: sqlite3.Row) -> AnalysisRun:
        request = json.loads(row["request_json"])
        context = request.get("request_context", {})
        report = Report.model_validate_json(row["report_json"]) if row["report_json"] else None
        if report and report.pipeline_trace and row["status"] == "completed":
            restore_initial_timing(report.pipeline_trace, self._timing_events(row["run_id"], row["last_event_id"]))
        return AnalysisRun(
            run_id=row["run_id"],
            status=row["status"],
            created_at=datetime.fromtimestamp(row["created_at"], UTC).isoformat(),
            updated_at=datetime.fromtimestamp(row["updated_at"], UTC).isoformat(),
            last_event_id=row["last_event_id"],
            mode=row["mode"],
            input_preview=row["input_preview"],
            raw_input=request["raw_input"],
            report=report,
            error=row["error"],
            resumable=row["status"] == "interrupted",
            parent_run_id=row["parent_run_id"],
            root_run_id=row["root_run_id"],
            revision=row["revision"],
            cancel_requested=bool(row["cancel_requested"]),
            stop_reason=row["stop_reason"],
            review_note=context.get("review_note", ""),
            review_claim_indices=context.get("review_claim_indices", []),
        )

    def _check_capacity(self, connection: sqlite3.Connection, *, exclude_run_id: str = "") -> None:
        count = connection.execute("SELECT COUNT(*) FROM runs WHERE status IN ('queued', 'running')").fetchone()[0]
        interrupted = connection.execute(
            "SELECT run_id FROM runs WHERE status IN ('interrupted', 'cancelled') AND run_id != ?", (exclude_run_id,)
        ).fetchall()
        for row in interrupted:
            execution_lock = self._try_execution_lock(row["run_id"])
            if execution_lock is None:
                count += 1
            else:
                execution_lock.close()
        if count >= self.max_active:
            raise AppError(status_code=429, code="run_capacity_exceeded", message="Too many analyses are running.")

    def create(self, request: AnalyzeRequest) -> AnalysisRun:
        run_id, owner = uuid4().hex, uuid4().hex
        payload = request.model_copy(deep=True)
        for key in ("parent_run_id", "root_run_id", "revision", "review_claim_texts", "review_claim_types", "review_claim_indices", "supplemental_urls", "review_note"):
            payload.request_context.pop(key, None)
        payload.request_context["run_id"] = run_id
        requested_mode = payload.request_context.get("mode")
        mode = "deep" if isinstance(requested_mode, str) and requested_mode.strip().lower() == "deep" else "fast"
        payload.request_context["mode"] = mode
        preview = " ".join(payload.raw_input.split())[:140]
        now = self.clock()
        execution_lock = None
        try:
            with self._transaction() as connection:
                self._cleanup(connection)
                self._check_capacity(connection)
                execution_lock = self._try_execution_lock(run_id)
                if execution_lock is None:
                    raise AppError(status_code=409, code="run_still_executing", message="Analysis is still stopping. Retry later.")
                connection.execute(
                    "INSERT INTO runs (run_id,status,created_at,updated_at,request_json,mode,input_preview,owner,lease_until,root_run_id) "
                    "VALUES (?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run_id, now, now, payload.model_dump_json(), mode, preview, owner, now + self.lease_seconds, run_id),
                )
                run = self._view(self._row(connection, run_id))
        except BaseException:
            if execution_lock is not None:
                execution_lock.close()
            raise
        self._launch(run_id, owner, execution_lock)
        return run

    def get(self, run_id: str) -> AnalysisRun:
        self._sweep_if_due()
        with self._connection() as connection:
            return self._view(self._row(connection, run_id))

    def diagnostics(self, run_id: str) -> AnalysisRunDiagnostics | None:
        self._sweep_if_due()
        with self._connection() as connection:
            # One indexed lookup, even for large reports. Never select the request or report.
            row = connection.execute(
                "SELECT status, stop_reason, llm_call_count, reserved_tokens, e.event_json "
                "FROM runs r LEFT JOIN events e ON e.run_id=r.run_id AND e.event_id=r.last_event_id "
                "AND r.status IN ('completed','failed','cancelled') WHERE r.run_id=?", (run_id,),
            ).fetchone()
        if row is None:
            return None
        reason = row["stop_reason"]
        if reason not in {None, "user_cancelled", "call_budget_exhausted", "token_budget_exhausted",
                          "deadline_exceeded", "agent_timeout"}:
            reason = "unknown"
        return AnalysisRunDiagnostics(
            status=row["status"], stop_reason=reason, llm_calls=row["llm_call_count"],
            reserved_tokens=row["reserved_tokens"], observation=read_observation(row["event_json"], run_id),
        )

    def recheck(self, parent_run_id: str, request: AnalysisRecheckRequest) -> AnalysisRun:
        request = AnalysisRecheckRequest.model_validate(request.model_dump())
        run_id, owner = uuid4().hex, uuid4().hex
        execution_lock = None
        try:
            with self._transaction() as connection:
                self._cleanup(connection)
                parent = self._row(connection, parent_run_id)
                existing = connection.execute(
                    "SELECT * FROM runs WHERE parent_run_id=? AND request_id=?", (parent_run_id, str(request.request_id)),
                ).fetchone()
                if existing is not None:
                    return self._view(existing)
                if parent["status"] != "completed" or not parent["report_json"]:
                    raise AppError(status_code=409, code="run_not_completed", message="Only a completed report can be rechecked.")
                report = Report.model_validate_json(parent["report_json"])
                indices = sorted(set(request.claim_indices)) if request.claim_indices else list(range(len(report.claim_results)))
                if not indices or len(indices) > 50 or any(index < 0 or index >= len(report.claim_results) for index in indices):
                    raise AppError(status_code=422, code="invalid_claim_indices", message="Choose claims present in the parent report.")
                self._check_capacity(connection)
                payload = AnalyzeRequest.model_validate_json(parent["request_json"])
                source_urls = list(request.source_urls) or list(payload.request_context.get("supplemental_urls", []))
                revision = connection.execute(
                    "SELECT MAX(revision)+1 FROM runs WHERE root_run_id=?", (parent["root_run_id"],),
                ).fetchone()[0]
                payload.request_context.update({
                    "run_id": run_id, "mode": "deep", "parent_run_id": parent_run_id,
                    "root_run_id": parent["root_run_id"], "revision": revision,
                    "review_claim_texts": [report.claim_results[index].claim for index in indices],
                    "review_claim_types": [report.claim_results[index].claim_type for index in indices],
                    "review_claim_indices": indices, "supplemental_urls": source_urls,
                    "review_note": request.note,
                })
                execution_lock = self._try_execution_lock(run_id)
                if execution_lock is None:
                    raise AppError(status_code=409, code="run_still_executing", message="Analysis is still stopping. Retry later.")
                now = self.clock()
                connection.execute(
                    "INSERT INTO runs (run_id,status,created_at,updated_at,request_json,mode,input_preview,owner,lease_until,"
                    "parent_run_id,root_run_id,revision,request_id) VALUES (?, 'queued', ?, ?, ?, 'deep', ?, ?, ?, ?, ?, ?, ?)",
                    (run_id, now, now, payload.model_dump_json(), parent["input_preview"], owner, now + self.lease_seconds,
                     parent_run_id, parent["root_run_id"], revision, str(request.request_id)),
                )
                run = self._view(self._row(connection, run_id))
        except BaseException:
            if execution_lock is not None:
                execution_lock.close()
            raise
        self._launch(run_id, owner, execution_lock)
        return run

    def versions(self, run_id: str) -> AnalysisRunHistory:
        with self._transaction() as connection:
            self._cleanup(connection)
            root_run_id = self._row(connection, run_id)["root_run_id"]
            rows = connection.execute("SELECT * FROM runs WHERE root_run_id=? ORDER BY revision", (root_run_id,)).fetchall()
            return AnalysisRunHistory(root_run_id=root_run_id, revisions=[
                AnalysisRunSummary(
                    run_id=row["run_id"], parent_run_id=row["parent_run_id"], revision=row["revision"],
                    status=row["status"], mode=row["mode"],
                    created_at=datetime.fromtimestamp(row["created_at"], UTC).isoformat(),
                    updated_at=datetime.fromtimestamp(row["updated_at"], UTC).isoformat(),
                ) for row in rows
            ])

    def changes(self, run_id: str) -> AnalysisRunComparison:
        with self._transaction() as connection:
            self._cleanup(connection)
            run = self._view(self._row(connection, run_id))
            if run.parent_run_id is None:
                return AnalysisRunComparison(run_id=run_id, parent_run_id=None)
            parent = self._view(self._row(connection, run.parent_run_id))
            if run.report is None or parent.report is None:
                raise AppError(status_code=409, code="report_not_available", message="Both reports must be available for comparison.")
            return compare_reports(run_id, run.parent_run_id, parent.report, run.report, run.review_claim_indices)

    def cancel(self, run_id: str) -> AnalysisRun:
        with self._transaction() as connection:
            self._cleanup(connection)
            row = self._row(connection, run_id)
            if row["status"] not in _ACTIVE | {"interrupted"}:
                return self._view(row)
            self._mark_stopped(connection, run_id, "user_cancelled")
            return self._view(self._row(connection, run_id))

    def _mark_stopped(self, connection: sqlite3.Connection, run_id: str, reason: str) -> None:
        self._append(connection, run_id, {
            "type": "complete", "run_id": run_id, "success": False,
            "cancelled": True, "stop_reason": reason, **completion_fields(run_id, stopped=reason),
        })
        connection.execute(
            "UPDATE runs SET status='cancelled', cancel_requested=?, stop_reason=?, "
            "owner=NULL, lease_until=NULL WHERE run_id=?", (reason == "user_cancelled", reason, run_id),
        )

    def _stop(self, run_id: str, owner: str, reason: str) -> None:
        with self._transaction() as connection:
            if self._owns(connection, run_id, owner):
                self._mark_stopped(connection, run_id, reason)

    def cancellation_requested(self, run_id: str) -> bool:
        with self._connection() as connection:
            row = connection.execute("SELECT cancel_requested, status FROM runs WHERE run_id=?", (run_id,)).fetchone()
            return row is None or bool(row["cancel_requested"]) or row["status"] == "cancelled"

    def _reserve_model_call(
        self, run_id: str, owner: str, estimated_tokens: int, *, max_llm_calls: int, max_tokens: int,
    ) -> None:
        with self._transaction() as connection:
            row = self._row(connection, run_id)
            if row["cancel_requested"] or row["status"] == "cancelled":
                raise RunStopped(row["stop_reason"] or "user_cancelled")
            if not self._owns(connection, run_id, owner):
                raise RunStopped("lease_lost")
            estimated_tokens = max(0, estimated_tokens)
            if max_llm_calls and row["llm_call_count"] >= max_llm_calls:
                raise ModelBudgetExceeded("call_budget_exhausted")
            if max_tokens and row["reserved_tokens"] + estimated_tokens > max_tokens:
                raise ModelBudgetExceeded("token_budget_exhausted")
            connection.execute(
                "UPDATE runs SET llm_call_count=llm_call_count+1, reserved_tokens=reserved_tokens+? WHERE run_id=?",
                (estimated_tokens, run_id),
            )

    def resume(self, run_id: str) -> AnalysisRun:
        owner = uuid4().hex
        execution_lock = None
        try:
            with self._transaction() as connection:
                self._cleanup(connection)
                row = self._row(connection, run_id)
                if row["status"] in _ACTIVE or row["status"] in {"completed", "cancelled"}:
                    return self._view(row)
                if row["status"] == "failed":
                    raise AppError(status_code=409, code="run_failed", message="A failed analysis requires a new run.")
                execution_lock = self._try_execution_lock(run_id)
                if execution_lock is None:
                    raise AppError(status_code=409, code="run_still_executing", message="Analysis is still stopping. Retry later.")
                self._check_capacity(connection, exclude_run_id=run_id)
                now = self.clock()
                connection.execute(
                    "UPDATE runs SET status='queued', owner=?, lease_until=?, updated_at=?, error=NULL WHERE run_id=?",
                    (owner, now + self.lease_seconds, now, run_id),
                )
                run = self._view(self._row(connection, run_id))
        except BaseException:
            if execution_lock is not None:
                execution_lock.close()
            raise
        self._launch(run_id, owner, execution_lock)
        return run

    def _launch(self, run_id: str, owner: str, execution_lock: BinaryIO) -> None:
        try:
            Thread(target=self._worker, args=(run_id, owner, execution_lock), name=f"analysis-{run_id}", daemon=True).start()
        except Exception:
            try:
                self._finish(run_id, owner, error="analysis_unavailable")
            finally:
                execution_lock.close()

    def _owns(self, connection: sqlite3.Connection, run_id: str, owner: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM runs WHERE run_id=? AND owner=? AND status IN ('queued', 'running') AND lease_until > ?",
            (run_id, owner, self.clock()),
        ).fetchone() is not None

    def _append(self, connection: sqlite3.Connection, run_id: str, event: dict[str, Any]) -> None:
        event = {"emitted_at": datetime.fromtimestamp(self.clock(), UTC).isoformat(), **event}
        connection.execute(
            "UPDATE runs SET last_event_id=last_event_id+1, updated_at=? WHERE run_id=?", (self.clock(), run_id)
        )
        connection.execute(
            "INSERT INTO events (run_id,event_id,event_json) "
            "SELECT run_id,last_event_id,? FROM runs WHERE run_id=?",
            (json.dumps(event, ensure_ascii=False), run_id),
        )

    def _push(self, run_id: str, owner: str, event: dict[str, Any]) -> None:
        with self._transaction() as connection:
            if not self._owns(connection, run_id, owner):
                raise RuntimeError("analysis lease lost")
            self._append(connection, run_id, event)

    def _renew(self, run_id: str, owner: str) -> bool:
        with self._transaction() as connection:
            if not self._owns(connection, run_id, owner):
                return False
            connection.execute(
                "UPDATE runs SET lease_until=?, updated_at=? WHERE run_id=?",
                (self.clock() + self.lease_seconds, self.clock(), run_id),
            )
        return True

    def _heartbeat(self, run_id: str, owner: str, stop: Event) -> None:
        while not stop.wait(self.lease_seconds / 3):
            try:
                if not self._renew(run_id, owner):
                    return
            except sqlite3.Error:
                logger.warning("analysis_run_lease_renewal_failed run_id=%s", run_id)
                return

    def _finish(self, run_id: str, owner: str, *, report: Report | None = None, error: str | None = None,
                error_type: str | None = None) -> None:
        with self._transaction() as connection:
            if not self._owns(connection, run_id, owner):
                return
            if self._row(connection, run_id)["cancel_requested"]:
                self._mark_stopped(connection, run_id, "user_cancelled")
                return
            if report is not None:
                self._append(connection, run_id, {"type": "report", "run_id": run_id, "report": report.model_dump(mode="json")})
            else:
                self._append(connection, run_id, {
                    "type": "error", "run_id": run_id, "code": error,
                    "message": "Analysis could not be completed. Please start a new run.", "status_code": 500,
                    "error_type": error_type,
                })
            self._append(connection, run_id, {
                "type": "complete", "run_id": run_id, "success": report is not None, **completion_fields(run_id, report),
            })
            connection.execute(
                "UPDATE runs SET status=?, report_json=?, error=?, owner=NULL, lease_until=NULL WHERE run_id=?",
                ("completed" if report is not None else "failed", report.model_dump_json() if report else None, error, run_id),
            )

    def _worker(self, run_id: str, owner: str, execution_lock: BinaryIO) -> None:
        stop = Event()
        settings = get_settings()
        control = RunControl(
            cancelled=lambda: self.cancellation_requested(run_id),
            stop_callback=lambda reason: self._stop(run_id, owner, reason),
            reserve_callback=lambda estimate: self._reserve_model_call(
                run_id, owner, estimate, max_llm_calls=settings.analysis_run_max_llm_calls, max_tokens=settings.agent_max_token_budget,
            ),
        )

        def push(event: dict[str, Any]) -> None:
            control.check()
            self._push(run_id, owner, event)
            if event.get("type") == "stage":
                observe(EvidenceTrace.stage, event)

        push.run_control = control
        push.run_id = run_id
        try:
            push.evidence_trace = EvidenceTrace()
        except Exception:
            pass  # Completion and budgets are independent of diagnostics.
        token = set_progress_callback(push)
        control_token = set_run_control(control)
        try:
            with self._transaction() as connection:
                if not self._owns(connection, run_id, owner):
                    return
                payload = AnalyzeRequest.model_validate_json(self._row(connection, run_id)["request_json"])
                connection.execute("UPDATE runs SET status='running' WHERE run_id=?", (run_id,))
            Thread(target=self._heartbeat, args=(run_id, owner, stop), daemon=True).start()
            self._push(run_id, owner, {"type": "session", "run_id": run_id, "summary": "分析任务已开始或恢复。"})
            report = self.pipeline_factory().analyze(payload)
            if not self._renew(run_id, owner):
                return
            self._record_experience(run_id, payload, report)
            self._finish(run_id, owner, report=report)
        except RunStopped as exc:
            try:
                self._stop(run_id, owner, exc.reason)
            except sqlite3.Error:
                logger.warning("analysis_run_stop_failed run_id=%s", run_id)
        except Exception as exc:
            logger.warning("analysis_run_failed run_id=%s error_type=%s", run_id, type(exc).__name__)
            try:
                self._finish(run_id, owner, error="analysis_failed" if isinstance(exc, AppError) else "internal_server_error",
                             error_type=type(exc).__name__)
            except sqlite3.Error:
                logger.warning("analysis_run_finalization_failed run_id=%s", run_id)
        finally:
            stop.set()
            reset_run_control(control_token)
            reset_progress_callback(token)
            execution_lock.close()

    @staticmethod
    def _record_experience(run_id: str, payload: AnalyzeRequest, report: Report) -> None:
        try:
            settings = get_settings()
            if settings.agent_playbooks_enabled:
                record_checking_experience(
                    run_id=run_id,
                    raw_input=payload.raw_input,
                    report=report,
                    output_dir=settings.analysis_run_dir / "experience",
                    playbook_dir=settings.agent_playbook_dir,
                )
        except Exception as exc:
            logger.warning("analysis_run_experience_failed run_id=%s error_type=%s", run_id, type(exc).__name__)

    def validate_event_cursor(self, run_id: str, after: int) -> None:
        self._sweep_if_due()
        with self._connection() as connection:
            state = self._row(connection, run_id, event_state_only=True)
        if after > state["last_event_id"]:
            raise AppError(status_code=422, code="invalid_event_cursor", message="Event cursor is ahead of this run.")

    def _read_event_page(
        self, run_id: str, after: int, *, event_state_only: bool,
    ) -> tuple[list[dict[str, Any]], sqlite3.Row]:
        self._sweep_if_due()
        with self._connection() as connection:
            # One WAL snapshot for status, cursor and rows. Release it before decoding or yielding.
            connection.execute("BEGIN")
            state = self._row(connection, run_id, event_state_only=event_state_only)
            rows = connection.execute(
                "SELECT event_id,event_json FROM events WHERE run_id=? AND event_id>? ORDER BY event_id LIMIT 200",
                (run_id, after),
            ).fetchall()
        page = [{"event_id": row["event_id"], "event": json.loads(row["event_json"])} for row in rows]
        for envelope in page:
            event = envelope["event"]
            if event.get("type") != "report" or event.get("run_id") != run_id or state["status"] != "completed":
                continue
            raw = event["report"].get("pipeline_trace") if isinstance(event.get("report"), dict) else None
            if not raw:
                continue
            try:
                trace = PipelineTrace.model_validate(raw)
            except ValueError:
                continue  # Keep an unrecognized historical payload replayable.
            step = restore_initial_timing(trace, self._timing_events(run_id, state["last_event_id"]))
            if step is not None:
                original = next(s for s in raw["steps"] if s["stage_key"] == step.stage_key)
                original.update(step.model_dump(include={"started_at", "ended_at", "duration_ms", "offset_ms"}))
        return page, state

    def event_page(self, run_id: str, after: int) -> tuple[list[dict[str, Any]], AnalysisRun]:
        page, row = self._read_event_page(run_id, after, event_state_only=False)
        return page, self._view(row)

    async def events(self, run_id: str, after: int = 0) -> AsyncIterator[str]:
        cursor = after
        heartbeat_at = time.monotonic()
        while True:
            try:
                page, state = await asyncio.to_thread(self._read_event_page, run_id, cursor, event_state_only=True)
            except AppError:
                return
            for envelope in page:
                cursor = envelope["event_id"]
                yield json.dumps(envelope, ensure_ascii=False) + "\n"
            if state["status"] not in _ACTIVE and cursor >= state["last_event_id"]:
                return
            if time.monotonic() - heartbeat_at >= 10:
                yield json.dumps({"type": "heartbeat", "run_id": run_id}) + "\n"
                heartbeat_at = time.monotonic()
            if cursor >= state["last_event_id"]:
                await asyncio.sleep(0.1)


@lru_cache(maxsize=8)
def _manager(directory: Path, retention_seconds: float, max_active: int) -> AnalysisRunManager:
    return AnalysisRunManager(directory, retention_seconds=retention_seconds, max_active=max_active)


def get_analysis_run_manager() -> AnalysisRunManager:
    settings = get_settings()
    return _manager(settings.analysis_run_dir, settings.analysis_run_retention_seconds, settings.analysis_run_max_active)
