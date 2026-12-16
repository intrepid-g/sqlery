"""Tests for RQ 3.x drop-in compatibility (issues #34 and #28)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from sqlery.compat.rq import (
    Callback,
    CanceledJobRegistry,
    DeferredJobRegistry,
    Dependency,
    DequeueTimeout,
    DeserializationError,
    DuplicateJobError,
    FailedJobRegistry,
    FinishedJobRegistry,
    InvalidJobDependency,
    InvalidJobOperation,
    Job,
    JobStatus,
    NoSuchJobError,
    Queue,
    RateLimit,
    ReadyJobRegistry,
    Repeat,
    Retry,
    ScheduledJobRegistry,
    SimpleWorker,
    SpawnWorker,
    StartedJobRegistry,
    TimeoutFormatError,
    Webhook,
    Worker,
    cancel_job,
    requeue_job,
)

# ---------------------------------------------------------------------------
# Module-level tasks & callbacks (importable by dotted path)
# ---------------------------------------------------------------------------

CB_EVENTS: list[tuple] = []


def add_task(a: int, b: int = 0) -> int:
    return a + b


def strict_task(x: int) -> int:
    """Accepts ONLY `x` — any leaked RQ kwarg raises TypeError."""
    return x * 10


def failing_task() -> None:
    raise ValueError("boom-rq3")


def rq_success_cb(job, connection, result):
    CB_EVENTS.append(("success", job.id, result))


def rq_failure_cb_5arg(job, connection, exc_type, exc_value, tb):
    CB_EVENTS.append(("failure5", job.id, exc_type, str(exc_value), tb is not None))


@pytest.fixture(autouse=True)
def _clear_events():
    CB_EVENTS.clear()


@pytest.fixture()
def sa_backend(tmp_path):
    """Real SQLite-backed SQLAlchemyBackend with is_django_mode patched to False."""
    from sqlery.fastapi_sqlery import database
    from sqlery.fastapi_sqlery.backend import SQLAlchemyBackend

    database.init_database(f"sqlite:///{tmp_path / 'rq3.db'}")
    backend = SQLAlchemyBackend()
    with (
        patch("sqlery.compat.rq.is_django_mode", return_value=False),
        patch("sqlery.compat.rq.get_backend", return_value=backend),
    ):
        yield backend


# ---------------------------------------------------------------------------
# 1. Submodule imports & public names
# ---------------------------------------------------------------------------


def test_submodule_imports():
    from sqlery.compat.rq.callbacks import Callback as _Cb
    from sqlery.compat.rq.decorators import job as _job
    from sqlery.compat.rq.exceptions import (
        DequeueTimeout as _DT,
        DeserializationError as _DE,
        DuplicateJobError as _DJE,
        InvalidJobDependency as _IJD,
        InvalidJobOperation as _IJO,
        NoSuchJobError as _NSJE,
        TimeoutFormatError as _TFE,
    )
    from sqlery.compat.rq.job import Dependency as _Dep, Job as _Job, JobStatus as _JS
    from sqlery.compat.rq.queue import Queue as _Q
    from sqlery.compat.rq.rate_limit import RateLimit as _RL
    from sqlery.compat.rq.registry import (
        CanceledJobRegistry as _CJR,
        DeferredJobRegistry as _DJR,
        FailedJobRegistry as _FJR,
        FinishedJobRegistry as _FinJR,
        ReadyJobRegistry as _RJR,
        ScheduledJobRegistry as _SJR,
        StartedJobRegistry as _StJR,
    )
    from sqlery.compat.rq.repeat import Repeat as _Rep
    from sqlery.compat.rq.webhook import Webhook as _Wh
    from sqlery.compat.rq.worker import (
        SimpleWorker as _SW,
        SpawnWorker as _SpW,
        Worker as _W,
    )

    assert _Cb is Callback
    assert callable(_job)
    assert _NSJE is NoSuchJobError
    assert _DJE is DuplicateJobError
    assert _IJO is InvalidJobOperation
    assert _IJD is InvalidJobDependency
    assert _DE is DeserializationError
    assert _DT is DequeueTimeout
    assert _TFE is TimeoutFormatError
    assert _Dep is Dependency
    assert _Job is Job
    assert _JS is JobStatus
    assert _Q is Queue
    assert _RL is RateLimit
    assert _Rep is Repeat
    assert _Wh is Webhook
    assert _W is Worker
    assert _SW is SimpleWorker
    assert _SpW is SpawnWorker
    assert _FJR is FailedJobRegistry
    assert _StJR is StartedJobRegistry
    assert _FinJR is FinishedJobRegistry
    assert _SJR is ScheduledJobRegistry
    assert _DJR is DeferredJobRegistry
    assert _CJR is CanceledJobRegistry
    assert _RJR is ReadyJobRegistry


def test_job_status_members():
    assert JobStatus.CREATED.value == "created"
    assert JobStatus.QUEUED.value == "queued"
    assert JobStatus.STARTED.value == "running"
    assert JobStatus.FINISHED.value == "success"
    assert JobStatus.FAILED.value == "failed"
    assert JobStatus.CANCELED.value == "cancelled"
    assert JobStatus.CANCELLED.value == "cancelled"
    assert JobStatus.RATE_LIMITED.value == "rate_limited"
    assert JobStatus.READY_TO_ENQUEUE.value == "ready_to_enqueue"


def test_retry_enqueue_at_front():
    r = Retry(max=3, interval=[10, 30, 60], enqueue_at_front=True)
    assert r.max == 3
    assert r.intervals == [10, 30, 60]
    assert r.interval == [10, 30, 60]
    assert r.enqueue_at_front is True

    r2 = Retry(2, 5, True)
    assert r2.enqueue_at_front is True


# ---------------------------------------------------------------------------
# 2. Queue(is_async=False) inline execution
# ---------------------------------------------------------------------------


def test_queue_is_async_false_runs_inline():
    q = Queue("inline", is_async=False)
    job = q.enqueue(
        add_task,
        3,
        b=4,
        job_id="inline-1",
        meta={"k": "v"},
        on_success=Callback(rq_success_cb),
    )
    assert job.id == "inline-1"
    assert job.is_finished
    assert job.result == 7
    assert job.return_value() == 7
    assert job.meta == {"k": "v"}
    assert CB_EVENTS == [("success", "inline-1", 7)]


def test_queue_is_async_false_failure_callback_5arg():
    q = Queue("inline", is_async=False)
    with pytest.raises(ValueError, match="boom-rq3"):
        q.enqueue(
            failing_task,
            job_id="inline-fail",
            on_failure=Callback(rq_failure_cb_5arg),
        )
    assert len(CB_EVENTS) == 1
    kind, jid, exc_type, msg, has_tb = CB_EVENTS[0]
    assert kind == "failure5"
    assert jid == "inline-fail"
    assert exc_type is ValueError
    assert msg == "boom-rq3"
    assert has_tb is True


# ---------------------------------------------------------------------------
# 3. Reserved RQ 3.x kwargs never leak into task kwargs
# ---------------------------------------------------------------------------


def test_reserved_kwargs_never_leak_into_task(sa_backend):
    q = Queue("default")
    job = q.enqueue(
        strict_task,
        kwargs={"x": 5},
        job_timeout="2m",
        depends_on=Dependency(["dep-1"], allow_failure=True),
        on_success=Callback(rq_success_cb),
        on_failure=Callback(rq_failure_cb_5arg),
        on_stopped=Callback(rq_failure_cb_5arg),
        ttl=60,
        result_ttl=120,
        failure_ttl=300,
        description="my desc",
        rate_limit=RateLimit(10, 60),
        unique=True,
        webhooks=[Webhook("https://example.com/hook")],
        meta={"env": "test"},
        job_id="strict-1",
    )
    assert job.id == "strict-1"
    assert job.kwargs == {"x": 5}
    assert job.meta == {"env": "test"}
    # Execute via Worker(burst=True) — must NOT raise TypeError from leaked kwargs!
    w = Worker([q])
    assert w.work(burst=True) is True
    job.refresh()
    assert job.is_finished
    assert job.result == "50" or job.result == 50


def test_invalid_timeout_raises_timeout_format_error(sa_backend):
    q = Queue("default")
    with pytest.raises(TimeoutFormatError):
        q.enqueue(strict_task, 1, job_timeout="not-a-timeout")


# ---------------------------------------------------------------------------
# 4. Meta persistence, Job properties, fetch by string job_id, cancel/requeue
# ---------------------------------------------------------------------------


def test_job_fetch_by_string_id_and_meta_persistence(sa_backend):
    q = Queue("emails")
    job = q.enqueue(add_task, 10, b=20, job_id="email-42", meta={"step": 1})
    assert job.id == "email-42"
    assert job.args == (10,)
    assert job.kwargs == {"b": 20}
    assert job.origin == "emails"
    assert job.func_name.endswith("add_task")
    assert job.enqueued_at is not None

    fetched = Job.fetch("email-42")
    assert fetched.id == "email-42"
    assert fetched.meta == {"step": 1}

    fetched.meta["step"] = 2
    fetched.save_meta()
    refetched = Job.fetch("email-42")
    assert refetched.meta == {"step": 2}


def test_cancel_and_requeue_job(sa_backend):
    q = Queue("default")
    job = q.enqueue(add_task, 1, 2, job_id="cancel-me")
    assert cancel_job("cancel-me") is True
    job.refresh()
    assert job.is_canceled

    new_job = requeue_job("cancel-me")
    assert new_job.is_queued


# ---------------------------------------------------------------------------
# 5. Queue inspection, enqueue_call, prepare_data, enqueue_many, registries
# ---------------------------------------------------------------------------


def test_queue_methods_and_registries(sa_backend):
    q = Queue("work")
    assert q.is_empty()
    assert len(q) == 0

    j1 = q.enqueue_call(add_task, args=(1, 2), job_id="j1")
    datas = [
        Queue.prepare_data(add_task, args=(3, 4), job_id="j2"),
        Queue.prepare_data(add_task, args=(5, 6), job_id="j3"),
    ]
    j2, j3 = q.enqueue_many(datas)

    assert q.count == 3
    assert len(q) == 3
    assert not q.is_empty()
    assert set(q.job_ids) == {"j1", "j2", "j3"}
    assert len(q.jobs) == 3
    assert q.fetch_job("j2").id == "j2"
    assert q.fetch_job("nonexistent") is None
    assert "j1" in q.ready_job_registry
    assert len(q.ready_job_registry) == 3

    # Drain with Worker.work(burst=True)
    w = SimpleWorker(["work"])
    assert w.work(burst=True) is True
    assert q.is_empty()
    assert set(q.finished_job_registry.get_job_ids()) == {"j1", "j2", "j3"}

    # Empty a fresh queue
    q.enqueue(add_task, 1, 1, job_id="to-empty")
    assert q.empty() == 1
    assert q.is_empty()


# ---------------------------------------------------------------------------
# 6. 5-arg failure callback via real Worker
# ---------------------------------------------------------------------------


def test_worker_invokes_5arg_failure_callback(sa_backend):
    q = Queue("default")
    q.enqueue(failing_task, job_id="fail-5arg", on_failure=Callback(rq_failure_cb_5arg))
    w = Worker([q])
    assert w.work(burst=True) is True
    assert len(CB_EVENTS) == 1
    kind, jid, exc_type, msg, has_tb = CB_EVENTS[0]
    assert kind == "failure5"
    assert jid == "fail-5arg"
    assert exc_type is ValueError
    assert msg == "boom-rq3"
    assert has_tb is True


# ---------------------------------------------------------------------------
# 7. enqueue_at naive datetime -> local time converted to UTC
# ---------------------------------------------------------------------------


def test_enqueue_at_naive_datetime_uses_local_time(sa_backend):
    q = Queue("sched")
    naive = datetime(2030, 6, 15, 12, 0, 0)
    expected_utc = naive.astimezone(UTC)
    job = q.enqueue_at(naive, add_task, 1, 2, job_id="naive-dt")
    assert job.is_scheduled
    assert "naive-dt" in q.scheduled_job_registry
    stored_at = job._qj.scheduled_at
    if stored_at.tzinfo is None:
        stored_at = stored_at.replace(tzinfo=UTC)
    assert stored_at == expected_utc


# ---------------------------------------------------------------------------
# 8. Repeat, unique, and @job decorator
# ---------------------------------------------------------------------------


def test_repeat_enqueues_extra_runs_eagerly(sa_backend):
    q = Queue("rep")
    first = q.enqueue(add_task, 1, 2, job_id="rep-1", repeat=Repeat(times=2, interval=30))
    assert first.id == "rep-1"
    all_jobs = sa_backend.get_jobs(queue_name="rep", limit=10)
    assert len(all_jobs) == 3  # initial + 2 repeats


def test_unique_deduplicates_by_job_id(sa_backend):
    q = Queue("uniq")
    j1 = q.enqueue(add_task, 1, 2, job_id="u1", unique=True)
    j2 = q.enqueue(add_task, 1, 2, job_id="u1", unique=True)
    assert j1.pk == j2.pk
    assert q.count == 1


def test_rq_decorators_job(sa_backend):
    from sqlery.compat.rq.decorators import job as rq_job

    @rq_job("decq", timeout="1m")
    def dec_task(a, b=1):
        return a + b

    j = dec_task.delay(2, b=3)
    assert j.origin == "decq"
    assert j.args == (2,)
    assert j.kwargs == {"b": 3}

    j2 = dec_task.enqueue(4, b=5)
    assert j2.origin == "decq"
