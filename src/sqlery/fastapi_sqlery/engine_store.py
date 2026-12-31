"""What ``sqlery.core.engine_watch`` reads and writes, in standalone mode (#97)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Callable

from sqlalchemy import delete, inspect, or_, text, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from ..core.models import (
    EngineAlarm,
    EngineRun,
    JobAttempt,
    JobHistory,
    JobReady,
    QueuedJob,
    Worker,
)
from .database import get_engine


class StandaloneEngineStore:
    can_pause = False  # the worker table has no paused_until

    def __init__(self) -> None:
        self._available = False

    def _session(self) -> Session:
        return Session(get_engine(), expire_on_commit=False)

    def available(self) -> bool:
        """Whether the migration has run; asked again until it has."""
        if not self._available:
            names = inspect(get_engine()).get_table_names()
            needed = {EngineRun.__tablename__, EngineAlarm.__tablename__}
            self._available = needed <= set(names)
        return self._available

    def _write(self, statement: Any) -> int:
        with self._session() as session:
            count = session.execute(statement).rowcount
            session.commit()
            return count

    def _add(self, row: Any) -> int:
        with self._session() as session:
            session.add(row)
            session.commit()
            return row.id

    def _all(self, statement: Any) -> list:
        with self._session() as session:
            return list(session.exec(statement).all())

    # --- starts ---

    def add_run(self, **fields: Any) -> int:
        return self._add(EngineRun(**fields))

    def runs(self, since: datetime, limit: int) -> list:
        """The runs that have not ended and those that ended since then, newest first."""
        chosen = or_(EngineRun.ended_at.is_(None), EngineRun.ended_at >= since)
        return self._all(select(EngineRun).where(chosen).order_by(EngineRun.id.desc()).limit(limit))

    def runs_at(self, node_id: str, pid: int) -> list:
        here = select(EngineRun).where(EngineRun.node_id == node_id, EngineRun.pid == pid)
        return self._all(here.order_by(EngineRun.id.desc()).limit(5))

    def update_run(self, run_id: int, only_open: bool = False, **fields: Any) -> bool:
        statement = update(EngineRun).where(EngineRun.id == run_id)
        if only_open:
            statement = statement.where(EngineRun.ended_at.is_(None))
        return bool(self._write(statement.values(**fields)))

    def tell(self, node_id: str, pids: list[int], now: datetime) -> None:
        self._write(
            update(EngineRun)
            .where(
                EngineRun.node_id == node_id,
                EngineRun.pid.in_(pids),
                EngineRun.ended_at.is_(None),
            )
            .values(told_at=now)
        )

    def prune(self, before: datetime) -> None:
        for table in (EngineRun, EngineAlarm):
            self._write(delete(table).where(table.ended_at < before))

    # --- alarms ---

    def alarms(self, since: datetime) -> list:
        chosen = or_(EngineAlarm.ended_at.is_(None), EngineAlarm.ended_at >= since)
        order = (EngineAlarm.started_at.desc(), EngineAlarm.id.desc())
        return self._all(select(EngineAlarm).where(chosen).order_by(*order))

    def open_alarm(self, **fields: Any) -> bool:
        """False when another process has opened it already."""
        try:
            self._add(EngineAlarm(**fields))
        except IntegrityError:
            return False
        return True

    def update_alarm(self, alarm_id: int, **fields: Any) -> bool:
        still_open = (EngineAlarm.id == alarm_id, EngineAlarm.ended_at.is_(None))
        return bool(self._write(update(EngineAlarm).where(*still_open).values(**fields)))

    # --- workers ---

    def workers(self) -> list:
        return self._all(select(Worker).where(Worker.pid != 0))

    @staticmethod
    def address(node_id: str, pid: int) -> Any:
        """The row's key: its ``node_id`` is the host name whatever ``NODE_ID`` says."""
        return uuid.uuid5(uuid.NAMESPACE_URL, f"sqlery-worker:worker_{node_id}_{pid}")

    @staticmethod
    def address_of(worker: Any) -> Any:
        return worker.id

    def pause(self, worker: Any, now: datetime) -> None:
        raise NotImplementedError("a standalone worker cannot be paused")

    def if_idle(self, worker: Any, act: Callable[[], None]) -> bool:
        """Run ``act`` while the worker is between two jobs and cannot claim the next one.

        The lock holds back every claim for these milliseconds. The row turns idle when a
        job's outcome is stored, before its callbacks run; only a beat after that shows that
        the worker is back in its main loop.
        """
        with self._session() as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET LOCAL lock_timeout = '200ms'"))
                session.execute(text(f"LOCK TABLE {JobAttempt.__tablename__} IN SHARE MODE"))
            else:  # a write takes SQLite's only write lock
                session.execute(
                    update(Worker).where(Worker.id == worker.id).values(status=Worker.status)
                )
            row = session.exec(
                select(Worker).where(Worker.id == worker.id, Worker.status == "idle")
            ).first()
            if row is None:
                return False
            unsettled = select(JobAttempt.id).where(
                JobAttempt.worker_id == worker.id,
                or_(
                    JobAttempt.finished_at.is_(None),
                    JobAttempt.finished_at >= row.last_heartbeat,
                ),
            )
            if session.exec(unsettled.limit(1)).first() is not None:
                return False
            act()
            session.commit()
        return True

    # --- jobs ---

    def waiting(self, queue: str, now: datetime, due_before: datetime, limit: int) -> list[tuple]:
        """``(job id, allow_parallel, tags, due)`` of claimable jobs due since then."""
        entries = self._all(
            select(JobReady.job_id)
            .where(
                JobReady.queue_name == queue,
                JobReady.created_at <= due_before,
                or_(JobReady.scheduled_at.is_(None), JobReady.scheduled_at <= due_before),
            )
            .order_by(JobReady.priority.desc(), JobReady.created_at)
            .limit(limit)
        )
        rows = self._all(
            select(
                QueuedJob.id,
                QueuedJob.allow_parallel,
                QueuedJob.tags,
                QueuedJob.created_at,
                QueuedJob.scheduled_at,
            ).where(QueuedJob.id.in_(entries), QueuedJob.status == "queued")
        )
        return [
            (id_, parallel, tags or [], max(created, scheduled or created))
            for id_, parallel, tags, created, scheduled in rows
        ]

    def is_running(self, queue: str) -> bool:
        running = (
            select(QueuedJob.id)
            .join(JobAttempt, JobAttempt.job_id == QueuedJob.id)
            .where(QueuedJob.queue_name == queue, JobAttempt.finished_at.is_(None))
        )
        return bool(self._all(running.limit(1)))

    def attempts(self, since: datetime, limit: int) -> list[tuple]:
        """The newest finished attempts: ``(job id, node, pid, claimed_at, outcome)``."""
        newest = self._all(
            select(
                JobAttempt.job_id,
                JobAttempt.node_id,
                JobAttempt.worker_pid,
                JobAttempt.claimed_at,
                JobAttempt.outcome,
            )
            .order_by(JobAttempt.id.desc())
            .limit(limit)
        )
        return [tuple(row) for row in newest if row[4] and row[3] >= since]

    def first_tries(self, job_ids: list[int], since: datetime) -> dict[int, tuple[str, str]]:
        """Task and queue of those finished jobs that are no retries."""
        rows = self._all(
            select(JobHistory.id, JobHistory.task_path, JobHistory.queue_name).where(
                JobHistory.id.in_(job_ids),
                JobHistory.finished_at >= since,
                JobHistory.retry_count == 0,
            )
        )
        return {id_: (task, queue) for id_, task, queue in rows}

    @staticmethod
    def now() -> datetime:
        return datetime.now(UTC)
