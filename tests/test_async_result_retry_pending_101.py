"""``AsyncResult`` between a failed attempt and its retry (#101), in both modes.

The worker marks the attempt failed, with a ``retry_pending`` marker, and creates the retry a
moment later. A reader in between must not take that for the final result.
"""

import pytest

from sqlery.core.result import AsyncResult, TaskFailedError, apply_async_job
from sqlery.core.worker import JobExecutor

calls = []


def fails_once():
    calls.append(1)
    if len(calls) == 1:
        raise ValueError("first try")
    return "second try"


@pytest.fixture(params=["standalone", pytest.param("django", marks=pytest.mark.django_db)])
def backend(request, tmp_path):
    calls.clear()
    if request.param == "django":
        from sqlery.django_sqlery.backend import DjangoBackend

        return DjangoBackend()
    from sqlery.fastapi_sqlery import database
    from sqlery.fastapi_sqlery.backend import SQLAlchemyBackend

    database.init_database(f"sqlite:///{tmp_path / 'r.db'}")
    return SQLAlchemyBackend()


def run(backend, job_id):
    JobExecutor(backend=backend).execute_job(backend.claim_job_by_id(job_id, "w"))


def enqueue(backend):
    return apply_async_job(f"{__name__}.fails_once", {}, max_retries=1, backend=backend)


class WorkerDied(BaseException):
    pass


def die(*args, **kwargs):
    raise WorkerDied


def fail_and_die(backend, monkeypatch):
    """Fail the first attempt in a worker that dies before it creates the retry."""
    result = enqueue(backend)
    with monkeypatch.context() as patch:
        patch.setattr(JobExecutor, "_retry_job", die)
        with pytest.raises(WorkerDied):
            run(backend, result.id)
    assert backend.get_job_by_id(result.id).status == "failed"
    return result


def test_pending_retry_is_not_a_failure(backend, monkeypatch):
    result = enqueue(backend)
    create_retry, seen = JobExecutor._retry_job, []

    def look_first(self, *args, **kwargs):
        with pytest.raises(TimeoutError):
            result.get(timeout=0)
        with pytest.raises(TimeoutError):
            result.get(timeout=0, propagate=False)
        seen.append((result.state, result.ready(), result.failed(), result.error, result.traceback))
        return create_retry(self, *args, **kwargs)

    monkeypatch.setattr(JobExecutor, "_retry_job", look_first)
    run(backend, result.id)
    assert seen == [("PENDING", False, False, None, None)]
    run(backend, backend.get_latest_retry(result.id).id)
    assert result.get(timeout=0) == "second try"


def test_get_waits_until_the_retry_is_there(backend, monkeypatch):
    result = fail_and_die(backend, monkeypatch)

    def recover(seconds):  # what happens while get() sleeps
        assert JobExecutor(backend=backend).recover_lost_retries(grace_seconds=0) == 1
        run(backend, backend.get_latest_retry(result.id).id)

    monkeypatch.setattr("sqlery.core.result.time.sleep", recover)
    assert result.get(timeout=60) == "second try"


def test_retry_that_is_never_made_ends_as_failed(backend, monkeypatch):
    result = fail_and_die(backend, monkeypatch)
    assert result.state == "PENDING"
    backend.settle_retry_pending(result.id)  # the sweep, when it finds no retry to make
    assert (result.state, result.ready(), result.error) == ("FAILURE", True, "first try")
    with pytest.raises(TaskFailedError, match="first try"):
        result.get(timeout=0)


def test_last_attempt_fails_at_once(backend):
    result = apply_async_job("operator.truediv", {"_args": [1, 0]}, max_retries=0, backend=backend)
    run(backend, result.id)
    assert AsyncResult(result.id, backend=backend).state == "FAILURE"


def test_celery_layer_calls_it_retry(backend, monkeypatch):
    from sqlery.compat.celery.exceptions import TimeoutError as CeleryTimeoutError
    from sqlery.compat.celery.result import AsyncResult as CeleryResult

    result = CeleryResult(fail_and_die(backend, monkeypatch).id, backend=backend)
    assert (result.state, result.ready(), result.result) == ("RETRY", False, None)
    with pytest.raises(CeleryTimeoutError):
        result.get(timeout=0)
    backend.settle_retry_pending(result.id)
    assert result.state == "FAILURE"
