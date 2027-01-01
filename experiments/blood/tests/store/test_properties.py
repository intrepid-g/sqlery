"""Computations of the Blood store against the Python functions, over many random inputs."""

import json
import random
import subprocess
import unicodedata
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
UNICODE = int(unicodedata.unidata_version.split(".")[0])
MICRO = timedelta(microseconds=1)


def blood(op, cases):
    done = subprocess.run([PROBE], input=json.dumps({"op": op, "cases": cases, "unicode": UNICODE}) + "\n", capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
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


SCRIPTS = "\u0660\u06f0\u0966\uff10\u0e50\U0001d7ce\U0001d7f6"  # zeros
STRANGE = ["\u00b2", "\u00bd", "\u2160", "\u4e00", "\u3007", "\u3231", "\u2460", "\u5146", "\U0001f101", "1\u00b2", "\u00b2-3", "*/\u00bd", "1_0", "0_", "\x1c5", "\u20035", "5\u00a0", "9" * 25,
           "1-" + "9" * 25, "*/-1", "0" * 5000, "\u0660" * 4300, "\u200b5", "\u2212" + "1", "\u00e9", "'", "-", "/", "--", "+", "1.5", "1-2-3", "1/2/3", "x-1", "1-x", "x/1", ",", "\ufb01"]  # fmt: skip


def test_cron_in_other_digits():
    """`int()` reads the decimal digits of every script, and `isnumeric()` accepts even more."""
    r = random.Random(5)

    def turned(text):
        return "".join(chr(ord(r.choice(SCRIPTS)) + int(c)) if c.isdigit() and r.random() < 0.5 else c for c in text)

    cases = [{"expr": turned(expression(r)), "base": moment(r)} for _ in range(2500)]
    cases += [{"expr": " ".join([*["*"] * i, odd, *["*"] * (4 - i)]), "base": moment(r)} for odd in STRANGE for i in range(5) if " " not in odd]
    cases += [{"expr": turned(e), "base": moment(r)} for e in ODD if e.startswith("solar") for _ in range(20)]
    cases += [{"expr": e, "base": moment(r)} for e in [
        "solar:sunset 1_0 2_0.5", "solar:sunset 1__0 2", "solar:sunset nan 2", "solar:sunset inf 2", "solar:sunset 1e1 +2 \u0661m", "solar:sunset .5 5.", "solar:sunset 0x1 2", "solar:sunset 1 2 1.\u0665h",
        "solar:sunset 1 2 .5h", "solar:sunset 1 2 1_0", "\x1csolar:sunset 1 2\x1f", "solar:sunset\x1c1\u30002", "SOLAR:SUNSET 1 2 5M", "\u017folar:sunset 1 2", "solar:sunset 1 2 5\u017f", "solar:sunset _1 2",
    ]]  # fmt: skip
    compare("cron", cases, lambda c: outcome(lambda: next_cron_occurrence(c["expr"], EPOCH + c["base"] * MICRO)))


def test_every_character():
    """What a character is worth as a digit, and whether it is numeric or blank, for all of Unicode."""

    def python(c):
        out = []
        for n in range(c["from"], c["to"]):
            x = chr(n)
            d = unicodedata.decimal(x, None)
            if not 0xD800 <= n < 0xE000:
                out += [f"{n}={d} "] * (d is not None) + [f"{n}n "] * x.isnumeric() + [f"{n}b "] * x.isspace()
        return "".join(out)

    compare("characters", [{"from": n, "to": n + 0x1000} for n in range(0, 0x110000, 0x1000)], python)


def test_what_is_left_of_a_set():
    """`list(set(a) - set(b))` keeps the order CPython walks it in; a text would have none."""
    r = random.Random(11)

    def one(top):
        n = r.randrange(-top, top)
        return r.choice([n, n, n, n, float(n), n / 8, n * 1e18, n * 2**70, n + 0.1, n * 1e-9, None, True, False, 2**61 - 1 + n, 1 - 2**61])

    cases = []
    for _ in range(4000):
        size, top = r.choice([1, 3, 6, 12, 40, 200]), r.choice([5, 40, 1000, 10**6, 10**15])
        a = [one(top) for _ in range(r.randint(1, size))]
        b = [int(x) for x in a if type(x) in (int, float) and abs(x) < 2**63 and r.random() < 0.6]
        cases.append({"all": a, "gone": b})
    compare("missing", cases, lambda c: repr(list(set(c["all"]) - set(c["gone"]))))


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
    rules = [{"late": a, "reject": b, "child": c, "max": m, "abandoned": n, "retry": t} for a in (False, True) for b in (False, True) for c in (False, True) for m in range(4) for n in range(5) for t in (False, True)]
    compare("crash", rules, lambda c: zombie_sweep.crash_recovery_action(acks_late=c["late"], reject_on_worker_lost=c["reject"], is_child_crash=c["child"], abandoned_attempts=c["abandoned"], max_crash_requeues=c["max"], retry_on_crash=c["retry"], has_retry_budget=True))
