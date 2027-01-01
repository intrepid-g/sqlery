"""#85: crash recovery ends the attempt it looked at, never a later one of another worker."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from sqlery.core.async_worker import _SkipJobsBackend, _SyncLivenessAdapter
from sqlery.core.attempts import attempt_of
from sqlery.core.daemon import DaemonManager
from sqlery.core.job import job as core_job
from sqlery.core.worker import WorkerProcess
from tests.test_acks_late_64 import _create_and_claim
from tests.test_attempt_fencing_138 import mode  # noqa: F401
from tests.test_ready_queue_139 import async_mode  # noqa: F401


@core_job(acks_late=True, reject_on_worker_lost=True, max_crash_requeues=9)
def requeued():
    return "ok"


@core_job
def failed():
    return "ok"


both_policies = pytest.mark.parametrize("task", [requeued, failed])


def _another_worker_takes_it(mode, job):  # noqa: F811
    assert mode.backend.release_job(job.id)
    again = mode.backend.claim_job(["default"], "worker_other_1")
    assert again.id == job.id
    return attempt_of(again)


def _still_runs(mode, job):  # noqa: F811
    attempts = mode.attempts(job.id)  # dicts or rows, depending on the fixture
    is_open = [a["open"] if isinstance(a, dict) else a.finished_at is None for a in attempts]
    assert sorted(is_open) == [False, True]
    assert mode.job(job.id).status != "failed" and job.id not in mode.ready()


@both_policies
def test_after_a_crashed_child(mode, task):  # noqa: F811
    job = _create_and_claim(mode, task)
    worker = WorkerProcess(queues=["default"], backend=mode.backend)

    def child_is_gone():
        _another_worker_takes_it(mode, job)
        return True, 137

    result = worker._await_child(job, 999999, child_is_gone)

    assert not result["success"]
    _still_runs(mode, job)


def _sweep(backend, takeover):
    """The zombie sweep; the job changes hands between its look and its decision."""
    with patch.object(DaemonManager, "_probe_pid", side_effect=lambda *a: takeover() and False):
        return DaemonManager._fail_zombie_running_jobs(backend, queue_names=["default"])


@both_policies
def test_in_the_zombie_sweep(mode, task):  # noqa: F811
    job = _create_and_claim(mode, task)
    assert _sweep(mode.backend, lambda: _another_worker_takes_it(mode, job)) == 0
    _still_runs(mode, job)


def test_in_the_sweep_of_an_async_worker(async_mode):  # noqa: F811
    job = _create_and_claim(async_mode, failed)

    async def run():
        adapter = _SyncLivenessAdapter(async_mode.abackend, asyncio.get_running_loop())
        backend = _SkipJobsBackend(adapter, list)
        takeover = lambda: _another_worker_takes_it(async_mode, job)  # noqa: E731
        return await asyncio.to_thread(_sweep, backend, takeover)

    assert asyncio.run(run()) == 0
    _still_runs(async_mode, job)


def test_the_own_attempt_is_released(mode):  # noqa: F811
    job = _create_and_claim(mode, requeued)
    assert mode.backend.release_job(job.id, attempt=attempt_of(job)) is True
    assert mode.backend.release_job(job.id, attempt=attempt_of(job)) is False
    assert mode.job(job.id).status == "queued" and job.id in mode.ready()
