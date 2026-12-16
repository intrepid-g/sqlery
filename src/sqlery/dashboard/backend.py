"""Pluggable dashboard backend interface and native Sqlery implementation.

Allows the sqlery dashboard UI & API to operate against either:
- ``SqleryDashboardBackend`` (native sqlery: Django or Standalone)
- ``CeleryDashboardBackend`` (drop-in Celery monitoring & operations)
- Any custom ``DashboardBackend`` subclass
"""

from __future__ import annotations

import abc
import time
from datetime import UTC, datetime, timedelta
from typing import Any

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


class DashboardBackend(abc.ABC):
    """Abstract adapter interface for the sqlery dashboard."""

    backend_type: str = "generic"

    def __init__(self) -> None:
        self.throughput = ThroughputTracker(max_samples=60, window_seconds=60.0)

    @property
    def capabilities(self) -> dict[str, bool]:
        return {
            "recover_stuck": True,
            "purge_queue": True,
            "bulk_retry": True,
            "cancel_job": True,
            "clear_dead_workers": True,
            "pause_queue": True,
            "resume_queue": True,
            "toggle_scheduled_task": True,
            "autoscale": False,
            "solar_tasks": True,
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
        snap = self.get_snapshot(stuck_threshold_seconds=stuck_threshold_seconds)
        return {
            "backend_type": snap["backend_type"],
            "timestamp": snap["timestamp"],
            "status": snap["status"],
            "counts": snap["counts"],
            "queues": snap["queues"],
            "workers": snap["workers"],
            "stuck_jobs": snap["stuck_jobs"],
            "throughput": snap["throughput"],
            "capabilities": snap["capabilities"],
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

    def _serialize_job(self, job: Any) -> dict[str, Any]:
        started = _as_utc(getattr(job, "started_at", None))
        age_seconds = None
        if started is not None and getattr(job, "status", None) == "running":
            age_seconds = max(0, int((datetime.now(UTC) - started).total_seconds()))
        return {
            "id": str(getattr(job, "id", "")),
            "task_path": getattr(job, "task_path", ""),
            "queue_name": getattr(job, "queue_name", "default"),
            "status": getattr(job, "status", "unknown"),
            "priority": getattr(job, "priority", 0),
            "worker_id": getattr(job, "worker_id", None) or getattr(job, "worker_pid", None),
            "created_at": _iso(getattr(job, "created_at", None)),
            "started_at": _iso(started),
            "finished_at": _iso(getattr(job, "finished_at", None)),
            "running_seconds": age_seconds,
            "error": (getattr(job, "error", None) or "")[:300],
            "retry_count": getattr(job, "retry_count", 0),
            "max_retries": getattr(job, "max_retries", 0),
        }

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

    def detect_stuck_jobs(self, threshold_seconds: int = 300) -> list[dict[str, Any]]:
        running = self._safe_call("get_running_jobs", default=[]) or []
        workers = self._safe_call("get_worker_heartbeats", active_only=False, default=[]) or []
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
            reason = None
            if wid and wid in dead_worker_ids:
                reason = "dead_worker"
            elif started is not None and (now - started).total_seconds() >= threshold_seconds:
                reason = f"running_over_{threshold_seconds}s"
            if reason is not None:
                data = self._serialize_job(job)
                data["stuck_reason"] = reason
                stuck.append(data)
        return stuck

    def get_snapshot(self, stuck_threshold_seconds: int = 300) -> dict[str, Any]:
        db_stats = self._safe_call("get_database_stats", default={}) or {}
        raw_queues = self._safe_call("get_queue_stats", default={}) or {}
        raw_workers = self._safe_call("get_worker_heartbeats", active_only=False, default=[]) or []
        raw_running = self._safe_call("get_running_jobs", default=[]) or []
        raw_tasks = self._safe_call("get_scheduled_tasks", enabled_only=False, default=[]) or []

        job_counts = db_stats.get("job_counts", {}) if isinstance(db_stats, dict) else {}
        queued = int(job_counts.get("queued", 0))
        running = int(job_counts.get("running", len(raw_running)))
        success = int(job_counts.get("success", 0))
        failed = int(job_counts.get("failed", 0))
        total = int(db_stats.get("total_jobs", queued + running + success + failed))

        stuck_jobs = self.detect_stuck_jobs(threshold_seconds=stuck_threshold_seconds)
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

        # Determine overall health status
        dead_workers = sum(1 for w in workers if w["is_dead"])
        if stuck_jobs or (queued > 0 and len(workers) > 0 and dead_workers == len(workers)):
            status = "clogged"
        elif failed > 0 or dead_workers > 0:
            status = "degraded"
        else:
            status = "healthy"

        return {
            "backend_type": self.backend_type,
            "timestamp": time.time(),
            "status": status,
            "counts": {
                "queued": queued,
                "running": running,
                "success": success,
                "failed": failed,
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
        return {"success": True, "queue_name": queue_name, "retried_count": retried}

    def cancel_job(self, job_id: str, terminate: bool = False) -> dict[str, Any]:
        typed_id: Any = int(job_id) if str(job_id).isdigit() else job_id
        ok = bool(self._safe_call("cancel_job", typed_id, default=False))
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
        return {"success": True, "cleared_count": cleared}

    def pause_queue(self, queue_name: str) -> dict[str, Any]:
        self._paused_queues.add(queue_name)
        return {"success": True, "queue_name": queue_name, "paused": True}

    def resume_queue(self, queue_name: str) -> dict[str, Any]:
        self._paused_queues.discard(queue_name)
        return {"success": True, "queue_name": queue_name, "paused": False}

    def toggle_scheduled_task(self, task_id: str, enabled: bool) -> dict[str, Any]:
        typed_id: Any = int(task_id) if str(task_id).isdigit() else task_id
        if hasattr(self.core, "update_scheduled_task"):
            self.core.update_scheduled_task(typed_id, enabled=enabled)
            return {"success": True, "task_id": str(task_id), "enabled": enabled}
        return {"success": False, "error": "Backend does not support updating scheduled tasks"}
