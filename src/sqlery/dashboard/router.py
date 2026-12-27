"""FastAPI router for the v2 live dashboard API (throughput, SSE delta stream, unclog ops).

Works identically against ``SqleryDashboardBackend`` and ``CeleryDashboardBackend``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import get_dashboard_backend

router = APIRouter(prefix="/api/v2", tags=["dashboard-v2"])


class RecoverStuckRequest(BaseModel):
    job_ids: list[str] | None = None
    threshold_seconds: int = Field(default=300, ge=1)
    action: str = Field(default="requeue", pattern="^(requeue|fail)$")


class PurgeQueueRequest(BaseModel):
    queue_name: str = Field(..., min_length=1)


class BulkRetryRequest(BaseModel):
    queue_name: str | None = None
    limit: int = Field(default=100, ge=1, le=10000)


class RetryJobRequest(BaseModel):
    job_id: str = Field(..., min_length=1)


class CancelJobRequest(BaseModel):
    job_id: str = Field(..., min_length=1)
    terminate: bool = False


class ClearDeadWorkersRequest(BaseModel):
    stale_seconds: int = Field(default=120, ge=1)


class QueueToggleRequest(BaseModel):
    queue_name: str = Field(..., min_length=1)


class TaskToggleRequest(BaseModel):
    task_id: str = Field(..., min_length=1)
    enabled: bool


class AutoscaleRequest(BaseModel):
    max_concurrency: int = Field(..., ge=1)
    min_concurrency: int = Field(default=0, ge=0)


@router.get("/snapshot")
async def api_v2_snapshot(
    stuck_threshold: int = Query(default=300, ge=1),
) -> dict[str, Any]:
    """Full dashboard snapshot including live throughput, queues, workers, solar tasks, and stuck jobs."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.get_snapshot, stuck_threshold)


@router.get("/delta")
async def api_v2_delta(
    since: float | None = Query(default=None),
    stuck_threshold: int = Query(default=300, ge=1),
) -> dict[str, Any]:
    """Lightweight delta payload for low-latency live polling."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.get_delta, since, stuck_threshold)


@router.get("/stream")
async def api_v2_stream(
    interval: float = Query(default=1.5, ge=0.5, le=30.0),
    stuck_threshold: int = Query(default=300, ge=1),
    max_events: int | None = Query(default=None, ge=1),
):
    """Server-Sent Events (SSE) stream pushing continuous throughput & status deltas."""

    async def event_generator():
        sent = 0
        while True:
            backend = get_dashboard_backend()
            payload = await asyncio.to_thread(backend.get_delta, None, stuck_threshold)
            yield f"event: delta\ndata: {json.dumps(payload)}\n\n"
            sent += 1
            if max_events is not None and sent >= max_events:
                break
            await asyncio.sleep(interval)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/jobs")
async def api_v2_jobs(
    status: str = Query(default="all"),
    queue: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    stuck_threshold: int = Query(default=300, ge=1),
) -> dict[str, Any]:
    """Full-lifecycle job explorer with status tabs, queue filter, search, and pagination."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(
        backend.list_jobs,
        status,
        queue,
        q,
        limit,
        offset,
        stuck_threshold,
    )


@router.get("/jobs/{job_id}")
async def api_v2_job_detail(job_id: str) -> dict[str, Any]:
    """Full job detail for the slide-over inspector (kwargs, output, traceback, attempts, timings)."""
    backend = get_dashboard_backend()
    detail = await asyncio.to_thread(backend.get_job_detail, job_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return detail


@router.post("/unclog/retry-job")
async def api_v2_retry_job(req: RetryJobRequest) -> dict[str, Any]:
    """Retry/re-enqueue a single job."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.retry_job, req.job_id)


@router.get("/stuck")
async def api_v2_stuck(
    threshold_seconds: int = Query(default=300, ge=1),
) -> dict[str, Any]:
    """Detect stuck or orphaned running jobs."""
    backend = get_dashboard_backend()
    stuck = await asyncio.to_thread(backend.detect_stuck_jobs, threshold_seconds)
    return {"stuck_count": len(stuck), "stuck_jobs": stuck}


@router.post("/unclog/recover-stuck")
async def api_v2_recover_stuck(req: RecoverStuckRequest) -> dict[str, Any]:
    """Requeue or mark failed stuck/orphaned running jobs."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(
        backend.recover_stuck_jobs,
        req.job_ids,
        req.threshold_seconds,
        req.action,
    )


@router.post("/unclog/purge-queue")
async def api_v2_purge_queue(req: PurgeQueueRequest) -> dict[str, Any]:
    """Drain/purge all queued jobs in a queue."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.purge_queue, req.queue_name)


@router.post("/unclog/bulk-retry")
async def api_v2_bulk_retry(req: BulkRetryRequest) -> dict[str, Any]:
    """Bulk retry failed jobs."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.bulk_retry_failed, req.queue_name, req.limit)


@router.post("/unclog/cancel-job")
async def api_v2_cancel_job(req: CancelJobRequest) -> dict[str, Any]:
    """Cancel/revoke a queued or running job."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.cancel_job, req.job_id, req.terminate)


@router.post("/unclog/clear-dead-workers")
async def api_v2_clear_dead_workers(req: ClearDeadWorkersRequest) -> dict[str, Any]:
    """Clear dead/stale worker records."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.clear_dead_workers, req.stale_seconds)


@router.post("/unclog/pause-queue")
async def api_v2_pause_queue(req: QueueToggleRequest) -> dict[str, Any]:
    """Pause a queue."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.pause_queue, req.queue_name)


@router.post("/unclog/resume-queue")
async def api_v2_resume_queue(req: QueueToggleRequest) -> dict[str, Any]:
    """Resume a paused queue."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.resume_queue, req.queue_name)


@router.post("/unclog/toggle-task")
async def api_v2_toggle_task(req: TaskToggleRequest) -> dict[str, Any]:
    """Enable or disable a scheduled (cron or solar) task."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.toggle_scheduled_task, req.task_id, req.enabled)


@router.post("/unclog/autoscale")
async def api_v2_autoscale(req: AutoscaleRequest) -> dict[str, Any]:
    """Autoscale worker pool (Celery backend)."""
    backend = get_dashboard_backend()
    return await asyncio.to_thread(backend.autoscale, req.max_concurrency, req.min_concurrency)
