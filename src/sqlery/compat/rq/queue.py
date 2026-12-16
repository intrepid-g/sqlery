"""RQ 3.x-compatible Queue class, EnqueueData, and get_queue helper."""

from __future__ import annotations

import logging
import traceback as tb_mod
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Iterable

from sqlery.core.utils import import_task

from ._helpers import (
    _get_backend,
    _is_django_mode,
    _normalize_when_local_to_utc,
    _parse_timeout,
    _resolve_task_path,
)
from .callbacks import Callback
from .exceptions import NoSuchJobError
from .job import Dependency, Job, JobStatus, Retry
from .rate_limit import RateLimit
from .registry import (
    CanceledJobRegistry,
    DeferredJobRegistry,
    FailedJobRegistry,
    FinishedJobRegistry,
    ReadyJobRegistry,
    ScheduledJobRegistry,
    StartedJobRegistry,
)
from .repeat import Repeat

logger = logging.getLogger(__name__)


@dataclass
class EnqueueData:
    """Data container returned by ``Queue.prepare_data()`` for ``Queue.enqueue_many()``."""

    func: Callable | str
    args: tuple = ()
    kwargs: dict[str, Any] = field(default_factory=dict)
    timeout: int | str | None = None
    result_ttl: int | None = None
    ttl: int | None = None
    failure_ttl: int | None = None
    description: str | None = None
    job_id: str | None = None
    at_front: bool = False
    meta: dict[str, Any] | None = None
    retry: Retry | None = None
    on_success: Callback | Callable | None = None
    on_failure: Callback | Callable | None = None
    on_stopped: Callback | Callable | None = None
    depends_on: Any = None
    repeat: Repeat | None = None
    rate_limit: RateLimit | None = None
    unique: bool = False
    webhooks: Any = None


def _make_queue(name: str):
    """Return the underlying sqlery queue object for the current mode."""
    if _is_django_mode():
        from sqlery.django_sqlery.backend import DjangoBackend as _DB
        from sqlery.django_sqlery.queue import Queue as _DQ

        return _DQ(name, backend=_DB())
    from sqlery.core.job_queue import Queue as _CoreQ

    return _CoreQ(name)


def _extract_dependency_ids(depends_on: Any) -> list[str]:
    if depends_on is None:
        return []
    if isinstance(depends_on, Dependency):
        return depends_on.dependencies_ids
    if isinstance(depends_on, Job):
        return [depends_on.id]
    if isinstance(depends_on, (str, int)):
        return [str(depends_on)]
    if isinstance(depends_on, Iterable):
        ids: list[str] = []
        for item in depends_on:
            ids.extend(_extract_dependency_ids(item))
        return ids
    return [str(depends_on)]


