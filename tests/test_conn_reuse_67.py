"""#67: a job child keeps its PostgreSQL connection, but nothing a job did to it.

Standalone children reconnected for every job. Now they keep the connection, like Django ones, and
in both modes the session is reset between jobs and dropped after a failed one.
"""

import os
from unittest.mock import MagicMock

import pytest

from sqlery.core import db_resilience, session_reset
from sqlery.core.db_resilience import configure_connection_resilience
from sqlery.core.pool import resolve_pool_settings
from sqlery.core.session_reset import finish_job_sessions
from tests.pg_url import sqlalchemy_pg_url

PG_URL = os.environ.get("SQLERY_TEST_PG_URL")


@pytest.fixture
def fake_engine(monkeypatch):
    from sqlery.fastapi_sqlery import database

    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine._sqlery_pg_guard_installed = True
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    return engine


def test_unchanged_settings_keep_the_pool(fake_engine):
    for _ in range(3):
        db_resilience._install_standalone_pg_settings({"lock_timeout": 1})
    assert fake_engine.dispose.call_count == 1


def test_changed_settings_replace_the_pool(fake_engine):
    db_resilience._install_standalone_pg_settings({"lock_timeout": 1, "statement_timeout": 2})
    db_resilience._install_standalone_pg_settings({"lock_timeout": 1})
    assert fake_engine.dispose.call_count == 2
    assert db_resilience._standalone_session_settings == {"lock_timeout": 1}


def test_a_forked_process_drops_the_inherited_pool(fake_engine, monkeypatch):
    """Even with equal settings: the inherited connections belong to the parent."""
    db_resilience._install_standalone_pg_settings({"lock_timeout": 1})
    monkeypatch.setattr(db_resilience.os, "getpid", lambda: -1)
    db_resilience._install_standalone_pg_settings({"lock_timeout": 1})
    assert fake_engine.dispose.call_count == 2


@pytest.fixture
def pg_engine(monkeypatch):
    from sqlery import compat
    from sqlery.fastapi_sqlery import database
    from sqlery.fastapi_sqlery.backend import SQLAlchemyBackend

    monkeypatch.setattr(database, "_engine", None)
    database.init_database(sqlalchemy_pg_url(PG_URL))
    monkeypatch.setattr(compat, "_backend", SQLAlchemyBackend())
    monkeypatch.setattr(db_resilience, "_django_connection", None)
    engine = database.get_engine()
    yield engine
    from sqlalchemy import text

    with engine.connect() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
        conn.commit()
    engine.dispose()


def _session(engine):
    from sqlalchemy import text

    with engine.connect() as conn:
        return (
            conn.execute(text("SELECT pg_backend_pid()")).scalar(),
            conn.execute(text("SHOW statement_timeout")).scalar(),
        )


@pytest.mark.postgres
@pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set")
def test_jobs_share_a_session_and_survive_a_dropped_one(pg_engine):
    from sqlalchemy import create_engine, text

    configure_connection_resilience()
    worker_pid, worker_timeout = _session(pg_engine)
    assert worker_timeout == "30s"

    configure_connection_resilience(for_job_child=True)
    first = _session(pg_engine)
    assert first[0] != worker_pid and first[1] == "0"  # user queries are not limited
    configure_connection_resilience(for_job_child=True)
    assert _session(pg_engine) == first

    admin = create_engine(sqlalchemy_pg_url(PG_URL))
    with admin.connect() as conn:
        conn.execute(text("SELECT pg_terminate_backend(:p)"), {"p": first[0]})
    admin.dispose()
    configure_connection_resilience(for_job_child=True)
    replaced = _session(pg_engine)
    assert replaced[0] != first[0] and replaced[1] == "0"


# ---- what a job leaves behind --------------------------------------------------------------
DIRTY = [
    "SET lock_timeout = '1ms'",
    "SET search_path = 'nowhere'",
    "SET TIME ZONE 'Asia/Tokyo'",
    "CREATE TEMP TABLE leak (i int)",
    "SELECT pg_advisory_lock(42)",
]
STATE = (
    "SELECT pg_backend_pid(), current_setting('lock_timeout'), current_setting('search_path'), "
    "current_setting('TimeZone'), to_regclass('pg_temp.leak')::text, "
    "(SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid())"
)


