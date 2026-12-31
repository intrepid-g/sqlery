"""What ``sqlery.core.engine_watch`` reads and writes, in Django mode (#97)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable

from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from sqlery.django_sqlery import timezone

from .db_compat import write_atomic
from .models import EngineAlarm, EngineRun, JobAttempt, JobHistory, JobReady, QueuedJob, Worker

PAUSE_SECONDS = 120


class DjangoEngineStore:
    can_pause = True

    def __init__(self) -> None:
        self._available = False

    def available(self) -> bool:
        """Whether the migration has run; asked again until it has."""
        if not self._available:
            names = set(connection.introspection.table_names())
            needed = {EngineRun._meta.db_table, EngineAlarm._meta.db_table}
            self._available = needed <= names
        return self._available

    # --- starts ---

    def add_run(self, **fields: Any) -> int:
        return EngineRun.objects.create(**fields).pk

    def runs(self, since: datetime, limit: int) -> list:
        """The runs that have not ended and those that ended since then, newest first."""
        chosen = Q(ended_at__isnull=True) | Q(ended_at__gte=since)
        return list(EngineRun.objects.filter(chosen).order_by("-id")[:limit])

    def runs_at(self, node_id: str, pid: int) -> list:
        return list(EngineRun.objects.filter(node_id=node_id, pid=pid).order_by("-id")[:5])

    def update_run(self, run_id: int, only_open: bool = False, **fields: Any) -> bool:
        rows = EngineRun.objects.filter(id=run_id)
        if only_open:
            rows = rows.filter(ended_at__isnull=True)
        return bool(rows.update(**fields))

    def tell(self, node_id: str, pids: list[int], now: datetime) -> None:
        EngineRun.objects.filter(node_id=node_id, pid__in=pids, ended_at__isnull=True).update(
            told_at=now
        )

    def prune(self, before: datetime) -> None:
        EngineRun.objects.filter(ended_at__lt=before).delete()
        EngineAlarm.objects.filter(ended_at__lt=before).delete()

    # --- alarms ---

    def alarms(self, since: datetime) -> list:
        chosen = Q(ended_at__isnull=True) | Q(ended_at__gte=since)
        return list(EngineAlarm.objects.filter(chosen).order_by("-started_at", "-id"))

    def open_alarm(self, **fields: Any) -> bool:
        """False when another process has opened it already."""
        try:
            with transaction.atomic():
                EngineAlarm.objects.create(**fields)
        except IntegrityError:
            return False
        return True

    def update_alarm(self, alarm_id: int, **fields: Any) -> bool:
        return bool(EngineAlarm.objects.filter(id=alarm_id, ended_at__isnull=True).update(**fields))

    # --- workers ---

    def workers(self) -> list:
        return list(Worker.objects.exclude(pid=0))

    @staticmethod
    def address(node_id: str, pid: int) -> Any:
        return node_id, pid

    @staticmethod
    def address_of(worker: Any) -> Any:
        return worker.node_id, worker.pid

    def pause(self, worker: Any, now: datetime) -> None:
        """Let it finish its job and claim no other; a pause of the user's stays as it is."""
        until = now + timedelta(seconds=PAUSE_SECONDS)
        Worker.objects.filter(Q(paused_until__isnull=True) | Q(paused_until__lt=until)).filter(
            id=worker.id
        ).update(paused_until=until)

    def if_idle(self, worker: Any, act: Callable[[], None]) -> bool:
        """Run ``act`` while the worker is between two jobs and cannot claim the next one.

        The lock holds back every claim for these milliseconds. The row turns idle when a
        job's outcome is stored, before its callbacks run; only a beat after that shows that
        the worker is back in its main loop.
        """
        with write_atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '200ms'")
                    cursor.execute(f"LOCK TABLE {JobAttempt._meta.db_table} IN SHARE MODE")
            row = Worker.objects.filter(id=worker.id, status="idle").first()
            if row is None:
                return False
            attempts = JobAttempt.objects.filter(worker_id=worker.id)
            if attempts.filter(finished_at__isnull=True).exists():
                return False
            if attempts.filter(finished_at__gte=row.last_heartbeat).exists():
                return False
            act()
        return True

    # --- jobs ---

    def waiting(self, queue: str, now: datetime, due_before: datetime, limit: int) -> list[tuple]:
        """``(job id, allow_parallel, tags, due)`` of claimable jobs due since then."""
        entries = (
            JobReady.objects.filter(queue_name=queue, created_at__lte=due_before)
            .filter(Q(scheduled_at__isnull=True) | Q(scheduled_at__lte=due_before))
            .order_by("-priority", "created_at")
            .values_list("job_id", flat=True)[:limit]
        )
        jobs = QueuedJob.objects.filter(id__in=list(entries), status="queued")
        return [
            (id_, parallel, tags or [], max(created, scheduled or created))
            for id_, parallel, tags, created, scheduled in jobs.values_list(
                "id", "allow_parallel", "tags", "created_at", "scheduled_at"
            )
        ]

    def is_running(self, queue: str) -> bool:
        open_ = JobAttempt.objects.filter(finished_at__isnull=True).values("job_id")
        return QueuedJob.objects.filter(queue_name=queue, id__in=open_).exists()

    def attempts(self, since: datetime, limit: int) -> list[tuple]:
        """The newest finished attempts: ``(job id, node, pid, claimed_at, outcome)``."""
        newest = JobAttempt.objects.order_by("-id").values_list(
            "job_id", "node_id", "worker_pid", "claimed_at", "outcome"
        )[:limit]
        return [row for row in newest if row[4] and row[3] >= since]

    def first_tries(self, job_ids: list[int], since: datetime) -> dict[int, tuple[str, str]]:
        """Task and queue of those finished jobs that are no retries."""
        rows = JobHistory.objects.filter(id__in=job_ids, finished_at__gte=since, retry_count=0)
        return {
            id_: (task, queue)
            for id_, task, queue in rows.values_list("id", "task_path", "queue_name")
        }

    @staticmethod
    def now() -> datetime:
        return timezone.now()
