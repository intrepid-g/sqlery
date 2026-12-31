"""What the two ORMs render for the statements of ``sqlery/sql/catalogue.json``.

``standalone_refs(dialect)`` and ``django_refs(connection)`` build every query of the catalogue
with the ORM, with a marker in place of each parameter, and return its text in the catalogue's
notation. ``test_sql_catalogue.py`` compares them with the file. After a schema or query change,
rewrite one target with::

    python -m tests.sql_catalogue_refs standalone.postgresql      # no database needed
    SQLERY_TEST_PG_URL=... python -m tests.sql_catalogue_refs django.postgresql
"""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

#: Type of each parameter, whatever the target.
TYPES = {
    "job_id": "bigint", "job_ids": "bigint", "exclude_ids": "bigint", "parent_job_id": "bigint",
    "dependency_id": "bigint", "dependency_ids": "bigint", "current_job_id": "bigint",
    "attempt_id": "bigint", "after_job_id": "bigint",
    "priority": "integer", "after_priority": "integer", "expected_version": "integer",
    "worker_pid": "integer", "child_pid": "integer", "pid": "integer", "limit": "integer",
    "offset": "integer", "version": "integer", "jobs_processed": "integer", "one": "integer",
    "slot": "smallint", "slot_2": "smallint", "slot_3": "smallint",
    "now": "timestamptz", "since": "timestamptz", "created_at": "timestamptz",
    "after_created_at": "timestamptz", "scheduled_at": "timestamptz",
    "blocked_at": "timestamptz", "claimed_at": "timestamptz", "started_at": "timestamptz",
    "finished_at": "timestamptz", "last_heartbeat": "timestamptz", "entered_at": "timestamptz",
    "exited_at": "timestamptz",
    "duration_seconds": "double", "total_busy_seconds": "double",
    "runs": "json", "tag_list": "json", "dependency_list": "json", "metadata": "json",
    "worker_id": "uuid", "worker_ids": "uuid",
    "queue_name": "text", "queues": "text", "locked_queues": "text", "status": "text",
    "status_2": "text", "status_3": "text", "outcome": "text", "token": "text",
    "node_id": "text", "termination_reason": "text", "output": "text", "error": "text",
    "traceback": "text", "tag": "text", "tags": "text", "key": "text", "registry_type": "text",
}
LISTS = {
    "job_ids", "exclude_ids", "dependency_ids", "worker_ids", "queues", "locked_queues", "tags",
}
ATTEMPT = ("started_at", "worker_id", "worker_pid", "child_pid")


def qualified(table: str, columns, quote: str = "") -> str:
    return ", ".join(f"{quote}{table}{quote}.{quote}{c}{quote}" for c in columns)


def _use_macros(sql: str, columns: dict) -> str:
    for name, text in sorted(columns.items(), key=lambda kv: -len(kv[1])):
        sql = sql.replace(text, "{%s.*}" % name)
    return sql


# --------------------------------------------------------------------------------------------
# Standalone (SQLAlchemy)
# --------------------------------------------------------------------------------------------


class P:
    """Marker of a parameter: SQLAlchemy keeps it as the bound value."""

    def __init__(self, name):
        self.name = name


def standalone_columns() -> dict:
    from sqlalchemy import select

    from sqlery.core import models as m

    out = {}
    for name, model in {
        "queued_job": m.QueuedJob, "job_history": m.JobHistory, "job_all": m.JobAll,
        "job_ready": m.JobReady, "job_attempt": m.JobAttempt, "worker": m.Worker,
    }.items():
        out[name] = qualified(
            model.__table__.name, [c.name for c in select(model).selected_columns]
        )
    return out


