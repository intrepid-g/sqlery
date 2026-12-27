"""Drop-in Celery dashboard backend adapter for sqlery.

Allows users to install ``sqlery`` and run **only the dashboard** against an
existing Celery application (broker + workers + optional beat schedule) without
migrating any tasks to sqlery.

Usage::

    from myproject.celery import app as celery_app
    from sqlery.dashboard import CeleryDashboardBackend, create_dashboard_app

    dashboard_app = create_dashboard_app(backend=CeleryDashboardBackend(celery_app))

Or via environment variable::

    SQLERY_CELERY_APP=myproject.celery:app uvicorn sqlery.fastapi_sqlery.app:app

``celery`` is strictly optional — importing this module never requires ``celery``
to be installed.
"""

from __future__ import annotations

import importlib
import time
from datetime import UTC, datetime
from typing import Any

from ..contract import dashboard as dash_contract
from .backend import DashboardBackend


def _load_celery_app(app_or_path: Any) -> Any:
    """Resolve a Celery app instance or ``'module.path:attr'`` import string."""
    if not isinstance(app_or_path, str):
        return app_or_path

    if ":" in app_or_path:
        module_path, attr = app_or_path.split(":", 1)
    else:
        module_path, attr = app_or_path, "app"

    try:
        mod = importlib.import_module(module_path)
    except ImportError as exc:
        raise ImportError(
            f"Could not import Celery app module '{module_path}': {exc}. "
            "Ensure your project is on PYTHONPATH and 'celery' is installed."
        ) from exc

    if not hasattr(mod, attr):
        raise AttributeError(f"Module '{module_path}' has no attribute '{attr}'")
    return getattr(mod, attr)


