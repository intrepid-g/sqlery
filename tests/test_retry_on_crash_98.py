"""#98: ``RETRY_ON_CRASH`` decides, everywhere the same, if ``max_retries`` covers a crash."""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from unittest.mock import patch

import pytest

from sqlery import compat
from sqlery.core.async_worker import AsyncWorker
from sqlery.core.crash import create_retry
from sqlery.core.daemon import DaemonManager
from sqlery.core.job import job as core_job
from sqlery.core.worker import JobExecutor, WorkerProcess
from tests.test_acks_late_64 import _simulate_dead_worker_sweep
from tests.test_attempt_fencing_138 import DjangoMode, StandaloneMode, mode  # noqa: F401
from tests.test_ready_queue_139 import async_mode  # noqa: F401

DEAD = "worker_deadhost_999999"


@core_job
def crashes():
    os._exit(137)


@core_job(acks_late=True, max_crash_requeues=1)
def late():
    os._exit(137)


@core_job(acks_late=True, reject_on_worker_lost=True, max_crash_requeues=1)
def late_child():
    os._exit(137)


@pytest.fixture(params=[None, "off", "on"], ids=["default", "off", "on"])
def setting(request, monkeypatch):
    """The setting as the environment gives it; returns whether crashes are retried."""
    monkeypatch.delenv("SQLERY_RETRY_ON_CRASH", raising=False)
    if request.param is not None:
        monkeypatch.setenv("SQLERY_RETRY_ON_CRASH", "1" if request.param == "on" else "0")
    return request.param == "on"


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("SQLERY_RETRY_ON_CRASH", "1")


def _claimed(mode, func=crashes, worker=DEAD, **kw):  # noqa: F811
    kw = {"kwargs": {}, "max_retries": 1, "retry_backoff": 1.0, **kw}
    created = mode.new_job(task_path=func.task_path, **kw)
    claimed = mode.backend.claim_job(["default"], worker)
    assert claimed.id == created.id
    return claimed


def _check(mode, job, retried):  # noqa: F811
    retry = mode.backend.get_latest_retry(job.id)
    row = mode.job(job.id)
    if not retried:
        assert retry is None and row.status == "failed"
        assert "retry_pending" not in (row.termination_reason or "")
        return
    assert row.status == "archived"  # one failed attempt, one retry
    assert (retry.status, retry.retry_count, retry.parent_job_id) == ("queued", 1, job.id)


# ---- Where crashes are noticed ------------------------------------------------------------------


@pytest.mark.parametrize("pool", ["fork", "prefork"])
def test_the_child_dies(mode, setting, pool):  # noqa: F811
    worker = WorkerProcess(queues=["default"], backend=mode.backend, pool=pool)
    job = _claimed(mode)
    worker._execute_claimed(job)
    _check(mode, job, setting)


def test_the_worker_dies(mode, setting):  # noqa: F811
    job = _claimed(mode)
    assert _simulate_dead_worker_sweep(mode) == 1
    _check(mode, job, setting)
    assert _simulate_dead_worker_sweep(mode) == 0


def test_the_stale_job_cleanup(mode, setting):  # noqa: F811
    job = _claimed(mode)
    _backdate(mode, job)
    with patch.object(JobExecutor, "_kill_worker_process", return_value=False):
        JobExecutor(backend=mode.backend).cleanup_stale_jobs()
    _check(mode, job, setting)


def _backdate(mode, job):  # noqa: F811
    """The job started a day ago."""
    _change_attempts(mode, job, lambda a: {"claimed_at": a.claimed_at - timedelta(days=1)})


def _by_another_process(mode, job):  # noqa: F811
    """The attempt is not this process's: who stores its own job does not look for its row."""
    _change_attempts(mode, job, lambda a: {"worker_pid": 999999})


def _change_attempts(mode, job, change):  # noqa: F811
    if isinstance(mode, DjangoMode):
        from sqlery.django_sqlery.models import JobAttempt

        for a in JobAttempt.objects.filter(job_id=job.id):
            JobAttempt.objects.filter(id=a.id).update(**change(a))
        return
    from sqlmodel import Session, select

    from sqlery.core.models import JobAttempt
    from sqlery.fastapi_sqlery.database import get_engine

    with Session(get_engine()) as session:
        for a in session.exec(select(JobAttempt).where(JobAttempt.job_id == job.id)):
            for name, value in change(a).items():
                setattr(a, name, value)
            session.add(a)
        session.commit()


@pytest.mark.parametrize("sweep", ["orphans", "stale", "daemon start", "registry", "ghost"])
def test_the_sweeps_of_django(mode, setting, sweep, monkeypatch):  # noqa: F811
    """run_jobs, the daemon's start-up and the old daemon worker."""
    if not isinstance(mode, DjangoMode):
        pytest.skip("Django only")
    from sqlery.django_sqlery._executor_impl import TaskExecutor
    from sqlery.core import daemon
    from sqlery.django_sqlery.models import JobAttempt, QueuedJob, Worker
    from sqlery.django_sqlery.worker_registry import cleanup_dead_workers

    # The module has no models if it was imported before Django was set up, as here.
    monkeypatch.setattr(daemon, "QueuedJob", QueuedJob)
    monkeypatch.setattr(daemon, "JobAttempt", JobAttempt)
    executor = TaskExecutor()
    if sweep in ("daemon start", "registry"):
        mode.backend.update_worker_heartbeat(DEAD, "busy")
    job = _claimed(mode)
    _by_another_process(mode, job)
    if sweep == "orphans":
        executor._fail_orphaned_job(job, 999999, job.open_attempt())
    elif sweep == "stale":
        _backdate(mode, job)
        executor._cleanup_stale_jobs()
    elif sweep == "daemon start":
        DaemonManager._fail_orphaned_jobs_for_worker(None, mode.backend, DEAD)
    else:
        if sweep == "registry":
            row = Worker.objects.get(pid=999999)
            old = row.last_heartbeat - timedelta(days=1)
            Worker.objects.filter(pk=row.pk).update(current_job_id=job.id, last_heartbeat=old)
        else:
            Worker.objects.all().delete()  # no worker row claims to run it
        cleanup_dead_workers()
    _check(mode, job, setting)