def standalone_statements(dialect_name: str) -> dict:
    """``{name: SQLAlchemy statement}`` for one dialect."""
    from sqlalchemy import String, and_, bindparam, func, insert, select, text, update

    from sqlery.core import ready, ready_sql
    from sqlery.core.attempts import AttemptHandle
    from sqlery.core.models import (
        JobAll, JobAttempt, JobBlocked, JobReady, QueuedJob, ScheduledTask, Worker,
    )
    from sqlery.fastapi_sqlery import attempt_sql, history_sql

    pg = dialect_name == "postgresql"
    now, job_id = P("now"), P("job_id")
    created_at = P("created_at")
    handle = AttemptHandle(P("attempt_id"), P("token"), job_id, None, None, None)
    q: dict = {}

    # ready queue
    for suffix, after, locked in (
        ("", None, ()),
        (".after", True, ()),
        (".serial", None, [P("locked_queues")]),
        (".after.serial", True, [P("locked_queues")]),
    ):
        if suffix == ".serial":
            continue  # a queue is known to be locked only once an entry has been inspected
        cursor = (P("after_priority"), P("after_created_at"), P("after_job_id")) if after else None
        q["ready.next" + suffix] = ready_sql.next_entry_stmt(
            [P("queues")], now, cursor, lock=pg, locked_queues=locked
        )
    q["ready.any_claimable"] = ready_sql.next_entry_stmt([P("queues")], now, None, lock=False)
    q["ready.next_due"] = ready_sql.next_due_stmt([P("queues")], now)
    q["ready.delete_entry"] = ready_sql.delete_entry_stmt(P("slot"), job_id)
    q["ready.delete_jobs"] = ready_sql.delete_ready_stmt([P("job_ids")])
    entry = {c: P(c) for c in ("slot", "job_id", "queue_name", "priority", "created_at",
                               "scheduled_at")}
    q["ready.add"] = ready_sql.insert_ready_stmt(dialect_name, [entry])
    q["ready.edit"] = ready_sql.update_ready_stmt(
        job_id, {c: P(c) for c in ("queue_name", "priority", "scheduled_at")}
    )
    if pg:
        mine = and_(JobReady.slot.in_(ready.SLOTS), JobReady.job_id == job_id)
        q["ready.lock_job"] = select(JobReady).where(*mine.clauses).with_for_update(skip_locked=True)
        q["ready.has_job"] = select(JobReady.job_id).where(*mine.clauses)
        q["lock.try_advisory"] = text(
            "SELECT pg_try_advisory_xact_lock(hashtext(:t))"
        ).bindparams(bindparam("t", P("key"), type_=String()))

    # blocked set
    q["blocked.delete_jobs"] = ready_sql.delete_blocked_stmt([P("job_ids")])
    q["blocked.dependents"] = (
        select(JobBlocked.job_id, JobBlocked.created_at)
        .where(JobBlocked.dependency_id.in_([P("dependency_ids")]))
        .distinct()
    )
    blocked = ready_sql._insert(dialect_name, JobBlocked.__table__).values(
        [{c: P(c) for c in ("job_id", "dependency_id", "created_at", "blocked_at")}]
    )
    q["blocked.add"] = blocked.on_conflict_do_nothing(index_elements=["job_id", "dependency_id"])

    # jobs
    q["job.by_id"] = select(QueuedJob).where(QueuedJob.id == job_id)
    q["job.by_key"] = ready_sql.job_of_entry_stmt(
        SimpleNamespace(job_id=job_id, created_at=created_at)
    )
    lock = (
        select(QueuedJob.status, QueuedJob.version)
        .where(QueuedJob.id == job_id)
        .where(QueuedJob.created_at == created_at)
    )
    q["job.lock_for_claim"] = lock.with_for_update(skip_locked=True) if pg else lock
    q["job.request_revoke"] = (
        update(QueuedJob)
        .where(QueuedJob.id == job_id)
        .where(attempt_sql.running_clause())
        .values(termination_reason="revoke_requested")
    )
    q["job.revoke_requested"] = (
        select(QueuedJob.id)
        .where(QueuedJob.id == job_id)
        .where(attempt_sql.running_clause())
        .where(QueuedJob.termination_reason == "revoke_requested")
    )
    q["job.failed_by_id"] = select(QueuedJob.created_at, QueuedJob.termination_reason).where(
        QueuedJob.id == job_id, QueuedJob.status == "failed"
    )
    failed = {c: P(c) for c in ("finished_at", "duration_seconds", "error", "traceback",
                                "termination_reason", "runs", *ATTEMPT)}
    keep = (
        update(QueuedJob)
        .where(QueuedJob.id == job_id)
        .values(version=QueuedJob.version + 1, status="failed", **failed)
    )
    q["job.fail_in_place"] = keep
    q["job.fail_in_place.versioned"] = keep.where(QueuedJob.version == P("expected_version"))
    q["history.by_id"] = history_sql.history_by_id_stmt(job_id)
    q["any_job.by_ids"] = history_sql.anywhere_in_stmt([P("job_ids")])
    q["any_job.latest_retry"] = history_sql.latest_retry_stmt(job_id)
    q["any_job.parent"] = select(JobAll.parent_job_id).where(JobAll.id == job_id)

    # attempts
    q["attempt.is_open"] = (
        select(JobAttempt.id)
        .where(JobAttempt.job_id == job_id)
        .where(JobAttempt.finished_at.is_(None))
        .limit(1)
    )
    q["attempt.open"] = insert(JobAttempt.__table__).values(
        {c.name: P(c.name) for c in JobAttempt.__table__.c if c.name != "id"}
    )
    if pg:  # SQLite reports the id as the cursor's lastrowid
        q["attempt.open"] = q["attempt.open"].returning(JobAttempt.__table__.c.id)
    q["attempt.open_of_jobs"] = attempt_sql.open_attempts_stmt([P("job_ids")])
    q["attempt.running_ids"] = ready_sql.open_attempt_job_ids_stmt([P("job_ids")])
    q["attempt.close"] = attempt_sql.close_exact_stmt(handle, P("outcome"), now)
    q["attempt.close_open"] = (
        update(JobAttempt)
        .where(JobAttempt.job_id == job_id)
        .where(JobAttempt.finished_at.is_(None))
        .values(finished_at=now, outcome=P("outcome"))
    )
    q["attempt.set_child_pid"] = attempt_sql.child_pid_stmt(None, P("child_pid"), handle)
    q["attempt.set_child_pid.by_job"] = attempt_sql.child_pid_stmt(job_id, P("child_pid"), None)

    # queue locks and tags
    holders = (
        select(QueuedJob.timeout_seconds, JobAttempt.claimed_at, Worker.status,
               Worker.last_heartbeat)
        .join(JobAttempt, and_(JobAttempt.job_id == QueuedJob.id, JobAttempt.finished_at.is_(None)))
        .outerjoin(Worker, Worker.id == JobAttempt.worker_id)
        .where(QueuedJob.queue_name == P("queue_name"), QueuedJob.status == "queued")
    )
    q["queue.lock_holders"] = holders
    q["tag.running"] = select(JobAll.tags).where(JobAll.status.in_(["running"]))
    q["tag.started"] = (
        select(JobAll.tags)
        .where(JobAll.status.in_(["running", "success", "failed"]))
        .where(JobAll.started_at != None, JobAll.started_at >= P("since"))  # noqa: E711
    )

    # workers and schedule
    q["worker.by_id"] = select(Worker).where(Worker.id == P("worker_id"))
    for changed in ("", ".status", ".job", ".status.job", ".count", ".status.count",
                    ".job.count", ".status.job.count"):
        names = {"last_heartbeat": P("last_heartbeat")}
        if ".status" in changed:
            names["status"] = P("status")
        if ".job" in changed:
            names["current_job_id"] = P("current_job_id")
        if ".count" in changed:
            names["jobs_processed"] = P("jobs_processed")
        q["worker.beat" + changed] = (
            update(Worker.__table__).where(Worker.__table__.c.id == P("worker_id")).values(names)
        )
    q["schedule.next_run"] = select(func.min(ScheduledTask.next_run_at)).where(
        ScheduledTask.enabled == True,  # noqa: E712
        ScheduledTask.queue_name.in_([P("queues")]),
    )

    # terminal transition
    def move(values, **fences):
        fences = {k: v for k, v in fences.items()}
        given = {c: P(c) for c in values}
        return history_sql.move_statements(job_id, P("status"), given, now=now, **fences)

    ran = ("finished_at", "duration_seconds", "runs")
    by_status = {"created_at": created_at, "require_status": P("status_from")}
    versioned = {"expected_version": P("expected_version")}
    waiting = {"created_at": created_at, "require_status": "queued", "require_idle": True}
    for name, columns, fences in (
        ("success", (*ran, "output", *ATTEMPT), {}),
        ("success.versioned", (*ran, "output", *ATTEMPT), versioned),
        ("success.no_attempt", (*ran, "output"), {}),
        ("success.no_attempt.versioned", (*ran, "output"), versioned),
        ("failed", (*ran, "error", "traceback", "termination_reason", *ATTEMPT), {}),
        ("failed.versioned", (*ran, "error", "traceback", "termination_reason", *ATTEMPT), versioned),
        ("failed.no_attempt", (*ran, "error", "traceback", "termination_reason"), {}),
        ("failed.no_attempt.versioned", (*ran, "error", "traceback", "termination_reason"), versioned),
        ("waiting", ("error", "termination_reason", "finished_at"), waiting),
        ("settle", ("termination_reason",), by_status),
    ):
        q["finish.insert." + name] = move(columns, **fences)[1]
    for name, fences in (
        ("", {}), (".versioned", versioned), (".waiting", waiting), (".settle", by_status),
    ):
        lock_stmt, _, delete_stmt = move((), **fences)
        q["finish.lock" + name] = lock_stmt
        q["finish.delete" + name] = delete_stmt
    return q


