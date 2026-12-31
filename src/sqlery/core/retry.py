"""Celery-style retry policy: ``autoretry_for``, ``Retry`` / ``self.retry()``, ``bind=True``.

Policy is declared on the task function (``@job(autoretry_for=..., retry_backoff_max=...,
retry_jitter=..., bind=True)``) and read by the executors when a job fails, so it applies
uniformly to ``enqueue`` / ``delay`` / ``apply_async`` / scheduled runs with no extra storage.
Jobs whose task declares none of these behave exactly as before.
"""

from __future__ import annotations

import logging
import random
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "RETRY_PENDING",
    "pending_reason",
    "settled_reason",
    "is_retry_pending",
    "retry_budget_left",
    "Retry",
    "TaskContext",
    "RetryPolicy",
    "get_retry_policy",
    "policy_allows_retry",
    "retry_countdown",
    "retry_job_fields",
    "shape_retry_delay",
    "webhook_fields",
]


# A job that failed and WILL be retried is failed with this ``termination_reason`` (optionally
# ``retry_pending:<original reason>``). The failure write and the retry's creation are two
# separate writes; if the worker dies between them, this marker is what lets the sweeper find the
# job and create the retry it was owed (see ``recover_lost_retries``). It is cleared when the retry
# exists. No schema change: it lives in the existing ``termination_reason`` column.
from ..contract.retry_policy import (
    RETRY_PENDING_PREFIX,
    has_retry_budget,
    retry_delay_seconds,
    retry_is_pending,
)

RETRY_PENDING = RETRY_PENDING_PREFIX


def pending_reason(reason: str = "") -> str:
    """``termination_reason`` to store when failing a job that will be retried."""
    return RETRY_PENDING + (f":{reason}" if reason else "")


def settled_reason(reason: str) -> str:
    """The original reason once the retry exists (``retry_pending:timeout`` -> ``timeout``)."""
    if reason == RETRY_PENDING:
        return ""
    if reason.startswith(RETRY_PENDING + ":"):
        return reason[len(RETRY_PENDING) + 1:]
    return reason


def is_retry_pending(reason: str | None) -> bool:
    return retry_is_pending(reason)


def retry_budget_left(job: Any) -> bool:
    """True if ``max_retries`` allows another attempt (ignores the exception policy)."""
    max_retries = getattr(job, "max_retries", 0) or 0
    retry_count = getattr(job, "retry_count", 0) or 0
    return has_retry_budget(retry_count, max_retries)


class Retry(Exception):
    """Ask the executor to retry the current job (Celery's ``Retry``).

    Raise it from a task, or call ``self.retry(...)`` on a ``bind=True`` task. It still
    honours ``max_retries``: with no retries left the job fails (carrying ``exc``'s message).

    Args:
        exc: Underlying exception that caused the retry (its message is recorded).
        countdown: Seconds to wait before the next attempt (overrides the backoff).
        message: Text used when ``exc`` is not given.
    """

    def __init__(
        self,
        exc: BaseException | None = None,
        countdown: float | None = None,
        message: str | None = None,
    ):
        self.exc = exc
        self.countdown = countdown
        text = message or (f"{type(exc).__name__}: {exc}" if exc is not None else "Retry requested")
        super().__init__(text)


@dataclass
class TaskContext:
    """What a ``bind=True`` task receives as its first argument (Celery's ``self``)."""

    id: Any = None
    task_path: str = ""
    retries: int = 0
    max_retries: int = 0
    queue: str = ""
    meta: dict = field(default_factory=dict)

    @classmethod
    def from_job(cls, job: Any) -> "TaskContext":
        return cls(
            id=getattr(job, "id", None),
            task_path=getattr(job, "task_path", "") or "",
            retries=getattr(job, "retry_count", 0) or 0,
            max_retries=getattr(job, "max_retries", 0) or 0,
            queue=getattr(job, "queue_name", "") or "",
            meta=getattr(job, "meta", None) or {},
        )

    @property
    def request(self) -> "TaskContext":
        """Celery-compatible alias: ``self.request.retries`` works."""
        return self

    def retry(
        self,
        exc: BaseException | None = None,
        countdown: float | None = None,
        message: str | None = None,
    ):
        """Raise :class:`Retry`. Never returns."""
        raise Retry(exc=exc, countdown=countdown, message=message)


@dataclass(frozen=True)
class RetryPolicy:
    autoretry_for: tuple[type, ...] | None = None  # None = retry on any exception (legacy)
    backoff_max: float | None = None
    jitter: bool | None = None  # None = fall back to the RETRY_JITTER config


def get_retry_policy(task_func: Any) -> RetryPolicy:
    """Read the policy declared on a task function (``@job(...)`` attributes)."""
    af = getattr(task_func, "autoretry_for", None)
    return RetryPolicy(
        autoretry_for=tuple(af) if af else None,
        backoff_max=getattr(task_func, "retry_backoff_max", None),
        jitter=getattr(task_func, "retry_jitter", None),
    )


