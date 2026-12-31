"""#85: a soft limit on a job without a timeout of its own leaves the default hard limit on.

No test waits for a limit: the task reads the timer and raises the signal itself.
"""

from __future__ import annotations

import signal

import pytest

from sqlery import compat
from sqlery.core import worker as worker_module
from sqlery.core.execution import SoftTimeLimitExceeded
from sqlery.core.job import job as core_job
from sqlery.core.worker import JobExecutor
from tests.test_attempt_fencing_138 import mode  # noqa: F401

SEEN = []


def _left():
    return signal.getitimer(signal.ITIMER_REAL)[0]


@core_job(soft_time_limit=1000)
def ignores_the_soft_limit():
    SEEN.append(_left())
    try:
        signal.raise_signal(signal.SIGALRM)  # the soft limit is over
    except SoftTimeLimitExceeded:
        SEEN.append(_left())
    signal.raise_signal(signal.SIGALRM)  # and so is the hard one, if there is one


@core_job(soft_time_limit=1000)
def returns_in_time():
    return "ok"


@pytest.fixture(autouse=True)
def _alarm():
    """No alarm of ours (or of pytest-timeout) in the way, and none left behind."""
    before = signal.getsignal(signal.SIGALRM)
    timer = signal.setitimer(signal.ITIMER_REAL, 0)
    SEEN.clear()
    yield
    signal.signal(signal.SIGALRM, before)
    signal.setitimer(signal.ITIMER_REAL, *timer)


@pytest.fixture
def default_limit(monkeypatch):
    def set_default(seconds):
        real = compat.get_config

        def fake(name, default=None):
            return seconds if name == "DEFAULT_TIMEOUT_SECONDS" else real(name, default)

        monkeypatch.setattr(worker_module, "get_config", fake)

    return set_default


@pytest.mark.parametrize("run", ["execute_job", "run_job_in_child"])
@pytest.mark.parametrize("default", [5000, 500])
def test_the_default_limit_still_applies(mode, default_limit, monkeypatch, run, default):  # noqa: F811
    default_limit(default)
    monkeypatch.setattr(signal, "signal", _only_sigalrm(signal.signal))
    job = mode.new_job(task_path=ignores_the_soft_limit.task_path, kwargs={})

    getattr(JobExecutor(backend=mode.backend), run)(mode.claim())

    stored = mode.job(job.id)
    assert (stored.status, stored.error) == (
        "failed", f"Job {job.id} exceeded timeout of {default} seconds"
    )
    if default > 1000:  # soft limit first, then what is left of the default
        assert 900 < SEEN[0] <= 1000
        assert 3900 < SEEN[1] <= 4000
    else:  # the hard limit comes first: the soft one is not armed
        assert len(SEEN) == 1 and 400 < SEEN[0] <= 500


def _only_sigalrm(real):
    """run_job_in_child resets signal handlers, which must not reach the test process."""

    def install(signum, handler):
        return real(signum, handler) if signum == signal.SIGALRM else None

    return install


@pytest.mark.django_db(transaction=True)
def test_run_jobs_leaves_no_alarm_behind():
    """``run_jobs`` has no default limit, so nothing else disarms the soft one."""
    from sqlery.django_sqlery.models import QueuedJob
    from sqlery.executor import TaskExecutor

    job = QueuedJob.objects.create(task_path=returns_in_time.task_path)

    assert TaskExecutor().execute_job(job).status == "success"
    assert _left() == 0