#: Text of one repeated row, and the statements that repeat it.
_ROWS = re.compile(r"VALUES (\([^()]*\))")


def standalone_refs(dialect_name: str) -> dict:
    """``{name: {"sql", "params", "repeat"}}`` as SQLAlchemy renders it."""
    if dialect_name == "postgresql":
        from sqlalchemy.dialects.postgresql import psycopg

        dialect = psycopg.dialect()
        token = r"%\((\w+)\)s"
    else:
        from sqlalchemy.dialects.sqlite import pysqlite

        dialect = pysqlite.dialect(paramstyle="named")
        token = r"(?<!:):(\w+)"
    columns = standalone_columns()
    out = {}
    for name, stmt in standalone_statements(dialect_name).items():
        compiled = stmt.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})
        values = compiled.construct_params()
        sql = re.sub(r"\s+", " ", str(compiled)).strip()
        params: dict = {}

        def one(match, sql=sql, values=values, params=params):
            bind = match.group(1)
            value = values[bind]
            if isinstance(value, P):
                param = "expected_status" if value.name == "status_from" else value.name
                params[param] = {}
                return f":{param}[]" if param in LISTS else f":{param}"
            before = sql[: match.start()].rstrip()
            if before.endswith("LIMIT"):
                base = "limit"
            elif before.endswith("OFFSET"):
                base = "offset"
            else:
                base = re.sub(r"(_\d+)+$", "", bind)
                if before.endswith("+"):
                    base = "one"
            param, n = base, 1
            while param in params and params[param].get("value", ...) != value:
                n += 1
                param = f"{base}_{n}"
            params[param] = {"value": value}
            return f":{param}"

        text = re.sub(token, one, sql)
        out[name] = _spec(name, _use_macros(text, columns), params)
    return out


