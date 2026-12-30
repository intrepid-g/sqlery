"""#66: a claim blocked by a queue's lock costs the same however deep the queue is.

It used to read every waiting job page by page, locking them on PostgreSQL, so adding workers
to a queue of non-parallel jobs slowed it down.
"""

import time
from contextlib import contextmanager

import pytest

from tests.test_ready_queue_139 import DjangoMode, mode  # noqa: F401


@contextmanager
def _counted(mode):
    statements = []
    if isinstance(mode, DjangoMode):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            yield statements
        statements.extend(q["sql"] for q in captured.captured_queries)
        return
    from sqlalchemy import event

    from sqlery.fastapi_sqlery.database import get_engine

    def note(_conn, _cur, sql, *_a):
        statements.append(sql)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", note)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", note)


def _blocked_claim_cost(mode):
    with _counted(mode) as statements:
        assert mode.claim() is None
    return len(statements)


def test_a_blocked_claim_does_not_read_the_whole_queue(mode):
    holder = mode.new_job(allow_parallel=False)
    assert mode.claim().id == holder.id
    for _ in range(12):
        mode.new_job(allow_parallel=False)
    shallow = _blocked_claim_cost(mode)
    for _ in range(40):
        mode.new_job(allow_parallel=False)
    assert _blocked_claim_cost(mode) == shallow


def test_runnable_jobs_behind_a_deep_locked_queue_are_claimed_in_order(mode):
    holder = mode.new_job(allow_parallel=False)
    assert mode.claim().id == holder.id
    blocked = [mode.new_job(allow_parallel=False) for _ in range(25)]
    first = mode.new_job(allow_parallel=True)
    second = mode.new_job(allow_parallel=True)
    other = mode.new_job(queue_name="reports", allow_parallel=False)
    claimed = [mode.backend.claim_job(["default", "reports"], "trigger-test") for _ in range(4)]
    assert [j and j.id for j in claimed] == [first.id, second.id, other.id, None]
    assert mode.ready() == {j.id for j in blocked}
    for job in (holder, first, second):
        mode.finish(job if job is holder else next(c for c in claimed if c and c.id == job.id))
    assert mode.claim().id == blocked[0].id


def test_a_worker_claiming_from_the_queue_makes_others_skip_it_once(mode):
    """The lock being busy is remembered for the scan, not asked again for each job."""
    if not mode.pg:
        pytest.skip("needs PostgreSQL: SQLite takes no lock")
    for _ in range(30):
        mode.new_job(allow_parallel=False)
    parallel = mode.new_job(allow_parallel=True)
    with _hold_queue_lock(mode):
        started = time.monotonic()
        with _counted(mode) as statements:
            assert mode.claim().id == parallel.id
        assert time.monotonic() - started < 5
    assert len(statements) < 45


@contextmanager
def _hold_queue_lock(mode):
    import os

    import psycopg

    from sqlery.core.claiming import QUEUE_LOCK_PREFIX

    key = QUEUE_LOCK_PREFIX + "default"
    if isinstance(mode, DjangoMode):
        from django.db import connection

        cfg = connection.settings_dict
        conn = psycopg.connect(
            dbname=cfg["NAME"], user=cfg["USER"], password=cfg["PASSWORD"],
            host=cfg["HOST"], port=cfg["PORT"] or 5432,
        )
        conn.execute("INSERT INTO sqlery_tag_lock (tag) VALUES (%s)", (key,))
        conn.commit()
        conn.execute("SELECT 1 FROM sqlery_tag_lock WHERE tag = %s FOR UPDATE", (key,))
    else:
        conn = psycopg.connect(os.environ["SQLERY_TEST_PG_URL"])
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
    try:
        yield
    finally:
        conn.rollback()
        conn.close()
