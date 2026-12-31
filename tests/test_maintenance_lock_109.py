"""#109: an error during partition maintenance does not leave its advisory lock behind.

Standalone runs the maintenance in psycopg's implicit transaction, Django in autocommit, or in
the ``atomic`` block of a caller. In a transaction the failed statement aborts it, and the
unlock used to fail with it: the connection kept the session lock.
"""

from __future__ import annotations

import os
from contextlib import nullcontext

import psycopg
import pytest

from sqlery.core import maintenance, partitioning, scheduler
from tests.test_attempt_fencing_138 import DjangoMode, mode  # noqa: F401

PG_URL = os.environ.get("SQLERY_TEST_PG_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set"),
]

HISTORY = "sqlery_job_history"
ENSURE, RECLAIM = partitioning.ADVISORY_LOCK_ENSURE, partitioning.ADVISORY_LOCK_RECLAIM
MISSING = "sqlery_no_such_table"  # the first look at its partitions fails

FAILING = {
    "ensure_future": (
        ENSURE, lambda cur: partitioning.ensure_future_partitions(cur, MISSING, "1 day", 1)
    ),
    "ensure_live": (ENSURE, lambda cur: partitioning.ensure_live_partitions(cur, MISSING)),
    "reclaim": (
        RECLAIM, lambda cur: partitioning.reclaim_drained_partitions(cur, MISSING, "30 days")
    ),
    "reclaim_live": (
        RECLAIM, lambda cur: partitioning.reclaim_drained_live_partitions(cur, MISSING)
    ),
}


@pytest.fixture
def other(mode):  # noqa: F811
    """A second maintainer: its own connection to the same database."""
    with maintenance._raw_cursor(mode.backend) as cur:
        if cur is None:
            pytest.skip("this mode runs on SQLite")
        cur.execute("SELECT current_database()")
        (name,) = cur.fetchone()
    with psycopg.connect(PG_URL, dbname=name, autocommit=True) as conn:
        yield conn


def _is_free(conn, key):
    (got,) = conn.execute("SELECT pg_try_advisory_lock(%s)", [key]).fetchone()
    if got:
        conn.execute("SELECT pg_advisory_unlock(%s)", [key])
    return got


def _is_undefined_table(exc):
    return partitioning._is_db_error(exc, psycopg.errors.UndefinedTable)


@pytest.mark.parametrize("name", FAILING)
def test_the_lock_is_free_after_an_error(mode, other, name):  # noqa: F811
    key, run = FAILING[name]
    with pytest.raises(Exception) as caught:
        with maintenance._raw_cursor(mode.backend) as cur:
            run(cur)
    assert _is_free(other, key)
    assert _is_undefined_table(caught.value)  # the original error, not that of the unlock


@pytest.mark.parametrize("name", ["ensure_future", "ensure_live", "reclaim"])
def test_the_transaction_of_the_caller_keeps_its_work(mode, other, name):  # noqa: F811
    key, run = FAILING[name]
    if isinstance(mode, DjangoMode):
        from django.db import transaction

        block = transaction.atomic()
    else:
        block = nullcontext()  # raw_cursor() commits at its end
    try:
        with block, maintenance._raw_cursor(mode.backend) as cur:
            cur.execute("CREATE TABLE lock_109_work (id int)")
            with pytest.raises(Exception) as caught:
                run(cur)
            assert _is_undefined_table(caught.value)
            assert _is_free(other, key)
            seen = other.execute("SELECT to_regclass('lock_109_work')").fetchone()
            assert seen == (None,)  # not committed on the caller's behalf
        assert other.execute("SELECT to_regclass('lock_109_work')").fetchone() != (None,)
    finally:
        other.execute("DROP TABLE IF EXISTS lock_109_work")


@pytest.mark.parametrize("hook_commits", [False, True])
def test_a_failed_drop_that_was_only_logged(mode, other, hook_commits):  # noqa: F811
    """The handler goes on; in a transaction the aborted state must still reach the caller."""
    other.execute(
        f"CREATE TABLE {HISTORY}_old PARTITION OF {HISTORY}"
        " FOR VALUES FROM ('2020-01-01') TO ('2020-01-02')"
    )
    other.execute(f"CREATE VIEW {HISTORY}_kept AS SELECT id FROM {HISTORY}_old")

    def hook(cur, name):
        if hook_commits:
            cur.connection.commit()

    in_autocommit = isinstance(mode, DjangoMode)
    expected = (
        nullcontext() if in_autocommit else pytest.raises(psycopg.errors.InFailedSqlTransaction)
    )
    try:
        with expected, maintenance._raw_cursor(mode.backend) as cur:
            partitioning.reclaim_drained_partitions(cur, HISTORY, "30 days", hook)
        assert _is_free(other, RECLAIM)
    finally:
        other.execute(f"DROP TABLE {HISTORY}_old CASCADE")


def test_promotion_releases_its_lock(mode, other, monkeypatch):  # noqa: F811
    monkeypatch.setattr(scheduler, "_PROMOTION_LOOKAHEAD_SECONDS", "soon")
    with pytest.raises(Exception) as caught:
        with maintenance._raw_cursor(mode.backend) as cur:
            scheduler.promote_due_scheduled_jobs(cur)
    assert _is_free(other, scheduler.ADVISORY_LOCK_PROMOTE)
    assert not partitioning._is_db_error(caught.value, psycopg.errors.InFailedSqlTransaction)


def test_a_django_block_marked_for_rollback(mode, other):  # noqa: F811
    """Django's cursor refuses every statement then, the unlock included."""
    if not isinstance(mode, DjangoMode):
        pytest.skip("Django only")
    from django.db import transaction

    with transaction.atomic(), maintenance._raw_cursor(mode.backend) as cur:
        with pytest.raises(transaction.TransactionManagementError):
            with partitioning._releasing_lock(cur, RECLAIM):
                cur.execute("SELECT pg_advisory_lock(%s)", [RECLAIM])
                transaction.set_rollback(True)
        assert _is_free(other, RECLAIM)