def _spec(name: str, sql: str, params: dict) -> dict:
    repeat = {}
    if name in ("ready.add", "blocked.add"):
        row = _ROWS.search(sql).group(1)
        sql = sql.replace(row, "{rows}")
        repeat = {"rows": {"sql": row, "separator": ", "}}
    typed = {}
    for param, spec in params.items():
        kind = "text" if param == "expected_status" else TYPES[param]
        typed[param] = {"type": kind, **({"list": True} if param in LISTS else {}), **spec}
        if repeat and re.search(rf":{param}\b", repeat["rows"]["sql"]):
            typed[param]["in"] = "rows"
    return {"sql": sql, "params": typed, **({"repeat": repeat} if repeat else {})}


# --------------------------------------------------------------------------------------------
# Django
# --------------------------------------------------------------------------------------------


class _Captured(Exception):
    pass


def django_columns() -> dict:
    from sqlery.django_sqlery import models as m

    return {
        name: qualified(model._meta.db_table, [f.column for f in model._meta.concrete_fields], '"')
        for name, model in {
            "queued_job": m.QueuedJob, "job_history": m.JobHistory, "job_all": m.JobAll,
            "job_ready": m.JobReady, "job_attempt": m.JobAttempt, "worker": m.Worker,
            "tag_lock": m.TagLock,
        }.items()
    }


def _django_markers() -> dict:
    """A distinct value of the right type for every parameter."""
    out = {}
    for i, (name, kind) in enumerate(TYPES.items()):
        out[name] = {
            "bigint": 7_000_000_000 + i,
            "integer": 1_900_000_000 + i,
            "smallint": 30_000 + i,
            "timestamptz": dt.datetime(2099, 1, 1, 1, 1, 1, i + 1, tzinfo=dt.UTC),
            "uuid": uuid.UUID(int=2**120 + i),
            "text": f"\u00a7{name}",
            "double": 1_000_000.5 + i,
            "json": [f"\u00a7{name}"],
        }[kind]
    out["expected_status"] = "\u00a7expected_status"
    return out


