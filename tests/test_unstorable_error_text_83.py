"""#83: an error text that the database cannot store does not cost the job its outcome or retry."""

from __future__ import annotations

import asyncio

import pytest
from asgiref.sync import sync_to_async
from django.db import connections

from sqlery.core.async_worker import AsyncWorker
from sqlery.core.job import job as core_job
from sqlery.core.worker import JobExecutor
from tests.test_attempt_fencing_138 import DjangoMode, mode  # noqa: F401
from tests.test_ready_queue_139 import async_mode  # noqa: F401

BAD_TEXTS = pytest.mark.parametrize(
    "text, stored",
    [
        ("bad byte \x00 here", "bad byte � here"),
        ("half a pair \ud83d here", "half a pair ? here"),
    ],
    ids=["NUL", "lone surrogate"],
)


@core_job
def raises(escaped):
    raise ValueError(escaped.encode().decode("unicode_escape"))  # JSON arguments cannot hold it


def _new_job(mode, text, **kw):
    escaped = text.encode("unicode_escape").decode()
    return mode.new_job(
        task_path=raises.task_path, kwargs={"escaped": escaped}, max_retries=1, **kw
    )


def _check(mode, job_id, stored, status="archived"):  # its retry exists
    done = mode.job(job_id)
    assert (done.status, done.error) == (status, stored)
    assert f"ValueError: {stored}" in done.traceback
    assert mode.backend.get_latest_retry(job_id) is not None


def _in_process(mode, job):
    JobExecutor(backend=mode.backend).execute_job(job)


def _as_a_worker_child(mode, job):
    """What the forked and the prefork child call for each job."""
    assert JobExecutor(backend=mode.backend).run_job_in_child(job) == 1


@pytest.mark.parametrize("run", [_in_process, _as_a_worker_child])
@BAD_TEXTS
def test_the_failure_is_stored_and_retried(mode, run, text, stored):  # noqa: F811
    _new_job(mode, text)
    job = mode.claim()

    run(mode, job)

    _check(mode, job.id, stored)
    assert mode.job(job.id).runs[-1]["error"] == stored


@pytest.mark.django_db(transaction=True)
@BAD_TEXTS
def test_the_run_jobs_executor_stores_it_too(text, stored):
    from sqlery.django_sqlery.backend import DjangoBackend
    from sqlery.executor import TaskExecutor

    mode = DjangoMode(DjangoBackend())
    job = _new_job(mode, text)
    TaskExecutor().execute_job(job)
    _check(mode, job.id, stored, status="failed")  # this executor does not archive it


ASYNC_QUEUE = "unstorable"  # its own: other tests leave jobs in the shared PostgreSQL schema


def _run_async_worker(abackend):
    async def run():
        worker = AsyncWorker(abackend, [ASYNC_QUEUE], poll_interval=0.05)
        try:
            await asyncio.wait_for(worker.run(max_jobs=1), timeout=60)
        finally:
            await sync_to_async(connections.close_all)()  # those of asgiref's thread

    asyncio.run(run())


@BAD_TEXTS
def test_the_standalone_async_worker_stores_it(async_mode, text, stored):  # noqa: F811
    job = _new_job(async_mode, text, queue_name=ASYNC_QUEUE)
    _run_async_worker(async_mode.abackend)
    _check(async_mode, job.id, stored)


@pytest.mark.django_db(transaction=True)
@BAD_TEXTS
def test_the_django_async_worker_stores_it(text, stored):
    from sqlery.django_sqlery.async_backend import DjangoAsyncBackend
    from sqlery.django_sqlery.backend import DjangoBackend

    mode = DjangoMode(DjangoBackend())
    job = _new_job(mode, text, queue_name=ASYNC_QUEUE)
    _run_async_worker(DjangoAsyncBackend())
    _check(mode, job.id, stored)
