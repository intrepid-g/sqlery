"""One rule for a job whose process died before it reported an outcome (#98).

Every place that notices a crash asks :func:`crash_action`: the worker whose child died, the
zombie sweep (daemon and ``AsyncWorker``), ``run_jobs``, the stale-job clean-up and the daemon's
start-up. Jobs that Lambda or an HTTP trigger ran are found by the same sweeps.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

from sqlery.compat import JobFencingError
from sqlery.contract.zombie_sweep import crash_recovery_action

from .attempts import attempt_kwargs
from .liveness import _env_bool, resolve_crash_policy
from .retry import is_retry_pending, pending_reason, retry_budget_left

logger = logging.getLogger(__name__)

__all__ = ["crash_action", "create_retry", "recover_crashed", "retry_on_crash"]


def retry_on_crash() -> bool:
    """The setting: does ``max_retries`` cover crashes too? (env var > config > ``False``)"""
    from sqlery.compat import get_config

    env = _env_bool("SQLERY_RETRY_ON_CRASH")
    return env if env is not None else bool(get_config("RETRY_ON_CRASH", False))


def crash_action(job: Any, *, is_child_crash: bool, abandoned_attempts: int) -> str:
    """``'requeue'``, ``'retry'`` or ``'fail'`` for a crashed job (clause ZS-6).

    Args:
        job: Anything with ``task_path``, ``max_retries`` and ``retry_count``.
        is_child_crash: Only the job's child died; its worker noticed.
        abandoned_attempts: Earlier attempts of this job that ended in a crash.
    """
    acks_late, reject_on_worker_lost, max_requeues = resolve_crash_policy(
        getattr(job, "task_path", None)
    )
    return crash_recovery_action(
        acks_late=acks_late,
        reject_on_worker_lost=reject_on_worker_lost,
        is_child_crash=is_child_crash,
        abandoned_attempts=abandoned_attempts,
        max_crash_requeues=max_requeues,
        retry_on_crash=retry_on_crash(),
        has_retry_budget=retry_budget_left(job),
    )


def create_retry(backend: Any, job_id: Any) -> None:
    """Create the retry of a crashed job that was failed with the ``retry_pending`` marker.

    Never raises: ``recover_lost_retries`` finds the marker if this fails.
    """
    from .worker import JobExecutor

    try:
        job = backend.get_job_by_id(job_id)
        # Finished by somebody else meanwhile, so nothing to retry.
        if job is not None and job.status == "failed" and is_retry_pending(job.termination_reason):
            JobExecutor(backend=backend)._retry_job(job)
    except Exception as e:
        logger.error(f"Failed to create the retry of crashed job {job_id}: {e}")


def recover_crashed(
    backend: Any,
    job: Any,
    *,
    error: str,
    traceback: str = "",
    reason: str = "",
    attempt: Any = None,
    is_child_crash: bool = False,
    may_requeue: bool = True,
) -> str | None:
    """Requeue, retry or fail one crashed job; returns what was done.

    Args:
        reason: ``termination_reason`` of the failure.
        attempt: Handle of the attempt that crashed (default: the one ``job`` was claimed
            with). Only that attempt is ended, never a later one of another worker.
        may_requeue: False when sqlery itself killed the job for running too long: ``acks_late``
            is about lost workers and does not cover that.

    Returns:
        ``'requeue'``, ``'retry'``, ``'fail'``, or None if the attempt had ended already.
    """
    handle = attempt if attempt is not None else job
    if may_requeue:
        count = getattr(backend, "count_abandoned_attempts", None)
        action = crash_action(
            job,
            is_child_crash=is_child_crash,
            abandoned_attempts=count(job.id) if count is not None else 0,
        )
    else:
        action = "retry" if retry_on_crash() and retry_budget_left(job) else "fail"

    if action == "requeue" and hasattr(backend, "release_job"):
        released = backend.release_job(job.id, **attempt_kwargs(handle, backend.release_job))
        if released is False:
            logger.warning(f"Crashed job {job.id} was recovered already")
            return None
        logger.warning(f"Requeued job {job.id} after a crash: {error}")
        return action

    retry = action == "retry"
    kwargs = attempt_kwargs(handle, backend.mark_job_failed)
    if "termination_reason" in inspect.signature(backend.mark_job_failed).parameters:
        kwargs["termination_reason"] = pending_reason(reason) if retry else reason
    try:
        backend.mark_job_failed(job.id, error=error, traceback=traceback, **kwargs)
    except JobFencingError:
        logger.warning(f"Crashed job {job.id} was recovered already")
        return None
    if retry:
        create_retry(backend, job.id)
    return action