@contextmanager
def _first_statement(connection):
    """Yields a dict that receives the first statement run inside, which is not executed."""
    got: dict = {}

    def wrapper(execute, sql, params, many, context):
        if sql.split()[0] in ("SAVEPOINT", "RELEASE", "ROLLBACK", "BEGIN", "SET"):
            return execute(sql, params, many, context)
        got["sql"], got["params"] = sql, params
        raise _Captured

    from django.db import transaction

    try:
        with transaction.atomic(), connection.execute_wrapper(wrapper):
            yield got
    except _Captured:
        pass


def django_calls(vendor: str) -> dict:
    """``{name: function running the ORM expression}``; ``m`` maps a parameter to its marker."""
    from django.db import models as dm
    from django.db.models import F, Min, Q

    from sqlery.contract import worker as worker_contract
    from sqlery.core.ready import SLOTS
    from sqlery.django_sqlery import models as m
    from sqlery.django_sqlery.db_compat import atomic_claim_job_queryset as claimable

    pg = vendor == "postgresql"
    v = _django_markers()
    job_id, now, created_at = v["job_id"], v["now"], v["created_at"]
    jobs, ready, attempts = m.QueuedJob.objects, m.JobReady.objects, m.JobAttempt.objects
    workers, any_job, blocked = m.Worker.objects, m.JobAll.objects, m.JobBlocked.objects
    due = ready.filter(queue_name__in=[v["queues"]]).filter(
        Q(scheduled_at__isnull=True) | Q(scheduled_at__lte=now)
    )
    order = ("-priority", "created_at", "job_id")
    serial = jobs.filter(
        id=dm.OuterRef("job_id"), created_at=dm.OuterRef("created_at"), allow_parallel=False
    )
    in_locked = Q(queue_name__in=[v["locked_queues"]]) & dm.Exists(serial)
    is_open = {"finished_at__isnull": True}
    entry = {c: v[c] for c in ("slot", "job_id", "queue_name", "priority", "created_at",
                               "scheduled_at")}
    worker_row = workers.filter(node_id=v["node_id"], pid=v["pid"])
    beat = {c: v[c] for c in ("status", "current_job_id", "last_heartbeat")}
    count = {"jobs_processed": v["jobs_processed"]}
    busy = {"total_busy_seconds": v["total_busy_seconds"]}
    failed = {c: v[c] for c in ("finished_at", "duration_seconds", "error", "traceback",
                                "termination_reason", "runs", *ATTEMPT)}
    started = any_job.filter(
        status__in=["running", "success", "failed"], started_at__gte=v["since"],
        started_at__isnull=False,
    )

    def page(qs):
        return lambda: list(claimable(qs).order_by(*order)[: v["limit"]])

    def create(model, **values):
        return lambda: model(**values).save(force_insert=True)

    def at(name, call):
        """``call`` with the clock (``auto_now`` fields) stopped at a parameter's marker."""
        def run():
            from django.utils import timezone

            original, timezone.now = timezone.now, lambda: v[name]
            try:
                return call()
            finally:
                timezone.now = original
        return run

    def saved_worker():
        row = m.Worker(id=v["worker_id"], **beat)
        row._state.adding = False
        row.save(update_fields=["status", "current_job_id", "last_heartbeat"])

    q = {
        "ready.page": page(due),
        "ready.page.after": page(due.exclude(job_id__in=[v["exclude_ids"]])),
        "ready.page.after.serial": page(
            due.exclude(job_id__in=[v["exclude_ids"]]).exclude(in_locked)
        ),
        "ready.any_claimable": due.exists,
        "ready.next_due": lambda: ready.filter(
            queue_name__in=[v["queues"]], scheduled_at__gt=now
        ).aggregate(m=Min("scheduled_at")),
        "ready.delete_entry": ready.filter(slot__in=[v["slot"]], job_id=job_id).delete,
        "ready.delete_job": ready.filter(slot__in=SLOTS, job_id=job_id).delete,
        "ready.delete_jobs": ready.filter(slot__in=SLOTS, job_id__in=[v["job_ids"]]).delete,
        "ready.add": lambda: ready.bulk_create([m.JobReady(**entry)], ignore_conflicts=True),
        "blocked.delete_job": blocked.filter(job_id=job_id).delete,
        "blocked.delete_jobs": blocked.filter(job_id__in=[v["job_ids"]]).delete,
        "blocked.dependents": lambda: list(
            blocked.filter(dependency_id__in=[v["dependency_ids"]])
            .values_list("job_id", "created_at").distinct()
        ),
        "blocked.add": lambda: blocked.bulk_create(
            [m.JobBlocked(job_id=job_id, dependency_id=v["dependency_id"],
                          created_at=created_at, blocked_at=v["blocked_at"])],
            ignore_conflicts=True,
        ),
        "job.by_id": lambda: jobs.get(id=job_id),
        "job.by_key": lambda: list(jobs.filter(id=job_id, created_at=created_at)),
        "job.by_key.first": jobs.filter(id=job_id, created_at=created_at).first,
        "job.by_ids": lambda: list(jobs.filter(id__in=[v["job_ids"]])),
        "job.queued_by_id": jobs.filter(id=job_id, status="queued").first,
        "job.waiting_by_id": jobs.waiting().filter(id=job_id).first,
        "job.waiting_with_ttl": lambda: list(jobs.waiting().filter(ttl__isnull=False)),
        "job.lock_for_claim": lambda: (
            (lambda qs: qs.select_for_update(skip_locked=True) if pg else qs)(
                jobs.filter(id=job_id, created_at=created_at)
            ).values_list("status", "version").first()
        ),
        "job.request_revoke": lambda: jobs.running().filter(id=job_id).update(
            termination_reason="revoke_requested"
        ),
        "job.revoke_requested": jobs.running().filter(
            id=job_id, termination_reason="revoke_requested"
        ).exists,
        "job.failed_by_id": jobs.filter(id=job_id, status="failed")
        .values("created_at", "termination_reason").first,
        "job.fail_in_place.versioned": lambda: jobs.filter(
            id=job_id, created_at=created_at, version=v["expected_version"]
        ).update_in_place(status="failed", version=F("version") + 1, **failed),
        "history.by_id": m.JobHistory.objects.filter(id=job_id).first,
        "any_job.ids": lambda: list(
            any_job.filter(id__in=[v["job_ids"]]).values_list("id", flat=True)
        ),
        "any_job.by_ids": lambda: list(any_job.filter(id__in=[v["job_ids"]])),
        "any_job.latest_retry": any_job.filter(parent_job_id=job_id)
        .order_by("-created_at", "-id").first,
        "any_job.parent": any_job.filter(id=job_id).order_by()
        .values_list("parent_job_id", flat=True).first,
        "attempt.is_open": attempts.filter(job_id=job_id, **is_open).exists,
        "attempt.open": create(
            m.JobAttempt, **{c: v[c] for c in (
                "job_id", "token", "worker_id", "worker_pid", "claimed_at", "node_id")}
        ),
        "attempt.open_of_job": attempts.filter(job_id=job_id, **is_open).order_by("-id").first,
        "attempt.open_of_jobs": lambda: list(
            attempts.filter(job_id__in=[v["job_ids"]], **is_open)
        ),
        "attempt.open_of_jobs.ordered": lambda: list(
            attempts.filter(job_id__in=[v["job_ids"]], **is_open).order_by("id")
        ),
        "attempt.running_ids": lambda: list(
            attempts.filter(job_id__in=[v["job_ids"]], **is_open).values_list("job_id", flat=True)
        ),
        "attempt.owners": lambda: list(
            attempts.filter(job_id__in=[v["job_ids"]], **is_open)
            .values_list("job_id", "worker_id", "claimed_at")
        ),
        "attempt.close": lambda: attempts.filter(
            id=v["attempt_id"], token=v["token"], **is_open
        ).update(finished_at=now, outcome=v["outcome"]),
        "attempt.close_open": lambda: attempts.filter(job_id=job_id, **is_open).update(
            finished_at=now, outcome=v["outcome"]
        ),
        "attempt.set_child_pid": lambda: attempts.filter(**is_open).filter(
            id=v["attempt_id"], token=v["token"]
        ).update(child_pid=v["child_pid"]),
        "attempt.set_child_pid.by_job": lambda: attempts.filter(**is_open).filter(
            job_id=job_id
        ).update(child_pid=v["child_pid"]),
        "queue.running_timeouts": lambda: list(
            jobs.running().filter(queue_name=v["queue_name"]).values_list("id", "timeout_seconds")
        ),
        "tag_lock.existing": lambda: list(
            m.TagLock.objects.filter(tag__in=[v["tags"]]).values_list("tag", flat=True)
        ),
        "tag_lock.lock": lambda: list(
            (lambda qs: qs.select_for_update(skip_locked=True) if pg else qs)(
                m.TagLock.objects.filter(tag__in=[v["tags"]])
            )
        ),
        "tag_lock.limits": lambda: list(
            m.TagLock.objects.filter(concurrency_limit__isnull=False)
            .values_list("tag", "concurrency_limit")
        ),
        "worker.by_address": worker_row.first,
        "worker.by_id": workers.filter(id=v["worker_id"]).first,
        "worker.by_ids": lambda: list(workers.filter(id__in=[v["worker_ids"]])),
        "worker.beat": lambda: worker_row.update(**beat),
        "worker.beat.count": lambda: worker_row.update(**beat, **count),
        "worker.beat.count.busy": lambda: worker_row.update(**beat, **count, **busy),
        "worker.claimed": at("last_heartbeat", saved_worker),
        "worker.release": lambda: workers.filter(
            id=v["worker_id"], current_job_id=job_id
        ).update(**worker_contract.release_fields()),
        "registry.add": at("entered_at", create(
            m.JobRegistry, job_id=job_id, registry_type=v["registry_type"],
            metadata=v["metadata"],
        )),
        "schedule.next_run": lambda: m.ScheduledTask.objects.filter(
            enabled=True, next_run_at__isnull=False, queue_name__in=[v["queues"]]
        ).aggregate(m=Min("next_run_at")),
    }
    if pg:
        entries = ready.filter(slot__in=SLOTS, job_id=job_id)
        q["ready.lock_job"] = lambda: list(entries.select_for_update(skip_locked=True))
        q["ready.has_job"] = entries.exists
        q["job.waiting_dependents"] = lambda: list(
            jobs.waiting().filter(dependencies__contains=v["dependency_list"])
        )
        q["tag.running"] = jobs.running().filter(tags__contains=v["tag_list"]).count
        q["tag.started"] = started.filter(tags__contains=v["tag_list"]).count
    else:
        q["job.waiting_dependents"] = lambda: list(
            jobs.waiting().exclude(dependencies=[]).exclude(dependencies__isnull=True)
        )
        q["tag.running"] = lambda: list(jobs.running().values_list("tags", flat=True))
        q["tag.started"] = lambda: list(started.values_list("tags", flat=True))
    # Several jobs at once: the parenthesised pairs of one repeated group.
    q["job.by_keys"] = lambda: list(
        jobs.filter(Q(id=job_id, created_at=created_at) | Q(id=v["job_ids"], created_at=now))
    )
    return q


