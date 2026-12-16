"""Compatibility layer for RQ (Redis Queue) 1.x / 2.x / 3.x.

Permanent first-class feature — drop-in replacement for RQ. Change only imports
to migrate from RQ to SQLery:

    # Before (RQ)
    from rq import Queue, Retry, Worker, Callback, RateLimit, Repeat, Webhook
    from rq.job import Job, Dependency, JobStatus
    from rq.registry import FailedJobRegistry
    from rq.decorators import job

    # After (SQLery)
    from sqlery.compat.rq import Queue, Retry, Worker, Callback, RateLimit, Repeat, Webhook
    from sqlery.compat.rq.job import Job, Dependency, JobStatus
    from sqlery.compat.rq.registry import FailedJobRegistry
    from sqlery.compat.rq.decorators import job
"""

from __future__ import annotations

import logging
import random
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlery.compat import get_backend, is_django_mode
from sqlery.core.utils import import_task

from .callbacks import Callback
from .decorators import job
from .exceptions import (
    DequeueTimeout,
    DeserializationError,
    DuplicateJobError,
    InvalidJobDependency,
    InvalidJobOperation,
    NoSuchJobError,
    TimeoutFormatError,
)
from .job import (
    Dependency,
    Job,
    JobStatus,
    Retry,
    cancel_job,
    get_current_job,
    requeue_job,
)
from .queue import EnqueueData, Queue, get_queue
from .rate_limit import RateLimit
from .registry import (
    BaseRegistry,
    CanceledJobRegistry,
    DeferredJobRegistry,
    FailedJobRegistry,
    FinishedJobRegistry,
    ReadyJobRegistry,
    ScheduledJobRegistry,
    StartedJobRegistry,
)
from .repeat import Repeat
from .webhook import Webhook
from .worker import SimpleWorker, SpawnWorker, Worker

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Module-level utility functions (replacing utils/rq.py)
# ---------------------------------------------------------------------------


def get_job_registry_summary(queue_name: str) -> dict[str, list[int]]:
    """Return job IDs grouped by status for the given queue.

    Drop-in for RQ's StartedJobRegistry / FinishedJobRegistry enumeration.
    """
    summary: dict[str, list[int]] = {
        "started": [],
        "finished": [],
        "failed": [],
        "scheduled": [],
        "queued": [],
    }

    if is_django_mode():
        from sqlery.django_sqlery.models import JobAll

        qs = JobAll.objects.filter(queue_name=queue_name).values("id", "status", "scheduled_at")
        for row in qs:
            status = row["status"]
            pk = row["id"]
            if status == "running":
                summary["started"].append(pk)
            elif status == "success":
                summary["finished"].append(pk)
            elif status == "failed":
                summary["failed"].append(pk)
            elif status == "queued" and row.get("scheduled_at"):
                summary["scheduled"].append(pk)
            else:
                summary["queued"].append(pk)
    else:
        jobs = get_backend().get_jobs(queue_name=queue_name, limit=100000)
        for job_obj in jobs:
            status = job_obj.status
            pk = job_obj.id
            if status == "running":
                summary["started"].append(pk)
            elif status == "success":
                summary["finished"].append(pk)
            elif status == "failed":
                summary["failed"].append(pk)
            elif status == "queued" and getattr(job_obj, "scheduled_at", None):
                summary["scheduled"].append(pk)
            else:
                summary["queued"].append(pk)

    return summary


def clear_failed_jobs(queue_name: str) -> int:
    """Delete all failed jobs in the given queue."""
    if is_django_mode():
        from sqlery.django_sqlery.cleanup import _delete_history
        from sqlery.django_sqlery.models import JobHistory

        return _delete_history(JobHistory.objects.filter(queue_name=queue_name, status="failed"))
    result = get_backend().cleanup_jobs(status="failed", queue_name=queue_name)
    return result.get("deleted", 0)


