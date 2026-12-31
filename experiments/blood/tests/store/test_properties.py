"""Computations of the Blood store against the Python functions, over many random inputs."""

import json
import random
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import PROBE

from sqlery.contract import zombie_sweep
from sqlery.core import retry, worker
from sqlery.core.pg_notify import sanitize_queue_name_to_channel
from sqlery.crontab import next_cron_occurrence
from sqlery.django_sqlery.friendly_name import uuid_to_friendly

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICRO = timedelta(microseconds=1)


def blood(op, cases):
    done = subprocess.run([PROBE], input=json.dumps({"op": op, "cases": cases}) + "\n", capture_output=True, text=True, timeout=300, check=True)
    return json.loads(done.stdout)


def compare(op, cases, python):
    assert len(cases) > 0
    wrong = [(c, p, b) for c, p, b in zip(cases, map(python, cases), blood(op, cases), strict=True) if p != b]
    assert not wrong, f"{len(wrong)} of {len(cases)}, such as {wrong[:3]}"


def moment(r):
    """Some instant from 1990 to 2060, to the microsecond half of the time."""
    us = r.randrange(631152000, 2840140800) * 1_000_000 + r.choice([0, r.randrange(1_000_000)])
    return us


def field(r, low, high, names=()):
    def one():
        return r.choice(names) if names and r.random() < 0.2 else str(r.randint(low, high))

    kind = r.random()
    if kind < 0.35:
        return "*"
    if kind < 0.55:
        return f"*/{r.randint(1, high)}"
    if kind < 0.7:
        a, b = sorted((r.randint(low, high), r.randint(low, high)))
        return f"{a}-{b}" + (f"/{r.randint(1, 5)}" if r.random() < 0.4 else "")
    if kind < 0.85:
        return ",".join(one() for _ in range(r.randint(2, 4)))
    return one()


MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
DAYS = "sun mon tue wed thu fri sat".split()
ODD = ["", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * 31 2 *", "*/0 * * * *", "a * * * *", "@hourly", "@weekly", "@yearly",
       "@monthly", "@midnight", "@annually", "@never", "* * * * 7", "* * 29 2 *", "0 0 * * MON", " 0  0 1 JAN * ", "-1 * * * *", "1, * * * *", "1/2 * * * *", "+1 * * * *",
       "solar:sunrise 52.5 13.4", "solar:sunset -33.9 151.2 -15m", "solar:noon 1 2", "solar:sunrise 95 0", "solar:sunset 80 20", "solar:", "solar:dusk_civil 60 10"]  # fmt: skip


def expression(r):
    if r.random() < 0.1:
        return r.choice(ODD)
    return " ".join([field(r, 0, 59), field(r, 0, 23), field(r, 1, 31), field(r, 1, 12, MONTHS), field(r, 0, 7, DAYS)])


def outcome(call):
    try:
        return (call() - EPOCH) // MICRO
    except Exception as e:
        return str(e)


@pytest.mark.parametrize("seed", range(4))
def test_cron(seed):
    r = random.Random(seed)
    cases = [{"expr": expression(r), "base": moment(r)} for _ in range(1500)]
    compare("cron", cases, lambda c: outcome(lambda: next_cron_occurrence(c["expr"], EPOCH + c["base"] * MICRO)))


def test_odd_cron():
    r = random.Random(9)
    cases = [{"expr": e, "base": moment(r)} for e in ODD for _ in range(8)]
    cases.append({"expr": "5-1 * * * *", "base": moment(r)})  # Python tries every minute until the year 10000
    compare("cron", cases, lambda c: outcome(lambda: next_cron_occurrence(c["expr"], EPOCH + c["base"] * MICRO)))


def test_next_run_is_never_in_the_past(monkeypatch):
    from sqlery.core import scheduler

    r, clock = random.Random(5), {}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr(scheduler, "datetime", Clock)
    cases = []
    for _ in range(400):
        now = moment(r)
        cases.append({"expr": expression(r), "base": now - r.randrange(-86400, 40 * 86400) * 1_000_000, "now": now})

    def python(c):
        clock["now"] = EPOCH + c["now"] * MICRO
        return outcome(lambda: scheduler.Scheduler.calculate_next_run(None, c["expr"], EPOCH + c["base"] * MICRO))

    compare("next_run_from", cases, python)


def test_backoff(monkeypatch):
    r, settings, task = random.Random(6), {}, SimpleNamespace()
    monkeypatch.setattr(worker, "get_config", lambda name, default=None: settings.get(name, default))
    monkeypatch.setattr(retry, "_load_task", lambda job: task)
    cases = []
    for _ in range(3000):
        c = {"count": r.randint(0, 40), "backoff": r.choice([0.0, 1.0, r.uniform(0, 100)])}
        if r.random() < 0.3:
            c["intervals"] = [r.choice([r.randint(0, 900), r.uniform(0, 900)]) for _ in range(r.randint(0, 5))]
        for key in ("retry_backoff_max", "backoff_max", "countdown"):
            if r.random() < 0.2:
                c[key] = r.choice([0.0, r.uniform(0, 1000)])
        cases.append(c)

    def python(c):
        settings["RETRY_BACKOFF_MAX"] = c.get("retry_backoff_max")
        task.retry_backoff_max = c.get("backoff_max")
        delay = worker.compute_retry_delay(c["backoff"] or 1.0, c["count"], c.get("intervals"))
        return retry.shape_retry_delay(delay, None, countdown=c.get("countdown"))

    compare("delay", cases, python)


def test_jitter_stays_below_the_delay():
    for key in ("jitter", "retry_jitter"):
        got = blood("delay", [{"count": 3, "backoff": 2.0, key: True}] * 2000)
        assert 0 <= min(got) < 1 and 15 < max(got) <= 16 and len(set(got)) > 1900
        assert 7.5 < sum(got) / len(got) < 8.5


def test_names_channels_and_the_crash_rule():
    r = random.Random(7)
    ids = [{"id": str(uuid.UUID(int=r.getrandbits(128)))} for _ in range(3000)] + [{"id": str(uuid.UUID(int=n))} for n in (0, 2**128 - 1)]
    compare("friendly", ids, lambda c: uuid_to_friendly(uuid.UUID(c["id"])))
    letters = "abzAZ09_- .é€\U0001f600\n'\""
    queues = [{"queue": "".join(r.choice(letters) for _ in range(r.randint(1, 70))) + "x"} for _ in range(2000)]
    compare("channel", queues, lambda c: sanitize_queue_name_to_channel(c["queue"]))
    rules = [{"late": a, "reject": b, "child": c, "max": m, "abandoned": n} for a in (False, True) for b in (False, True) for c in (False, True) for m in range(4) for n in range(5)]
    compare("crash", rules, lambda c: zombie_sweep.crash_recovery_action(acks_late=c["late"], reject_on_worker_lost=c["reject"], is_child_crash=c["child"], abandoned_attempts=c["abandoned"], max_crash_requeues=c["max"]) == "requeue")