def django_finish_statements() -> dict:
    """``finish.*``: the statements ``history.move`` composes for the usual transitions."""
    from sqlery.django_sqlery import history

    v = _django_markers()
    ran = ("finished_at", "duration_seconds", "runs")
    error = ("error", "traceback", "termination_reason")
    versioned = (v["expected_version"], None, False)
    waiting = (v["expected_version"], None, True)
    settle = (None, v["expected_status"], False)
    out = {}

    def statements(columns, fences):
        given = {c: v[c] for c in columns}
        return history._move_statements(job_id=v["job_id"], created_at=v["created_at"],
                                        status=v["status"], values=given,
                                        expected_version=fences[0], require_status=fences[1],
                                        require_idle=fences[2])

    original = history.timezone
    history.timezone = SimpleNamespace(now=lambda: v["now"])
    try:
        for name, columns, fences in (
            ("success.versioned", (*ran, "output", *ATTEMPT), versioned),
            ("success.no_attempt.versioned", (*ran, "output"), versioned),
            ("failed.versioned", (*ran, *error, *ATTEMPT), versioned),
            ("failed.no_attempt.versioned", (*ran, *error), versioned),
            ("waiting", (*ran, *error), waiting),
            ("settle", ("termination_reason",), settle),
        ):
            out["finish.insert." + name] = statements(columns, fences)[1]
        for name, fences in (
            (".versioned", versioned), (".waiting", waiting), (".settle", settle),
        ):
            lock, _, delete = statements((), fences)
            out["finish.lock" + name] = lock
            out["finish.delete" + name] = delete
    finally:
        history.timezone = original
    return out