def test_the_deadline_of_the_old_daemon(mode, setting):  # noqa: F811
    if not isinstance(mode, DjangoMode):
        pytest.skip("Django only")
    from sqlery.django_sqlery.deadlines import _reconcile_overdue_job
    from sqlery.django_sqlery.models import QueuedJob, Worker

    job = _claimed(mode)
    _reconcile_overdue_job(QueuedJob, Worker, job.id, 999999, 5, False)
    if setting:
        _check(mode, job, True)
    else:  # it stays in the live table, as before
        assert mode.job(job.id).termination_reason == "daemon_timeout_kill"
        assert mode.backend.get_latest_retry(job.id) is None


def test_the_sweep_of_an_async_worker(async_mode, setting):  # noqa: F811
    job = _claimed(async_mode)

    async def sweep():
        await AsyncWorker(async_mode.abackend, queues=["default"])._recover_orphans()

    with patch.object(DaemonManager, "_probe_pid", return_value=False):
        asyncio.run(sweep())
    _check(async_mode, job, setting)


# ---- The rule -----------------------------------------------------------------------------------


def test_max_retries_is_the_limit(mode, on):  # noqa: F811
    for spent in ({"max_retries": 1, "retry_count": 1}, {"max_retries": 0}):
        job = _claimed(mode, **spent)
        _simulate_dead_worker_sweep(mode)
        _check(mode, job, False)


def test_acks_late_decides_alone_where_it_covers_the_crash(mode, on):  # noqa: F811
    """One crash costs a requeue or a retry, never both; the cap stays the limit."""
    job = _claimed(mode, late)
    _simulate_dead_worker_sweep(mode)
    assert mode.job(job.id).status == "queued" and mode.backend.get_latest_retry(job.id) is None
    assert mode.backend.claim_job(["default"], DEAD).id == job.id
    _simulate_dead_worker_sweep(mode)  # the cap of 1 is reached: final, no retry after it
    _check(mode, job, False)


def test_a_dead_child_without_reject_on_worker_lost_is_a_retry(mode, on):  # noqa: F811
    worker = WorkerProcess(queues=["default"], backend=mode.backend, pool="fork")
    job = _claimed(mode, late)
    worker._execute_claimed(job)
    _check(mode, job, True)
    # With reject_on_worker_lost the requeue covers it.
    job = _claimed(mode, late_child)
    worker._execute_claimed(job)
    assert mode.job(job.id).status == "queued" and mode.backend.get_latest_retry(job.id) is None


def test_a_retry_that_could_not_be_created_is_recovered(mode, on):  # noqa: F811
    """The failure carries the marker, so dependents wait and the lost-retry sweep finds it."""
    job = _claimed(mode)
    with patch.object(JobExecutor, "_retry_job", side_effect=RuntimeError("no database")):
        assert _simulate_dead_worker_sweep(mode) == 1
    row = mode.job(job.id)
    assert (row.status, row.termination_reason) == ("failed", "retry_pending:zombie_job")
    create_retry(mode.backend, job.id)
    create_retry(mode.backend, job.id)  # once is enough
    _check(mode, job, True)


def test_a_worker_whose_row_was_deleted(mode, on):  # noqa: F811
    """The live row references the worker; the failure must not fail on that."""
    worker = "worker_deadhost_888888"
    for sweep in (_simulate_dead_worker_sweep, _clean_up):
        mode.backend.update_worker_heartbeat(worker, "busy")
        job = _claimed(mode, worker=worker)
        _by_another_process(mode, job)
        assert mode.backend.delete_worker_registration(worker) == 1
        sweep(mode)
        _check(mode, job, True)


def _clean_up(mode):  # noqa: F811
    for job in mode.backend.get_running_jobs():
        _backdate(mode, job)
    with patch.object(JobExecutor, "_kill_worker_process", return_value=False):
        JobExecutor(backend=mode.backend).cleanup_stale_jobs()


def test_the_configuration_of_both_modes(mode, monkeypatch):  # noqa: F811
    from sqlery.core.crash import retry_on_crash

    monkeypatch.delenv("SQLERY_RETRY_ON_CRASH", raising=False)
    assert retry_on_crash() is False
    if isinstance(mode, StandaloneMode):
        from sqlery.fastapi_sqlery.config import StandaloneConfig

        assert StandaloneConfig().get("RETRY_ON_CRASH") is False
        monkeypatch.setenv("SQLERY_RETRY_ON_CRASH", "true")
        assert StandaloneConfig().get("RETRY_ON_CRASH") is True
        monkeypatch.delenv("SQLERY_RETRY_ON_CRASH")
    real = compat.get_config
    monkeypatch.setattr(
        compat, "get_config", lambda k, d=None: True if k == "RETRY_ON_CRASH" else real(k, d)
    )
    assert retry_on_crash() is True