def _global_jitter() -> bool:
    try:
        from sqlery.compat import get_config

        return bool(get_config("RETRY_JITTER", False))
    except Exception:
        return False


def _load_task(job: Any):
    try:
        from .utils import import_task

        return import_task(job.task_path)
    except Exception:
        return None


def policy_allows_retry(job: Any, exc: BaseException | None) -> bool:
    """Whether the *exception* permits a retry (``max_retries`` is checked separately).

    - explicit :class:`Retry` -> always yes
    - task declares ``autoretry_for`` -> only for matching exceptions
    - otherwise -> yes (legacy behaviour: any failure retries while attempts remain)
    """
    if isinstance(exc, Retry):
        return True
    task = _load_task(job)
    if task is None:
        return True
    policy = get_retry_policy(task)
    if policy.autoretry_for is None:
        return True
    return exc is not None and isinstance(exc, policy.autoretry_for)


def retry_countdown(exc: BaseException | None) -> float | None:
    """Explicit delay requested via ``Retry(countdown=...)``, if any."""
    return exc.countdown if isinstance(exc, Retry) else None


def shape_retry_delay(delay: float, job: Any, *, countdown: float | None = None) -> float:
    """Apply per-task ``retry_backoff_max`` / ``retry_jitter`` (explicit countdown wins)."""
    if countdown is not None:
        return float(countdown)
    task = _load_task(job)
    policy = get_retry_policy(task) if task is not None else RetryPolicy()
    if policy.backoff_max:
        delay = min(delay, float(policy.backoff_max))
    if policy.jitter and not _global_jitter():
        delay = random.uniform(0, delay)  # (global RETRY_JITTER already jittered upstream)
    return delay


def webhook_fields(job: Any) -> dict[str, Any]:
    """The job's webhook settings, for its retry (Django jobs only; standalone has none)."""
    names = ("webhook_url", "webhook_events", "webhook_max_retries")
    return {name: getattr(job, name) for name in names if hasattr(job, name)}


def retry_job_fields(failed_job: Any) -> tuple[dict[str, Any], float]:
    """Job-spec columns for the retry row of ``failed_job``, plus its delay in seconds.

    Mirrors ``JobExecutor._retry_job`` for backends that insert the row themselves (the async
    backends): ``job_name`` becomes ``<name>:retry:<n>``, and TTLs, dependencies, tags, meta,
    retry intervals and callbacks carry over. Excludes ``status`` and ``scheduled_at``.
    """
    retry_count = getattr(failed_job, "retry_count", None) or 0
    backoff = float(getattr(failed_job, "retry_backoff", None) or 1.0)
    intervals = getattr(failed_job, "retry_intervals", None)
    if intervals:
        delay = float(intervals[min(retry_count, len(intervals) - 1)])
    else:
        delay = retry_delay_seconds(retry_count, backoff)

    original_name = getattr(failed_job, "job_name", None)
    retry_name = None
    if original_name:
        # Strip every ":retry:N" segment (may sit mid-name), then append the next one.
        base_name = re.sub(r":retry:\d+", "", original_name)
        retry_name = f"{base_name}:retry:{retry_count + 1}"

    kwargs = failed_job.kwargs
    fields = {
        "task_path": failed_job.task_path,
        "kwargs": dict(kwargs) if isinstance(kwargs, dict) else {},
        "queue_name": getattr(failed_job, "queue_name", "default"),
        "priority": getattr(failed_job, "priority", 0) or 0,
        "parent_job_id": failed_job.id,
        "retry_count": retry_count + 1,
        "max_retries": getattr(failed_job, "max_retries", 0) or 0,
        "retry_backoff": backoff,
        "allow_parallel": bool(getattr(failed_job, "allow_parallel", False)),
        "timeout_seconds": getattr(failed_job, "timeout_seconds", None),
        "job_name": retry_name,
        "retry_intervals": intervals,
        "dependencies": list(getattr(failed_job, "dependencies", None) or []),
        "tags": list(getattr(failed_job, "tags", None) or []),
        "meta": getattr(failed_job, "meta", None),
        "on_success_path": getattr(failed_job, "on_success_path", "") or "",
        "on_failure_path": getattr(failed_job, "on_failure_path", "") or "",
        "result_ttl": getattr(failed_job, "result_ttl", None),
        "failure_ttl": getattr(failed_job, "failure_ttl", None),
        # Old: these were lost (#85)
        "ttl": getattr(failed_job, "ttl", None),
        "scheduled_task_id": getattr(failed_job, "scheduled_task_id", None),
        **webhook_fields(failed_job),
    }
    return fields, delay
