"""Sqlery - Job queue + cron scheduling for Python.

A lightweight, database-backed job queue with support for PostgreSQL and SQLite.

This is a monorepo containing:
- Core standalone package (future: pip install sqlery)
- Django integration (future: pip install django-sqlery)

For Django projects:
    # In settings.py INSTALLED_APPS
    'sqlery.django_sqlery',

    # In your tasks
    from sqlery.django_sqlery.decorators import job
    from sqlery.django_sqlery.models import QueuedJob

For standalone projects (FastAPI, Flask, etc.):
    from sqlery.compat import initialize, get_backend
    from sqlery.core import Queue, Worker
"""

# Old: __version__ = "0.22.1"  — drifted from pyproject.toml; version now has a single source of truth.
# Single source of truth: pyproject.toml [project].version. Read it from installed package metadata
# so there is exactly one place to bump. Fallback to "0.0.0+unknown" when running from a source tree
# that has not been installed (no dist metadata available).
from importlib.metadata import PackageNotFoundError, version as _pkg_version

try:
    __version__ = _pkg_version("sqlery")
except PackageNotFoundError:
    __version__ = "0.0.0+unknown"

# Re-exports for backward compatibility
from .core.job_queue import (
    Queue,
    enqueue,
    enqueue_at,
    get_queue,
    claim_job,
    get_queue_stats,
    cancel_job,
    retry_failed_jobs,
)
from .core.canvas import chain, chord, group
from .core.cache import (
    compute_cache_key,
    get_cached_result,
    invalidate_cache,
    set_cached_result,
)
from .core.checkpoint import checkpoint, get_checkpoint
from .core.result import AsyncResult, revoke
from .core.tag_limits import (
    delete_tag_concurrency_limit,
    get_tag_concurrency_limits,
    set_tag_concurrency_limit,
)
from .core.worker import JobExecutor, WorkerProcess
from .solar import SolarSchedule, solar_spec

# Alias WorkerProcess as Worker for backward compatibility
Worker = WorkerProcess

# Try to import Django-specific decorators (may fail in non-Django mode)
try:
    from .django_sqlery.decorators import job, async_job
except ImportError:
    # Not in Django mode - decorators not available
    pass

# Try to import AsyncQueue (may not be available in all modes)
try:
    # from .async_worker import AsyncQueue  # Wrong module — AsyncQueue lives in async_queue.py
    from .async_queue import AsyncQueue
except ImportError:
    pass

# django-tasks-scheduler compatibility layer available as:
#   from sqlery.compat.scheduler import Task, TaskType, ...
# Not imported here to avoid circular imports during Django app loading.

# RQ compatibility layer available as:
#   from sqlery.compat.rq import Queue, get_queue, Retry, get_current_job, ...
# Not imported here to avoid circular imports during Django app loading.

__all__ = [
    "__version__",
    "Queue",
    "AsyncResult",
    "revoke",
    "chain",
    "group",
    "chord",
    "Worker",
    "WorkerProcess",
    "JobExecutor",
    "enqueue",
    "enqueue_at",
    "get_queue",
    "claim_job",
    "get_queue_stats",
    "cancel_job",
    "retry_failed_jobs",
    "SolarSchedule",
    "solar_spec",
]