def django_refs(connection) -> dict:
    """``{name: {"sql", "params", "repeat"}}`` as Django renders it on ``connection``."""
    vendor = connection.vendor
    by_value = {}
    for name, value in _django_markers().items():
        by_value[_plain(value)] = name
        if isinstance(value, dt.datetime):
            by_value[str(connection.ops.adapt_datetimefield_value(value))] = name
    columns = django_columns()
    captured = {}
    for name, call in django_calls(vendor).items():
        with _first_statement(connection) as got:
            call()
        captured[name] = (got["sql"], got["params"])
    captured.update(django_finish_statements())
    if vendor != "postgresql":  # history.move locks the row on PostgreSQL only
        captured = {n: s for n, s in captured.items() if not n.startswith("finish.lock")}
    out = {}
    for name, (sql, args) in captured.items():
        params: dict = {}
        rest = iter(args or ())

        def one(match, rest=rest, params=params):
            value = next(rest)
            param = by_value.get(_plain(value))
            if param is None:
                return _literal(value, vendor)
            params[param] = {}
            return f":{param}[]" if param in LISTS and name != "job.by_keys" else f":{param}"

        text = re.sub("%s", one, sql)
        text = text.replace(str(_django_markers()["limit"]), ":limit")
        if ":limit" in text:
            params["limit"] = {}
        out[name] = _spec(name, _use_macros(text, columns), params)
    # Two pairs were rendered: keep the first as the repeated group.
    pairs = out["job.by_keys"]
    first = re.search(r"\(\([^()]*\)", pairs["sql"]).group(0)[1:]
    pairs["sql"] = re.sub(r"\(\([^()]*\) OR \([^()]*\)\)", "({rows})", pairs["sql"])
    pairs["repeat"] = {"rows": {"sql": first, "separator": " OR "}}
    pairs["params"] = {
        n: {"type": TYPES[n], "in": "rows"} for n in ("created_at", "job_id")
    }
    return out