class Queue:
    """Drop-in replacement for RQ 3.x's ``Queue`` class.

    Translates RQ options to sqlery's native Queue/Backend API so migrating
    projects need only change imports.
    """

    def __init__(
        self,
        name: str = "default",
        default_timeout: int | str | None = None,
        connection: Any = None,
        is_async: bool = True,
        serializer: Any = None,
        job_class: type[Job] | None = None,
        **_ignored: Any,
    ):
        self.name = name
        self.default_timeout = _parse_timeout(default_timeout) if default_timeout is not None else None
        self.connection = connection
        self.is_async = bool(is_async)
        self.serializer = serializer
        self.job_class = job_class or Job
        self._q = _make_queue(name)

    # --- Internal helpers ---

    def _extract_rq_options(self, kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Separate reserved RQ options from task kwargs.

        Reserved RQ options are NEVER leaked into task kwargs.
        Returns ``(rq_opts, task_kwargs)``.
        """
        opts: dict[str, Any] = {}

        # Positional/keyword args passed via RQ kwargs
        opts["args"] = kwargs.pop("args", None)
        explicit_kwargs = kwargs.pop("kwargs", None)

        # Identifiers & scheduling
        opts["job_id"] = kwargs.pop("job_id", None)
        opts["at_front"] = bool(kwargs.pop("at_front", False))
        opts["unique"] = bool(kwargs.pop("unique", False))

        # Timeout (job_timeout takes precedence if timeout not given)
        raw_timeout = kwargs.pop("timeout", None)
        raw_job_timeout = kwargs.pop("job_timeout", None)
        effective_timeout = raw_timeout if raw_timeout is not None else raw_job_timeout
        if effective_timeout is None:
            effective_timeout = self.default_timeout
        opts["timeout"] = _parse_timeout(effective_timeout)

        # Retry, dependencies, callbacks
        opts["retry"] = kwargs.pop("retry", None)
        opts["depends_on"] = kwargs.pop("depends_on", None)
        opts["on_success"] = kwargs.pop("on_success", None)
        opts["on_failure"] = kwargs.pop("on_failure", None)
        opts["on_stopped"] = kwargs.pop("on_stopped", None)

        # Metadata & approximations
        opts["meta"] = kwargs.pop("meta", None)
        opts["repeat"] = kwargs.pop("repeat", None)
        opts["rate_limit"] = kwargs.pop("rate_limit", None)
        opts["webhooks"] = kwargs.pop("webhooks", None)

        # Consumed RQ-only options (never leaked to task kwargs)
        opts["ttl"] = kwargs.pop("ttl", None)
        opts["result_ttl"] = kwargs.pop("result_ttl", None)
        opts["failure_ttl"] = kwargs.pop("failure_ttl", None)
        opts["description"] = kwargs.pop("description", None)
        kwargs.pop("pipeline", None)
        kwargs.pop("job_class", None)
        kwargs.pop("serializer", None)

        task_kwargs: dict[str, Any] = {}
        if isinstance(explicit_kwargs, dict):
            task_kwargs.update(explicit_kwargs)
        task_kwargs.update(kwargs)

        return opts, task_kwargs

    def _run_inline(
        self,
        func: Callable | str,
        pos_args: tuple,
        task_kwargs: dict[str, Any],
        opts: dict[str, Any],
    ) -> Job:
        """Execute a job synchronously when ``Queue(is_async=False)``."""
        fn = import_task(func) if isinstance(func, str) else func
        func_name = _resolve_task_path(func)
        now = datetime.now(UTC)
        try:
            result = fn(*pos_args, **task_kwargs)
            job = self.job_class._from_inline(
                func_name=func_name,
                origin=self.name,
                args=pos_args,
                kwargs=task_kwargs,
                job_id=str(opts["job_id"]) if opts.get("job_id") is not None else None,
                meta=opts.get("meta"),
                status=JobStatus.FINISHED.value,
                result=result,
                now=now,
            )
            on_success = opts.get("on_success")
            if on_success is not None:
                cb = on_success.func if isinstance(on_success, Callback) else on_success
                if isinstance(cb, str):
                    cb = import_task(cb)
                cb(job, self.connection, result)
            return job
        except Exception as exc:
            exc_str = tb_mod.format_exc()
            job = self.job_class._from_inline(
                func_name=func_name,
                origin=self.name,
                args=pos_args,
                kwargs=task_kwargs,
                job_id=str(opts["job_id"]) if opts.get("job_id") is not None else None,
                meta=opts.get("meta"),
                status=JobStatus.FAILED.value,
                exc_info=exc_str,
                now=now,
            )
            on_failure = opts.get("on_failure") or opts.get("on_stopped")
            if on_failure is not None:
                cb = on_failure.func if isinstance(on_failure, Callback) else on_failure
                if isinstance(cb, str):
                    cb = import_task(cb)
                cb(job, self.connection, type(exc), exc, exc.__traceback__)
            raise

    def _enqueue_single(
        self,
        func: Callable | str,
        pos_args: tuple,
        task_kwargs: dict[str, Any],
        opts: dict[str, Any],
        *,
        scheduled_at: datetime | None = None,
        delay: timedelta | None = None,
    ) -> Job:
        # Handle unique=True when job_id is already queued/scheduled
        if opts.get("unique") and opts.get("job_id") is not None:
            existing = self.fetch_job(str(opts["job_id"]))
            if existing is not None and existing.get_status() in (
                JobStatus.QUEUED.value,
                JobStatus.SCHEDULED.value,
            ):
                return existing

        # Inline execution for is_async=False
        if not self.is_async:
            return self._run_inline(func, pos_args, task_kwargs, opts)

        mapped: dict[str, Any] = dict(task_kwargs)

        if pos_args:
            mapped["_args"] = list(pos_args)

        if opts.get("job_id") is not None:
            mapped["job_name"] = str(opts["job_id"])

        if opts.get("timeout") is not None:
            mapped["timeout_seconds"] = opts["timeout"]

        retry: Retry | None = opts.get("retry")
        if retry is not None:
            mapped["max_retries"] = retry.max
            if len(retry.intervals) == 1:
                mapped["retry_backoff"] = retry.intervals[0]
            else:
                mapped["retry_intervals"] = list(retry.intervals)

        if opts.get("at_front"):
            mapped["priority"] = 100

        # RateLimit approximation: map to job tag for TAG_CONCURRENCY_LIMITS / TAG_RATE_LIMITS
        rate_limit = opts.get("rate_limit")
        if isinstance(rate_limit, RateLimit):
            mapped["_tags"] = [rate_limit.tag]

        # Callbacks
        on_success = opts.get("on_success")
        if on_success is not None:
            mapped["on_success_path"] = _resolve_task_path(on_success)
        on_failure = opts.get("on_failure") or opts.get("on_stopped")
        if on_failure is not None:
            mapped["on_failure_path"] = _resolve_task_path(on_failure)

        # Dependencies
        dep_ids = _extract_dependency_ids(opts.get("depends_on"))

        if _is_django_mode():
            # DjangoQueue expects 'timeout' instead of 'timeout_seconds', and 'depends_on'
            if "timeout_seconds" in mapped:
                mapped["timeout"] = mapped.pop("timeout_seconds")
            if "on_success_path" in mapped:
                mapped["on_success"] = mapped.pop("on_success_path")
            if "on_failure_path" in mapped:
                mapped["on_failure"] = mapped.pop("on_failure_path")
            if dep_ids:
                mapped["depends_on"] = dep_ids
            # DjangoQueue doesn't accept _tags directly; pop if unsupported
            tags = mapped.pop("_tags", None)
            if delay is not None:
                raw_job = self._q.enqueue_in(delay, func, **mapped)
            elif scheduled_at is not None:
                raw_job = self._q.enqueue_at(scheduled_at, func, **mapped)
            else:
                raw_job = self._q.enqueue(func, **mapped)
            if tags and hasattr(raw_job, "tags"):
                raw_job.tags = list(tags)
                if hasattr(raw_job, "save"):
                    raw_job.save(update_fields=["tags"])
        else:
            task_path = _resolve_task_path(func)
            # Standalone Core Queue.enqueue doesn't accept job_name/on_success_path/retry_intervals
            # directly if passed to backend.create_job via **kwargs, which stores them in job.kwargs
            # unless passed via backend.create_job. Let's call backend.create_job directly for full fidelity!
            backend = _get_backend()
            tags = mapped.pop("_tags", None)
            job_name = mapped.pop("job_name", None)
            timeout_seconds = mapped.pop("timeout_seconds", None)
            max_retries = mapped.pop("max_retries", 0)
            retry_backoff = mapped.pop("retry_backoff", 1.0)
            priority = mapped.pop("priority", 0)
            on_success_path = mapped.pop("on_success_path", "")
            on_failure_path = mapped.pop("on_failure_path", "")
            mapped.pop("retry_intervals", None)

            run_at = scheduled_at
            if delay is not None:
                run_at = datetime.now(UTC) + delay

            create_kw: dict[str, Any] = {}
            if job_name is not None:
                create_kw["job_name"] = job_name
            if on_success_path:
                create_kw["on_success_path"] = on_success_path
            if on_failure_path:
                create_kw["on_failure_path"] = on_failure_path
            if tags:
                create_kw["tags"] = tags
            if dep_ids:
                create_kw["dependencies"] = dep_ids

            raw_job = backend.create_job(
                task_path=task_path,
                kwargs=mapped,
                queue_name=self.name,
                priority=priority,
                scheduled_at=run_at,
                max_retries=max_retries,
                retry_backoff=retry_backoff,
                allow_parallel=False,
                timeout_seconds=timeout_seconds,
                **create_kw,
            )

        job = self.job_class(raw_job)

        # Persist meta in both Django and standalone mode
        meta = opts.get("meta")
        if meta:
            job.meta = dict(meta)
            job.save_meta()

        return job

    def _enqueue_with_repeat(
        self,
        func: Callable | str,
        pos_args: tuple,
        task_kwargs: dict[str, Any],
        opts: dict[str, Any],
        *,
        scheduled_at: datetime | None = None,
        delay: timedelta | None = None,
    ) -> Job:
        first_job = self._enqueue_single(
            func, pos_args, task_kwargs, opts, scheduled_at=scheduled_at, delay=delay
        )
        repeat: Repeat | None = opts.get("repeat")
        if repeat is not None and repeat.times > 0 and self.is_async:
            base_time = scheduled_at or (
                datetime.now(UTC) + delay if delay is not None else datetime.now(UTC)
            )
            cumulative = 0
            # Repeat(times=N) in RQ means repeat N additional times after the initial run
            for idx in range(repeat.times):
                cumulative += repeat.get_interval(idx)
                extra_opts = dict(opts)
                extra_opts["repeat"] = None
                if extra_opts.get("job_id") is not None:
                    extra_opts["job_id"] = f"{extra_opts['job_id']}:repeat:{idx + 1}"
                extra_at = base_time + timedelta(seconds=cumulative) if cumulative > 0 else None
                self._enqueue_single(
                    func, pos_args, task_kwargs, extra_opts, scheduled_at=extra_at
                )
        return first_job

    # --- Public Enqueue API ---

    def enqueue(self, func: Callable | str, *args: Any, **kwargs: Any) -> Job:
        """Enqueue a job immediately."""
        opts, task_kwargs = self._extract_rq_options(kwargs)
        rq_args = opts.get("args")
        if rq_args is not None:
            pos_args = tuple(args) + tuple(rq_args)
        else:
            pos_args = tuple(args)
        return self._enqueue_with_repeat(func, pos_args, task_kwargs, opts)

    def enqueue_in(self, delay: timedelta, func: Callable | str, *args: Any, **kwargs: Any) -> Job:
        """Enqueue a job after a ``timedelta`` delay."""
        opts, task_kwargs = self._extract_rq_options(kwargs)
        rq_args = opts.get("args")
        pos_args = (tuple(args) + tuple(rq_args)) if rq_args is not None else tuple(args)
        return self._enqueue_with_repeat(func, pos_args, task_kwargs, opts, delay=delay)

    def enqueue_at(self, when: datetime, func: Callable | str, *args: Any, **kwargs: Any) -> Job:
        """Enqueue a job at a specific datetime.

        Naive datetimes are interpreted as local time and converted to UTC
        (matching RQ's ``Queue.enqueue_at`` semantics).
        """
        utc_when = _normalize_when_local_to_utc(when)
        opts, task_kwargs = self._extract_rq_options(kwargs)
        rq_args = opts.get("args")
        pos_args = (tuple(args) + tuple(rq_args)) if rq_args is not None else tuple(args)
        return self._enqueue_with_repeat(func, pos_args, task_kwargs, opts, scheduled_at=utc_when)

    def enqueue_call(
        self,
        func: Callable | str,
        args: tuple | list | None = None,
        kwargs: dict[str, Any] | None = None,
        timeout: int | str | None = None,
        result_ttl: int | None = None,
        ttl: int | None = None,
        failure_ttl: int | None = None,
        description: str | None = None,
        depends_on: Any = None,
        job_id: str | None = None,
        at_front: bool = False,
        meta: dict[str, Any] | None = None,
        retry: Retry | None = None,
        on_success: Callback | Callable | None = None,
        on_failure: Callback | Callable | None = None,
        on_stopped: Callback | Callable | None = None,
        repeat: Repeat | None = None,
        rate_limit: RateLimit | None = None,
        unique: bool = False,
        webhooks: Any = None,
        **_ignored: Any,
    ) -> Job:
        """Drop-in for ``rq.Queue.enqueue_call()``."""
        call_kwargs: dict[str, Any] = {
            "args": args,
            "kwargs": kwargs,
            "timeout": timeout,
            "result_ttl": result_ttl,
            "ttl": ttl,
            "failure_ttl": failure_ttl,
            "description": description,
            "depends_on": depends_on,
            "job_id": job_id,
            "at_front": at_front,
            "meta": meta,
            "retry": retry,
            "on_success": on_success,
            "on_failure": on_failure,
            "on_stopped": on_stopped,
            "repeat": repeat,
            "rate_limit": rate_limit,
            "unique": unique,
            "webhooks": webhooks,
        }
        return self.enqueue(func, **call_kwargs)

    @staticmethod
    def prepare_data(
        func: Callable | str,
        args: tuple | list | None = None,
        kwargs: dict[str, Any] | None = None,
        timeout: int | str | None = None,
        result_ttl: int | None = None,
        ttl: int | None = None,
        failure_ttl: int | None = None,
        description: str | None = None,
        job_id: str | None = None,
        at_front: bool = False,
        meta: dict[str, Any] | None = None,
        retry: Retry | None = None,
        on_success: Callback | Callable | None = None,
        on_failure: Callback | Callable | None = None,
        on_stopped: Callback | Callable | None = None,
        depends_on: Any = None,
        repeat: Repeat | None = None,
        rate_limit: RateLimit | None = None,
        unique: bool = False,
        webhooks: Any = None,
        **_ignored: Any,
    ) -> EnqueueData:
        """Drop-in for ``rq.Queue.prepare_data()``."""
        return EnqueueData(
            func=func,
            args=tuple(args) if args else (),
            kwargs=dict(kwargs) if kwargs else {},
            timeout=timeout,
            result_ttl=result_ttl,
            ttl=ttl,
            failure_ttl=failure_ttl,
            description=description,
            job_id=job_id,
            at_front=at_front,
            meta=meta,
            retry=retry,
            on_success=on_success,
            on_failure=on_failure,
            on_stopped=on_stopped,
            depends_on=depends_on,
            repeat=repeat,
            rate_limit=rate_limit,
            unique=unique,
            webhooks=webhooks,
        )

    def enqueue_many(
        self,
        job_datas: Iterable[EnqueueData],
        pipeline: Any = None,
        group_id: str | None = None,
    ) -> list[Job]:
        """Drop-in for ``rq.Queue.enqueue_many()``."""
        jobs: list[Job] = []
        for data in job_datas:
            job = self.enqueue_call(
                data.func,
                args=data.args,
                kwargs=data.kwargs,
                timeout=data.timeout,
                result_ttl=data.result_ttl,
                ttl=data.ttl,
                failure_ttl=data.failure_ttl,
                description=data.description,
                depends_on=data.depends_on,
                job_id=data.job_id,
                at_front=data.at_front,
                meta=data.meta,
                retry=data.retry,
                on_success=data.on_success,
                on_failure=data.on_failure,
                on_stopped=data.on_stopped,
                repeat=data.repeat,
                rate_limit=data.rate_limit,
                unique=data.unique,
                webhooks=data.webhooks,
            )
            jobs.append(job)
        return jobs

    # --- Queue inspection & management ---

    def _get_queued_raw_jobs(self) -> list[Any]:
        if _is_django_mode():
            from sqlery.django_sqlery.models import QueuedJob

            return list(
                QueuedJob.objects.filter(
                    queue_name=self.name, status="queued", scheduled_at__isnull=True
                ).order_by("-priority", "created_at", "id")
            )
        jobs = _get_backend().get_jobs(status="queued", queue_name=self.name, limit=100000)
        return [j for j in jobs if getattr(j, "scheduled_at", None) is None]

    def get_jobs(self, offset: int = 0, length: int = -1) -> list[Job]:
        raw = self._get_queued_raw_jobs()
        if length == -1:
            sliced = raw[offset:]
        else:
            sliced = raw[offset : offset + length]
        return [self.job_class(j) for j in sliced]

    @property
    def jobs(self) -> list[Job]:
        return self.get_jobs()

    def get_job_ids(self, offset: int = 0, length: int = -1) -> list[str]:
        return [j.id for j in self.get_jobs(offset=offset, length=length)]

    @property
    def job_ids(self) -> list[str]:
        return self.get_job_ids()

    @property
    def count(self) -> int:
        return len(self._get_queued_raw_jobs())

    def __len__(self) -> int:
        return self.count

    def is_empty(self) -> bool:
        return self.count == 0

    def fetch_job(self, job_id: str | int) -> Job | None:
        try:
            job = self.job_class.fetch(job_id, connection=self.connection)
        except NoSuchJobError:
            return None
        if job.origin != self.name:
            return None
        return job

    def empty(self) -> int:
        """Remove/cancel all queued jobs in this queue and return the count."""
        raw = self._get_queued_raw_jobs()
        count = 0
        for qj in raw:
            job = self.job_class(qj)
            job.delete()
            count += 1
        return count

    # --- Registries ---

    @property
    def failed_job_registry(self) -> FailedJobRegistry:
        return FailedJobRegistry(queue=self, connection=self.connection)

    @property
    def started_job_registry(self) -> StartedJobRegistry:
        return StartedJobRegistry(queue=self, connection=self.connection)

    @property
    def finished_job_registry(self) -> FinishedJobRegistry:
        return FinishedJobRegistry(queue=self, connection=self.connection)

    @property
    def scheduled_job_registry(self) -> ScheduledJobRegistry:
        return ScheduledJobRegistry(queue=self, connection=self.connection)

    @property
    def deferred_job_registry(self) -> DeferredJobRegistry:
        return DeferredJobRegistry(queue=self, connection=self.connection)

    @property
    def canceled_job_registry(self) -> CanceledJobRegistry:
        return CanceledJobRegistry(queue=self, connection=self.connection)

    @property
    def ready_job_registry(self) -> ReadyJobRegistry:
        return ReadyJobRegistry(queue=self, connection=self.connection)

    def __repr__(self) -> str:
        return f"<rq.compat.Queue '{self.name}'>"


def get_queue(name: str = "default", **kwargs: Any) -> Queue:
    """Return an RQ-compatible Queue instance.

    Drop-in for ``scheduler.queues.get_queue``.
    """
    return Queue(name, **kwargs)


__all__ = [
    "EnqueueData",
    "Queue",
    "get_queue",
]
