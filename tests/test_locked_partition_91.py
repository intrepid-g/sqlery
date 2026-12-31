"""#91: a partition that cannot be dropped now does not end the partition tick, in either mode.

Django's cursor raises Django's own exceptions, with the psycopg error as their cause; the
handlers of ``core/partitioning.py`` caught psycopg's only.
"""

from __future__ import annotations

import os

import psycopg
import pytest

from sqlery.core import maintenance, partitioning
from tests.test_attempt_fencing_138 import mode  # noqa: F401

PG_URL = os.environ.get("SQLERY_TEST_PG_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set"),
]

LIVE, HISTORY = "sqlery_queued_job", "sqlery_job_history"


def _sql(mode, statement):  # noqa: F811
    with maintenance._raw_cursor(mode.backend) as cur:
        cur.execute(statement)
        return cur.fetchall() if cur.description else None


@pytest.fixture
def pg(mode):  # noqa: F811
    with maintenance._raw_cursor(mode.backend) as cur:
        if cur is None:
            pytest.skip("this mode runs on SQLite")
    yield mode
    for table in (LIVE, HISTORY):
        for day in (1, 2):
            _sql(mode, f"DROP TABLE IF EXISTS {table}_old{day} CASCADE")


def _two_drained(mode, table):  # noqa: F811
    """Two partitions of long ago without a row; they are looked at in this order."""
    for day in (1, 2):
        _sql(
            mode,
            f"CREATE TABLE {table}_old{day} PARTITION OF {table}"
            f" FOR VALUES FROM ('2020-01-0{day}') TO ('2020-01-0{day + 1}')",
        )


def _left(mode, table):  # noqa: F811
    rows = _sql(
        mode, f"SELECT relname FROM pg_class WHERE relname LIKE '{table}\\_old_' ORDER BY 1"
    )
    return [name.removeprefix(f"{table}_") for (name,) in rows]


@pytest.fixture
def reader(pg):
    """A connection of another program to the same database."""
    ((name,),) = _sql(pg, "SELECT current_database()")
    with psycopg.connect(PG_URL, dbname=name) as conn:
        yield conn
        conn.rollback()


def test_the_tick_skips_a_locked_partition_and_drops_the_other(pg, reader):
    _two_drained(pg, LIVE)
    reader.execute(f"SELECT count(*) FROM {LIVE}_old1")  # its transaction stays open

    maintenance.partition_tick(pg.backend)
    assert _left(pg, LIVE) == ["old1"]

    reader.rollback()
    maintenance.partition_tick(pg.backend)
    assert _left(pg, LIVE) == []


@pytest.mark.parametrize("scan", ["before the lock", "under the lock"])
def test_a_scan_that_takes_too_long_skips_its_partition_only(pg, monkeypatch, scan):
    _two_drained(pg, LIVE)
    monkeypatch.setattr(partitioning, "RECLAIM_STATEMENT_TIMEOUT_MS", 300)
    real, looks = partitioning._partition_has_rows, []

    def slow(cur, name):
        if name.endswith("old1"):
            looks.append(name)
            if len(looks) == (1 if scan == "before the lock" else 2):
                cur.execute("SELECT pg_sleep(60)")
        return real(cur, name)

    monkeypatch.setattr(partitioning, "_partition_has_rows", slow)
    maintenance.partition_tick(pg.backend)
    assert _left(pg, LIVE) == ["old1"]


def test_any_other_database_error_skips_its_partition_only(pg, monkeypatch):
    _two_drained(pg, LIVE)
    real = partitioning._partition_has_rows

    def broken(cur, name):
        if name.endswith("old1"):
            cur.execute("SELECT 1/0")
        return real(cur, name)

    monkeypatch.setattr(partitioning, "_partition_has_rows", broken)
    maintenance.partition_tick(pg.backend)
    assert _left(pg, LIVE) == ["old1"]


def test_an_error_of_our_own_is_not_hidden(pg, monkeypatch):
    _two_drained(pg, LIVE)

    def wrong(cur, name):
        raise KeyError(name)

    monkeypatch.setattr(partitioning, "_partition_has_rows", wrong)
    with maintenance._raw_cursor(pg.backend) as cur, pytest.raises(KeyError):
        partitioning.reclaim_drained_live_partitions(cur, LIVE)


def test_a_drop_that_fails_after_retention_does_not_stop_the_next_one(pg):
    _two_drained(pg, HISTORY)
    _sql(pg, f"CREATE VIEW {HISTORY}_kept AS SELECT id FROM {HISTORY}_old1")  # refuses the drop
    with maintenance._raw_cursor(pg.backend) as cur:
        # Each statement on its own, as Django runs it: a failed one aborts nothing else.
        raw = cur.connection
        before = raw.autocommit
        if not before:
            raw.commit()
            raw.autocommit = True
        try:
            dropped = partitioning.reclaim_drained_partitions(cur, HISTORY, "30 days")
        finally:
            if not before:
                raw.autocommit = False
    assert dropped == 1
    assert _left(pg, HISTORY) == ["old1"]  # detached, for someone to look at


def test_a_standalone_error_and_djangos_are_the_same_error():
    from django.db.utils import OperationalError

    locked = psycopg.errors.LockNotAvailable("locked")
    wrapped = OperationalError("locked")
    wrapped.__cause__ = locked
    for exc in (locked, wrapped):
        assert partitioning._is_db_error(exc, psycopg.errors.LockNotAvailable)
        assert not partitioning._is_db_error(exc, psycopg.errors.QueryCanceled)
    assert not partitioning._is_db_error(OperationalError("locked"), psycopg.Error)
