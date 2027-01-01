"""The value conversions against Python's own, on random input."""

import json
import math
import random
import re
import struct
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.dialects import sqlite

from sqlery.core import db_resilience

SEED = random.randrange(2**32)
N = 20_000
WRITTEN = re.compile(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(\.\d+)?(Z|[+-][01]\d(:[0-5]\d(:[0-5]\d)?)?)?")


@pytest.fixture
def rng():
    print("seed", SEED)
    return random.Random(SEED)


def ask_all(p, what, texts):
    """One answer per text, without waiting for each round trip."""
    out = []
    for i in range(0, len(texts), 100):
        chunk = texts[i : i + 100]
        for text in chunk:
            p.send("convert", what=what, text=text)
        out += [p.receive() for _ in chunk]
    return out


def test_timestamps(probe, rng):
    p = probe()
    first, span = datetime(1, 1, 1), datetime.max - datetime(1, 1, 1)
    store = sqlite.dialect().type_descriptor(__import__("sqlalchemy").DateTime()).dialect_impl(sqlite.dialect()).bind_processor(sqlite.dialect())
    stamps = [datetime(1, 1, 1), datetime.max, datetime(1970, 1, 1), datetime(1969, 12, 31, 23, 59, 59, 999999), datetime(2024, 2, 29)]
    for _ in range(N):
        d = first + timedelta(microseconds=rng.randrange(span // timedelta(microseconds=1)))
        stamps.append(rng.choice([d, d.replace(microsecond=0), d.replace(microsecond=rng.randrange(1000) * 1000)]))
    zone = timezone.utc
    for d, a in zip(stamps, ask_all(p, "time", [str(d) for d in stamps]), strict=True):
        aware = d.replace(tzinfo=zone)
        assert a["us"] == (aware - datetime(1970, 1, 1, tzinfo=zone)) // timedelta(microseconds=1)
        assert (a["sqlalchemy"], a["django"]) == (store(d), str(d))
        assert (a["postgres"], a["isoformat"]) == (str(aware), aware.isoformat())


def test_timestamp_offsets_and_garbage(probe, rng):
    p = probe()
    texts = ["2026-01-01", "infinity", "0044-03-15 12:00:00+00 BC", "12026-01-01 00:00:00", "2023-02-29 00:00:00", "", "2026-01-01 24:01:00",
             "2026-01-01T00:00:00Z", "2026-01-01 00:00", "0001-01-01 00:00:00+01:00"]  # fmt: skip
    for _ in range(N):
        d = datetime(1000, 1, 1) + timedelta(seconds=rng.randrange(250_000_000_000), microseconds=rng.randrange(10**6))
        off = timezone(rng.choice([1, -1]) * timedelta(hours=rng.randrange(15), minutes=rng.randrange(60), seconds=rng.choice([0, 0, 32])))
        text = d.replace(tzinfo=off).isoformat(rng.choice(" T"))
        if rng.random() < 0.3:  # break it somewhere
            i = rng.randrange(len(text))
            text = text[:i] + rng.choice("0159:-+. TZx") + text[i + rng.randrange(2) :]
        texts.append(text)
    read = refused = 0
    for text, a in zip(texts, ask_all(p, "time", texts), strict=True):
        try:
            d = datetime.fromisoformat(text)
            d = d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
            want = (d - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)
        except (ValueError, OverflowError):
            assert "us" not in a, text
            refused += 1
            continue
        # Python also takes any character between date and time, week dates and compact forms, which no backend writes.
        if "us" in a or WRITTEN.fullmatch(text):
            assert a.get("us") == want, text
            read += 1
    assert read > N / 2 and refused > N / 10


def test_floats(probe, rng):
    p = probe()
    xs = [0.0, -0.0, 1e16, 1e15, 9999999999999998.0, 1e-4, 1e-5, 5e-324, 1.7976931348623157e308, 1e22, 1e23, 0.1 + 0.2]
    while len(xs) < N:
        x = struct.unpack("d", rng.randbytes(8))[0]
        xs += [x] if math.isfinite(x) else []
        xs.append(rng.uniform(-1000, 1000) * 10 ** rng.randrange(-8, 20))
    for x, a in zip(xs, ask_all(p, "float", [repr(x) for x in xs]), strict=True):
        assert a["out"] == json.dumps(x)


def text(rng):
    pools = ["abc \"\\/", "\x00\x01\x08\x0c\n\r\t\x1f\x7f", "éß ￿", "😀\U0010ffff"]
    return "".join(rng.choice(rng.choice(pools)) for _ in range(rng.randrange(8)))


def value(rng, depth=0):
    kind = rng.randrange(8 if depth < 4 else 6)
    if kind == 6:
        return [value(rng, depth + 1) for _ in range(rng.randrange(4))]
    if kind == 7:
        return {text(rng): value(rng, depth + 1) for _ in range(rng.randrange(4))}
    return [None, rng.random() < 0.5, rng.randrange(-(10**25), 10**25), rng.randrange(-9, 9), rng.gauss(0, 1e9), text(rng)][kind]


def test_json(probe, rng):
    p = probe()
    values = [value(rng) for _ in range(N)] + [math.nan, math.inf, -math.inf, {}, [], [{}]]
    # Written in every spelling Python reads, it comes back in the one Python writes.
    spelled = [json.dumps(v, ensure_ascii=rng.random() < 0.5, indent=rng.choice([None, 1]), separators=rng.choice([None, (",", ":")])) for v in values]
    for s, a in zip(spelled, ask_all(p, "json", spelled), strict=True):
        assert a["out"] == json.dumps(json.loads(s))


def test_json_garbage(probe, rng):
    p = probe()
    texts = ['{"a":1,"b":2,"a":3}', "-0", "-0.0", "1e5", "01", "1.", ".5", "+1", "[1,]", "{,}", '"\t"', '"\\x"', "nul", "", " ", "[" * 2000, '"\\ud83d\\ude00"', "1E+2", "[1 2]"]
    for _ in range(N):
        s = json.dumps(value(rng))
        i = rng.randrange(len(s) + 1)
        texts.append(s[:i] + rng.choice('0-.eE+"\\,:[]{} ntu') + s[i + rng.randrange(3) :])
    wrong = 0
    for s, a in zip(texts, ask_all(p, "json", texts), strict=True):
        try:
            want = json.dumps(json.loads(s))
        except (ValueError, RecursionError):
            want = None
            wrong += 1
        if want is not None and "\\ud" in want and "out" not in a:
            json.loads(s)  # a lone surrogate: Python holds it, Blood text cannot
            continue
        assert a.get("out") == want, s
    assert wrong > N / 10


def test_error_texts(probe, rng):
    p = probe()
    lists = [v for v in vars(db_resilience).values() if isinstance(v, (list, tuple)) and v and all(isinstance(x, re.Pattern) for x in v)]
    known = [x.pattern for v in lists for x in v]
    assert len(known) > 15
    known = [k.replace("\\", "") for k in known] + ["connection to server at x failed", "connection to server", "failed", "database table is locked", "connection to server\nfailed"]
    texts = []
    for _ in range(N):
        text = rng.choice(["", "x ", "\n"]) + rng.choice(["", " ", "\n", " - "]).join(rng.sample(known, rng.randrange(1, 3)))
        i = rng.randrange(len(text) + 1)
        text = text[:i] + rng.choice(["", "", "", "z", "\n"]) + text[i:]
        texts.append("".join(rng.choice([c.upper(), c]) for c in text))
    for text, a in zip(texts, ask_all(p, "error", texts), strict=True):
        assert (a["transient"], a["lost"]) == (db_resilience._is_transient_error(Exception(text)), db_resilience.is_connection_lost(Exception(text))), text
