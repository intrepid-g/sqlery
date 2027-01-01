"""#85: AsyncWorker marks a failure that it will retry, so nobody takes it for final."""

from __future__ import annotations

import asyncio

import pytest
from asgiref.sync import sync_to_async
from django.db import connections

from sqlery.core.async_worker import AsyncWorker
from sqlery.core.job import job as core_job
from tests.test_attempt_fencing_138 import DjangoMode
from tests.test_ready_queue_139 import async_mode  # noqa: F401

QUEUE = "marker85"  # its own: other tests leave jobs in the shared PostgreSQL schema


@core_job
def fails():
    raise RuntimeError("nope")


def _django():
    from sqlery.django_sqlery.async_backend import DjangoAsyncBackend
    from sqlery.django_sqlery.backend import DjangoBackend

    mode = DjangoMode(DjangoBackend())
    mode.abackend = DjangoAsyncBackend()
    return mode


def _run_one(mode, before_the_retry=None):
    """Run one job; ``before_the_retry`` is called in the gap between failure and retry."""
    create_retry = mode.abackend.arequeue_retry

    async def arequeue_retry(job):
        if before_the_retry is not None:
            await sync_to_async(before_the_retry)()
        await create_retry(job)

    async def run():
        worker = AsyncWorker(mode.abackend, [QUEUE], poll_interval=0.05)
        try:
            await asyncio.wait_for(worker.run(max_jobs=1), timeout=60)
        finally:
            await sync_to_async(connections.close_all)()  # those of asgiref's thread

    mode.abackend.arequeue_retry = arequeue_retry
    try:
        asyncio.run(run())
    finally:
        del mode.abackend.arequeue_retry


TASKS = pytest.mark.parametrize("task_path", [f"{__name__}.fails", "no_such_module_85.task"])


@TASKS
def test_a_sweep_before_the_retry_exists_leaves_the_dependents(async_mode, task_path):  # noqa: F811
    _check_the_gap(async_mode, task_path)


@pytest.mark.django_db(transaction=True)
@TASKS
def test_a_sweep_before_the_retry_exists_leaves_the_dependents_django(task_path):
    _check_the_gap(_django(), task_path)


def _check_the_gap(amode, task_path):
    parent = amode.new_job(task_path=task_path, kwargs={}, max_retries=1, queue_name=QUEUE)
    child = amode.new_job(dependencies=[parent.id], queue_name="other85")
    seen = []

    def sweep():
        amode.backend.maintain_ready_queue()
        amode.backend.maintain_ready_queue()
        seen.append((amode.job(parent.id).termination_reason, amode.job(child.id).status))

    _run_one(amode, sweep)

    assert seen == [("retry_pending", "queued")]
    done = amode.job(parent.id)
    assert (done.status, done.termination_reason or "") == ("archived", "")
    assert amode.backend.get_latest_retry(parent.id) is not None
    assert amode.job(child.id).status == "queued"


def test_a_failure_without_retries_is_final_at_once(async_mode):  # noqa: F811
    _check_final(async_mode)


@pytest.mark.django_db(transaction=True)
def test_a_failure_without_retries_is_final_at_once_django():
    _check_final(_django())


def _check_final(amode):
    parent = amode.new_job(task_path="no_such_module_85.task", kwargs={}, queue_name=QUEUE)
    _run_one(amode)
    done = amode.job(parent.id)
    assert (done.status, done.termination_reason or "") == ("failed", "")
    assert amode.backend.get_latest_retry(parent.id) is None
