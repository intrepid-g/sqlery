"""Framework-agnostic data structures for daemon liveness checks.

The daemon's zombie-detection logic operates on plain structured records so it
can run identically against either integration backend (Django ORM or
SQLAlchemy/SQLModel). Each backend builds these records from its own models;
the decision logic in ``daemon._fail_zombie_running_jobs`` never touches an ORM.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlery.contract.config import misconfiguration
from sqlery.contract.dead_worker_reaper import probe_found_process

logger = logging.getLogger(__name__)


@dataclass
class RunningJobLiveness:
    """A snapshot of a single ``status='running'`` job plus its worker.

    All datetimes are timezone-aware UTC. When the job has no worker assigned,
    ``has_worker`` is False and every ``worker_*`` field is None.

    Attributes:
        job_id: Primary key of the running job.
        started_at: When the job began executing (tz-aware UTC) or None.
        worker_pid: OS PID recorded on the job, or None.
        worker_node_id: node_id of the assigned worker, or None.
        worker_status: Assigned worker's status (idle/busy/dead), or None.
        worker_current_job_id: Job id the worker currently claims, or None.
        worker_last_heartbeat: Worker's last heartbeat (tz-aware UTC) or None.
        worker_friendly_name: Human-friendly worker name for logging, or None.
        has_worker: True if a worker row is assigned to this job.
        attempt: AttemptHandle of the open attempt that was looked at: recovery acts on this
            one only, never on a later attempt of the same job (#85).
    """

    job_id: int
    started_at: datetime | None
    worker_pid: int | None
    worker_node_id: str | None
    worker_status: str | None
    worker_current_job_id: int | None
    worker_last_heartbeat: datetime | None
    worker_friendly_name: str | None
    has_worker: bool
    task_path: str | None = None
    abandoned_attempts: int = 0
    attempt: Any = None
    max_retries: int = 0
    retry_count: int = 0


def _env_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    return raw.strip().lower() in ("true", "1", "yes")


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def resolve_crash_policy(task_path: str | None = None) -> tuple[bool, bool, int]:
    """Resolve ``(acks_late, reject_on_worker_lost, max_crash_requeues)`` for a task.

    Precedence: task decorator ``@job(...)`` > ``SQLERY_*`` env var > global config > default
    (``False``, ``False``, ``3``). Unimportable tasks fall back to global defaults.
    """
    from sqlery.compat import get_config
    from sqlery.contract.zombie_sweep import DEFAULT_MAX_CRASH_REQUEUES

    env_acks = _env_bool("SQLERY_TASK_ACKS_LATE")
    env_reject = _env_bool("SQLERY_TASK_REJECT_ON_WORKER_LOST")
    env_cap = _env_int("SQLERY_MAX_CRASH_REQUEUES")

    acks_late = (
        env_acks if env_acks is not None else bool(get_config("TASK_ACKS_LATE", False))
    )
    reject_on_worker_lost = (
        env_reject
        if env_reject is not None
        else bool(get_config("TASK_REJECT_ON_WORKER_LOST", False))
    )
    raw_cap = (
        env_cap
        if env_cap is not None
        else get_config("MAX_CRASH_REQUEUES", DEFAULT_MAX_CRASH_REQUEUES)
    )
    max_crash_requeues = (
        DEFAULT_MAX_CRASH_REQUEUES if raw_cap is None else max(0, int(raw_cap))
    )

    if task_path:
        try:
            from .utils import import_task

            task_func = import_task(task_path)
        except Exception:
            task_func = None
        if task_func is not None:
            t_acks = getattr(task_func, "acks_late", None)
            if t_acks is not None:
                acks_late = bool(t_acks)
            t_reject = getattr(task_func, "reject_on_worker_lost", None)
            if t_reject is not None:
                reject_on_worker_lost = bool(t_reject)
            t_cap = getattr(task_func, "max_crash_requeues", None)
            if t_cap is not None:
                max_crash_requeues = max(0, int(t_cap))

    return acks_late, reject_on_worker_lost, max_crash_requeues


def check_liveness_config(heartbeat_interval: float, alive_timeout: float) -> None:
    """Edge: warn once at startup when the heartbeat cannot keep a worker alive (CFG-1).

    A warning, not an error: a deploy that runs today must keep running.
    """
    problem = misconfiguration(heartbeat_interval, alive_timeout)
    if problem:
        logger.warning(problem)


def pid_exists(pid: int) -> bool:
    """Edge: probe a PID with signal 0 and let clause DWR-3 read the outcome."""
    try:
        os.kill(pid, 0)
    except OSError as e:
        return probe_found_process(e)
    return True
