"""#78: a child that ends without reporting an outcome is a crash, whatever its exit status."""

from __future__ import annotations

import os

import pytest

from sqlery.core.job import job as core_job
from sqlery.core.worker import WorkerProcess
from tests.test_acks_late_64 import _create_and_claim
from tests.test_attempt_fencing_138 import mode  # noqa: F401


@core_job
def leaves_with_zero():
    os._exit(0)


@core_job(acks_late=True, reject_on_worker_lost=True, max_crash_requeues=1)
def leaves_with_zero_and_is_requeued():
    os._exit(0)


@core_job
def returns_normally():
    return "ok"


@pytest.fixture(params=["prefork", "fork"])
def worker(request, mode):  # noqa: F811
    worker = WorkerProcess(queues=["default"], backend=mode.backend, pool=request.param)
    yield worker
    worker._stop_pool_child()


def test_exit_status_zero_without_an_outcome_fails_the_job(mode, worker):  # noqa: F811
    job = _create_and_claim(mode, leaves_with_zero)

    result = worker._execute_claimed(job)

    assert result == {"success": False, "error": "Child exited with status 0"}
    stored = mode.job(job.id)
    assert (stored.status, stored.error) == ("failed", "Child process exited with status 0")
    assert [a["open"] for a in mode.attempts(job.id)] == [False]  # the queue lock is released


def test_exit_status_zero_follows_the_crash_policy(mode, worker):  # noqa: F811
    job = _create_and_claim(mode, leaves_with_zero_and_is_requeued)
    worker._execute_claimed(job)
    assert mode.job(job.id).status == "queued" and job.id in mode.ready()

    again = mode.backend.claim_job(["default"], "worker_deadhost_999999")
    worker._execute_claimed(again)  # past max_crash_requeues
    assert mode.job(job.id).status == "failed"


def test_a_child_that_reported_a_refused_result_did_not_crash(mode, worker, monkeypatch):  # noqa: F811
    """run_job_in_child returns 0 without a stored outcome when its result was superseded:
    whoever superseded it decides about the job, not this worker."""
    monkeypatch.setattr(worker.executor, "run_job_in_child", lambda job: 0)
    job = _create_and_claim(mode, returns_normally)

    assert worker._execute_claimed(job)["success"]

    assert mode.job(job.id).status == "running"
    assert [a["open"] for a in mode.attempts(job.id)] == [True]
