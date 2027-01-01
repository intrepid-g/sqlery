"""FastAPI application for sqlery standalone mode.

Provides web UI and REST API for job queue management.
"""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import jinja2  # noqa: F401  (missing jinja2 must be an ImportError, not starlette's AssertionError)
import uvicorn
from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from ..compat import get_backend, is_standalone_mode
from ..core import engine_watch
from .auth import install as install_auth

# Create FastAPI app
app = FastAPI(
    title="sqlery Dashboard",
    description="Background job queue management for Python",
    version="1.0.0",
)

# SEC-01: install dashboard auth middleware BEFORE any include_router calls so it
# covers every route (including the /trigger admin endpoint added in Plan 02-08).
install_auth(app)


# /healthz: liveness probe — middleware unconditionally bypasses auth on this path.
@app.get("/healthz")
async def healthz():
    """Liveness endpoint; always reachable in all auth modes."""
    return {"status": "ok"}


# Mount the HTTP trigger router (SMOD-03). Pure-core handler lives in
# sqlery.core.triggers; this adapter is a thin request/response wrapper.
from .triggers import router as _trigger_router  # noqa: E402
app.include_router(_trigger_router)

# Mount v2 live dashboard API router (throughput, SSE delta stream, unclog ops, Celery compat)
from ..dashboard import get_dashboard_backend  # noqa: E402
from ..dashboard.router import router as _dashboard_v2_router  # noqa: E402
app.include_router(_dashboard_v2_router)

# Get templates directory
TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

# Create directories if they don't exist
TEMPLATES_DIR.mkdir(exist_ok=True)
STATIC_DIR.mkdir(exist_ok=True)

# Set up Jinja2 templates
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
# Builtins the templates call directly; Jinja does not expose them by default.
templates.env.globals.update(min=min, max=max, str=str)

# Old: _REQUEST_FIRST = next(iter(inspect.signature(templates.TemplateResponse).parameters)) == "request"
# and a legacy TemplateResponse(name, context) branch. On starlette 0.48 the signature is wrapped,
# so the check read "args" and picked the legacy form, which starlette 1.0 removes (#37).
# The request-first form exists since starlette 0.29, which the standalone extra requires.


def _render(name: str, context: dict, status_code: int = 200):
    """Render a template with the request-first TemplateResponse form (starlette >= 0.29)."""
    return templates.TemplateResponse(context["request"], name, context, status_code=status_code)


# Mount static files (if directory exists and has content)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ============================================================================
# Request/Response Models
# ============================================================================

class CreateJobRequest(BaseModel):
    """Request model for creating a job."""
    task_path: str = Field(..., description="Python import path to task function")
    kwargs: dict = Field(default_factory=dict, description="Task arguments")
    queue_name: str = Field(default="default", description="Queue name")
    priority: int = Field(default=5, ge=0, le=10, description="Priority (0-10)")
    scheduled_at: datetime | None = Field(None, description="Schedule for future execution")
    max_retries: int = Field(default=3, ge=0, description="Maximum retry attempts")
    retry_backoff: float = Field(default=30.0, ge=0, description="Retry backoff in seconds")
    allow_parallel: bool = Field(default=True, description="Allow parallel execution")
    timeout_seconds: int | None = Field(None, ge=1, description="Task timeout in seconds")


class CreateScheduledTaskRequest(BaseModel):
    """Request model for creating a scheduled task."""
    name: str = Field(..., description="Unique task name")
    task_path: str = Field(..., description="Python import path to task function")
    cron_expression: str = Field(..., description="Cron expression for scheduling")
    queue_name: str = Field(default="default", description="Queue name")
    priority: int = Field(default=5, ge=0, le=10, description="Priority (0-10)")
    enabled: bool = Field(default=True, description="Whether task is enabled")


class UpdateScheduledTaskRequest(BaseModel):
    """Request model for updating a scheduled task."""
    name: str | None = None
    task_path: str | None = None
    cron_expression: str | None = None
    queue_name: str | None = None
    priority: int | None = Field(None, ge=0, le=10)
    enabled: bool | None = None


