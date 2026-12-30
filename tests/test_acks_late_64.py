"""Crash recovery under acks_late / reject_on_worker_lost with poison-pill cap (#64)."""

from __future__ import annotations

import os
import threading
from unittest.mock import patch

import pytest

from sqlery import compat
from sqlery.compat import JobFencingError
from sqlery.core.attempts import attempt_of
from sqlery.core.daemon import DaemonManager
from sqlery.core.job import job as core_job
from sqlery.core.worker import JobExecutor, WorkerProcess
from tests.test_attempt_fencing_138 import DjangoMode, StandaloneMode, mode, needs_pg  # noqa: F401


@core_job
def task_default():
    return "ok"


@core_job(acks_late=True)
def task_acks_late():
    return "ok"


@core_job(acks_late=True, max_crash_requeues=2)
def task_acks_late_cap2():
    return "ok"


@core_job(acks_late=True)
def task_acks_late_raises():
    raise RuntimeError("task bug")


@core_job(acks_late=True, reject_on_worker_lost=True, max_crash_requeues=2)
def task_child_requeue():
    os._exit(137)


@core_job(acks_late=True, reject_on_worker_lost=False)
def task_child_fail():
    os._exit(137)


def _set_config(monkeypatch, **overrides):
    real = compat.get_config
    monkeypatch.setattr(
        compat, "get_config", lambda name, default=None: overrides.get(name, real(name, default))
    )


def _create_and_claim(mode, task_func):
    created = mode.backend.create_job(
        task_path=task_func.task_path,
        kwargs={},
        queue_name="default",
        priority=0,
        scheduled_at=None,
        max_retries=0,
        retry_backoff=1.0,
        allow_parallel=False,
        timeout_seconds=None,
    )
    claimed = mode.backend.claim_job(["default"], "worker_deadhost_999999")
    assert claimed is not None and claimed.id == created.id
    return claimed


def _simulate_dead_worker_sweep(mode):
    """Run the zombie sweep as if the claiming worker's PID is gone."""
    with patch.object(DaemonManager, "_probe_pid", return_value=False):
        return DaemonManager._fail_zombie_running_jobs(mode.backend, queue_names=["default"])


def _is_pg(mode) -> bool:
    if isinstance(mode, DjangoMode):
        from django.db import connection

        return connection.vendor == "postgresql"
    from sqlery.fastapi_sqlery import database as db_mod

    return db_mod.get_engine().dialect.name == "postgresql"


# ---- Flag OFF (default) ------------------------------------------------------------------------


def test_default_flag_off_marks_zombie_job_failed(mode):
    job = _create_and_claim(mode, task_default)
    assert _simulate_dead_worker_sweep(mode) == 1
    row = mode.job(job.id)
    assert row.status == "failed"
    assert row.termination_reason == "zombie_job"
    assert mode.ready() == set()


# ---- Flag ON: decorator & global config --------------------------------------------------------


def test_acks_late_requeues_abandoned_job_and_fences_stale_worker(mode):
    job = _create_and_claim(mode, task_acks_late)
    stale_handle = attempt_of(job)
    assert stale_handle is not None

    assert _simulate_dead_worker_sweep(mode) == 1
    assert _simulate_dead_worker_sweep(mode) == 0  # idempotent: already requeued
    assert mode.job(job.id).status == "queued"
    assert job.id in mode.ready()

    # Stale worker wakes up and tries to complete — rejected by attempt fence.
    with pytest.raises(JobFencingError):
        mode.backend.mark_job_success(job.id, output="stale", attempt=stale_handle)

    # A healthy worker claims and finishes the requeued job.
    reclaimed = mode.backend.claim_job(["default"], "worker_alive_1")
    assert reclaimed is not None and reclaimed.id == job.id
    done = JobExecutor(backend=mode.backend).execute_job(reclaimed)
    assert done.status == "success"
    assert [a["outcome"] for a in mode.attempts(job.id)] == ["abandoned", "success"]


def test_global_task_acks_late_flag_requeues_plain_tasks(mode, monkeypatch):
    _set_config(monkeypatch, TASK_ACKS_LATE=True)
    job = _create_and_claim(mode, task_default)
    assert _simulate_dead_worker_sweep(mode) == 1
    assert mode.job(job.id).status == "queued"
    assert job.id in mode.ready()


def test_normal_task_exception_still_fails_under_acks_late(mode):
    job = _create_and_claim(mode, task_acks_late_raises)
    done = JobExecutor(backend=mode.backend).execute_job(job)
    assert done.status == "failed"
    assert mode.ready() == set()


# ---- Poison-pill cap ---------------------------------------------------------------------------


def test_poison_pill_cap_fails_job_after_max_crash_requeues(mode):
    job = _create_and_claim(mode, task_acks_late_cap2)

    # Crashes 1 and 2 requeue the job.
    for crash_num in (1, 2):
        assert _simulate_dead_worker_sweep(mode) == 1
        assert mode.job(job.id).status == "queued"
        assert mode.backend.count_abandoned_attempts(job.id) == crash_num
        reclaimed = mode.backend.claim_job(["default"], f"worker_dead_{crash_num}")
        assert reclaimed is not None and reclaimed.id == job.id

    # Crash 3 hits max_crash_requeues=2 -> permanently failed as zombie_job.
    assert _simulate_dead_worker_sweep(mode) == 1
    final = mode.job(job.id)
    assert final.status == "failed"
    assert final.termination_reason == "zombie_job"
    assert mode.ready() == set()


# ---- Forked child crash (reject_on_worker_lost) ------------------------------------------------


def test_child_crash_requeues_only_when_reject_on_worker_lost_is_true(mode):
    worker = WorkerProcess(queues=["default"], backend=mode.backend, pool="fork")

    # acks_late=True, reject_on_worker_lost=False -> fails (Celery default).
    j_fail = _create_and_claim(mode, task_child_fail)
    worker._execute_claimed(j_fail)
    assert mode.job(j_fail.id).status == "failed"

    # acks_late=True, reject_on_worker_lost=True -> requeues up to cap (2), then fails.
    j_req = _create_and_claim(mode, task_child_requeue)
    for expected_abandoned in (1, 2):
        worker._execute_claimed(j_req)
        assert mode.job(j_req.id).status == "queued"
        assert mode.backend.count_abandoned_attempts(j_req.id) == expected_abandoned
        j_req = mode.backend.claim_job(["default"], f"worker_alive_{expected_abandoned}")
        assert j_req is not None

    worker._execute_claimed(j_req)
    assert mode.job(j_req.id).status == "failed"


# ---- Concurrent recovery attempts (PostgreSQL) -------------------------------------------------


@needs_pg
def test_concurrent_zombie_recovery_requeues_job_exactly_once(mode):
    if not _is_pg(mode):
        pytest.skip("real multi-thread recovery concurrency needs PostgreSQL")
    job = _create_and_claim(mode, task_acks_late)
    n = 4
    barrier = threading.Barrier(n)
    counts: list[int] = [0] * n
    errors: list[BaseException] = []

    with patch.object(DaemonManager, "_probe_pid", return_value=False):
        def sweep(i: int):
            try:
                barrier.wait(timeout=10)
                counts[i] = DaemonManager._fail_zombie_running_jobs(
                    mode.backend, queue_names=["default"]
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                if isinstance(mode, DjangoMode):
                    from django.db import connection

                    connection.close()

        threads = [threading.Thread(target=sweep, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

    assert not errors
    assert sum(counts) == 1
    assert mode.job(job.id).status == "queued"
    assert mode.ready() == {job.id}
    assert mode.backend.count_abandoned_attempts(job.id) == 1
