"""#72: the standalone async claim follows the same rules as the sync claim.

It had its own loop, which ignored ``allow_parallel=False``, dependencies, tag limits and TTL.
"""

import asyncio
import threading
import time
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest

from tests.test_ready_queue_139 import async_mode  # noqa: F401


def _aclaim(m, queues=("default",)):
    return asyncio.run(m.abackend.aclaim_job(list(queues), "async-test"))


def test_async_claims_run_a_queue_of_non_parallel_jobs_one_at_a_time(async_mode):
    m = async_mode
    first, second = (m.new_job(allow_parallel=False) for _ in range(2))
    held = _aclaim(m)
    assert held.id == first.id
    assert _aclaim(m) is None
    assert m.ready() == {second.id}
    m.finish(held)
    assert _aclaim(m).id == second.id


def test_async_and_sync_claims_respect_each_other(async_mode):
    m = async_mode
    for _ in range(3):
        m.new_job(allow_parallel=False)
    held = _aclaim(m)
    assert m.claim() is None
    m.finish(held)
    held = m.claim()
    assert held is not None
    assert _aclaim(m) is None


def test_parallel_jobs_and_other_queues_pass_a_locked_queue(async_mode):
    m = async_mode
    m.new_job(allow_parallel=False)
    _aclaim(m)
    m.new_job(allow_parallel=False)
    parallel = m.new_job(allow_parallel=True)
    other = m.new_job(queue_name="reports", allow_parallel=False)
    got = [_aclaim(m, ("default", "reports")) for _ in range(3)]
    assert [j and j.id for j in got] == [parallel.id, other.id, None]


def test_async_claim_waits_for_dependencies(async_mode):
    m = async_mode
    parent = m.new_job()
    child = m.new_job(dependencies=[parent.id], priority=9)
    held = _aclaim(m)
    assert held.id == parent.id
    assert _aclaim(m) is None
    assert m.blocked() == {child.id}
    m.finish(held)
    assert _aclaim(m).id == child.id


def test_async_claim_fails_a_job_whose_dependency_failed(async_mode):
    m = async_mode
    parent = m.new_job()
    m.finish(_aclaim(m), ok=False)
    child = m.new_job(dependencies=[parent.id])
    assert _aclaim(m) is None
    assert m.status(child.id) == "failed"


def test_async_claim_respects_a_configured_tag_limit(async_mode):
    m = async_mode
    m.limit_tag("gpu", 1)
    first, second = (m.new_job(tags=["gpu"]) for _ in range(2))
    held = _aclaim(m)
    assert held.id == first.id
    assert _aclaim(m) is None
    m.finish(held)
    assert _aclaim(m).id == second.id


def test_async_claim_respects_a_tag_limit_stored_in_the_database(async_mode):
    m = async_mode
    m.backend.set_tag_concurrency_limit("gpu", 1)
    for _ in range(2):
        m.new_job(tags=["gpu"])
    assert _aclaim(m) is not None
    assert _aclaim(m) is None


def test_async_claim_expires_jobs_past_their_ttl(async_mode):
    from sqlalchemy import update

    from sqlery.core.models import QueuedJob

    m = async_mode
    job = m.new_job(ttl=5)
    old = datetime.now(UTC) - timedelta(minutes=5)
    with m.backend._get_session() as session:
        from sqlery.core.models import JobReady

        session.exec(update(QueuedJob).where(QueuedJob.id == job.id).values(created_at=old))
        session.exec(update(JobReady).where(JobReady.job_id == job.id).values(created_at=old))
        session.commit()
    assert _aclaim(m) is None
    assert m.status(job.id) == "failed"


def _rival_after_first_check(m, monkeypatch, before_rival=lambda: None):
    """Let another worker claim right after our claim saw the queue free."""
    from sqlery.fastapi_sqlery.backend import SQLAlchemyBackend

    real = SQLAlchemyBackend._queue_locked
    rival = []

    def checked(self, session, job, cache):
        locked = real(self, session, job, cache)
        if not rival:
            rival.append(None)
            before_rival()
            rival[0] = m.claim()
        return locked

    monkeypatch.setattr(SQLAlchemyBackend, "_queue_locked", checked)
    return rival


@pytest.mark.parametrize("claimer", ["sync", "async"])
@pytest.mark.parametrize("rival_takes", ["the same job", "another job"])
def test_a_rival_claim_between_the_check_and_the_claim_wins(
    async_mode, monkeypatch, claimer, rival_takes
):
    """SQLite takes no queue lock, so the check is repeated once the write lock is held."""
    m = async_mode
    if m.pg:
        pytest.skip("PostgreSQL holds the queue's advisory lock here")
    for _ in range(2):
        m.new_job(allow_parallel=False)
    urgent = (lambda: m.new_job(allow_parallel=False, priority=9))
    rival = _rival_after_first_check(
        m, monkeypatch, urgent if rival_takes == "another job" else lambda: None
    )
    ours = m.claim() if claimer == "sync" else _aclaim(m)
    assert rival[0] is not None
    assert ours is None
    assert len(m.ready()) == (2 if rival_takes == "another job" else 1)


def test_mixed_sync_and_async_workers_never_overlap(async_mode):
    m = async_mode
    jobs = 24
    for _ in range(jobs):
        m.new_job(allow_parallel=False)
    running, overlaps, done = set(), [], []
    guard = threading.Lock()
    # The sync SQLite engine shares one connection between threads: use it one at a time. The
    # async side has its own, as another process would.
    sync_db = nullcontext() if m.pg else threading.Lock()
    deadline = time.monotonic() + 40

    def started(job):
        with guard:
            if running:
                overlaps.append((job.id, set(running)))
            running.add(job.id)

    def ended(job):
        # Before the completion is written: from then on the next job may start.
        with guard:
            running.discard(job.id)
            done.append(job.id)

    def busy(exc):
        return "locked" in str(exc)  # SQLite writers contending; the worker loop retries too

    def finish(job):
        while True:
            try:
                with sync_db:
                    return m.finish(job)
            except Exception as exc:
                if not busy(exc):
                    raise
                time.sleep(0.01)

    def sync_worker():
        while len(done) < jobs and time.monotonic() < deadline:
            try:
                with sync_db:
                    job = m.claim()
            except Exception as exc:
                if not busy(exc):
                    raise
                job = None
            if job is None:
                time.sleep(0.005)
                continue
            started(job)
            time.sleep(0.004)
            ended(job)
            finish(job)

    async def async_worker():
        while len(done) < jobs and time.monotonic() < deadline:
            try:
                job = await m.abackend.aclaim_job(["default"], "async-test")
            except Exception as exc:
                if not busy(exc):
                    raise
                job = None
            if job is None:
                await asyncio.sleep(0.005)
                continue
            started(job)
            await asyncio.sleep(0.004)
            ended(job)
            await asyncio.to_thread(finish, job)

    async def async_side():
        await asyncio.gather(async_worker(), async_worker())

    threads = [threading.Thread(target=sync_worker) for _ in range(2)]
    for t in threads:
        t.start()
    asyncio.run(async_side())
    for t in threads:
        t.join()
    assert overlaps == []
    assert sorted(done) == sorted(set(done)) and len(done) == jobs