# ============================================================================
# Dashboard Routes
# ============================================================================

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Main dashboard with overview statistics (auto-switches to Pro UI in Celery mode)."""
    dash_backend = get_dashboard_backend()
    if dash_backend.backend_type == "celery":
        return _render(
            "pro_dashboard.html",
            {"request": request, "backend_type": "celery", "page": "dashboard"},
        )

    backend = get_backend()

    # Get statistics
    stats = backend.get_database_stats()
    queue_stats = backend.get_queue_stats()
    workers = backend.get_worker_heartbeats(active_only=True)

    # Get recent jobs (last 10)
    recent_jobs = backend.get_running_jobs()[:10]

    return _render(
        "dashboard.html",
        {
            "request": request,
            "stats": stats,
            "queue_stats": queue_stats,
            "workers": workers,
            "recent_jobs": recent_jobs,
            "page": "dashboard",
        },
    )


@app.get("/pro", response_class=HTMLResponse)
async def pro_dashboard(request: Request):
    """Live Pro Dashboard: continuous throughput sparklines, SSE/delta updates, unclog controls."""
    dash_backend = get_dashboard_backend()
    return _render(
        "pro_dashboard.html",
        {
            "request": request,
            "backend_type": dash_backend.backend_type,
            "page": "pro_dashboard",
        },
    )


@app.get("/jobs", response_class=HTMLResponse)
async def jobs_list(
    request: Request,
    status: str = None,
    queue: str = None,
    page: int = 1,
    per_page: int = 50,
):
    """List all jobs with optional filters."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()

    # Calculate offset for pagination
    offset = (page - 1) * per_page

    # Get jobs with filters and pagination
    jobs = backend.get_jobs(
        status=status,
        queue_name=queue,
        limit=per_page,
        offset=offset,
    )

    # Get total count for pagination
    total_count = backend.count_jobs(
        status=status,
        queue_name=queue,
    )

    # Calculate pagination info
    total_pages = (total_count + per_page - 1) // per_page
    has_prev = page > 1
    has_next = page < total_pages

    return _render(
        "jobs_list.html",
        {
            "request": request,
            "jobs": jobs,
            "status_filter": status,
            "queue_filter": queue,
            "page": page,
            "per_page": per_page,
            "total_count": total_count,
            "total_pages": total_pages,
            "has_prev": has_prev,
            "has_next": has_next,
            "nav_page": "jobs",
        },
    )


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_detail(request: Request, job_id: int):
    """Job detail view."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    job = backend.get_job_by_id(job_id)

    if not job:
        return _render(
            "error.html",
            {"request": request, "error": f"Job {job_id} not found"},
            status_code=404,
        )

    return _render(
        "job_detail.html",
        {
            "request": request,
            "job": job,
            "page": "jobs",
        },
    )


@app.get("/scheduled-tasks", response_class=HTMLResponse)
async def scheduled_tasks_list(request: Request):
    """List all scheduled tasks."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    tasks = backend.get_scheduled_tasks()

    return _render(
        "scheduled_tasks.html",
        {
            "request": request,
            "tasks": tasks,
            "page": "scheduled_tasks",
        },
    )


@app.get("/workers", response_class=HTMLResponse)
async def workers_list(request: Request):
    """List all workers."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    workers = backend.get_worker_heartbeats(active_only=False)

    return _render(
        "workers.html",
        {
            "request": request,
            "workers": workers,
            "page": "workers",
        },
    )


@app.get("/registries", response_class=HTMLResponse)
async def registries_view(request: Request):
    """View job registries."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()

    # Get jobs in each registry type
    registries = {
        'started': backend.get_registry_jobs('started', limit=50),
        'finished': backend.get_registry_jobs('finished', limit=50),
        'failed': backend.get_registry_jobs('failed', limit=50),
    }

    return _render(
        "registries.html",
        {
            "request": request,
            "registries": registries,
            "page": "registries",
        },
    )


# ============================================================================
# API Routes
# ============================================================================

