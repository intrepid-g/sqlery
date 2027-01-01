"""#85: a result with characters that a database refuses does not make the job fail."""

from __future__ import annotations

import pytest

from sqlery.core.job import job as core_job
from sqlery.core.worker import JobExecutor
from sqlery.core.result import AsyncResult, deserialize_result, serialize_result
from tests.test_attempt_fencing_138 import DjangoMode, mode  # noqa: F401
from tests.test_ready_queue_139 import async_mode  # noqa: F401
from tests.test_unstorable_error_text_83 import (
    ASYNC_QUEUE,
    _in_process,
    _run_async_worker,
)


def _as_a_worker_child(mode, job):  # noqa: F811
    """What the forked and the prefork child call for each job."""
    assert JobExecutor(backend=mode.backend).run_job_in_child(job) == 0


RESULTS = pytest.mark.parametrize(
    "result", ["a \x00 b", "half a pair \ud83d"], ids=["NUL", "lone surrogate"]
)


@core_job
def returns(escaped):
    return escaped.encode().decode("unicode_escape")  # JSON arguments cannot hold it


def _new_job(mode, result, **kw):  # noqa: F811
    escaped = result.encode("unicode_escape").decode()
    return mode.new_job(task_path=returns.task_path, kwargs={"escaped": escaped}, **kw)


def _check(mode, job_id, result):  # noqa: F811
    done = mode.job(job_id)
    assert (done.status, done.error or "") == ("success", "")
    assert AsyncResult(job_id, backend=mode.backend).get(timeout=0) == result


@pytest.mark.parametrize("run", [_in_process, _as_a_worker_child])
@RESULTS
def test_the_worker_stores_it(mode, run, result):  # noqa: F811
    job = _new_job(mode, result)
    run(mode, mode.claim())
    _check(mode, job.id, result)


@pytest.mark.django_db(transaction=True)
@RESULTS
def test_run_jobs_stores_it(result):
    from sqlery.django_sqlery.backend import DjangoBackend
    from sqlery.executor import TaskExecutor

    mode = DjangoMode(DjangoBackend())
    job = _new_job(mode, result)
    TaskExecutor().execute_job(job)
    _check(mode, job.id, result)


@RESULTS
def test_the_standalone_async_worker_stores_it(async_mode, result):  # noqa: F811
    job = _new_job(async_mode, result, queue_name=ASYNC_QUEUE)
    _run_async_worker(async_mode.abackend)
    _check(async_mode, job.id, result)


@pytest.mark.django_db(transaction=True)
@RESULTS
def test_the_django_async_worker_stores_it(result):
    from sqlery.django_sqlery.async_backend import DjangoAsyncBackend
    from sqlery.django_sqlery.backend import DjangoBackend

    mode = DjangoMode(DjangoBackend())
    job = _new_job(mode, result, queue_name=ASYNC_QUEUE)
    _run_async_worker(DjangoAsyncBackend())
    _check(mode, job.id, result)


def test_any_other_string_is_stored_as_it_is():
    for text in ("", "plain", "ü 😀 \n\t", '{"a": 1}'):
        assert serialize_result(text) == text


def test_a_result_that_is_no_json_either():
    circular = ["\x00"]
    circular.append(circular)
    assert "\x00" not in serialize_result(circular)
    assert deserialize_result(serialize_result("\x00")) == "\x00"
