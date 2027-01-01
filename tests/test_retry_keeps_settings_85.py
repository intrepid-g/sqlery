"""#85: a retry keeps the job's ttl, its scheduled task and (Django) its webhook settings."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from sqlery.core.claiming import expire_ttl_jobs
from sqlery.core.retry import retry_job_fields
from sqlery.core.worker import JobExecutor
from tests.test_attempt_fencing_138 import DjangoMode, mode  # noqa: F401

WEBHOOK = {
    "webhook_url": "https://hooks.example.com/x",
    "webhook_events": ["success"],  # nothing is sent for the failure
    "webhook_max_retries": 7,
}


def fails():
    raise ValueError("nope")


def _spec(mode):  # noqa: F811
    task = mode.backend.create_scheduled_task(
        name="nightly", task_path="operator.add", cron_expression="0 3 * * *",
        queue_name="default", priority=0,
    )
    webhook = WEBHOOK if isinstance(mode, DjangoMode) else {}
    return {"ttl": 60, "scheduled_task_id": task.id, **webhook}


def _values(job, spec):
    return {name: getattr(job, name) for name in spec}


def test_the_worker_carries_them_over(mode):  # noqa: F811
    spec = _spec(mode)
    job = mode.new_job(task_path=f"{__name__}.fails", kwargs={}, max_retries=1, **spec)
    JobExecutor(backend=mode.backend).execute_job(mode.claim())
    assert _values(mode.backend.get_latest_retry(job.id), spec) == spec


def test_the_async_backends_carry_them_over(mode):  # noqa: F811
    spec = _spec(mode)
    job = mode.new_job(max_retries=1, **spec)
    fields, _delay = retry_job_fields(mode.job(job.id))
    assert {name: fields[name] for name in spec} == spec
    assert ("webhook_url" in fields) == isinstance(mode, DjangoMode)


@pytest.mark.django_db(transaction=True)
def test_run_jobs_carries_them_over():
    from sqlery.django_sqlery.backend import DjangoBackend
    from sqlery.django_sqlery.models import QueuedJob
    from sqlery.executor import TaskExecutor

    spec = _spec(DjangoMode(DjangoBackend()))
    job = QueuedJob.objects.create(task_path=f"{__name__}.fails", max_retries=1, **spec)
    TaskExecutor().execute_job(job)
    assert _values(QueuedJob.objects.get(parent_job_id=job.id), spec) == spec


def test_a_ttl_counts_from_the_time_the_job_is_due(mode):  # noqa: F811
    """Else a retry whose backoff is longer than its ttl would never run."""
    from sqlery.core.claiming import ttl_passed

    now = datetime.now(timezone.utc)
    waits = mode.new_job(ttl=60, scheduled_at=now + timedelta(hours=1))
    late = mode.new_job(ttl=60, scheduled_at=now - timedelta(hours=1))
    stored = mode.job(waits.id)
    due = now + timedelta(hours=1)
    assert not ttl_passed(stored, due + timedelta(seconds=59))
    assert ttl_passed(stored, due + timedelta(seconds=61))
    assert expire_ttl_jobs(mode.backend) == 0
    assert (mode.job(waits.id).status, mode.job(late.id).status) == ("queued", "queued")
