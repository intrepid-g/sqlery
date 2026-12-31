"""The SQL catalogue (``sqlery/sql/catalogue.json``) and the code that runs it.

The first part compares the file with what SQLAlchemy and Django render for the same queries,
so it cannot drift from the models. The second part checks what running it without the ORM must
preserve: the same objects, and the ORM path for whoever listens to the ORM's writes.
"""

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from sqlery.sql import Statement, available, catalogue
from tests import sql_catalogue_refs as refs
from tests.test_ready_queue_139 import (  # noqa: F401  (fixture used by name)
    mode,
)


# ---- the file says what the ORMs say ---------------------------------------------------------
def _same(target, found, columns):
    queries = catalogue()["queries"]
    assert catalogue()["columns"][target.split(".")[0]] == {
        name: [part.rsplit(".", 1)[1].strip('"') for part in text.split(", ")]
        for name, text in columns.items()
    }
    assert {n for n in queries if available(n, target)} == set(found)
    for name, ref in found.items():
        assert queries[name]["sql"][target] == ref["sql"], name
        for param, spec in ref["params"].items():
            assert queries[name]["params"][param] == spec, (name, param)
        if "repeat" in ref:
            rows = queries[name]["repeat"]["rows"]
            assert rows["sql"][target] == ref["repeat"]["rows"]["sql"], name
            assert rows["separator"] == ref["repeat"]["rows"]["separator"], name


@pytest.mark.parametrize("dialect", ["postgresql", "sqlite"])
def test_standalone_text_is_what_sqlalchemy_renders(dialect):
    _same(f"standalone.{dialect}", refs.standalone_refs(dialect), refs.standalone_columns())


def _django_text(vendor):
    import django
    from django.db import connection

    if django.VERSION < (6, 1):
        # Same queries, other spelling: "U0" unquoted, NOT "x" for "x" = 0.
        pytest.skip("the file has the text of Django 6.1")
    if connection.vendor != vendor:
        pytest.skip(f"this run is on {connection.vendor}")
    _same(f"django.{vendor}", refs.django_refs(connection), refs.django_columns())


@pytest.mark.django_db(transaction=True)
def test_django_sqlite_text_is_what_django_renders():
    _django_text("sqlite")


@pytest.mark.postgres
@pytest.mark.skipif(not os.environ.get("SQLERY_TEST_PG_URL"), reason="SQLERY_TEST_PG_URL not set")
@pytest.mark.django_db(transaction=True)
def test_django_postgresql_text_is_what_django_renders():
    _django_text("postgresql")


# ---- the loader ------------------------------------------------------------------------------
def test_every_query_is_documented_and_renders_for_each_of_its_targets():
    data = catalogue()
    types = {t for names in data["format"]["types"] for t in names.split(", ")}
    for name, query in data["queries"].items():
        assert query["doc"], name
        params = {}
        for param, spec in query["params"].items():
            assert spec["type"] in types, (name, param)
            if spec.get("in") != "rows" and "value" not in spec:
                params[param] = [1, 2] if spec.get("list") else 1
        if "repeat" in query:
            row = {n: 1 for n, s in query["params"].items() if s.get("in") == "rows"}
            params["rows"] = [row, row]
        for target in query["sql"]:
            columns = {t: "x" for t in data["columns"][target.split(".")[0]]}
            sql, args = Statement(name, target, "%s", columns, {})(params)
            assert sql.count("%s") == len(args), (name, target)
            assert not re.search(r"\{|(?<!:):[a-z]", sql), (name, target)


def test_a_list_renders_one_placeholder_per_value_and_matches_nothing_when_empty():
    query = Statement("ready.delete_jobs", "django.sqlite", "%s", {}, {})
    sql, args = query({"job_ids": [7, 8]})
    assert "(%s, %s)" in sql and args == (7, 8)
    sql, args = query({"job_ids": []})
    assert "(NULL)" in sql and args == ()


# ---- the same objects ------------------------------------------------------------------------
@contextmanager
def _signal(signal, sender):
    seen = []

    def listener(sender, **kwargs):
        seen.append(kwargs.get("instance"))

    signal.connect(listener, sender=sender)
    try:
        yield seen
    finally:
        signal.disconnect(listener, sender=sender)


