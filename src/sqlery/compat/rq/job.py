"""RQ-compatible Job, JobStatus, Retry, Dependency, and job helper functions."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Iterable

from ._helpers import _get_backend, _is_django_mode
from .callbacks import Callback
from .exceptions import InvalidJobDependency, InvalidJobOperation, NoSuchJobError

logger = logging.getLogger(__name__)


@dataclass(init=False)
class Retry:
    """RQ-compatible Retry descriptor (``Retry(max, interval=0, enqueue_at_front=False)``).

    Args:
        max: Maximum number of retries.
        interval: Seconds between retries: a single int (broadcast to all retries)
            or a list of seconds.
        enqueue_at_front: Whether retried jobs should be placed at the front of the queue.
        intervals: Backward-compatible alias for ``interval``.
    """

    max: int = 0
    intervals: list[int] = field(default_factory=lambda: [0])
    enqueue_at_front: bool = False

    def __init__(
        self,
        max: int = 0,
        interval: int | list[int] = 0,
        enqueue_at_front: bool = False,
        *,
        intervals: int | list[int] | None = None,
    ):
        self.max = max
        if intervals is not None:
            interval = intervals
        if isinstance(interval, int):
            interval = [interval] * (max if max > 1 else 1)
        self.intervals = list(interval) or [0]
        self.enqueue_at_front = bool(enqueue_at_front)

    @property
    def interval(self) -> list[int]:
        return self.intervals


class JobStatus(str, Enum):
    """Job status enumeration compatible with RQ 3.x and django-tasks-scheduler."""

    CREATED = "created"
    QUEUED = "queued"
    STARTED = "running"
    FINISHED = "success"
    FAILED = "failed"
    STOPPED = "cancelled"
    SCHEDULED = "scheduled"
    DEFERRED = "deferred"
    CANCELED = "cancelled"
    CANCELLED = "cancelled"
    RATE_LIMITED = "rate_limited"
    READY_TO_ENQUEUE = "ready_to_enqueue"


class Dependency:
    """Drop-in for ``rq.job.Dependency``."""

    def __init__(
        self,
        jobs: Any,
        allow_failure: bool = False,
        enqueue_at_front: bool = False,
    ):
        if jobs is None:
            raise InvalidJobDependency("Dependency `jobs` cannot be None")
        if isinstance(jobs, (str, int, Job)) or not isinstance(jobs, Iterable):
            jobs_list = [jobs]
        else:
            jobs_list = list(jobs)
        if not jobs_list:
            raise InvalidJobDependency("Dependency `jobs` cannot be empty")
        self.dependencies: list[Any] = jobs_list
        self.allow_failure = bool(allow_failure)
        self.enqueue_at_front = bool(enqueue_at_front)

    @property
    def dependencies_ids(self) -> list[str]:
        ids: list[str] = []
        for item in self.dependencies:
            if isinstance(item, Job):
                ids.append(item.id)
            elif _pk_of(item) is not None:  # Old: item.pk, else item.id (#85)
                ids.append(str(_pk_of(item)))
            else:
                ids.append(str(item))
        return ids

    def __repr__(self) -> str:
        return (
            f"Dependency(jobs={self.dependencies_ids!r}, "
            f"allow_failure={self.allow_failure!r}, "
            f"enqueue_at_front={self.enqueue_at_front!r})"
        )


def get_current_job():
    """Return the currently-executing job object, or None.

    Drop-in for ``rq.get_current_job()``. In Django mode delegates to the
    scheduler compat layer; in standalone mode reads the same contextvar
    set by WorkerProcess.
    """
    if _is_django_mode():
        from sqlery.compat.scheduler import get_current_job as _gcj

        return _gcj()
    try:
        from sqlery.core.worker import _current_job_var

        return _current_job_var.get(None)
    except Exception:
        return None


def _pk_of(qj: Any) -> int | None:
    """The job's integer id. A Django job's ``pk`` is the composite (created_at, id)."""
    # Old: return qj.pk  (a tuple for Django jobs, #85)
    pk = getattr(qj, "pk", None)
    if isinstance(pk, tuple):
        return pk[-1]
    return pk if pk is not None else getattr(qj, "id", None)


class Job:
    """RQ 3.x-compatible Job wrapper backed by QueuedJob or standalone Job model."""

    def __init__(self, queued_job: Any):
        self._qj = queued_job
        self._inline_result: Any = None
        self._has_inline_result: bool = False
        self._inline_exc_info: str | None = None

    @classmethod
    def _from_inline(
        cls,
        func_name: str,
        origin: str,
        args: tuple = (),
        kwargs: dict | None = None,
        job_id: str | None = None,
        meta: dict | None = None,
        status: str = "success",
        result: Any = None,
        exc_info: str | None = None,
        now: datetime | None = None,
    ) -> Job:
        """Create an in-memory Job for ``Queue(is_async=False)`` inline execution."""
        from types import SimpleNamespace

        full_kwargs = dict(kwargs or {})
        if args:
            full_kwargs["_args"] = list(args)
        ns = SimpleNamespace(
            id=job_id or "inline",
            pk=job_id or "inline",
            job_name=job_id,
            task_path=func_name,
            queue_name=origin,
            status=status,
            kwargs=full_kwargs,
            meta=dict(meta) if meta else {},
            output="" if result is None else str(result),
            error=exc_info or "",
            traceback=exc_info or "",
            created_at=now,
            started_at=now,
            finished_at=now,
            scheduled_at=None,
            max_retries=0,
            retry_count=0,
            retry_backoff=1.0,
            priority=0,
        )
        job = cls(ns)
        job._inline_result = result
        job._has_inline_result = True
        job._inline_exc_info = exc_info
        return job

    # -- Identifiers --

    @property
    def id(self) -> str:
        name = getattr(self._qj, "job_name", None)
        if name:
            return str(name)
        pk = _pk_of(self._qj)
        return str(pk) if pk is not None else ""

    @property
    def pk(self) -> Any:
        return _pk_of(self._qj)

    def get_id(self) -> str:
        return self.id

    # -- Status --

    def get_status(self, refresh: bool = False) -> str:
        if refresh:
            self.refresh()
        status = getattr(self._qj, "status", "queued")
        if status == "queued" and getattr(self._qj, "scheduled_at", None):
            return JobStatus.SCHEDULED.value
        if status == "failed" and (
            getattr(self._qj, "error", "") == "Cancelled by user"
            or getattr(self._qj, "termination_reason", "") == "cancelled"
        ):
            return JobStatus.CANCELED.value
        return status

    @property
    def is_created(self) -> bool:
        return self.get_status() == JobStatus.CREATED.value

    @property
    def is_queued(self) -> bool:
        return self.get_status() == JobStatus.QUEUED.value

    @property
    def is_started(self) -> bool:
        return self.get_status() == JobStatus.STARTED.value

    @property
    def is_finished(self) -> bool:
        return self.get_status() == JobStatus.FINISHED.value

    @property
    def is_failed(self) -> bool:
        return self.get_status() == JobStatus.FAILED.value

    @property
    def is_stopped(self) -> bool:
        return self.get_status() == JobStatus.STOPPED.value

    @property
    def is_scheduled(self) -> bool:
        return self.get_status() == JobStatus.SCHEDULED.value

    @property
    def is_deferred(self) -> bool:
        return self.get_status() == JobStatus.DEFERRED.value

    @property
    def is_canceled(self) -> bool:
        return self.get_status() == JobStatus.CANCELED.value

    @property
    def is_cancelled(self) -> bool:
        return self.is_canceled

    @property
    def is_rate_limited(self) -> bool:
        return self.get_status() == JobStatus.RATE_LIMITED.value

    @property
    def is_ready_to_enqueue(self) -> bool:
        return self.get_status() == JobStatus.READY_TO_ENQUEUE.value

    # -- Result / Error --

    @property
    def result(self) -> Any:
        if self._has_inline_result:
            return self._inline_result
        val = getattr(self._qj, "output", None)
        if val == "" and not self.is_finished:
            return None
        return val

    def return_value(self, refresh: bool = False) -> Any:
        if refresh:
            self.refresh()
        return self.result

    @property
    def exc_info(self) -> str | None:
        if self._inline_exc_info is not None:
            return self._inline_exc_info
        tb = getattr(self._qj, "traceback", None)
        if tb:
            return tb
        err = getattr(self._qj, "error", None)
        return err or None

    # -- Call metadata --

    @property
    def args(self) -> tuple:
        kw = getattr(self._qj, "kwargs", None) or {}
        raw = kw.get("_args")
        return tuple(raw) if raw else ()

    @property
    def kwargs(self) -> dict[str, Any]:
        kw = getattr(self._qj, "kwargs", None) or {}
        return {k: v for k, v in kw.items() if k != "_args"}

    @property
    def func_name(self) -> str:
        return getattr(self._qj, "task_path", "") or ""

    @property
    def origin(self) -> str:
        return getattr(self._qj, "queue_name", "default") or "default"

    @property
    def description(self) -> str:
        return getattr(self._qj, "job_name", None) or self.func_name

    # -- Timestamps --

    @property
    def enqueued_at(self) -> datetime | None:
        return getattr(self._qj, "created_at", None)

    @property
    def started_at(self) -> datetime | None:
        return getattr(self._qj, "started_at", None)

    @property
    def ended_at(self) -> datetime | None:
        return getattr(self._qj, "finished_at", None)

    # -- Meta --

    @property
    def meta(self) -> dict[str, Any]:
        m = getattr(self._qj, "meta", None)
        if m is None:
            m = {}
            try:
                self._qj.meta = m
            except Exception:
                pass
        return m

    @meta.setter
    def meta(self, value: dict[str, Any]) -> None:
        self._qj.meta = dict(value) if value is not None else {}

    def save_meta(self) -> None:
        """Persist ``self.meta`` to the underlying store in both Django and standalone mode."""
        if self._has_inline_result:
            return
        if _is_django_mode():
            if hasattr(self._qj, "save"):
                self._qj.save(update_fields=["meta"])
            return
        # Standalone mode: persist via backend session if available
        pk = _pk_of(self._qj)
        if pk is None:
            return
        try:
            backend = _get_backend()
            if not hasattr(backend, "_get_session"):
                return
            from sqlmodel import select
            from sqlery.core.models import JobHistory as SAJobHistory, QueuedJob as SAQueuedJob

            with backend._get_session() as session:
                row = (
                    session.exec(select(SAQueuedJob).where(SAQueuedJob.id == pk)).first()
                    or session.exec(select(SAJobHistory).where(SAJobHistory.id == pk)).first()
                )
                if row is not None:
                    row.meta = dict(self.meta)
                    session.add(row)
                    session.commit()
        except Exception:
            # MockBackend / in-memory test objects don't have a real SA database
            pass

    # -- Lifecycle operations --

    def refresh(self) -> None:
        """Reload job state from the database."""
        if self._has_inline_result:
            return
        pk = _pk_of(self._qj)
        if pk is None:
            return
        if _is_django_mode():
            from sqlery.django_sqlery.models import JobHistory, QueuedJob

            fresh = (
                QueuedJob.objects.filter(id=pk).first()
                or JobHistory.objects.filter(id=pk).first()
            )
            if fresh is not None:
                self._qj = fresh
        else:
            fresh = _get_backend().get_job_by_id(pk)
            if fresh is not None:
                self._qj = fresh

    def cancel(self) -> bool:
        """Cancel this job."""
        if self._has_inline_result:
            self._qj.status = JobStatus.CANCELED.value
            return True
        pk = _pk_of(self._qj)
        if pk is None:
            raise InvalidJobOperation("Cannot cancel job without a primary key")
        result = _get_backend().cancel_job(pk)
        self.refresh()
        return bool(result)

    def requeue(self) -> Job:
        """Re-enqueue a failed/cancelled job."""
        from .queue import Queue

        q = Queue(self.origin)
        task_kwargs = dict(self.kwargs)
        return q.enqueue(
            self.func_name,
            *self.args,
            job_id=getattr(self._qj, "job_name", None),
            meta=dict(self.meta) if self.meta else None,
            **task_kwargs,
        )

    def delete(self) -> None:
        """Delete the job. In standalone mode, cancels the job (closest equivalent)."""
        if self._has_inline_result:
            return
        if _is_django_mode():
            self._qj.delete()
        else:
            pk = _pk_of(self._qj)
            if pk is not None:
                _get_backend().cancel_job(pk)

    @classmethod
    def fetch(cls, job_id: str | int, connection: Any = None) -> Job:
        """Fetch a job by string ``job_id`` (``job_name`` or numeric PK).

        Raises ``NoSuchJobError`` if not found.
        """
        if job_id is None:
            raise NoSuchJobError("No such job: None")
        str_id = str(job_id)

        if _is_django_mode():
            from sqlery.django_sqlery.models import JobHistory, QueuedJob

            qj = None
            # Try numeric PK first if it looks like an int
            try:
                pk = int(str_id)
            except (ValueError, TypeError):
                pk = None

            if pk is not None:
                qj = (
                    QueuedJob.objects.filter(id=pk).first()
                    or JobHistory.objects.filter(id=pk).first()
                )
            if qj is None:
                qj = (
                    QueuedJob.objects.filter(job_name=str_id).order_by("-id").first()
                    or JobHistory.objects.filter(job_name=str_id).order_by("-id").first()
                )
            if qj is None:
                raise NoSuchJobError(f"No such job: {job_id}")
            return cls(qj)

        backend = _get_backend()
        qj = None
        try:
            pk = int(str_id)
        except (ValueError, TypeError):
            pk = None

        if pk is not None:
            qj = backend.get_job_by_id(pk)
        if qj is None:
            # Fallback: search by job_name
            for candidate in backend.get_jobs(limit=10000):
                if getattr(candidate, "job_name", None) == str_id:
                    qj = candidate
                    break
        if qj is None:
            raise NoSuchJobError(f"No such job: {job_id}")
        return cls(qj)

    def __repr__(self) -> str:
        return f"<Job {self.id}: {self.func_name}>"


def cancel_job(job_id: str | int, connection: Any = None) -> bool:
    """Drop-in for ``rq.cancel_job(job_id, connection=None)``."""
    job = Job.fetch(job_id, connection=connection)
    return job.cancel()


def requeue_job(job_id: str | int, connection: Any = None) -> Job:
    """Drop-in for ``rq.requeue_job(job_id, connection=None)``."""
    job = Job.fetch(job_id, connection=connection)
    return job.requeue()


__all__ = [
    "Callback",
    "Dependency",
    "Job",
    "JobStatus",
    "Retry",
    "cancel_job",
    "get_current_job",
    "requeue_job",
]