class CeleryDashboardBackend(DashboardBackend):
    """Dashboard backend adapter for an existing Celery application."""

    backend_type = "celery"

    def __init__(
        self,
        celery_app: Any,
        *,
        inspect_timeout: float = 1.5,
    ) -> None:
        super().__init__()
        self._celery_app = _load_celery_app(celery_app)
        self._inspect_timeout = float(inspect_timeout)
        self._paused_queues: set[str] = set()
        self._disabled_beat_tasks: set[str] = set()

    @classmethod
    def from_broker_url(
        cls,
        broker_url: str,
        *,
        result_backend: str | None = None,
        inspect_timeout: float = 1.5,
    ) -> "CeleryDashboardBackend":
        """Create a CeleryDashboardBackend directly from a broker URL."""
        try:
            from celery import Celery  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ImportError(
                "celery is required to connect by broker URL. "
                "Install it with: pip install celery"
            ) from exc

        app = Celery("sqlery_dashboard", broker=broker_url, backend=result_backend)
        return cls(app, inspect_timeout=inspect_timeout)

    @property
    def capabilities(self) -> dict[str, bool]:
        return {
            "recover_stuck": True,
            "purge_queue": True,
            "bulk_retry": False,
            "retry_job": False,
            "cancel_job": True,
            "clear_dead_workers": False,
            "pause_queue": True,
            "resume_queue": True,
            "toggle_scheduled_task": True,
            "autoscale": True,
            "pool_restart": True,
            "solar_tasks": True,
            "job_inspector": True,
        }

    def _inspect(self) -> Any:
        return self._celery_app.control.inspect(timeout=self._inspect_timeout)

    def _safe_inspect(self, method: str) -> dict[str, Any]:
        try:
            insp = self._inspect()
            fn = getattr(insp, method, None)
            if fn is None:
                return {}
            res = fn()
            return res if isinstance(res, dict) else {}
        except Exception:
            return {}

    def _format_beat_schedule(self) -> list[dict[str, Any]]:
        conf = getattr(self._celery_app, "conf", None)
        beat = getattr(conf, "beat_schedule", None) if conf is not None else None
        if not isinstance(beat, dict):
            return []

        tasks: list[dict[str, Any]] = []
        for name, entry in beat.items():
            if not isinstance(entry, dict):
                continue
            sched = entry.get("schedule")
            sched_str = str(sched)
            sched_cls = type(sched).__name__.lower()
            is_solar_sched = "solar" in sched_cls or sched_str.lower().startswith("solar")
            solar_desc = None
            if is_solar_sched:
                ev = getattr(sched, "event", None)
                lat = getattr(sched, "lat", getattr(sched, "latitude", None))
                lon = getattr(sched, "lon", getattr(sched, "longitude", None))
                if ev is not None and lat is not None and lon is not None:
                    solar_desc = f"{ev} at ({lat}, {lon})"
                else:
                    solar_desc = sched_str
            tasks.append(
                {
                    "id": name,
                    "name": name,
                    "task_path": entry.get("task", ""),
                    "cron_expression": sched_str,
                    "schedule_type": "solar" if is_solar_sched else sched_cls,
                    "is_solar": is_solar_sched,
                    "solar_description": solar_desc,
                    "queue_name": (entry.get("options") or {}).get("queue", "celery"),
                    "priority": (entry.get("options") or {}).get("priority", 0),
                    "enabled": name not in self._disabled_beat_tasks,
                    "next_run_at": None,
                    "last_run_at": None,
                }
            )
        return tasks

    def detect_stuck_jobs(self, threshold_seconds: int = 300) -> list[dict[str, Any]]:
        active_map = self._safe_inspect("active")
        now = time.time()
        stuck: list[dict[str, Any]] = []
        for worker_name, tasks in active_map.items():
            for t in tasks or []:
                time_start = t.get("time_start")
                if time_start is None:
                    continue
                age = now - float(time_start)
                if age >= threshold_seconds:
                    stuck.append(
                        {
                            "id": str(t.get("id", "")),
                            "task_path": t.get("name", ""),
                            "queue_name": (t.get("delivery_info") or {}).get("routing_key", "celery"),
                            "status": "running",
                            "worker_id": worker_name,
                            "started_at": datetime.fromtimestamp(float(time_start), tz=UTC).isoformat(),
                            "running_seconds": int(age),
                            "stuck_reason": f"running_over_{threshold_seconds}s",
                            "args": t.get("args", []),
                            "kwargs": t.get("kwargs", {}),
                        }
                    )
        return stuck

    def get_snapshot(self, stuck_threshold_seconds: int = 300) -> dict[str, Any]:
        ping_map = self._safe_inspect("ping")
        stats_map = self._safe_inspect("stats")
        active_map = self._safe_inspect("active")
        reserved_map = self._safe_inspect("reserved")
        scheduled_map = self._safe_inspect("scheduled")
        revoked_map = self._safe_inspect("revoked")
        queues_map = self._safe_inspect("active_queues")

        all_worker_names = sorted(
            set(ping_map) | set(stats_map) | set(active_map) | set(reserved_map)
        )

        workers: list[dict[str, Any]] = []
        recent_jobs: list[dict[str, Any]] = []
        queue_agg: dict[str, dict[str, int]] = {}
        total_processed = 0
        total_active = 0
        total_reserved = 0
        total_scheduled = 0
        total_revoked = 0

        now_ts = time.time()
        stuck_jobs: list[dict[str, Any]] = []

        for wname in all_worker_names:
            w_stats = stats_map.get(wname) or {}
            w_active = active_map.get(wname) or []
            w_reserved = reserved_map.get(wname) or []
            w_scheduled = scheduled_map.get(wname) or []
            w_revoked = revoked_map.get(wname) or []
            w_queues = queues_map.get(wname) or []

            totals_dict = w_stats.get("total") or {}
            w_processed = sum(int(v) for v in totals_dict.values() if isinstance(v, (int, float)))
            total_processed += w_processed
            total_active += len(w_active)
            total_reserved += len(w_reserved)
            total_scheduled += len(w_scheduled)
            total_revoked += len(w_revoked)

            pool_info = w_stats.get("pool") or {}
            concurrency = pool_info.get("max-concurrency", 1)
            alive = wname in ping_map

            workers.append(
                {
                    "id": wname,
                    "status": "busy" if w_active else ("idle" if alive else "dead"),
                    "pid": w_stats.get("pid"),
                    "host": wname.split("@", 1)[1] if "@" in wname else wname,
                    "current_job": str(w_active[0].get("id", "")) if w_active else "",
                    "jobs_processed": w_processed,
                    "last_heartbeat": datetime.now(UTC).isoformat() if alive else None,
                    "is_dead": not alive,
                    "active_count": len(w_active),
                    "reserved_count": len(w_reserved),
                    "concurrency": concurrency,
                }
            )

            for qinfo in w_queues:
                qname = qinfo.get("name", "celery")
                queue_agg.setdefault(qname, {"queued": 0, "running": 0, "success": 0, "failed": 0})

            for t in w_active:
                qname = (t.get("delivery_info") or {}).get("routing_key", "celery")
                q = queue_agg.setdefault(qname, {"queued": 0, "running": 0, "success": 0, "failed": 0})
                q["running"] += 1
                time_start = t.get("time_start")
                age = int(now_ts - float(time_start)) if time_start else None
                job_dict = {
                    "id": str(t.get("id", "")),
                    "task_path": t.get("name", ""),
                    "queue_name": qname,
                    "status": "running",
                    "priority": (t.get("delivery_info") or {}).get("priority", 0),
                    "worker_id": wname,
                    "started_at": datetime.fromtimestamp(float(time_start), tz=UTC).isoformat()
                    if time_start
                    else None,
                    "running_seconds": age,
                    "error": "",
                }
                recent_jobs.append(job_dict)
                if age is not None and age >= stuck_threshold_seconds:
                    stuck_jobs.append({**job_dict, "stuck_reason": f"running_over_{stuck_threshold_seconds}s"})

            for t in w_reserved:
                qname = (t.get("delivery_info") or {}).get("routing_key", "celery")
                q = queue_agg.setdefault(qname, {"queued": 0, "running": 0, "success": 0, "failed": 0})
                q["queued"] += 1

        queued_total = total_reserved + total_scheduled
        enqueued_total = total_processed + total_active + queued_total

        tp = self.throughput.record(
            enqueued_total=enqueued_total,
            completed_total=total_processed,
            failed_total=total_revoked,
            queued=queued_total,
            running=total_active,
            now=now_ts,
        )

        queues = [
            {
                "name": qname,
                "queued": qdata["queued"],
                "running": qdata["running"],
                "success": qdata["success"],
                "failed": qdata["failed"],
                "paused": qname in self._paused_queues,
            }
            for qname, qdata in sorted(queue_agg.items())
        ]

        if stuck_jobs or (not workers and queued_total > 0):
            status = "clogged"
        elif not workers:
            status = "degraded"
        else:
            status = "healthy"

        return {
            "backend_type": self.backend_type,
            "timestamp": now_ts,
            "status": status,
            "counts": {
                "queued": queued_total,
                "scheduled": total_scheduled,
                "running": total_active,
                "success": total_processed,
                "failed": total_revoked,
                "archived": 0,
                "total": enqueued_total,
                "stuck": len(stuck_jobs),
            },
            "queues": queues,
            "workers": workers,
            "stuck_jobs": stuck_jobs,
            "scheduled_tasks": self._format_beat_schedule(),
            "recent_jobs": recent_jobs[:25],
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
        """List active, reserved (queued), scheduled, and stuck Celery tasks."""
        status_norm = dash_contract.normalize_lifecycle_status(status)
        q_filter = queue_name.strip() if queue_name else None
        search_norm = (search or "").strip().lower()
        limit, offset = dash_contract.clamp_page_window(limit, offset)

        active_map = self._safe_inspect("active")
        reserved_map = self._safe_inspect("reserved")
        scheduled_map = self._safe_inspect("scheduled")
        now_ts = time.time()

        items: list[dict[str, Any]] = []
        counts = {"all": 0, "queued": 0, "scheduled": 0, "running": 0, "success": 0, "failed": 0, "archived": 0, "stuck": 0}

        for wname, tasks in active_map.items():
            for t in tasks or []:
                qname = (t.get("delivery_info") or {}).get("routing_key", "celery")
                ts = t.get("time_start")
                age = int(now_ts - float(ts)) if ts else None
                is_stuck = age is not None and age >= stuck_threshold_seconds
                counts["running"] += 1
                if is_stuck:
                    counts["stuck"] += 1
                if status_norm in ("all", "running") or (status_norm == "stuck" and is_stuck):
                    items.append({
                        "id": str(t.get("id", "")),
                        "task_path": t.get("name", ""),
                        "queue_name": qname,
                        "status": "running",
                        "is_scheduled": False,
                        "priority": (t.get("delivery_info") or {}).get("priority", 0),
                        "worker_id": wname,
                        "started_at": datetime.fromtimestamp(float(ts), tz=UTC).isoformat() if ts else None,
                        "running_seconds": age,
                        "stuck_reason": f"running_over_{stuck_threshold_seconds}s" if is_stuck else None,
                        "kwargs": t.get("kwargs", {}),
                        "args": t.get("args", []),
                        "error": "",
                        "retry_count": 0,
                        "max_retries": 0,
                        "tags": [],
                    })

        for wname, tasks in reserved_map.items():
            for t in tasks or []:
                qname = (t.get("delivery_info") or {}).get("routing_key", "celery")
                counts["queued"] += 1
                if status_norm in ("all", "queued"):
                    items.append({
                        "id": str(t.get("id", "")),
                        "task_path": t.get("name", ""),
                        "queue_name": qname,
                        "status": "queued",
                        "is_scheduled": False,
                        "priority": (t.get("delivery_info") or {}).get("priority", 0),
                        "worker_id": wname,
                        "kwargs": t.get("kwargs", {}),
                        "args": t.get("args", []),
                        "error": "",
                        "retry_count": 0,
                        "max_retries": 0,
                        "tags": [],
                    })

        for wname, tasks in scheduled_map.items():
            for entry in tasks or []:
                req = entry.get("request") or {}
                qname = (req.get("delivery_info") or {}).get("routing_key", "celery")
                counts["scheduled"] += 1
                if status_norm in ("all", "scheduled"):
                    items.append({
                        "id": str(req.get("id", "")),
                        "task_path": req.get("name", ""),
                        "queue_name": qname,
                        "status": "queued",
                        "is_scheduled": True,
                        "scheduled_at": entry.get("eta"),
                        "priority": (req.get("delivery_info") or {}).get("priority", 0),
                        "worker_id": wname,
                        "kwargs": req.get("kwargs", {}),
                        "args": req.get("args", []),
                        "error": "",
                        "retry_count": 0,
                        "max_retries": 0,
                        "tags": [],
                    })

        counts["all"] = counts["running"] + counts["queued"] + counts["scheduled"]
        if q_filter:
            items = [j for j in items if j.get("queue_name") == q_filter]
        if search_norm:
            items = [
                j for j in items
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
        return {
            "items": items[offset : offset + limit],
            "total": len(items),
            "counts": counts,
            "limit": limit,
            "offset": offset,
            "status": status_norm,
            "queue_name": q_filter,
            "search": search or "",
        }

    def get_job_detail(self, job_id: str) -> dict[str, Any] | None:
        listed = self.list_jobs(status="all", limit=200)
        for item in listed["items"]:
            if item["id"] == str(job_id):
                return item
        return None

    def recover_stuck_jobs(
        self,
        job_ids: list[str] | None = None,
        threshold_seconds: int = 300,
        action: str = "requeue",
    ) -> dict[str, Any]:
        target_ids = set(str(j) for j in job_ids) if job_ids else None
        stuck = self.detect_stuck_jobs(threshold_seconds=threshold_seconds)
        recovered: list[str] = []

        for item in stuck:
            tid = item["id"]
            if target_ids is not None and tid not in target_ids:
                continue
            try:
                self._celery_app.control.revoke(tid, terminate=True)
                if action == "requeue" and item.get("task_path"):
                    self._celery_app.send_task(
                        item["task_path"],
                        args=item.get("args", []),
                        kwargs=item.get("kwargs", {}),
                        queue=item.get("queue_name", "celery"),
                    )
                recovered.append(tid)
            except Exception:
                continue

        return {
            "success": True,
            "action": action,
            "recovered_count": len(recovered),
            "recovered_ids": recovered,
        }

    def purge_queue(self, queue_name: str) -> dict[str, Any]:
        purged = self._celery_app.control.purge()
        return {
            "success": True,
            "queue_name": queue_name,
            "purged_count": int(purged or 0),
        }

    def bulk_retry_failed(
        self,
        queue_name: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        return {
            "success": False,
            "error": "Celery broker does not store failed task payloads for bulk retry; use flower/result backend or requeue stuck tasks.",
            "retried_count": 0,
        }

    def cancel_job(self, job_id: str, terminate: bool = False) -> dict[str, Any]:
        self._celery_app.control.revoke(str(job_id), terminate=terminate)
        return {"success": True, "job_id": str(job_id), "terminated": terminate}

    def clear_dead_workers(self, stale_seconds: int = 120) -> dict[str, Any]:
        return {
            "success": True,
            "cleared_count": 0,
            "note": "Celery workers are discovered dynamically via ping; dead workers disappear automatically.",
        }

    def pause_queue(self, queue_name: str) -> dict[str, Any]:
        self._celery_app.control.cancel_consumer(queue_name)
        self._paused_queues.add(queue_name)
        return {"success": True, "queue_name": queue_name, "paused": True}

    def resume_queue(self, queue_name: str) -> dict[str, Any]:
        self._celery_app.control.add_consumer(queue_name)
        self._paused_queues.discard(queue_name)
        return {"success": True, "queue_name": queue_name, "paused": False}

    def toggle_scheduled_task(self, task_id: str, enabled: bool) -> dict[str, Any]:
        if enabled:
            self._disabled_beat_tasks.discard(task_id)
        else:
            self._disabled_beat_tasks.add(task_id)
        return {"success": True, "task_id": task_id, "enabled": enabled}

    def autoscale(self, max_concurrency: int, min_concurrency: int = 0) -> dict[str, Any]:
        self._celery_app.control.autoscale(max_concurrency, min_concurrency)
        return {
            "success": True,
            "max_concurrency": max_concurrency,
            "min_concurrency": min_concurrency,
        }

    def pool_restart(self) -> dict[str, Any]:
        self._celery_app.control.pool_restart()
        return {"success": True}