def _attrs(obj):
    return {
        k: (v, type(v)) for k, v in vars(obj).items() if k not in ("_state", "_sa_instance_state")
    }


@pytest.fixture
def standalone(tmp_path):
    from sqlery.fastapi_sqlery import database as db_mod
    from sqlery.fastapi_sqlery.backend import SQLAlchemyBackend

    db_mod._engine = None
    db_mod.init_database(f"sqlite:///{tmp_path / 'cat.db'}")
    try:
        yield SQLAlchemyBackend()
    finally:
        db_mod.get_engine().dispose()
        db_mod._engine = None


def test_standalone_objects_equal_the_orms(standalone):
    from sqlalchemy import inspect, select

    from sqlery.core import lean
    from sqlery.core.models import QueuedJob

    session_of = standalone._get_session
    with session_of() as session:
        session.add(QueuedJob(
            task_path="x", kwargs={"a": "é"}, tags=["t"], meta={"n": [1, None]},
            scheduled_at=datetime.now(UTC) + timedelta(hours=1), queue_name="cat",
        ))
        session.commit()
    with session_of() as session:
        orm = session.execute(select(QueuedJob)).scalars().one()
    with session_of() as session:
        ours = lean.first(session, "job.by_id", QueuedJob, job_id=orm.id)
    assert _attrs(ours) == _attrs(orm)
    a, b = inspect(ours), inspect(orm)
    assert (a.detached, a.key, a.modified, a.unloaded) == (
        b.detached, b.key, b.modified, b.unloaded,
    )
    ours.priority = 9  # usable like any detached object
    with session_of() as session:
        session.merge(ours)
        session.commit()
    with session_of() as session:
        assert session.get(QueuedJob, a.identity).priority == 9


@pytest.fixture
def django_backend(settings):
    from sqlery.django_sqlery.backend import DjangoBackend

    return DjangoBackend()


def _django_job(**kw):
    from sqlery.django_sqlery.models import QueuedJob

    return QueuedJob.objects.create(
        task_path="x", kwargs={"a": "é"}, queue_name="cat", tags=["t"], **kw
    )


@pytest.mark.django_db(transaction=True)
def test_django_objects_equal_the_orms(django_backend):
    from django.db.models.signals import post_init

    from sqlery.django_sqlery import lean
    from sqlery.django_sqlery.models import QueuedJob, Worker

    worker = Worker.objects.create(node_id="n", pid=1)
    job = _django_job(worker=worker, scheduled_at=datetime.now(UTC))
    with _signal(post_init, QueuedJob) as seen:
        ours = lean.first("job.by_id", QueuedJob, job_id=job.id)
        assert seen == [ours]
    orm = QueuedJob.objects.get(id=job.id)
    assert _attrs(ours) == _attrs(orm)
    assert (ours._state.db, ours._state.adding) == (orm._state.db, orm._state.adding)
    assert ours.worker == worker


# ---- whoever listens to the ORM is still told ------------------------------------------------
@pytest.mark.django_db(transaction=True)
def test_django_signals_of_the_internal_tables_still_fire(django_backend):
    from django.db.models.signals import post_delete, post_save

    from sqlery.django_sqlery import ready
    from sqlery.django_sqlery.models import JobAttempt, JobReady, JobRegistry, Worker

    worker = Worker.objects.create(node_id="n", pid=1)
    job = _django_job()
    with (
        _signal(post_save, JobAttempt) as opened,
        _signal(post_save, JobRegistry) as registered,
        _signal(post_save, Worker) as saved,
        _signal(post_delete, JobReady) as taken,
    ):
        assert ready.delete_entry(job.id) == 1
        JobAttempt.open_new(job, worker_id=worker.id, worker_pid=1)
        django_backend.add_job_to_registry(job.id, "started", {"a": 1})
        worker.status = "busy"
        worker.save(update_fields=["status", "current_job_id", "last_heartbeat"])
    assert [a.job_id for a in opened] == [job.id]
    assert [r.metadata for r in registered] == [{"a": 1}]
    assert saved == [worker]
    assert len(taken) == 1  # Django clears its key once deleted


