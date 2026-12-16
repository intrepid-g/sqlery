"""RQ 3.x-compatible Worker, SimpleWorker, and SpawnWorker."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Iterable

from ._helpers import _get_backend, _is_django_mode
from .queue import Queue

logger = logging.getLogger(__name__)


def _normalize_queues(queues: Any) -> list[Queue]:
    if queues is None:
        return [Queue("default")]
    if isinstance(queues, Queue):
        return [queues]
    if isinstance(queues, str):
        return [Queue(queues)]
    if isinstance(queues, Iterable):
        out: list[Queue] = []
        for q in queues:
            if isinstance(q, Queue):
                out.append(q)
            else:
                out.append(Queue(str(q)))
        return out or [Queue("default")]
    return [Queue(str(queues))]


class Worker:
    """RQ 3.x-compatible Worker backed by sqlery's executors.

    Supports ``Worker(queues, ...)``, ``worker.work(burst=True)``, and ``Worker.all()``.
    """

    def __init__(
        self,
        queues: Any = None,
        name: str | None = None,
        default_result_ttl: int | None = None,
        connection: Any = None,
        **_ignored: Any,
    ):
        self.queues: list[Queue] = _normalize_queues(queues)
        self.name: str = name or f"sqlery-rq-{uuid.uuid4().hex[:8]}"
        self.default_result_ttl = default_result_ttl
        self.connection = connection

    def queue_names(self) -> list[str]:
        return [q.name for q in self.queues]

    def work(
        self,
        burst: bool = False,
        logging_level: str | None = None,
        date_format: str | None = None,
        log_format: str | None = None,
        max_jobs: int | None = None,
        max_idle_time: int | None = None,
        with_scheduler: bool = False,
        **_ignored: Any,
    ) -> bool:
        """Process jobs from ``self.queues``.

        In ``burst=True`` mode (common in tests and one-shot runners), drains
        available jobs and returns ``True`` if at least one job was executed,
        ``False`` otherwise.
        """
        processed = 0
        q_names = self.queue_names()

        if _is_django_mode():
            from sqlery.django_sqlery.executor import TaskExecutor

            executor = TaskExecutor()
            while True:
                if max_jobs is not None and processed >= max_jobs:
                    break
                ran_any = False
                for qn in q_names:
                    if max_jobs is not None and processed >= max_jobs:
                        break
                    jobs = executor.run_queue_workers(queue_name=qn, max_jobs=1)
                    if jobs:
                        processed += len(jobs)
                        ran_any = True
                        break
                if not ran_any:
                    if burst or max_jobs is not None:
                        break
                    break
            return processed > 0

        from sqlery.core.worker import JobExecutor

        backend = _get_backend()
        executor = JobExecutor(backend=backend)
        while True:
            if max_jobs is not None and processed >= max_jobs:
                break
            job = backend.claim_job(queues=q_names, worker_id=self.name)
            if job is None:
                if burst or max_jobs is not None:
                    break
                break
            executor.execute_job(job)
            processed += 1
        return processed > 0

    @classmethod
    def all(cls, connection: Any = None, queue: Any = None) -> list[Any]:
        """Return all active sqlery workers (connection kwarg ignored).

        In Django mode returns Worker ORM instances (status idle or busy).
        In standalone mode returns worker heartbeat records from the backend.
        """
        if _is_django_mode():
            from sqlery.django_sqlery.models import Worker as _Worker

            return list(_Worker.objects.filter(status__in=["idle", "busy"]))
        return _get_backend().get_worker_heartbeats(active_only=True)

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} '{self.name}' queues={self.queue_names()!r}>"


class SimpleWorker(Worker):
    """Drop-in for ``rq.SimpleWorker`` (executes jobs in-process, same as sqlery Worker)."""


class SpawnWorker(Worker):
    """Drop-in for ``rq.SpawnWorker`` (alias for sqlery Worker)."""


__all__ = [
    "Worker",
    "SimpleWorker",
    "SpawnWorker",
]
