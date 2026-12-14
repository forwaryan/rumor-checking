from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import JSONResponse, StreamingResponse

from backend.app.models.schemas import (
    AnalysisRecheckRequest,
    AnalysisRun,
    AnalysisRunComparison,
    AnalysisRunDiagnostics,
    AnalysisRunHistory,
    AnalyzeRequest,
)
from backend.app.services.analysis_runs import AnalysisRunManager, get_analysis_run_manager

router = APIRouter()


@router.post("/analysis-runs", response_model=AnalysisRun, status_code=202)
def create_analysis_run(
    payload: AnalyzeRequest, manager: AnalysisRunManager = Depends(get_analysis_run_manager)
) -> AnalysisRun:
    return manager.create(payload)


@router.get("/analysis-runs/{run_id}", response_model=AnalysisRun)
def get_analysis_run(run_id: UUID, manager: AnalysisRunManager = Depends(get_analysis_run_manager)) -> AnalysisRun:
    return manager.get(run_id.hex)


@router.get("/analysis-runs/{run_id}/diagnostics", response_model=AnalysisRunDiagnostics)
def get_run_diagnostics(
    run_id: str, response: Response, manager: AnalysisRunManager = Depends(get_analysis_run_manager),
) -> AnalysisRunDiagnostics | JSONResponse:
    # Do not echo malformed input, validation details or a caller-provided request ID in the body.
    cache = "private, no-store"
    try:
        key = UUID(run_id).hex
    except ValueError:
        return JSONResponse({"code": "invalid_run_id"}, status_code=422, headers={"Cache-Control": cache})
    diagnostic = manager.diagnostics(key)
    if diagnostic is None:
        return JSONResponse({"code": "run_not_found"}, status_code=404, headers={"Cache-Control": cache})
    response.headers["Cache-Control"] = cache
    return diagnostic


@router.post("/analysis-runs/{run_id}/resume", response_model=AnalysisRun)
def resume_analysis_run(run_id: UUID, manager: AnalysisRunManager = Depends(get_analysis_run_manager)) -> AnalysisRun:
    return manager.resume(run_id.hex)


@router.post("/analysis-runs/{run_id}/recheck", response_model=AnalysisRun, status_code=202)
def recheck_analysis_run(
    run_id: UUID, payload: AnalysisRecheckRequest, manager: AnalysisRunManager = Depends(get_analysis_run_manager),
) -> AnalysisRun:
    return manager.recheck(run_id.hex, payload)


@router.get("/analysis-runs/{run_id}/versions", response_model=AnalysisRunHistory)
def analysis_run_versions(run_id: UUID, manager: AnalysisRunManager = Depends(get_analysis_run_manager)) -> AnalysisRunHistory:
    return manager.versions(run_id.hex)


@router.get("/analysis-runs/{run_id}/changes", response_model=AnalysisRunComparison)
def analysis_run_changes(run_id: UUID, manager: AnalysisRunManager = Depends(get_analysis_run_manager)) -> AnalysisRunComparison:
    return manager.changes(run_id.hex)


@router.post("/analysis-runs/{run_id}/cancel", response_model=AnalysisRun)
def cancel_analysis_run(run_id: UUID, manager: AnalysisRunManager = Depends(get_analysis_run_manager)) -> AnalysisRun:
    return manager.cancel(run_id.hex)


@router.get("/analysis-runs/{run_id}/events")
def analysis_run_events(
    run_id: UUID,
    after: int = Query(default=0, ge=0),
    manager: AnalysisRunManager = Depends(get_analysis_run_manager),
) -> StreamingResponse:
    manager.validate_event_cursor(run_id.hex, after)
    return StreamingResponse(
        manager.events(run_id.hex, after), media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