@pytest.mark.django_db(transaction=True)
def test_django_rows_are_the_same_with_and_without_listeners(django_backend):
    from django.db.models.signals import post_save

    from sqlery.django_sqlery.models import JobAttempt, JobRegistry

    def write():
        job = _django_job()
        JobAttempt.open_new(job, worker_id=None, worker_pid=3)
        django_backend.add_job_to_registry(job.id, "started")
        attempt = JobAttempt.objects.get(job_id=job.id)
        entry = JobRegistry.objects.get(job_id=job.id)
        volatile = {"_state", "id", "job_id", "token", "claimed_at", "entered_at"}
        return [
            {k: v for k, v in vars(row).items() if k not in volatile} for row in (attempt, entry)
        ]

    plain = write()
    with _signal(post_save, JobAttempt), _signal(post_save, JobRegistry):
        assert write() == plain


@pytest.mark.django_db(transaction=True)
def test_saving_a_deleted_worker_raises_as_the_orm_does():
    from django.db import DatabaseError

    from sqlery.django_sqlery.models import Worker

    worker = Worker.objects.create(node_id="n", pid=1)
    Worker.objects.all().delete()
    worker.id = worker.id or "0190d3c5-0000-7000-8000-000000000001"
    with pytest.raises(DatabaseError):
        worker.save(update_fields=["status", "current_job_id", "last_heartbeat"])


@pytest.mark.django_db(transaction=True)
def test_a_failed_write_marks_the_callers_transaction_for_rollback(django_backend):
    from django.db import DatabaseError, connection, transaction

    from sqlery.django_sqlery import lean
    from sqlery.django_sqlery.models import JobAttempt

    with transaction.atomic():
        with pytest.raises(DatabaseError):
            lean.insert(
                "attempt.open", JobAttempt, job_id=None, token="t", worker_id=None,
                worker_pid=None, node_id="n", claimed_at=datetime.now(UTC),
            )
        assert connection.needs_rollback
        transaction.set_rollback(True)


@pytest.mark.django_db(transaction=True)
def test_an_added_job_column_is_moved_to_history_by_the_composed_statement(monkeypatch):
    """A project may add a column to both job tables; the catalogue's INSERT does not know it."""
    from sqlery.django_sqlery import lean

    values = dict.fromkeys(("finished_at", "duration_seconds", "runs", "output"))
    assert lean.finish_queries(values, 1, None, False)
    lean._standard_columns.cache_clear()
    monkeypatch.setitem(
        catalogue()["columns"]["django"], "queued_job",
        catalogue()["columns"]["django"]["queued_job"][:-1],
    )
    try:
        assert lean.finish_queries(values, 1, None, False) is None
        job = _django_job()
        job.mark_success("done")
        from sqlery.django_sqlery.models import JobHistory

        assert JobHistory.objects.get(id=job.id).output == "done"
    finally:
        lean._standard_columns.cache_clear()


def test_standalone_mapper_listeners_still_see_heartbeats(standalone):
    from sqlalchemy import event

    from sqlery.core.models import Worker

    worker_id = "0190d3c5-0000-7000-8000-000000000001"
    seen = []

    def listener(mapper, connection, target):
        seen.append(target.status)

    standalone.update_worker_heartbeat(worker_id, status="idle")
    event.listen(Worker, "before_update", listener)
    try:
        standalone.update_worker_heartbeat(worker_id, status="busy", jobs_processed=3)
    finally:
        event.remove(Worker, "before_update", listener)
    assert seen == ["busy"]
    standalone.update_worker_heartbeat(worker_id, status="idle", jobs_processed=4)
    assert seen == ["busy"]
    with standalone._get_session() as session:
        from sqlalchemy import select

        row = session.execute(select(Worker)).scalars().one()
        assert (row.status, row.jobs_processed, row.current_job_id) == ("idle", 4, None)


def test_no_queue_means_nothing_due(mode):  # noqa: F811
    assert mode.backend.next_due_delay([]) is None
    assert mode.backend.has_claimable_ready([]) is False
    assert mode.backend.next_scheduled_run_at([]) is None
