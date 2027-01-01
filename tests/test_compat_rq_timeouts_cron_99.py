"""``sqlery.compat.rq.timeouts`` and ``sqlery.compat.rq.cron`` (#99), after rq 2.12.0."""

import signal
import time
from datetime import UTC, datetime, timedelta

import pytest

from sqlery.compat.noop import CompatNotSupportedError
from sqlery.compat.rq import cron, timeouts

NOON = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)


def work():
    """Never called: the queue is replaced."""


@pytest.fixture
def clock(monkeypatch):
    """A clock the test moves: ``clock[0]``."""
    current = [NOON]
    monkeypatch.setattr(cron, "now", lambda: current[0])
    return current


@pytest.fixture
def enqueued(monkeypatch):
    calls = []

    class FakeQueue:
        def __init__(self, name, connection=None):
            self.name = name

        def enqueue(self, func, args=(), kwargs=None, **options):
            calls.append((self.name, func, args, kwargs, options))

    monkeypatch.setattr(cron, "Queue", FakeQueue)
    return calls


def test_job_timeout_exception_is_what_a_timed_out_job_raises():
    assert timeouts.JobTimeoutException is TimeoutError
    assert issubclass(timeouts.HorseMonitorTimeoutException, timeouts.BaseTimeoutException)


def test_death_penalty_interrupts_the_block():
    class TooLong(Exception):
        pass

    around = signal.getitimer(signal.ITIMER_REAL)[0]  # pytest-timeout's own, or none
    with (
        pytest.raises(TooLong, match="0.01 seconds"),
        timeouts.UnixSignalDeathPenalty(0.01, TooLong),
    ):
        signal.pause()
    left = signal.getitimer(signal.ITIMER_REAL)[0]
    assert around - 5 < left <= around


def test_death_penalty_keeps_the_timeout_of_the_job_around_it():
    previous = signal.signal(signal.SIGALRM, lambda *_: None)
    try:
        signal.setitimer(signal.ITIMER_REAL, 10_000)
        with timeouts.get_default_death_penalty_class()(500):
            pass
        assert 500 < signal.getitimer(signal.ITIMER_REAL)[0] <= 10_000
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_timer_death_penalty_is_refused():
    with pytest.raises(CompatNotSupportedError, match="UnixSignalDeathPenalty"):
        timeouts.TimerDeathPenalty(1)


def test_interval_job_runs_at_once_and_then_every_interval(clock, enqueued):
    scheduler = cron.CronScheduler()
    job = scheduler.register(work, "q", args=(1,), kwargs={"a": 2}, interval=30, job_timeout=5)
    assert scheduler.enqueue_jobs() == [job]
    assert enqueued == [("q", work, (1,), {"a": 2}, {"job_timeout": 5, "result_ttl": 500})]
    assert scheduler.enqueue_jobs() == []
    assert scheduler.calculate_sleep_interval() == 30
    clock[0] += timedelta(seconds=30)
    assert scheduler.enqueue_jobs() == [job]


def test_cron_job_waits_for_its_time(clock, enqueued):
    scheduler = cron.CronScheduler()
    scheduler.register(work, "q", cron="5 12 * * *")
    assert scheduler.enqueue_jobs() == []
    assert scheduler.calculate_sleep_interval() == 60  # never sleeps longer
    clock[0] += timedelta(minutes=5)
    assert len(scheduler.enqueue_jobs()) == 1
    assert scheduler.get_jobs()[0].next_enqueue_time == NOON + timedelta(days=1, minutes=5)


def test_register_and_create_cron(clock, enqueued):
    cron.register(work, "q", interval=5)
    assert [job.queue_name for job in cron.create_cron().get_jobs()] == ["q"]
    assert cron.create_cron().get_jobs() == []


def test_load_config_from_file(tmp_path, clock):
    config = tmp_path / "cron_config.py"
    config.write_text(
        "from sqlery.compat.rq import cron\nimport time\n"
        "cron.register(time.time, 'q', cron='0 3 * * *')\n"
    )
    scheduler = cron.CronScheduler()
    scheduler.load_config_from_file(str(config))
    assert [(j.func, j.cron) for j in scheduler.get_jobs()] == [(time.time, "0 3 * * *")]


@pytest.mark.parametrize("timing", [{}, {"interval": 1, "cron": "* * * * *"}])
def test_exactly_one_of_interval_and_cron(timing):
    with pytest.raises(ValueError, match="interval"):
        cron.CronJob("q", work, **timing)


def test_monitoring_is_refused():
    for call in (
        lambda: cron.CronScheduler.all(),
        lambda: cron.CronScheduler.fetch("x"),
        lambda: cron.CronJob("q", work, interval=1).get_job_ids(),
    ):
        with pytest.raises(CompatNotSupportedError, match="dashboard"):
            call()
