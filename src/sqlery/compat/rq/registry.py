"""RQ-compatible job registries backed by sqlery's database tables."""

from __future__ import annotations

from typing import Any

from ._helpers import _get_backend, _is_django_mode
from .job import Job


class BaseRegistry:
    """Base class for RQ-compatible job registries."""

    # Subclasses override _status_filter and optionally _scheduled_only
    _status_filter: str = "queued"
    _scheduled_only: bool | None = None  # True = scheduled_at set, False = scheduled_at None

    def __init__(
        self,
        name: str = "default",
        connection: Any = None,
        job_class: type[Job] | None = None,
        queue: Any = None,
    ):
        if queue is not None:
            self.name = getattr(queue, "name", str(queue))
        else:
            self.name = name
        self.connection = connection
        self.job_class = job_class or Job

    def _query_jobs(self) -> list[Any]:
        if _is_django_mode():
            from sqlery.django_sqlery.models import JobAll

            qs = JobAll.objects.filter(queue_name=self.name, status=self._status_filter)
            if self._scheduled_only is True:
                qs = qs.filter(scheduled_at__isnull=False)
            elif self._scheduled_only is False:
                qs = qs.filter(scheduled_at__isnull=True)
            return list(qs.order_by("id"))

        jobs = _get_backend().get_jobs(
            status=self._status_filter,
            queue_name=self.name,
            limit=100000,
        )
        if self._scheduled_only is True:
            jobs = [j for j in jobs if getattr(j, "scheduled_at", None) is not None]
        elif self._scheduled_only is False:
            jobs = [j for j in jobs if getattr(j, "scheduled_at", None) is None]
        return jobs

    def get_job_ids(self, start: int = 0, end: int = -1) -> list[str]:
        """Return list of string job IDs in this registry (RQ slice semantics)."""
        jobs = self._query_jobs()
        ids = [Job(j).id for j in jobs]
        if end == -1:
            return ids[start:]
        return ids[start : end + 1]

    @property
    def count(self) -> int:
        return len(self.get_job_ids())

    def __len__(self) -> int:
        return self.count

    def __contains__(self, item: Any) -> bool:
        job_id = item.id if isinstance(item, Job) else str(item)
        return job_id in self.get_job_ids()

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} '{self.name}'>"


class FailedJobRegistry(BaseRegistry):
    _status_filter = "failed"


class StartedJobRegistry(BaseRegistry):
    _status_filter = "running"


class FinishedJobRegistry(BaseRegistry):
    _status_filter = "success"


class ScheduledJobRegistry(BaseRegistry):
    _status_filter = "queued"
    _scheduled_only = True


class DeferredJobRegistry(BaseRegistry):
    _status_filter = "deferred"


class CanceledJobRegistry(BaseRegistry):
    _status_filter = "cancelled"


class ReadyJobRegistry(BaseRegistry):
    _status_filter = "queued"
    _scheduled_only = False


__all__ = [
    "BaseRegistry",
    "FailedJobRegistry",
    "StartedJobRegistry",
    "FinishedJobRegistry",
    "ScheduledJobRegistry",
    "DeferredJobRegistry",
    "CanceledJobRegistry",
    "ReadyJobRegistry",
]