@app.get("/api/stats")
async def api_stats():
    """Get dashboard statistics (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    stats = backend.get_database_stats()
    queue_stats = backend.get_queue_stats()

    return {
        "database": stats,
        "queue": queue_stats,
        "timestamp": datetime.now(UTC).isoformat(),
    }


@app.get("/api/jobs")
async def api_jobs_list(
    status: str = None,
    queue: str = None,
    limit: int = 100,
    offset: int = 0,
):
    """Get jobs list (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()

    # Get jobs with filters and pagination
    jobs = backend.get_jobs(
        status=status,
        queue_name=queue,
        limit=limit,
        offset=offset,
    )

    # Get total count
    total_count = backend.count_jobs(
        status=status,
        queue_name=queue,
    )

    return {
        "jobs": [
            {
                "id": job.id,
                "task_path": job.task_path,
                "queue_name": job.queue_name,
                "status": job.status,
                "priority": job.priority,
                "created_at": job.created_at.isoformat() if job.created_at else None,
                "started_at": job.started_at.isoformat() if job.started_at else None,
                "finished_at": job.finished_at.isoformat() if job.finished_at else None,
            }
            for job in jobs
        ],
        "count": len(jobs),
        "total": total_count,
        "offset": offset,
        "limit": limit,
    }


@app.get("/api/jobs/{job_id}")
async def api_job_detail(job_id: int):
    """Get job details (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    job = backend.get_job_by_id(job_id)

    if not job:
        return {"error": f"Job {job_id} not found"}, 404

    return {
        "id": job.id,
        "task_path": job.task_path,
        "kwargs": job.kwargs,
        "queue_name": job.queue_name,
        "status": job.status,
        "priority": job.priority,
        "retry_count": job.retry_count,
        "max_retries": job.max_retries,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "duration_seconds": job.duration_seconds,
        "output": job.output,
        "error": job.error,
        "traceback": job.traceback,
        "runs": job.runs,
    }


@app.post("/api/jobs", status_code=201)
async def api_create_job(request: CreateJobRequest):
    """Create a new job (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()

    try:
        job = backend.create_job(
            task_path=request.task_path,
            kwargs=request.kwargs,
            queue_name=request.queue_name,
            priority=request.priority,
            scheduled_at=request.scheduled_at,
            max_retries=request.max_retries,
            retry_backoff=request.retry_backoff,
            allow_parallel=request.allow_parallel,
            timeout_seconds=request.timeout_seconds,
        )

        return {
            "success": True,
            "job": {
                "id": job.id,
                "task_path": job.task_path,
                "queue_name": job.queue_name,
                "status": job.status,
                "priority": job.priority,
                "created_at": job.created_at.isoformat() if job.created_at else None,
            },
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/jobs/{job_id}")
async def api_cancel_job(job_id: int):
    """Cancel a job (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    success = backend.cancel_job(job_id)

    if success:
        return {"success": True, "message": f"Job {job_id} cancelled"}
    else:
        raise HTTPException(status_code=400, detail="Job not found or not in queued status")


@app.get("/api/workers")
async def api_workers_list(active_only: bool = True):
    """Get workers list (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    workers = backend.get_worker_heartbeats(active_only=active_only)

    return {
        "workers": [
            {
                "id": str(worker.id),
                "node_id": worker.node_id,
                "pid": worker.pid,
                "status": worker.status,
                "queues": worker.queues,
                "last_heartbeat": worker.last_heartbeat.isoformat() if worker.last_heartbeat else None,
                "jobs_processed": worker.jobs_processed,
            }
            for worker in workers
        ],
        "count": len(workers),
    }


# The dashboards of both modes share the script; reading the file imports nothing of Django's.
ENGINE_SCRIPT = Path(__file__).parents[1] / "django_sqlery/static/sqlery/js/engine_alarms.js"


@app.get("/engine-alarms.js", include_in_schema=False)
async def engine_alarms_script():
    """The script that shows the alarms of the native engine."""
    return FileResponse(ENGINE_SCRIPT, media_type="text/javascript")


@app.get("/api/engine")
async def api_engine():
    """The native worker engine: which worker runs which engine and version, the open alarms
    and those of the last 24 hours (#97). A monitor may poll it."""
    return engine_watch.watch.report()


class EngineResetRequest(BaseModel):
    """Request model for allowing the native engine again."""
    node: str | None = Field(None, description="Node name; all nodes without it")


@app.post("/api/engine/reset")
async def api_engine_reset(body: EngineResetRequest, x_sqlery_action: str | None = Header(None)):
    """Let the workers of a node use the native engine again after it was switched off.

    A browser sends HTTP Basic credentials with a request from any site, but another site
    cannot add this header without the server's consent (CORS).
    """
    if x_sqlery_action != "engine-reset":
        raise HTTPException(status_code=403, detail="Send the header X-Sqlery-Action: engine-reset")
    return {"success": True, "nodes": engine_watch.reset(body.node, by="reset in the dashboard")}


@app.get("/api/scheduled-tasks")
async def api_scheduled_tasks_list():
    """Get scheduled tasks list (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    tasks = backend.get_scheduled_tasks()

    return {
        "tasks": [
            {
                "id": task.id,
                "name": task.name,
                "task_path": task.task_path,
                "cron_expression": task.cron_expression,
                "queue_name": task.queue_name,
                "priority": task.priority,
                "enabled": task.enabled,
                "last_run_at": task.last_run_at.isoformat() if task.last_run_at else None,
                "next_run_at": task.next_run_at.isoformat() if task.next_run_at else None,
            }
            for task in tasks
        ],
        "count": len(tasks),
    }


@app.post("/api/scheduled-tasks", status_code=201)
async def api_create_scheduled_task(request: CreateScheduledTaskRequest):
    """Create a new scheduled task (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()

    try:
        task = backend.create_scheduled_task(
            name=request.name,
            task_path=request.task_path,
            cron_expression=request.cron_expression,
            queue_name=request.queue_name,
            priority=request.priority,
            enabled=request.enabled,
        )

        return {
            "success": True,
            "task": {
                "id": task.id,
                "name": task.name,
                "task_path": task.task_path,
                "cron_expression": task.cron_expression,
                "queue_name": task.queue_name,
                "priority": task.priority,
                "enabled": task.enabled,
            },
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/scheduled-tasks/{task_id}")
async def api_scheduled_task_detail(task_id: int):
    """Get scheduled task details (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    task = backend.get_scheduled_task(task_id)

    if not task:
        raise HTTPException(status_code=404, detail=f"Scheduled task {task_id} not found")

    return {
        "id": task.id,
        "name": task.name,
        "task_path": task.task_path,
        "cron_expression": task.cron_expression,
        "queue_name": task.queue_name,
        "priority": task.priority,
        "enabled": task.enabled,
        "last_run_at": task.last_run_at.isoformat() if task.last_run_at else None,
        "next_run_at": task.next_run_at.isoformat() if task.next_run_at else None,
        "created_at": task.created_at.isoformat() if task.created_at else None,
    }


@app.put("/api/scheduled-tasks/{task_id}")
@app.patch("/api/scheduled-tasks/{task_id}")
async def api_update_scheduled_task(task_id: int, request: UpdateScheduledTaskRequest):
    """Update a scheduled task (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()

    # Check if task exists
    task = backend.get_scheduled_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Scheduled task {task_id} not found")

    try:
        # Build update dict with only provided fields
        updates = {}
        if request.name is not None:
            updates['name'] = request.name
        if request.task_path is not None:
            updates['task_path'] = request.task_path
        if request.cron_expression is not None:
            updates['cron_expression'] = request.cron_expression
        if request.queue_name is not None:
            updates['queue_name'] = request.queue_name
        if request.priority is not None:
            updates['priority'] = request.priority
        if request.enabled is not None:
            updates['enabled'] = request.enabled

        # Update task
        updated_task = backend.update_scheduled_task(task_id, **updates)

        return {
            "success": True,
            "task": {
                "id": updated_task.id,
                "name": updated_task.name,
                "task_path": updated_task.task_path,
                "cron_expression": updated_task.cron_expression,
                "queue_name": updated_task.queue_name,
                "priority": updated_task.priority,
                "enabled": updated_task.enabled,
            },
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/scheduled-tasks/{task_id}")
async def api_delete_scheduled_task(task_id: int):
    """Delete a scheduled task (JSON)."""
    # from ..compat import get_backend  # moved to top-level

    backend = get_backend()
    success = backend.delete_scheduled_task(task_id)

    if success:
        return {"success": True, "message": f"Scheduled task {task_id} deleted"}
    else:
        raise HTTPException(status_code=404, detail="Scheduled task not found")


# ============================================================================
# Health Check
# ============================================================================

@app.get("/health")
async def health_check():
    """Health check endpoint."""
    # from ..compat import is_standalone_mode  # moved to top-level

    from ..core.horizon import DEGRADED, check_horizon

    horizon = await asyncio.to_thread(check_horizon)
    return {
        "status": "degraded" if horizon["status"] == DEGRADED else "healthy",
        "mode": "standalone" if is_standalone_mode() else "django",
        "timestamp": datetime.now(UTC).isoformat(),
        "xmin_horizon": horizon,
    }


if __name__ == "__main__":
    # import uvicorn  # moved to top-level
    uvicorn.run(app, host="0.0.0.0", port=8000)
