"""TEST-03 — real-subprocess chaos suite (timeout/crash/retry/concurrent).

Uses ``subprocess.Popen`` workers from ``tests/chaos/conftest.py`` (not
``multiprocessing.Process``, per RESEARCH Pitfall #2) and the ``enqueue()``
helper for test-side job injection against the shared SQLite file.

Hypothesis settings are bounded (max_examples<=20, deadline=None,
suppress_health_check=[too_slow, function_scoped_fixture]) so CI stays
under the 5-minute chaos-suite budget.
"""

from __future__ import annotations

import os
import time

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from tests.chaos.conftest import (
    enqueue,
    managed_workers,
    wait_for_last_attempt,
    wait_for_status,
)
from tests.pg_url import sqlalchemy_pg_url

# Module-level timeout: per-test cap (T-03-11). Generous: a Hypothesis test starts its workers
# anew for every example, and a loaded machine must not decide the outcome.
# Old: pytest.mark.timeout(60)  (enough while every test skipped at its first example, #85)
pytestmark = pytest.mark.timeout(600)

# How long one job may take to finish. A test never waits that long unless it fails.
PATIENCE = 90.0


CHAOS_SETTINGS = settings(
    max_examples=10,  # Bounded — chaos is expensive (T-03-12).
    deadline=None,
    suppress_health_check=[
        HealthCheck.too_slow,
        HealthCheck.function_scoped_fixture,
    ],
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


TERMINAL = {"success", "failed", "completed"}


def _poll_until(db_url: str, job_id: int, deadline: float, statuses: set[str]):
    """Wrap wait_for_status with a relative deadline."""
    remaining = max(deadline - time.time(), 0.1)
    return wait_for_status(db_url, job_id, statuses, timeout=remaining)


# ---------------------------------------------------------------------------
# TestTimeoutBehavior
# ---------------------------------------------------------------------------


class TestTimeoutBehavior:
    """A job that exceeds its declared ``timeout_seconds`` is marked failed,
    not left hanging in 'running' (acceptance: TEST-03 timeout branch)."""

    def test_sleep_job_exceeds_timeout(self, chaos_db_url):
        job = enqueue(
            chaos_db_url,
            "tests.chaos.conftest.task_sleeps",
            kwargs={"seconds": 10.0},
            timeout_seconds=2,
            max_retries=0,
        )
        with managed_workers(1, chaos_db_url):
            final = wait_for_status(chaos_db_url, job.id, TERMINAL, timeout=PATIENCE)
        # Old: a skip when the worker did not get there, which hid that it was never found (#85)
        assert final is not None, "the job never finished"
        assert final.status == "failed"
        assert "exceeded timeout of 2 seconds" in final.error


# ---------------------------------------------------------------------------
# TestCrashRecovery
# ---------------------------------------------------------------------------


class TestCrashRecovery:
    """Child process exits non-zero — parent should detect and mark the job.

    Covers the 'os._exit non-zero' branch distinct from a Python exception.
    """

    def test_non_zero_child_exit(self, chaos_db_url):
        job = enqueue(
            chaos_db_url,
            "tests.chaos.conftest.task_crashes",
            max_retries=0,
        )
        with managed_workers(1, chaos_db_url):
            final = wait_for_status(chaos_db_url, job.id, TERMINAL, timeout=PATIENCE)
        assert final is not None, "the job never finished"
        assert (final.status, final.error) == ("failed", "Child process exited with status 137")


# ---------------------------------------------------------------------------
# TestSIGKILLRecovery
# ---------------------------------------------------------------------------


class TestSIGKILLRecovery:
    """SIGKILL bypasses Python — daemon zombie detection is the recovery path.

    Overlaps with TEST-04 (covered in detail in test_lease_zombie.py); here we
    only verify the job does not stay 'queued' forever once a worker has at
    least attempted it.
    """

    def test_sigkill_during_execution(self, chaos_db_url):
        job = enqueue(
            chaos_db_url,
            "tests.chaos.conftest.task_oom_signal",
            max_retries=0,
        )
        with managed_workers(1, chaos_db_url):
            # The parent sees its child die: no sweep is needed.
            final = wait_for_status(chaos_db_url, job.id, TERMINAL, timeout=PATIENCE)
        assert final is not None, "the job never finished"
        assert final.status == "failed"


# ---------------------------------------------------------------------------
# TestRetryExponentialBackoff
# ---------------------------------------------------------------------------


class TestRetryExponentialBackoff:
    """Verify retry_count progression for flaky tasks under randomized
    fail-counts (Hypothesis)."""

    @CHAOS_SETTINGS
    @given(fail_count=st.integers(min_value=1, max_value=3))
    def test_flaky_task_records_retry_count(self, chaos_db_url, fail_count, tmp_path_factory):
        state = tmp_path_factory.mktemp("retry") / "state.txt"
        job = enqueue(
            chaos_db_url,
            "tests.chaos.conftest.task_flaky",
            kwargs={"state_path": str(state), "fail_first_n": fail_count},
            max_retries=fail_count,
            retry_backoff=0.1,
        )
        with managed_workers(1, chaos_db_url):
            final = wait_for_last_attempt(chaos_db_url, job.id, TERMINAL, timeout=PATIENCE)
        assert final is not None, "the last attempt never finished"
        # It fails fail_count times and has as many retries, so the last one succeeds.
        assert (final.status, final.retry_count) == ("success", fail_count)
        assert state.read_text() == str(fail_count + 1)


# ---------------------------------------------------------------------------
# TestConcurrentClaimRace
# ---------------------------------------------------------------------------


class TestConcurrentClaimRace:
    """Three workers race for the same single-execution job — assert the
    side-effect file is written at most once across all worker subprocesses."""

    @CHAOS_SETTINGS
    @given(payload=st.integers(min_value=1, max_value=5))
    def test_single_execution_under_three_workers(self, chaos_db_url, payload, tmp_path_factory):
        counter = tmp_path_factory.mktemp("race") / f"counter_{payload}.bin"
        job = enqueue(
            chaos_db_url,
            "tests.chaos.conftest.task_increments_counter",
            kwargs={"path": str(counter)},
            max_retries=0,
        )
        with managed_workers(3, chaos_db_url):
            final = wait_for_status(chaos_db_url, job.id, TERMINAL, timeout=PATIENCE)
        assert final is not None, "the job never finished"
        assert final.status == "success"
        # Exactly one worker should have touched the counter file.
        # ported from test_worker_chaos.py::test_multiple_workers_same_job_race_condition
        # (legacy API used multiprocessing.Process; we use real subprocesses).
        size = os.path.getsize(counter)
        assert size == 1, (
            f"job executed more than once: counter size = {size} (double-claim race detected)"
        )


# ---------------------------------------------------------------------------
# Postgres mirror (plan 03-07, TEST-11)
# ---------------------------------------------------------------------------
# These classes duplicate the most engine-sensitive scenarios from above
# against a PG service. The PG branch is interesting because the claim
# race resolves via ``SELECT FOR UPDATE SKIP LOCKED`` (MVCC) rather than
# SQLite's optimistic-locking CAS.


@pytest.fixture
def chaos_pg_url():
    """Per-test PG database URL — gated on ``SQLERY_TEST_PG_URL``.

    We reuse the shared service DB; tests use unique job rows and
    short-lived workers so cross-test contamination is bounded. The
    ``managed_workers`` context tears down workers before the next test.
    """
    url = os.environ.get("SQLERY_TEST_PG_URL")
    if not url:
        pytest.skip("SQLERY_TEST_PG_URL not set; postgres chaos mirror skipped")
    return sqlalchemy_pg_url(url)


@pytest.mark.postgres
class TestTimeoutBehaviorPostgres:
    """Postgres mirror of :class:`TestTimeoutBehavior` — verifies the
    timeout safety-net path against a PG service (MVCC + statement_timeout)."""

    def test_sleep_job_exceeds_timeout(self, chaos_pg_url):
        job = enqueue(
            chaos_pg_url,
            "tests.chaos.conftest.task_sleeps",
            kwargs={"seconds": 10.0},
            timeout_seconds=2,
            max_retries=0,
        )
        with managed_workers(1, chaos_pg_url):
            final = wait_for_status(chaos_pg_url, job.id, TERMINAL, timeout=PATIENCE)
        assert final is not None, "the job never finished"
        assert final.status == "failed"
        assert "exceeded timeout of 2 seconds" in final.error


@pytest.mark.postgres
class TestConcurrentClaimRacePostgres:
    """Postgres mirror of :class:`TestConcurrentClaimRace`.

    On PG, ``SELECT FOR UPDATE SKIP LOCKED`` is the claim primitive, so
    this asserts that the row-lock semantics also prevent double-claim.
    """

    def test_single_execution_under_three_workers(self, chaos_pg_url, tmp_path_factory):
        counter = tmp_path_factory.mktemp("race-pg") / "counter.bin"
        job = enqueue(
            chaos_pg_url,
            "tests.chaos.conftest.task_increments_counter",
            kwargs={"path": str(counter)},
            max_retries=0,
        )
        with managed_workers(3, chaos_pg_url):
            final = wait_for_status(chaos_pg_url, job.id, TERMINAL, timeout=PATIENCE)
        assert final is not None, "the job never finished"
        assert final.status == "success"
        size = os.path.getsize(counter)
        assert size == 1, (
            f"job executed more than once on PG: counter size = {size} "
            f"(SELECT FOR UPDATE SKIP LOCKED contract violated)"
        )
