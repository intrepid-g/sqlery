"""RQ-compatible ``rq.cron``: ``CronScheduler``, ``CronJob``, ``register``, ``create_cron``.

As in RQ, the scheduler is a process of its own that keeps its jobs in memory and enqueues the
due ones, here through :class:`sqlery.compat.rq.Queue`. Nothing is written to the
``ScheduledTask`` table; for schedules that survive a restart, and that several hosts can run
without enqueueing twice, use sqlery's own ``ScheduledTask`` instead.

What RQ keeps in Redis for monitoring (``fetch``, ``all``, ``get_job_ids``) has no counterpart
and raises :class:`~sqlery.compat.noop.CompatNotSupportedError`.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import signal
import socket
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlery.compat.noop import unsupported
from sqlery.crontab import next_cron_occurrence

from .job import Job
from .queue import Queue

logger = logging.getLogger(__name__)

_MONITORING = "Read the jobs from sqlery's dashboard or the job tables instead."
_MAX_SLEEP_SECONDS = 60


def now() -> datetime:
    """Current time, UTC-aware."""
    return datetime.now(UTC)


class CronJob:
    """A function to enqueue every ``interval`` seconds or on a ``cron`` expression (UTC)."""

    def __init__(
        self,
        queue_name: str,
        func: Callable | None = None,
        func_name: str | None = None,
        args: tuple | None = None,
        kwargs: dict | None = None,
        interval: int | None = None,
        cron: str | None = None,
        job_timeout: int | None = None,
        result_ttl: int = 500,
        ttl: int | None = None,
        failure_ttl: int | None = None,
        meta: dict | None = None,
        webhooks: Sequence[Any] | None = None,
        name: str = "",
    ):
        if interval and cron:
            raise ValueError("Cannot specify both interval and cron parameters")
        if not interval and not cron:
            raise ValueError("Must specify either interval or cron parameter")
        if not func and not func_name:
            raise ValueError("Either func or func_name must be provided")
        self.func = func or None
        self.func_name = f"{func.__module__}.{func.__name__}" if func else func_name
        self.name = name or self.func_name
        self.args = args or ()
        self.kwargs = kwargs or {}
        self.interval = interval
        self.cron = cron
        self.queue_name = queue_name
        self.latest_enqueue_time: datetime | None = None
        self.next_enqueue_time = next_cron_occurrence(cron, now()) if cron else None
        options = {
            "job_timeout": job_timeout,
            "result_ttl": result_ttl,
            "ttl": ttl,
            "failure_ttl": failure_ttl,
            "meta": meta,
            "webhooks": list(webhooks) if webhooks else None,
        }
        self.job_options = {k: v for k, v in options.items() if v is not None}

    def enqueue(self, connection: Any = None) -> Job:
        """Enqueue this job now."""
        if not self.func:
            raise ValueError("CronJob has no function to enqueue.")
        job = Queue(self.queue_name, connection=connection).enqueue(
            self.func, args=self.args, kwargs=self.kwargs, **self.job_options
        )
        logger.info(f"Enqueued job {self.func_name} to queue {self.queue_name}")
        return job

    def get_next_enqueue_time(self) -> datetime:
        """Next run, from the cron expression or the interval since the last run."""
        if self.cron:
            return next_cron_occurrence(self.cron, self.latest_enqueue_time or now())
        if self.latest_enqueue_time:
            return self.latest_enqueue_time + timedelta(seconds=self.interval)
        return datetime.max.replace(tzinfo=UTC)

    def should_run(self) -> bool:
        """Whether the job is due. An interval job that never ran is due at once, as in RQ."""
        if not self.latest_enqueue_time and not self.cron:
            return True
        return bool(self.next_enqueue_time) and now() >= self.next_enqueue_time

    def set_enqueue_time(self, time: datetime) -> None:
        """Record a run at ``time`` and compute the next one."""
        self.latest_enqueue_time = time
        self.next_enqueue_time = self.get_next_enqueue_time()

    def get_job_ids(self, connection: Any = None, start: int = 0, end: int = -1) -> list[str]:
        raise unsupported("CronJob.get_job_ids", _MONITORING)


class CronScheduler:
    """Enqueues registered jobs when they are due. ``connection`` is ignored."""

    def __init__(
        self, connection: Any = None, logging_level: str | int = logging.INFO, name: str = ""
    ):
        self.connection = connection
        self._cron_jobs: list[CronJob] = []
        self.hostname = socket.gethostname()
        self.pid = os.getpid()
        self.name = name or f"{self.hostname}:{self.pid}:{uuid.uuid4().hex[:6]}"
        self.config_file = ""
        self.created_at = now()
        self.log = logger
        self._stop = False

    def register(
        self,
        func: Callable,
        queue_name: str,
        args: tuple | None = None,
        kwargs: dict | None = None,
        interval: int | None = None,
        cron: str | None = None,
        **options: Any,
    ) -> CronJob:
        """Register a function to run at an ``interval`` (seconds) or on a ``cron`` expression."""
        job = CronJob(
            queue_name, func, args=args, kwargs=kwargs, interval=interval, cron=cron, **options
        )
        self._cron_jobs.append(job)
        return job

    def get_jobs(self) -> list[CronJob]:
        """All registered cron jobs."""
        return self._cron_jobs

    def enqueue_jobs(self) -> list[CronJob]:
        """Enqueue every due job and return those cron jobs."""
        enqueue_time = now()
        due = [job for job in self._cron_jobs if job.should_run()]
        for job in due:
            job.enqueue(self.connection)
            job.set_enqueue_time(enqueue_time)
        return due

    def calculate_sleep_interval(self) -> float:
        """Seconds until the next job is due, at most 60."""
        times = [job.next_enqueue_time for job in self._cron_jobs if job.next_enqueue_time]
        if not times:
            return _MAX_SLEEP_SECONDS
        return min(max((min(times) - now()).total_seconds(), 0), _MAX_SLEEP_SECONDS)

    def _request_stop(self, signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    def start(self) -> None:
        """Run until SIGINT or SIGTERM."""
        signal.signal(signal.SIGINT, self._request_stop)
        signal.signal(signal.SIGTERM, self._request_stop)
        self.log.info(f"CronScheduler {self.name}: starting...")
        try:
            while True:
                self.enqueue_jobs()
                time.sleep(self.calculate_sleep_interval())
        except KeyboardInterrupt:
            self.log.info(f"CronScheduler {self.name}: stopped")

    def load_config_from_file(self, config_path: str) -> None:
        """Import a config (dotted path, or a ``.py`` path) and take the jobs it ``register``s."""
        self.config_file = config_path
        _job_data_registry.clear()
        try:
            if os.path.isabs(config_path):
                name = f"rq_cron_config_{os.path.basename(config_path).replace('.', '_')}"
                spec = importlib.util.spec_from_file_location(name, config_path)
                if spec is None or spec.loader is None:
                    raise ImportError("not a Python file")
                module = importlib.util.module_from_spec(spec)
                sys.modules[name] = module
                spec.loader.exec_module(module)
            else:
                name = config_path.removesuffix(".py").replace(os.path.sep, ".")
                if name in sys.modules:
                    importlib.reload(sys.modules[name])
                else:
                    importlib.import_module(name)
        except Exception as e:
            raise ImportError(f"Failed to load cron configuration '{config_path}': {e}") from e
        self._take_registered()

    def _take_registered(self) -> None:
        definitions = _job_data_registry[:]
        _job_data_registry.clear()
        for data in definitions:
            self.register(**data)

    @classmethod
    def fetch(cls, name: str, connection: Any = None) -> CronScheduler:
        raise unsupported("CronScheduler.fetch", _MONITORING)

    @classmethod
    def all(cls, connection: Any = None, cleanup: bool = True) -> list[CronScheduler]:
        raise unsupported("CronScheduler.all", _MONITORING)


_job_data_registry: list[dict] = []


def register(
    func: Callable,
    queue_name: str,
    args: tuple | None = None,
    kwargs: dict | None = None,
    interval: int | None = None,
    cron: str | None = None,
    **options: Any,
) -> dict:
    """Register a job from a config module, for ``load_config_from_file`` or ``create_cron``."""
    data = dict(
        func=func,
        queue_name=queue_name,
        args=args,
        kwargs=kwargs,
        interval=interval,
        cron=cron,
        **options,
    )
    _job_data_registry.append(data)
    return data


def create_cron(connection: Any = None) -> CronScheduler:
    """A :class:`CronScheduler` with every job registered so far."""
    scheduler = CronScheduler(connection=connection)
    scheduler._take_registered()
    return scheduler


__all__ = ["CronJob", "CronScheduler", "create_cron", "register"]
