"""#85: Lambda and HTTP triggers claim one job by its id; they respect ``allow_parallel=False``."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.test_attempt_fencing_138 import DjangoMode, mode, needs_pg  # noqa: F401


def _by_id(mode, job):  # noqa: F811
    return mode.backend.claim_job_by_id(job.id, "trigger-test")


@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "parallel"])
def test_a_serial_job_waits_for_the_one_that_runs(mode, parallel):  # noqa: F811
    first = mode.new_job(allow_parallel=parallel)
    second = mode.new_job(allow_parallel=parallel)
    other = mode.new_job(allow_parallel=False, queue_name="other")
    running = _by_id(mode, first)
    assert running.id == first.id
    assert (_by_id(mode, second) is not None) == parallel
    assert _by_id(mode, other).id == other.id  # another queue
    if parallel:
        return
    assert second.id in mode.ready()  # it is still waiting, and runs when the queue is free
    mode.backend.mark_job_success(running.id, output="")
    assert _by_id(mode, second).id == second.id


@needs_pg
def test_of_simultaneous_claims_one_wins(mode):  # noqa: F811
    from tests.test_acks_late_64 import _is_pg

    if not _is_pg(mode):
        pytest.skip("simultaneous claims need PostgreSQL")
    for _ in range(5):
        jobs = [mode.new_job(allow_parallel=False, queue_name="serial") for _ in range(4)]

        def claim(job):
            try:
                return _by_id(mode, job)
            finally:
                if isinstance(mode, DjangoMode):
                    from django.db import connection

                    connection.close()

        with ThreadPoolExecutor(4) as pool:
            won = [job for job in pool.map(claim, jobs) if job is not None]
        assert len(won) <= 1  # (none: each may find the queue's lock held by another)
        for job in won:
            mode.backend.mark_job_success(job.id, output="")
