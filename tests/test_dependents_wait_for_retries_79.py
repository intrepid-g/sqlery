"""#79: a job that will be retried has not failed yet: its dependents wait for the last attempt."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from sqlery.core.job import job as core_job
from sqlery.core.retry import Retry, is_retry_pending
from sqlery.core.worker import JobExecutor
from tests.test_attempt_fencing_138 import mode  # noqa: F401


@core_job(bind=True)
def fails_until(ctx, succeeds_on):
    if ctx.retries < succeeds_on:
        raise RuntimeError(f"attempt {ctx.retries} fails")
    return "ok"


@core_job(bind=True, autoretry_for=(KeyError,))
def asks_for_a_retry(ctx):
    if ctx.retries == 0:
        raise Retry(countdown=0)
    return "ok"


def _parent(mode, task=fails_until, max_retries=2, **kwargs):
    return mode.new_job(task_path=task.task_path, kwargs=kwargs, max_retries=max_retries)


def _run(mode, job_id):
    """Claim this job (its backoff is not waited for) and run it."""
    claimed = mode.backend.claim_job_by_id(job_id, "trigger-test")
    assert claimed is not None
    return JobExecutor(backend=mode.backend).execute_job(claimed)


def _retry_of(mode, job_id):
    retry = mode.backend.get_latest_retry(job_id)
    assert retry is not None
    return retry.id


def _look_at_dependents(mode):
    """What other workers do meanwhile: try to claim, and sweep the blocked jobs."""
    assert mode.claim() is None
    mode.backend.maintain_ready_queue()


@pytest.fixture(params=["looked at before", "not looked at"])
def child_of(request, mode):  # noqa: F811
    """Creates the dependent; a claim that met it has moved it to the blocked set."""

    def create(parent):
        child = mode.new_job(dependencies=[parent.id], priority=9)
        if request.param == "looked at before":
            claimed = mode.claim()  # the child comes first, is blocked, then the parent
            assert claimed.id == parent.id
            mode.backend.release_job(parent.id)
        return child

    return create


def test_the_dependent_runs_after_the_retry_that_succeeds(mode, child_of):  # noqa: F811
    parent = _parent(mode, succeeds_on=2)
    child = child_of(parent)

    _run(mode, parent.id)
    _look_at_dependents(mode)
    first = _retry_of(mode, parent.id)
    _run(mode, first)
    _look_at_dependents(mode)
    assert mode.job(child.id).status == "queued"

    second = _retry_of(mode, first)
    assert _run(mode, second).status == "success"
    assert mode.claim().id == child.id


def test_the_dependent_fails_with_the_last_attempt(mode, child_of):  # noqa: F811
    parent = _parent(mode, max_retries=1, succeeds_on=9)
    child = child_of(parent)
    grandchild = mode.new_job(dependencies=[child.id])

    _run(mode, parent.id)
    assert mode.job(child.id).status == "queued"
    assert _run(mode, _retry_of(mode, parent.id)).status == "failed"

    _look_at_dependents(mode)
    for waiting in (child, grandchild):
        stored = mode.job(waiting.id)
        assert (stored.status, stored.termination_reason) == ("failed", "dependency_failed")


def test_the_dependent_waits_for_a_retry_the_task_asked_for(mode, child_of):  # noqa: F811
    parent = _parent(mode, asks_for_a_retry)
    child = child_of(parent)

    _run(mode, parent.id)
    assert mode.job(child.id).status == "queued"
    _run(mode, _retry_of(mode, parent.id))
    assert mode.claim().id == child.id


def _lose_the_retry(mode, parent):
    with patch.object(JobExecutor, "_retry_job", side_effect=SystemExit("worker killed")):
        with pytest.raises(SystemExit):
            _run(mode, parent.id)
    assert is_retry_pending(mode.job(parent.id).termination_reason)


def test_the_dependent_waits_for_a_lost_retry(mode, child_of):  # noqa: F811
    parent = _parent(mode, succeeds_on=1)
    child = child_of(parent)

    _lose_the_retry(mode, parent)
    _look_at_dependents(mode)
    assert mode.job(child.id).status == "queued"

    assert JobExecutor(backend=mode.backend).recover_lost_retries(grace_seconds=0) == 1
    _run(mode, _retry_of(mode, parent.id))
    assert mode.claim().id == child.id


def test_the_dependent_fails_when_a_lost_retry_is_given_up(mode, child_of):  # noqa: F811
    parent = _parent(mode, succeeds_on=9)
    child = child_of(parent)
    _lose_the_retry(mode, parent)

    mode.backend.settle_retry_pending(parent.id)

    _look_at_dependents(mode)
    assert mode.job(child.id).termination_reason == "dependency_failed"


@pytest.mark.django_db(transaction=True)
def test_the_run_jobs_executor_waits_too():
    from sqlery.django_sqlery.backend import DjangoBackend
    from sqlery.django_sqlery.models import QueuedJob
    from sqlery.executor import TaskExecutor

    parent = QueuedJob.objects.create(
        task_path=fails_until.task_path, kwargs={"succeeds_on": 1}, max_retries=1
    )
    child = QueuedJob.objects.create(task_path=fails_until.task_path, dependencies=[parent.id])
    executor = TaskExecutor()

    executor.execute_job(parent)
    child.refresh_from_db()
    assert child.status == "queued"

    retry = QueuedJob.objects.get(parent_job_id=parent.id)
    executor.execute_job(retry)
    assert retry.status == "success"
    assert DjangoBackend().claim_job(["default"], "trigger-test").id == child.id