def delete_other_jobs_by_same_meta_tag(current_job_id: int, meta_tag: str) -> int:
    """Cancel all non-running jobs sharing the same meta['tag'] value."""
    cancelled = 0

    if is_django_mode():
        from sqlery.django_sqlery.models import QueuedJob

        candidates = QueuedJob.objects.filter(status="queued").exclude(id=current_job_id)
        for job_obj in candidates:
            if (job_obj.meta or {}).get("tag") == meta_tag:
                if get_backend().cancel_job(job_obj.id):
                    cancelled += 1
    else:
        backend = get_backend()
        jobs = backend.get_jobs(status="queued", limit=10000)
        for job_obj in jobs:
            if job_obj.id == current_job_id:
                continue
            if (getattr(job_obj, "meta", None) or {}).get("tag") == meta_tag:
                backend.cancel_job(job_obj.id)
                cancelled += 1

    return cancelled


def is_final_retry(job: Any) -> bool:
    """Return True if this is the last retry attempt for the given job."""
    return job.retry_count >= job.max_retries


def get_queue_wait_time(queue_name: str) -> int:
    """Return seconds since the oldest queued job was enqueued (0 if empty)."""
    if is_django_mode():
        from sqlery.django_sqlery.models import QueuedJob

        oldest = (
            QueuedJob.objects.filter(queue_name=queue_name, status="queued")
            .order_by("created_at")
            .values("created_at")
            .first()
        )
        if oldest is None:
            return 0
        delta = datetime.now(UTC) - oldest["created_at"]
        return max(0, int(delta.total_seconds()))

    jobs = get_backend().get_jobs(status="queued", queue_name=queue_name, limit=1)
    if not jobs:
        return 0
    created_at = getattr(jobs[0], "created_at", None)
    if created_at is None:
        return 0
    delta = datetime.now(UTC) - created_at
    return max(0, int(delta.total_seconds()))


def requeue_if_jobs_pending(
    current_job: Any,
    min_delay: int = 5,
    max_delay: int = 20,
    **override_kwargs: Any,
) -> bool:
    """Re-enqueue the current job with a random delay if the queue is busy."""
    if is_django_mode():
        from sqlery.django_sqlery.models import QueuedJob

        pending_count = (
            QueuedJob.objects.filter(
                queue_name=current_job.queue_name,
                status="queued",
            )
            .exclude(pk=current_job.pk)
            .count()
        )
    else:
        pending_count = get_backend().count_jobs(
            status="queued", queue_name=current_job.queue_name
        )
        if pending_count > 0:
            pending_count -= 1

    if pending_count == 0:
        return False

    delay_seconds = random.randint(min_delay, max_delay)
    func = import_task(current_job.task_path)

    enqueue_kwargs: dict[str, Any] = {
        "max_retries": current_job.max_retries,
        "retry_backoff": current_job.retry_backoff,
        "priority": current_job.priority,
    }
    if current_job.job_name:
        enqueue_kwargs["job_name"] = current_job.job_name
    if current_job.meta:
        enqueue_kwargs["meta"] = current_job.meta
    enqueue_kwargs.update(override_kwargs)

    task_kwargs = dict(current_job.kwargs or {})

    q = Queue(current_job.queue_name)
    q.enqueue_in(timedelta(seconds=delay_seconds), func, **task_kwargs, **enqueue_kwargs)
    return True


__all__ = [
    # Core RQ types & functions
    "Callback",
    "Dependency",
    "EnqueueData",
    "Job",
    "JobStatus",
    "Queue",
    "RateLimit",
    "Repeat",
    "Retry",
    "SimpleWorker",
    "SpawnWorker",
    "Webhook",
    "Worker",
    "cancel_job",
    "get_current_job",
    "get_queue",
    "job",
    "requeue_job",
    # Exceptions
    "DequeueTimeout",
    "DeserializationError",
    "DuplicateJobError",
    "InvalidJobDependency",
    "InvalidJobOperation",
    "NoSuchJobError",
    "TimeoutFormatError",
    # Registries
    "BaseRegistry",
    "CanceledJobRegistry",
    "DeferredJobRegistry",
    "FailedJobRegistry",
    "FinishedJobRegistry",
    "ReadyJobRegistry",
    "ScheduledJobRegistry",
    "StartedJobRegistry",
    # Legacy utility functions
    "clear_failed_jobs",
    "delete_other_jobs_by_same_meta_tag",
    "get_job_registry_summary",
    "get_queue_wait_time",
    "is_final_retry",
    "requeue_if_jobs_pending",
]
