"""Tests for ThroughputTracker, SqleryDashboardBackend, CeleryDashboardBackend, and v2 API."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from sqlery.dashboard import (
    CeleryDashboardBackend,
    SqleryDashboardBackend,
    ThroughputTracker,
    create_dashboard_app,
    set_dashboard_backend,
)
from sqlery.solar import solar


# ============================================================================
# 1. ThroughputTracker tests
# ============================================================================

def test_throughput_tracker_rates_and_reset_clamping():
    tracker = ThroughputTracker(max_samples=10, window_seconds=60.0)
    t0 = 1_000_000.0

    s0 = tracker.record(enqueued_total=100, completed_total=80, failed_total=5, queued=10, running=5, now=t0)
    assert s0["sample_count"] == 1
    assert s0["completed_per_sec"] == 0.0

    # 10 seconds later: +50 enqueued, +40 completed, +10 failed
    s1 = tracker.record(enqueued_total=150, completed_total=120, failed_total=15, queued=10, running=5, now=t0 + 10.0)
    assert s1["enqueued_per_sec"] == pytest.approx(5.0, rel=1e-2)
    assert s1["completed_per_sec"] == pytest.approx(4.0, rel=1e-2)
    assert s1["failed_per_sec"] == pytest.approx(1.0, rel=1e-2)
    assert s1["processed_per_min"] == pytest.approx(300.0, rel=1e-2)
    assert len(s1["history"]) == 2

    # Simulate counter drop after purge -> must clamp to >= 0
    s2 = tracker.record(enqueued_total=10, completed_total=5, failed_total=0, queued=2, running=1, now=t0 + 20.0)
    assert s2["completed_per_sec"] >= 0.0
    assert s2["failed_per_sec"] >= 0.0


# ============================================================================
# 2. SqleryDashboardBackend tests
# ============================================================================

def _make_fake_core_backend():
    now = datetime.now(UTC)
    core = MagicMock()
    core.get_database_stats.return_value = {
        "total_jobs": 25,
        "job_counts": {"queued": 5, "running": 2, "success": 15, "failed": 3},
    }
    core.get_queue_stats.return_value = {
        "default": {"queued": 4, "running": 2, "success": 15, "failed": 3},
        "emails": {"queued": 1, "running": 0, "success": 0, "failed": 0},
    }
    core.get_worker_heartbeats.return_value = [
        SimpleNamespace(
            id="w-alive", status="busy", pid=101, node_id="host1",
            current_job_id=1, jobs_processed=10, last_heartbeat=now,
        ),
        SimpleNamespace(
            id="w-dead", status="dead", pid=102, node_id="host1",
            current_job_id=2, jobs_processed=5, last_heartbeat=now - timedelta(minutes=10),
        ),
    ]
    core.get_running_jobs.return_value = [
        SimpleNamespace(
            id=1, task_path="app.tasks.fast", queue_name="default", status="running",
            priority=5, worker_id="w-alive", created_at=now - timedelta(seconds=10),
            started_at=now - timedelta(seconds=5), finished_at=None, error="",
            retry_count=0, max_retries=3, kwargs={},
        ),
        SimpleNamespace(
            id=2, task_path="app.tasks.stuck_job", queue_name="default", status="running",
            priority=5, worker_id="w-dead", created_at=now - timedelta(minutes=20),
            started_at=now - timedelta(minutes=15), finished_at=None, error="",
            retry_count=0, max_retries=3, kwargs={"x": 1},
        ),
    ]
    core.get_scheduled_tasks.return_value = [
        SimpleNamespace(
            id=10, name="Sunset Report", task_path="app.tasks.report",
            cron_expression="solar:sunset 40.7128 -74.0060 -15m",
            queue_name="default", priority=5, enabled=True,
            next_run_at=now + timedelta(hours=3), last_run_at=None,
        ),
    ]
    core.release_job = MagicMock()
    core.mark_job_failed = MagicMock()
    core.purge_queue = MagicMock(return_value=4)
    core.retry_failed_jobs = MagicMock(return_value=3)
    core.cancel_job = MagicMock(return_value=True)
    core.cleanup_dead_workers = MagicMock(return_value=1)
    core.update_scheduled_task = MagicMock()
    return core


def test_sqlery_dashboard_backend_snapshot_and_unclog():
    core = _make_fake_core_backend()
    backend = SqleryDashboardBackend(core_backend=core)

    snap = backend.get_snapshot(stuck_threshold_seconds=300)
    assert snap["backend_type"] == "sqlery"
    assert snap["status"] == "clogged"  # because job 2 is stuck on dead worker
    assert snap["counts"]["stuck"] == 1
    assert snap["stuck_jobs"][0]["id"] == "2"
    assert snap["stuck_jobs"][0]["stuck_reason"] == "dead_worker"

    # Solar task metadata surfaced in dashboard snapshot
    assert len(snap["scheduled_tasks"]) == 1
    assert snap["scheduled_tasks"][0]["is_solar"] is True
    assert "Sunset" in snap["scheduled_tasks"][0]["solar_description"]

    # Unclog operations
    rec = backend.recover_stuck_jobs(action="requeue")
    assert rec["success"] is True
    assert rec["recovered_count"] == 1
    core.release_job.assert_called_once_with(2)

    purged = backend.purge_queue("default")
    assert purged["purged_count"] == 4

    retried = backend.bulk_retry_failed(queue_name="default", limit=50)
    assert retried["retried_count"] == 3

    cancelled = backend.cancel_job("1")
    assert cancelled["success"] is True

    cleared = backend.clear_dead_workers(stale_seconds=120)
    assert cleared["cleared_count"] == 1

    assert backend.pause_queue("emails")["paused"] is True
    assert backend.resume_queue("emails")["paused"] is False
    assert backend.toggle_scheduled_task("10", enabled=False)["enabled"] is False


# ============================================================================
# 3. CeleryDashboardBackend tests (mocked Celery app — no celery dependency)
# ============================================================================

def _make_mock_celery_app():
    now = time.time()
    app = MagicMock()

    inspect = MagicMock()
    inspect.ping.return_value = {"celery@node1": {"ok": "pong"}}
    inspect.stats.return_value = {
        "celery@node1": {
            "pid": 4321,
            "pool": {"max-concurrency": 4},
            "total": {"tasks.add": 120, "tasks.sync": 30},
        }
    }
    inspect.active.return_value = {
        "celery@node1": [
            {
                "id": "task-stuck-1",
                "name": "tasks.heavy",
                "time_start": now - 600,
                "args": [1, 2],
                "kwargs": {},
                "delivery_info": {"routing_key": "default", "priority": 0},
            }
        ]
    }
    inspect.reserved.return_value = {
        "celery@node1": [
            {
                "id": "task-res-1",
                "name": "tasks.add",
                "delivery_info": {"routing_key": "default"},
            }
        ]
    }
    inspect.scheduled.return_value = {"celery@node1": []}
    inspect.revoked.return_value = {"celery@node1": ["task-rev-1"]}
    inspect.active_queues.return_value = {"celery@node1": [{"name": "default"}]}

    app.control.inspect.return_value = inspect
    app.control.purge.return_value = 7
    app.conf.beat_schedule = {
        "sunset-cleanup": {
            "task": "tasks.cleanup",
            "schedule": solar("sunset", 52.52, 13.405),
            "options": {"queue": "maintenance"},
        }
    }
    return app


def test_celery_dashboard_backend_snapshot_and_unclog():
    celery_app = _make_mock_celery_app()
    backend = CeleryDashboardBackend(celery_app)

    snap = backend.get_snapshot(stuck_threshold_seconds=300)
    assert snap["backend_type"] == "celery"
    assert snap["status"] == "clogged"
    assert snap["counts"]["running"] == 1
    assert snap["counts"]["queued"] == 1
    assert snap["counts"]["success"] == 150
    assert snap["counts"]["stuck"] == 1
    assert snap["capabilities"]["autoscale"] is True
    assert snap["scheduled_tasks"][0]["is_solar"] is True

    # Recover stuck task (revoke + re-send)
    rec = backend.recover_stuck_jobs(action="requeue", threshold_seconds=300)
    assert rec["recovered_count"] == 1
    celery_app.control.revoke.assert_called_with("task-stuck-1", terminate=True)
    celery_app.send_task.assert_called_once()

    # Purge, cancel, pause/resume, autoscale, pool_restart
    assert backend.purge_queue("default")["purged_count"] == 7
    assert backend.cancel_job("task-res-1", terminate=True)["terminated"] is True
    assert backend.pause_queue("default")["paused"] is True
    celery_app.control.cancel_consumer.assert_called_with("default")
    assert backend.resume_queue("default")["paused"] is False
    celery_app.control.add_consumer.assert_called_with("default")
    assert backend.autoscale(8, 2)["max_concurrency"] == 8
    celery_app.control.autoscale.assert_called_with(8, 2)
    assert backend.pool_restart()["success"] is True


# ============================================================================
# 4. FastAPI v2 Dashboard API + SSE + Pro HTML integration tests
# ============================================================================

def test_fastapi_v2_endpoints_with_celery_backend(monkeypatch):
    monkeypatch.setenv("SQLERY_DASHBOARD_AUTH", "disabled")
    celery_app = _make_mock_celery_app()
    backend = CeleryDashboardBackend(celery_app)
    app = create_dashboard_app(backend=backend)
    try:
        client = TestClient(app)

        # Root auto-switches to Pro Dashboard in Celery mode
        r_root = client.get("/")
        assert r_root.status_code == 200
        assert "sqlery Pro Dashboard" in r_root.text

        # Snapshot & Delta
        r_snap = client.get("/api/v2/snapshot")
        assert r_snap.status_code == 200
        assert r_snap.json()["backend_type"] == "celery"

        r_delta = client.get("/api/v2/delta")
        assert r_delta.status_code == 200
        assert "throughput" in r_delta.json()

        # SSE stream (bounded to 1 event for fast test)
        r_sse = client.get("/api/v2/stream?interval=0.5&max_events=1")
        assert r_sse.status_code == 200
        assert "event: delta" in r_sse.text

        # Unclog endpoints
        r_stuck = client.get("/api/v2/stuck?threshold_seconds=300")
        assert r_stuck.status_code == 200
        assert r_stuck.json()["stuck_count"] == 1

        r_purge = client.post("/api/v2/unclog/purge-queue", json={"queue_name": "default"})
        assert r_purge.status_code == 200
        assert r_purge.json()["purged_count"] == 7

        r_auto = client.post("/api/v2/unclog/autoscale", json={"max_concurrency": 6, "min_concurrency": 1})
        assert r_auto.status_code == 200
        assert r_auto.json()["success"] is True
    finally:
        set_dashboard_backend(None)