def _plain(value):
    """A hashable form of a parameter, whether or not Django has adapted it."""
    value = getattr(value, "obj", value)  # psycopg Jsonb
    if isinstance(value, uuid.UUID):
        return value.hex
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value.startswith("["):
        return json.dumps(json.loads(value), ensure_ascii=False)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _literal(value, vendor: str) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return ("true" if value else "false") if vendor == "postgresql" else str(int(value))
    if isinstance(value, int):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


# --------------------------------------------------------------------------------------------
# Writing the file
# --------------------------------------------------------------------------------------------


def merge(catalogue: dict, target: str, refs: dict, columns: dict) -> dict:
    """``catalogue`` with the queries of ``target`` replaced by ``refs``."""
    mode = target.split(".")[0]
    catalogue["columns"][mode] = {
        name: [part.rsplit(".", 1)[1].strip('"') for part in text.split(", ")]
        for name, text in columns.items()
    }
    queries = catalogue["queries"]
    for query in queries.values():
        query["sql"].pop(target, None)
    for name, ref in refs.items():
        query = queries.setdefault(name, {"doc": "", "params": {}, "sql": {}})
        for param, spec in ref["params"].items():
            known = query["params"].setdefault(param, spec)
            assert known == spec, (name, param, known, spec)
        query["sql"][target] = ref["sql"]
        if "repeat" in ref:
            rows = query.setdefault("repeat", {"rows": {"separator": "", "sql": {}}})["rows"]
            rows["separator"] = ref["repeat"]["rows"]["separator"]
            rows["sql"][target] = ref["repeat"]["rows"]["sql"]
    catalogue["queries"] = {n: q for n, q in sorted(queries.items()) if q["sql"]}
    return catalogue


def main(target: str) -> None:
    from sqlery.sql import CATALOGUE_PATH

    mode, dialect = target.split(".")
    if mode == "standalone":
        refs, columns = standalone_refs(dialect), standalone_columns()
    else:
        import django

        django.setup()
        from django.db import connection

        assert connection.vendor == dialect
        refs, columns = django_refs(connection), django_columns()
    catalogue = json.loads(CATALOGUE_PATH.read_text(encoding="utf-8"))
    text = json.dumps(merge(catalogue, target, refs, columns), indent=1, ensure_ascii=False)
    CATALOGUE_PATH.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    import os
    import sys

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")
    main(sys.argv[1])
