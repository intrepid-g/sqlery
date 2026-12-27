"""Pluggable dashboard backend interface and native Sqlery implementation.

Allows the sqlery dashboard UI & API to operate against either:
- ``SqleryDashboardBackend`` (native sqlery: Django or Standalone)
- ``CeleryDashboardBackend`` (drop-in Celery monitoring & operations)
- Any custom ``DashboardBackend`` subclass
"""

from __future__ import annotations

import abc
import threading
import time
from datetime import UTC, datetime
from typing import Any

from ..contract import dashboard as dash_contract
from ..solar import describe_solar, is_solar
from .throughput import ThroughputTracker


def _iso(dt: Any) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        return dt
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.isoformat()
    return str(dt)


def _as_utc(dt: Any) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    if isinstance(dt, str):
        try:
            parsed = datetime.fromisoformat(dt)
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except ValueError:
            return None
    return None


def _round_seconds(val: float | None) -> float | None:
    if val is None:
        return None
    return round(max(0.0, float(val)), 3)


class DashboardBackend(abc.ABC):
    """Abstract adapter interface for the sqlery dashboard."""

    backend_type: str = "generic"

    def __init__(self) -> None:
        self.throughput = ThroughputTracker(max_samples=60, window_seconds=60.0)
        self._cache_lock = threading.Lock()
        self._cached_snapshot: tuple[float, int, dict[str, Any]] | None = None
        self.snapshot_cache_ttl: float = dash_contract.DEFAULT_SNAPSHOT_CACHE_TTL_SECONDS

    def invalidate_cache(self) -> None:
        """Invalidate cached snapshot so the next poll/SSE tick reflects mutations immediately."""
        with self._cache_lock:
            self._cached_snapshot = None

    def get_cached_snapshot(
        self,
        stuck_threshold_seconds: int = 300,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Return a short-TTL cached snapshot so concurrent SSE tabs share one DB query."""
        now = time.monotonic()
        if not force:
            with self._cache_lock:
                if self._cached_snapshot is not None:
                    ts, cached_thresh, snap = self._cached_snapshot
                    if dash_contract.snapshot_cache_is_fresh(
                        ts, cached_thresh, stuck_threshold_seconds, self.snapshot_cache_ttl, now
                    ):
                        return snap
        snap = self.get_snapshot(stuck_threshold_seconds=stuck_threshold_seconds)
        with self._cache_lock:
            self._cached_snapshot = (time.monotonic(), stuck_threshold_seconds, snap)
        return snap

    @property
    def capabilities(self) -> dict[str, bool]:
        return {
            "recover_stuck": True,
            "purge_queue": True,
            "bulk_retry": True,
            "retry_job": True,
            "cancel_job": True,
            "clear_dead_workers": True,
            "pause_queue": True,
            "resume_queue": True,
            "toggle_scheduled_task": True,
            "autoscale": False,
            "solar_tasks": True,
            "job_inspector": True,
        }

    @abc.abstractmethod
    def get_snapshot(self, stuck_threshold_seconds: int = 300) -> dict[str, Any]:
        """Return a complete dashboard overview snapshot."""

    def get_delta(
        self,
        since_ts: float | None = None,
        stuck_threshold_seconds: int = 300,
    ) -> dict[str, Any]:
        """Return a lightweight delta payload for low-latency live polling/SSE."""
        snap = self.get_cached_snapshot(stuck_threshold_seconds=stuck_threshold_seconds)
        return {
            "backend_type": snap["backend_type"],
            "timestamp": snap["timestamp"],
            "status": snap["status"],
            "counts": snap["counts"],
            "queues": snap["queues"],
            "workers": snap["workers"],
            "stuck_jobs": snap["stuck_jobs"],
            "recent_jobs": snap.get("recent_jobs", []),
            "throughput": snap["throughput"],
            "capabilities": snap["capabilities"],
        }

    def list_jobs(
        self,
        status: str = "all",
        queue_name: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
        stuck_threshold_seconds: int = 300,
    ) -> dict[str, Any]:
        """Return paginated jobs across the full lifecycle."""
        return {
            "items": [],
            "total": 0,
            "counts": {},
            "limit": limit,
            "offset": offset,
            "status": status,
            "queue_name": queue_name,
            "search": search or "",
        }

    def get_job_detail(self, job_id: str) -> dict[str, Any] | None:
        """Return full job detail (kwargs, output, traceback, attempts, timings) or None."""
        return None

    def retry_job(self, job_id: str) -> dict[str, Any]:
        """Retry/re-enqueue a single job by ID."""
        return {
            "success": False,
            "error": f"Single-job retry is not supported by {self.backend_type} backend",
        }

    @abc.abstractmethod
    def detect_stuck_jobs(self, threshold_seconds: int = 300) -> list[dict[str, Any]]:
        """Detect running jobs that appear stuck or orphaned."""

    @abc.abstractmethod
    def recover_stuck_jobs(
        self,
        job_ids: list[str] | None = None,
        threshold_seconds: int = 300,
        action: str = "requeue",
    ) -> dict[str, Any]:
        """Recover stuck/orphaned jobs (action='requeue' or 'fail')."""

    @abc.abstractmethod
    def purge_queue(self, queue_name: str) -> dict[str, Any]:
        """Drain/purge all queued jobs in ``queue_name``."""

    @abc.abstractmethod
    def bulk_retry_failed(
        self,
        queue_name: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Retry failed jobs (optionally filtered by queue)."""

    @abc.abstractmethod
    def cancel_job(self, job_id: str, terminate: bool = False) -> dict[str, Any]:
        """Cancel/revoke a queued or running job."""

    @abc.abstractmethod
    def clear_dead_workers(self, stale_seconds: int = 120) -> dict[str, Any]:
        """Remove or mark dead/stale worker records."""

    @abc.abstractmethod
    def pause_queue(self, queue_name: str) -> dict[str, Any]:
        """Pause processing on a queue."""

    @abc.abstractmethod
    def resume_queue(self, queue_name: str) -> dict[str, Any]:
        """Resume processing on a paused queue."""

    @abc.abstractmethod
    def toggle_scheduled_task(self, task_id: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable a scheduled task."""

    def autoscale(self, max_concurrency: int, min_concurrency: int = 0) -> dict[str, Any]:
        """Optional worker pool autoscaling (supported by Celery backend)."""
        return {
            "success": False,
            "error": f"Autoscale is not supported by {self.backend_type} backend",
        }


class SqleryDashboardBackend(DashboardBackend):
    """Native sqlery dashboard backend (works with both Django and Standalone backends)."""

    backend_type = "sqlery"

    def __init__(self, core_backend: Any | None = None) -> None:
        super().__init__()
        self._core_backend = core_backend
        self._paused_queues: set[str] = set()

    @property
    def core(self) -> Any:
        if self._core_backend is not None:
            return self._core_backend
        from ..compat import get_backend

        return get_backend()

    def _safe_call(self, fn_name: str, *args: Any, default: Any = None, **kwargs: Any) -> Any:
        fn = getattr(self.core, fn_name, None)
        if fn is None:
            return default
        try:
            return fn(*args, **kwargs)
        except Exception:
            return default

    def _get_job_attempts(self, job_id: Any) -> list[dict[str, Any]]:
        """Fetch JobAttempt history for a job (works in both standalone and Django modes)."""
        if not str(job_id).isdigit():
            return []
        jid = int(job_id)
        # 1. Standalone SQLAlchemy/SQLModel backend
        get_session = getattr(self.core, "_get_session", None)
        if callable(get_session):
            try:
                from sqlmodel import select
                from ..core.models import JobAttempt

                with get_session() as session:
                    rows = session.exec(
                        select(JobAttempt)
                        .where(JobAttempt.job_id == jid)
                        .order_by(JobAttempt.claimed_at.desc(), JobAttempt.id.desc())
                        .limit(50)
                    ).all()
                    return [
                        {
                            "id": r.id,
                            "worker_id": str(r.worker_id) if r.worker_id else None,
                            "worker_pid": r.worker_pid,
                            "child_pid": r.child_pid,
                            "node_id": r.node_id,
                            "claimed_at": _iso(r.claimed_at),
                            "finished_at": _iso(r.finished_at),
                            "outcome": r.outcome or "running",
                            "duration_seconds": _round_seconds(
                                (
                                    (_as_utc(r.finished_at) or datetime.now(UTC))
                                    - _as_utc(r.claimed_at)
                                ).total_seconds()
                            )
                            if _as_utc(r.claimed_at)
                            else None,
                        }
                        for r in rows
                    ]
            except Exception:
                pass
        # 2. Django ORM backend
        try:
            from ..django_sqlery.models import JobAttempt as DjangoJobAttempt

            rows = DjangoJobAttempt.objects.filter(job_id=jid).order_by("-claimed_at", "-id")[:50]
            return [
                {
                    "id": r.id,
                    "worker_id": str(r.worker_id) if r.worker_id else None,
                    "worker_pid": r.worker_pid,
                    "child_pid": r.child_pid,
                    "node_id": getattr(r, "node_id", None),
                    "claimed_at": _iso(r.claimed_at),
                    "finished_at": _iso(r.finished_at),
                    "outcome": r.outcome or "running",
                    "duration_seconds": _round_seconds(
                        (
                            (_as_utc(r.finished_at) or datetime.now(UTC))
                            - _as_utc(r.claimed_at)
                        ).total_seconds()
                    )
                    if _as_utc(r.claimed_at)
                    else None,
                }
                for r in rows
            ]
        except Exception:
            return []

    def _serialize_job(self, job: Any, *, include_detail: bool = False) -> dict[str, Any]:
        now = datetime.now(UTC)
        created = _as_utc(getattr(job, "created_at", None))
        scheduled = _as_utc(getattr(job, "scheduled_at", None))
        started = _as_utc(getattr(job, "started_at", None))
        finished = _as_utc(getattr(job, "finished_at", None))
        status = getattr(job, "status", "unknown")

        is_scheduled = dash_contract.is_scheduled_for_future(status, scheduled, now)
        running_seconds = dash_contract.running_elapsed_seconds(status, started, now)
        duration_seconds = dash_contract.execution_duration_seconds(
            started, finished, getattr(job, "duration_seconds", None)
        )
        queue_wait_seconds = dash_contract.queue_wait_seconds(status, created, scheduled, started, now)

        raw_error = getattr(job, "error", None) or ""
        tags = getattr(job, "tags", None)
        if not isinstance(tags, list):
            tags = []

        data: dict[str, Any] = {
            "id": str(getattr(job, "id", "")),
            "job_name": getattr(job, "job_name", None),
            "task_path": getattr(job, "task_path", ""),
            "queue_name": getattr(job, "queue_name", "default"),
            "status": status,
            "is_scheduled": is_scheduled,
            "priority": getattr(job, "priority", 0),
            "worker_id": str(getattr(job, "worker_id", None) or getattr(job, "worker_pid", None) or "") or None,
            "worker_pid": getattr(job, "worker_pid", None),
            "child_pid": getattr(job, "child_pid", None),
            "created_at": _iso(created),
            "scheduled_at": _iso(scheduled),
            "started_at": _iso(started),
            "finished_at": _iso(finished),
            "queue_wait_seconds": queue_wait_seconds,
            "running_seconds": running_seconds,
            "duration_seconds": duration_seconds,
            "error": dash_contract.error_preview(raw_error, include_detail),
            "termination_reason": getattr(job, "termination_reason", None) or "",
            "retry_count": getattr(job, "retry_count", 0) or 0,
            "max_retries": getattr(job, "max_retries", 0) or 0,
            "parent_job_id": str(getattr(job, "parent_job_id", "")) if getattr(job, "parent_job_id", None) is not None else None,
            "timeout_seconds": getattr(job, "timeout_seconds", None),
            "tags": tags,
        }

        if include_detail:
            kwargs_val = getattr(job, "kwargs", None)
            meta_val = getattr(job, "meta", None)
            deps_val = getattr(job, "dependencies", None)
            runs_val = getattr(job, "runs", None)
            data.update(
                {
                    "kwargs": kwargs_val if isinstance(kwargs_val, dict) else {},
                    "output": getattr(job, "output", None) or "",
                    "traceback": getattr(job, "traceback", None) or "",
                    "meta": meta_val if isinstance(meta_val, dict) else {},
                    "dependencies": deps_val if isinstance(deps_val, list) else [],
                    "runs": runs_val if isinstance(runs_val, list) else [],
                    "attempts": self._get_job_attempts(data["id"]),
                    "retry_backoff": getattr(job, "retry_backoff", None),
                    "retry_intervals": getattr(job, "retry_intervals", None),
                    "allow_parallel": getattr(job, "allow_parallel", None),
                    "ttl": getattr(job, "ttl", None),
                    "result_ttl": getattr(job, "result_ttl", None),
                    "failure_ttl": getattr(job, "failure_ttl", None),
                    "on_success_path": getattr(job, "on_success_path", None) or "",
                    "on_failure_path": getattr(job, "on_failure_path", None) or "",
                    "scheduled_task_id": getattr(job, "scheduled_task_id", None),
                }
            )
        return data

    def _serialize_worker(self, w: Any, stale_seconds: int = 120) -> dict[str, Any]:
        now = datetime.now(UTC)
        hb = _as_utc(getattr(w, "last_heartbeat", None))
        status = getattr(w, "status", "unknown")
        is_dead = status == "dead" or (
            hb is not None and (now - hb).total_seconds() > stale_seconds
        )
        return {
            "id": str(getattr(w, "id", "")),
            "status": "dead" if is_dead else status,
            "pid": getattr(w, "pid", None),
            "host": getattr(w, "node_id", None) or getattr(w, "hostname", None) or "local",
            "current_job": str(getattr(w, "current_job_id", "") or ""),
            "jobs_processed": getattr(w, "jobs_processed", 0),
            "last_heartbeat": _iso(hb),
            "is_dead": is_dead,
            "active_count": 1 if getattr(w, "current_job_id", None) else 0,
            "reserved_count": 0,
            "concurrency": 1,
        }

    def _serialize_task(self, t: Any) -> dict[str, Any]:
        cron = getattr(t, "cron_expression", "") or ""
        solar_flag = is_solar(cron)
        return {
            "id": str(getattr(t, "id", "")),
            "name": getattr(t, "name", ""),
            "task_path": getattr(t, "task_path", ""),
            "cron_expression": cron,
            "schedule_type": "solar" if solar_flag else getattr(t, "schedule_type", "cron"),
            "is_solar": solar_flag,
            "solar_description": describe_solar(cron) if solar_flag else None,
            "queue_name": getattr(t, "queue_name", "default"),
            "priority": getattr(t, "priority", 0),
            "enabled": bool(getattr(t, "enabled", True)),
            "next_run_at": _iso(getattr(t, "next_run_at", None)),
            "last_run_at": _iso(getattr(t, "last_run_at", None)),
        }

    def _detect_stuck_from(
        self,
        running: list[Any],
        workers: list[Any],
        threshold_seconds: int = 300,
    ) -> list[dict[str, Any]]:
        dead_worker_ids = {
            str(getattr(w, "id", ""))
            for w in workers
            if self._serialize_worker(w)["is_dead"]
        }
        now = datetime.now(UTC)
        stuck: list[dict[str, Any]] = []
        for job in running:
            started = _as_utc(getattr(job, "started_at", None))
            wid = str(getattr(job, "worker_id", "") or "")
            reason = dash_contract.stuck_reason(started, wid, dead_worker_ids, threshold_seconds, now)
            if reason is not None:
                data = self._serialize_job(job)
                data["stuck_reason"] = reason
                stuck.append(data)
        return stuck

    def detect_stuck_jobs(self, threshold_seconds: int = 300) -> list[dict[str, Any]]:
        running = self._safe_call("get_running_jobs", default=[]) or []
        workers = self._safe_call("get_worker_heartbeats", active_only=False, default=[]) or []
        return self._detect_stuck_from(running, workers, threshold_seconds=threshold_seconds)

    def get_snapshot(self, stuck_threshold_seconds: int = 300) -> dict[str, Any]:
        db_stats = self._safe_call("get_database_stats", default={}) or {}
        raw_queues = self._safe_call("get_queue_stats", default={}) or {}
        raw_workers = self._safe_call("get_worker_heartbeats", active_only=False, default=[]) or []
        raw_running = self._safe_call("get_running_jobs", default=[]) or []
        raw_tasks = self._safe_call("get_scheduled_tasks", enabled_only=False, default=[]) or []

        job_counts = db_stats.get("job_counts", {}) if isinstance(db_stats, dict) else {}
        queued = int(job_counts.get("queued", 0))
        scheduled = int(job_counts.get("scheduled", 0))
        running = int(job_counts.get("running", len(raw_running)))
        success = int(job_counts.get("success", 0))
        failed = int(job_counts.get("failed", 0))
        archived = int(job_counts.get("archived", 0))
        total = int(db_stats.get("total_jobs", queued + running + success + failed + archived))

        # Reuse already-fetched running jobs and workers (eliminates 2 duplicate DB queries per tick)
        stuck_jobs = self._detect_stuck_from(
            raw_running,
            raw_workers,
            threshold_seconds=stuck_threshold_seconds,
        )
        tp = self.throughput.record(
            enqueued_total=total,
            completed_total=success,
            failed_total=failed,
            queued=queued,
            running=running,
        )

        queues: list[dict[str, Any]] = []
        if isinstance(raw_queues, dict):
            for qname, qdata in raw_queues.items():
                if isinstance(qdata, dict):
                    queues.append(
                        {
                            "name": qname,
                            "queued": int(qdata.get("queued", 0)),
                            "running": int(qdata.get("running", 0)),
                            "success": int(qdata.get("success", 0)),
                            "failed": int(qdata.get("failed", 0)),
                            "paused": qname in self._paused_queues,
                        }
                    )

        workers = [self._serialize_worker(w) for w in raw_workers]
        tasks = [self._serialize_task(t) for t in raw_tasks]
        recent_jobs = [self._serialize_job(j) for j in raw_running[:25]]

        # Determine overall health status via Clause DSH-9
        dead_workers = sum(1 for w in workers if w["is_dead"])
        status = dash_contract.system_health_status(
            stuck_count=len(stuck_jobs),
            queued_count=queued,
            failed_count=failed,
            worker_count=len(workers),
            dead_worker_count=dead_workers,
        )

        return {
            "backend_type": self.backend_type,
            "timestamp": time.time(),
            "status": status,
            "counts": {
                "queued": queued,
                "scheduled": scheduled,
                "running": running,
                "success": success,
                "failed": failed,
                "archived": archived,
                "total": total,
                "stuck": len(stuck_jobs),
            },
            "queues": queues,
            "workers": workers,
            "stuck_jobs": stuck_jobs,
            "scheduled_tasks": tasks,
            "recent_jobs": recent_jobs,
            "throughput": tp,
            "capabilities": self.capabilities,
        }

    def list_jobs(
        self,
        status: str = "all",
        queue_name: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
        stuck_threshold_seconds: int = 300,
    ) -> dict[str, Any]:
        """Return paginated jobs across the entire lifecycle (queued, scheduled, running, success, failed, archived, stuck)."""
        status_norm = dash_contract.normalize_lifecycle_status(status)
        q_filter = queue_name.strip() if queue_name else None
        search_norm = (search or "").strip().lower()
        limit, offset = dash_contract.clamp_page_window(limit, offset)

        db_stats = self._safe_call("get_database_stats", default={}) or {}
        job_counts = db_stats.get("job_counts", {}) if isinstance(db_stats, dict) else {}
        stuck_list = self.detect_stuck_jobs(threshold_seconds=stuck_threshold_seconds)

        if status_norm == "stuck":
            serialized = list(stuck_list)
            if q_filter:
                serialized = [j for j in serialized if j.get("queue_name") == q_filter]
        elif status_norm == "scheduled":
            now = datetime.now(UTC)
            staged = self._safe_call("get_staged_jobs", queue_name=q_filter, limit=500, offset=0, default=[]) or []
            queued_raw = self._safe_call("get_jobs", status="queued", queue_name=q_filter, limit=500, offset=0, default=[]) or []
            future_queued = [
                j for j in queued_raw
                if _as_utc(getattr(j, "scheduled_at", None)) is not None
                and _as_utc(getattr(j, "scheduled_at", None)) > now
            ]
            seen_ids: set[str] = set()
            serialized = []
            for j in list(staged) + future_queued:
                s = self._serialize_job(j)
                s["is_scheduled"] = True
                if s["id"] not in seen_ids:
                    seen_ids.add(s["id"])
                    serialized.append(s)
        else:
            db_status = None if status_norm == "all" else status_norm
            # Fetch a generous window when searching so substring search works across backends
            fetch_limit = 500 if search_norm else max(limit + offset, 200)
            raw_jobs = self._safe_call(
                "get_jobs",
                status=db_status,
                queue_name=q_filter,
                limit=fetch_limit,
                offset=0,
                default=[],
            ) or []
            serialized = [self._serialize_job(j) for j in raw_jobs]
            if status_norm == "queued":
                # Keep ready queued jobs first (or show all queued, clearly tagged if scheduled)
                serialized.sort(
                    key=lambda x: (
                        1 if x.get("is_scheduled") else 0,
                        -(x.get("priority") or 0),
                        x.get("created_at") or "",
                    )
                )
            else:
                # Newest first for running/success/failed/archived/all
                serialized.sort(
                    key=lambda x: (
                        x.get("finished_at") or x.get("started_at") or x.get("created_at") or "",
                        str(x.get("id") or ""),
                    ),
                    reverse=True,
                )

        if search_norm:
            serialized = [
                j for j in serialized
                if dash_contract.matches_job_search(
                    search_norm,
                    j.get("id", ""),
                    j.get("task_path", ""),
                    j.get("job_name"),
                    j.get("queue_name", ""),
                    j.get("error", ""),
                    j.get("tags") or [],
                )
            ]

        total = len(serialized)
        if not search_norm and status_norm not in ("stuck", "scheduled"):
            db_status = None if status_norm == "all" else status_norm
            counted = self._safe_call("count_jobs", status=db_status, queue_name=q_filter, default=None)
            if isinstance(counted, int) and counted >= total:
                total = counted

        page_items = serialized[offset : offset + limit]

        counts = {
            "all": int(db_stats.get("total_jobs", sum(int(v) for v in job_counts.values() if isinstance(v, (int, float))))),
            "queued": int(job_counts.get("queued", 0)),
            "scheduled": int(job_counts.get("scheduled", 0)),
            "running": int(job_counts.get("running", 0)),
            "success": int(job_counts.get("success", 0)),
            "failed": int(job_counts.get("failed", 0)),
            "archived": int(job_counts.get("archived", 0)),
            "stuck": len(stuck_list),
        }

        return {
            "items": page_items,
            "total": total,
            "counts": counts,
            "limit": limit,
            "offset": offset,
            "status": status_norm,
            "queue_name": q_filter,
            "search": search or "",
        }

    def get_job_detail(self, job_id: str) -> dict[str, Any] | None:
        typed_id: Any = int(job_id) if str(job_id).isdigit() else job_id
        job = self._safe_call("get_job_by_id", typed_id, default=None)
        if job is None:
            return None
        return self._serialize_job(job, include_detail=True)

    def retry_job(self, job_id: str) -> dict[str, Any]:
        typed_id: Any = int(job_id) if str(job_id).isdigit() else job_id
        job = self._safe_call("get_job_by_id", typed_id, default=None)
        if job is None:
            return {"success": False, "error": f"Job {job_id} not found"}
        if not hasattr(self.core, "create_job"):
            return {"success": False, "error": "Backend does not support creating jobs"}
        try:
            new_job = self.core.create_job(
                task_path=job.task_path,
                kwargs=getattr(job, "kwargs", None) or {},
                queue_name=getattr(job, "queue_name", "default"),
                priority=getattr(job, "priority", 0),
                scheduled_at=None,
                max_retries=getattr(job, "max_retries", 0),
                retry_backoff=getattr(job, "retry_backoff", 1.0),
                allow_parallel=getattr(job, "allow_parallel", True),
                timeout_seconds=getattr(job, "timeout_seconds", None),
            )
            self.invalidate_cache()
            new_id = str(getattr(new_job, "id", new_job))
            return {"success": True, "job_id": str(job_id), "new_job_id": new_id}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def recover_stuck_jobs(
        self,
        job_ids: list[str] | None = None,
        threshold_seconds: int = 300,
        action: str = "requeue",
    ) -> dict[str, Any]:
        if action not in ("requeue", "fail"):
            return {"success": False, "error": f"Invalid action '{action}' (use 'requeue' or 'fail')"}

        target_ids = set(str(j) for j in job_ids) if job_ids else None
        stuck = self.detect_stuck_jobs(threshold_seconds=threshold_seconds)
        recovered: list[str] = []

        for item in stuck:
            jid = item["id"]
            if target_ids is not None and jid not in target_ids:
                continue
            try:
                typed_id: Any = int(jid) if jid.isdigit() else jid
                if action == "requeue":
                    if hasattr(self.core, "release_job"):
                        self.core.release_job(typed_id)
                    elif hasattr(self.core, "mark_job_queued"):
                        self.core.mark_job_queued(typed_id)
                    elif hasattr(self.core, "update_job_status"):
                        self.core.update_job_status(typed_id, "queued")
                    else:
                        # Fallback: cancel & re-enqueue via create_job
                        job_obj = self._safe_call("get_job_by_id", typed_id)
                        self._safe_call("cancel_job", typed_id)
                        if job_obj is not None and hasattr(self.core, "create_job"):
                            self.core.create_job(
                                task_path=job_obj.task_path,
                                kwargs=getattr(job_obj, "kwargs", {}) or {},
                                queue_name=getattr(job_obj, "queue_name", "default"),
                                priority=getattr(job_obj, "priority", 0),
                            )
                else:
                    if hasattr(self.core, "mark_job_failed"):
                        self.core.mark_job_failed(typed_id, error="Marked failed via dashboard unstuck")
                    else:
                        self._safe_call("cancel_job", typed_id)
                recovered.append(jid)
            except Exception:
                continue

        self.invalidate_cache()
        return {
            "success": True,
            "action": action,
            "recovered_count": len(recovered),
            "recovered_ids": recovered,
        }

    def purge_queue(self, queue_name: str) -> dict[str, Any]:
        purged = 0
        if hasattr(self.core, "purge_queue"):
            purged = int(self.core.purge_queue(queue_name) or 0)
        elif hasattr(self.core, "get_jobs"):
            jobs = self.core.get_jobs(status="queued", queue_name=queue_name, limit=10000) or []
            for j in jobs:
                if self._safe_call("cancel_job", j.id, default=False):
                    purged += 1
        self.invalidate_cache()
        return {"success": True, "queue_name": queue_name, "purged_count": purged}

    def bulk_retry_failed(
        self,
        queue_name: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        retried = 0
        if hasattr(self.core, "retry_failed_jobs"):
            retried = int(self.core.retry_failed_jobs(queue_name=queue_name, max_jobs=limit) or 0)
        elif hasattr(self.core, "get_jobs") and hasattr(self.core, "create_job"):
            failed_jobs = self.core.get_jobs(status="failed", queue_name=queue_name, limit=limit) or []
            for j in failed_jobs:
                self.core.create_job(
                    task_path=j.task_path,
                    kwargs=getattr(j, "kwargs", {}) or {},
                    queue_name=getattr(j, "queue_name", "default"),
                    priority=getattr(j, "priority", 0),
                )
                retried += 1
        self.invalidate_cache()
        return {"success": True, "queue_name": queue_name, "retried_count": retried}

    def cancel_job(self, job_id: str, terminate: bool = False) -> dict[str, Any]:
        typed_id: Any = int(job_id) if str(job_id).isdigit() else job_id
        ok = bool(self._safe_call("cancel_job", typed_id, default=False))
        self.invalidate_cache()
        return {"success": ok, "job_id": str(job_id), "terminated": terminate}

    def clear_dead_workers(self, stale_seconds: int = 120) -> dict[str, Any]:
        cleared = 0
        if hasattr(self.core, "cleanup_dead_workers"):
            cleared = int(self.core.cleanup_dead_workers(stale_seconds=stale_seconds) or 0)
        elif hasattr(self.core, "delete_dead_workers"):
            cleared = int(self.core.delete_dead_workers() or 0)
        else:
            workers = self._safe_call("get_worker_heartbeats", active_only=False, default=[]) or []
            for w in workers:
                if self._serialize_worker(w, stale_seconds=stale_seconds)["is_dead"]:
                    if hasattr(self.core, "remove_worker"):
                        self.core.remove_worker(w.id)
                        cleared += 1
        self.invalidate_cache()
        return {"success": True, "cleared_count": cleared}

    def pause_queue(self, queue_name: str) -> dict[str, Any]:
        self._paused_queues.add(queue_name)
        self.invalidate_cache()
        return {"success": True, "queue_name": queue_name, "paused": True}

    def resume_queue(self, queue_name: str) -> dict[str, Any]:
        self._paused_queues.discard(queue_name)
        self.invalidate_cache()
        return {"success": True, "queue_name": queue_name, "paused": False}

    def toggle_scheduled_task(self, task_id: str, enabled: bool) -> dict[str, Any]:
        typed_id: Any = int(task_id) if str(task_id).isdigit() else task_id
        if hasattr(self.core, "update_scheduled_task"):
            self.core.update_scheduled_task(typed_id, enabled=enabled)
            self.invalidate_cache()
            return {"success": True, "task_id": str(task_id), "enabled": enabled}
        return {"success": False, "error": "Backend does not support updating scheduled tasks"}