class _Standalone:
    def __init__(self, engine):
        self.engine = engine

    def run(self, *statements):
        from sqlalchemy import text

        with self.engine.connect() as conn:
            for sql in statements:
                result = conn.execute(text(sql))
            row = result.fetchone() if result.returns_rows else None
            conn.commit()
        return row


class _Django:
    def run(self, *statements):
        from django.db import connection

        with connection.cursor() as cursor:
            for sql in statements:
                cursor.execute(sql)
            return cursor.fetchone() if cursor.description else None


@pytest.fixture(
    params=["standalone", pytest.param("django", marks=pytest.mark.django_db(transaction=True))]
)
def session(request):
    if request.param == "standalone":
        yield _Standalone(request.getfixturevalue("pg_engine"))
        return
    from django.db import connection

    if connection.vendor != "postgresql":
        pytest.skip("needs Django on PostgreSQL")
    yield _Django()
    connection.close()


needs_pg = [
    pytest.mark.postgres,
    pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set"),
]


class TestAfterAJob:
    pytestmark = needs_pg

    def test_the_next_job_finds_a_clean_session_on_the_same_connection(self, session):
        configure_connection_resilience(for_job_child=True)
        before = session.run(STATE)
        session.run(*DIRTY)
        assert session.run(STATE)[1:] != before[1:]
        finish_job_sessions(discard=False)
        configure_connection_resilience(for_job_child=True)
        assert session.run(STATE) == before

    def test_a_failed_job_costs_its_connection(self, session):
        before = session.run(STATE)
        finish_job_sessions(discard=True)
        assert session.run(STATE)[0] != before[0]

    def test_a_session_that_cannot_be_cleaned_is_replaced(self, session, monkeypatch):
        before = session.run(STATE)
        monkeypatch.setattr(session_reset, "RESET_SESSION_SQL", "SELECT nope FROM nowhere")
        finish_job_sessions(discard=False)
        assert session.run(STATE)[0] != before[0]

    def test_a_dead_connection_is_replaced(self, session):
        import psycopg

        before = session.run(STATE)
        with psycopg.connect(PG_URL, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (before[0],))
        finish_job_sessions(discard=False)
        assert session.run(STATE)[0] != before[0]


@pytest.mark.postgres
@pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set")
@pytest.mark.django_db(transaction=True)
def test_the_projects_connection_setup_is_replayed():
    from django.db import connection
    from django.db.backends.signals import connection_created

    if connection.vendor != "postgresql":
        pytest.skip("needs Django on PostgreSQL")

    def tenant(connection, **_):
        with connection.cursor() as cursor:
            cursor.execute("SET search_path = 'tenant', 'public'")

    connection.close()
    connection_created.connect(tenant)
    try:
        session = _Django()
        before = session.run(STATE)
        assert before[2] == "tenant, public"
        session.run(*DIRTY)
        finish_job_sessions(discard=False)
        after = session.run(STATE)
        assert after[0] == before[0] and after[2:] == before[2:]
    finally:
        connection_created.disconnect(tenant)
        connection.close()


def test_a_job_that_still_holds_a_connection_gets_a_new_pool(monkeypatch):
    engine = MagicMock()
    engine.pool.checkedout.return_value = 1
    monkeypatch.setattr(session_reset, "_django_postgres_connections", list)
    monkeypatch.setattr(session_reset, "_standalone_postgres_engine", lambda: engine)
    finish_job_sessions(discard=False)
    engine.dispose.assert_called_once_with()


@pytest.mark.parametrize(
    "max_tasks, reuse, expected",
    [(None, None, 100), (50, None, 50), (None, 1, 1), (None, 0, None), (None, "0", None)],
)
def test_the_default_refresh_rate(max_tasks, reuse, expected):
    assert resolve_pool_settings("prefork", max_tasks, None, reuse).db_reuse_max == expected
