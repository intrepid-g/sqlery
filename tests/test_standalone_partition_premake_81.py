"""#81: the partition tick creates the daily history and attempt partitions in both modes.

``CREATE TABLE ... PARTITION OF`` takes no bound parameters. Django's cursor inlines them on the
client; the raw psycopg cursor of standalone mode sends them to the server, which rejects them.
"""

from __future__ import annotations

import os
import time

import pytest
from psycopg import sql as pgsql

from sqlery.core import maintenance, partitioning
from tests.test_attempt_fencing_138 import mode  # noqa: F401

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        not os.environ.get("SQLERY_TEST_PG_URL"), reason="SQLERY_TEST_PG_URL not set"
    ),
]

DAILY = ("sqlery_job_history", "sqlery_job_attempt")


@pytest.fixture
def pg(mode):  # noqa: F811
    with maintenance._raw_cursor(mode.backend) as cur:
        if cur is None:
            pytest.skip("this mode runs on SQLite")
    for table in DAILY:
        _drop_partitions(mode, table)
    # The tests compare partitions of "today": do not start one shortly before midnight.
    ((left,),) = _sql(
        mode, "SELECT extract(epoch FROM date_trunc('day', now()) + interval '1 day' - now())"
    )
    if left < 60:
        time.sleep(float(left) + 1)
    return mode


def _sql(mode, statement, params=None):
    with maintenance._raw_cursor(mode.backend) as cur:
        cur.execute(statement, params)
        return cur.fetchall() if cur.description else None


def _partitions(mode, table):
    rows = _sql(
        mode,
        "SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) FROM pg_inherits i"
        " JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = %s::regclass",
        [table],
    )
    return {name for name, bound in rows if bound != "DEFAULT"}


def _drop_partitions(mode, table):
    """As an install that ran for longer than the partitions made when it was created."""
    for name in _partitions(mode, table):
        _sql(mode, pgsql.SQL("DROP TABLE {}").format(pgsql.Identifier(name)))
    assert _partitions(mode, table) == set()


def test_the_tick_creates_the_daily_partitions(pg):
    created, _ = maintenance.partition_tick(pg.backend)

    assert created >= 16
    for table in DAILY:
        assert len(_partitions(pg, table)) == 8  # the current day and SQLERY_PARTITION_PREMAKE
    assert maintenance.partition_tick(pg.backend)[0] == 0


def test_new_rows_go_to_the_partition_of_their_day(pg):
    maintenance.partition_tick(pg.backend)
    pg.new_job()
    pg.backend.mark_job_success(pg.claim().id, output="3")

    for table in DAILY:
        ((partition,),) = _sql(
            pg, pgsql.SQL("SELECT tableoid::regclass::text FROM {}").format(pgsql.Identifier(table))
        )
        assert partition in _partitions(pg, table)


def test_rows_in_the_default_partition_block_their_own_day_only(pg, caplog, monkeypatch):
    """What an affected install holds: today's rows are already in the DEFAULT partition."""
    monkeypatch.setattr(partitioning.logger, "disabled", False)  # alembic's logging setup does
    pg.new_job()
    pg.backend.mark_job_success(pg.claim().id, output="3")

    maintenance.partition_tick(pg.backend)

    for table in DAILY:
        assert len(_partitions(pg, table)) == 7
        assert f"Partition attach conflict for {table}_" in caplog.text
        count = pgsql.SQL("SELECT count(*) FROM {}").format(pgsql.Identifier(table))
        assert _sql(pg, count)[0][0] == 1


def test_a_sub_daily_interval_works_too(pg):
    with maintenance._raw_cursor(pg.backend) as cur:
        assert partitioning.ensure_future_partitions(cur, DAILY[0], "1 hour", 3) == 4
    assert len(_partitions(pg, DAILY[0])) == 4
