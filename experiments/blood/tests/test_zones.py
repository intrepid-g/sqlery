"""Time zones: the computation against Python's `zoneinfo`, the stored times against sqlery on Django."""

import json
import random
import sqlite3
import struct
import subprocess
import sys
import zoneinfo
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, _common

import psycopg
import pytest
from conftest import PASSWORD, Failed

EPOCH, US = datetime(1970, 1, 1), timedelta(microseconds=1)
FIRST, LAST = (datetime.min - EPOCH) // US, (datetime.max - EPOCH) // US
SEED = random.randrange(2**32)
CITIES = ["America/New_York", "Europe/Dublin", "Australia/Lord_Howe", "America/Sao_Paulo"]


def us_of(*parts):
    return (datetime(*parts) - EPOCH) // US


def python_local(z, us):
    try:
        t = (EPOCH + us * US).replace(tzinfo=timezone.utc).astimezone(z)
        return [(t.replace(tzinfo=None) - EPOCH) // US, bool(t.fold), t.isoformat()]
    except OverflowError:
        return None


def python_instant(z, wall, fold):
    us = wall - (EPOCH + wall * US).replace(tzinfo=z, fold=fold).utcoffset() // US
    return us if FIRST <= us <= LAST else None


def same_as_zoneinfo(p, name, paths, z, instants):
    walls = [[us + d, fold] for us in instants for d in (0, -3600 * 10**6, z.utcoffset(EPOCH) // US) for fold in (False, True) if FIRST <= us + d <= LAST]
    walls += [[local[0], fold] for local in (python_local(z, us) for us in instants) if local for fold in (False, True)]
    a = p.ask("zone", zone=name, paths=paths, utc=instants, wall=walls)
    for us, got in zip(instants, a["local"], strict=True):
        assert got == python_local(z, us), (name, us)
    for (wall, fold), got in zip(walls, a["instant"], strict=True):
        assert got == python_instant(z, wall, fold), (name, wall, fold)
    return len(instants) + len(walls)


def edges(second):
    return [(second + d) * 10**6 + rng_us for d in (-7200, -3601, -3600, -1, 0, 1, 1799, 3599, 3600, 7200) for rng_us in (0, 999999)]


def test_every_zone(probe):
    rng = random.Random(SEED)
    print("seed", SEED)
    p, checked = probe(), 0
    for name in sorted(zoneinfo.available_timezones()):
        z = ZoneInfo(name)
        with open(next(q for q in (Path(d) / name for d in zoneinfo.TZPATH) if q.is_file()), "rb") as f:
            changes = _common.load_data(f)[1]
        instants = [rng.randrange(FIRST, LAST) for _ in range(5)] + [rng.randrange(us_of(1900, 1, 1), us_of(2100, 1, 1)) for _ in range(5)] + [FIRST, LAST]
        for second in {*changes[:1], *changes[-1:], *rng.sample(changes, min(3, len(changes)))}:
            instants += edges(second)
        # The rule for the years after the file's list.
        year = rng.randrange(2038, 2500)
        day = datetime(year, 1, 1, tzinfo=timezone.utc)
        for _ in range(366):
            a, b = day, day + timedelta(days=1)
            if a.astimezone(z).utcoffset() != b.astimezone(z).utcoffset():
                while b - a > timedelta(seconds=1):
                    middle = a + (b - a) // 2
                    a, b = (middle, b) if a.astimezone(z).utcoffset() == middle.astimezone(z).utcoffset() else (a, middle)
                instants += edges(round(b.timestamp()))
            day += timedelta(days=1)
        checked += same_as_zoneinfo(p, name, list(zoneinfo.TZPATH), z, instants)
    print(f"{checked} conversions")


def tzif(footer, changes=(), kinds=((0, 0),)):
    """A version 2 file with these changes [(second, kind)], kinds [(offset, is dst)] and rule."""
    head = lambda v, t, k, c: b"TZif" + v + bytes(15) + struct.pack(">6l", 0, 0, 0, t, k, c)  # noqa: E731
    body = b"".join(struct.pack(">q", s) for s, _ in changes) + bytes(k for _, k in changes)
    body += b"".join(struct.pack(">lbb", o, d, 0) for o, d in kinds) + b"XXX\0"
    return head(b"2", 0, 1, 4) + struct.pack(">lbb", 0, 0, 0) + b"XXX\0" + head(b"2", len(changes), len(kinds), 4) + body + b"\n" + footer + b"\n"


@pytest.mark.parametrize("footer", [
    b"AAA3BBB,J60/2,J300/2", b"AAA3BBB,59/2,299/2", b"AAA3BBB,0/0,J365/25", b"IST-1GMT0,M10.5.0,M3.5.0/1", b"<-03>3<-02>,M3.5.0/-2,M10.5.0/-1",
    b"AAA-10:30BBB-11,M10.1.0,M4.1.0", b"AAA5BBB4:30:15,M1.1.1/167,M12.5.6/-167", b"CST+6", b"",
])  # fmt: skip
def test_rules_no_real_zone_has(probe, tmp_path, footer):
    (tmp_path / "Made").mkdir()
    for changes, kinds in [((), ((3600, 0),)), (((10**9, 1),), ((3600, 0), (7200, 1))), (((0, 1), (10**9, 0)), ((3600, 0), (7200, 1)))]:
        (tmp_path / "Made/Up").write_bytes(tzif(footer, changes, kinds))
        with open(tmp_path / "Made/Up", "rb") as f:
            z = ZoneInfo.from_file(f, key="Made/Up")
        instants = [us_of(y, m, d, h, 30) for y in (1969, 2023, 2024, 2100) for m, d in ((1, 1), (2, 28), (2, 29), (3, 1), (3, 31), (10, 27), (12, 31)) for h in (0, 5, 23) if (m, d) != (2, 29) or y == 2024]
        for year in (2023, 2024):  # every hour near a change
            day = datetime(year, 1, 1, tzinfo=timezone.utc)
            for i in range(366 * 24):
                t = day + timedelta(hours=i)
                if t.astimezone(z).utcoffset() != (t + timedelta(hours=1)).astimezone(z).utcoffset():
                    instants += edges(int(t.timestamp()) + 1800)
        same_as_zoneinfo(probe(), "Made/Up", [str(tmp_path)], z, instants)


def test_missing_data_is_an_error(probe, tmp_path):
    p = probe()
    (tmp_path / "Broken").write_bytes(b"TZif2 and nothing else")
    for name, paths in [("Europe/Berlin", [str(tmp_path)]), ("Mars/Base", list(zoneinfo.TZPATH)), ("../etc/passwd", list(zoneinfo.TZPATH)), ("/etc/passwd", [""]), ("Broken", [str(tmp_path)]), ("Europe", list(zoneinfo.TZPATH))]:  # fmt: skip
        with pytest.raises(Failed) as e:
            p.ask("zone", zone=name, paths=paths)
        assert e.value.kind == "no_zone", name
        for use_tz in (True, False):
            with pytest.raises(Failed) as e:
                p.open("sqlite", ":memory:", zone=name, paths=paths, use_tz=use_tz)
            assert e.value.kind == "no_zone"
    # The `tzdata` package's directory, after the system's: where it is the only one, it counts.
    package = tmp_path / "tzdata/zoneinfo/Europe"
    package.mkdir(parents=True)
    (package / "Berlin").write_bytes(next(Path(d) / "Europe/Berlin" for d in zoneinfo.TZPATH if (Path(d) / "Europe/Berlin").exists()).read_bytes())
    same_as_zoneinfo(p, "Europe/Berlin", [str(tmp_path / "none"), str(package.parent)], ZoneInfo("Europe/Berlin"), [us_of(2026, 10, 25, 1, 30)])


def django(engine, target, use_tz, zone, act, env=None, **more):
    import os

    ask = {"engine": engine, "target": target, "use_tz": use_tz, "zone": zone, "act": act, **more}
    done = subprocess.run([sys.executable, Path(__file__).parent / "django_times.py"], input=json.dumps(ask), capture_output=True, text=True, env={**os.environ, **(env or {})})
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.splitlines()[-1])


def moments(zone):
    """Instants and walls around the zone's changes in 2017 (when all of CITIES had them), and some plain ones."""
    z, instants, walls = ZoneInfo(zone), [us_of(2026, 7, 1, 12), us_of(2026, 1, 1, 0, 0, 0, 5), us_of(2045, 7, 1, 1)], []
    day = datetime(2017, 1, 1, tzinfo=timezone.utc)
    for i in range(0, 365 * 24):
        t = day + timedelta(hours=i)
        before, after = t.astimezone(z), (t + timedelta(hours=1)).astimezone(z)
        if before.utcoffset() != after.utcoffset():
            instants += [(t.replace(tzinfo=None) - EPOCH) // US + m * 60 * 10**6 + 1 for m in range(-90, 151, 15)]
    for us in instants:
        local = python_local(z, us)[0]
        walls += [local, local + 30 * 60 * 10**6, local + 3600 * 10**6]
    return instants, sorted(set(walls))


def compare(probe, engine, target, dsn, zone, use_tz, stored, env=None):
    instants, walls = moments(zone)
    n = len(instants) + len(walls)
    django(engine, target, use_tz, zone, "write", env, utc=instants, wall=walls, first=1)
    options = dict(zone=zone, use_tz=use_tz, paths=list(zoneinfo.TZPATH), writer="django", tz="" if env else zone)
    p = probe(env=env)
    p.open(engine, dsn, **options)
    mark = [f"${i}" for i in range(1, 4)] if engine == "postgres" else ["?"] * 3
    values = [["time", (EPOCH + us * US).isoformat() + "+00:00"] for us in instants] + [["local", str(us)] for us in walls]
    for i, value in enumerate(values):
        p.run(f"INSERT INTO sqlery_job_attempt (id, job_id, token, claimed_at) VALUES ({mark[0]}, 1, {mark[1]}, {mark[2]})", ["int", str(1001 + i)], ["text", "x"], value)
    rows = stored()
    theirs, ours = [r[1:] for r in rows if r[0] <= 1000], [r[1:] for r in rows if r[0] > 1000]
    assert len(theirs) == n
    for value, a, b in zip(values, theirs, ours, strict=True):
        assert a == b, (zone, use_tz, value)
    # Both sides read all rows, their own and the other's, as the same times.
    read = django(engine, target, use_tz, zone, "read", env)
    assert len(read) == 2 * n
    for want, got in zip(read, times(p), strict=True):
        assert got == want[1:], (zone, use_tz, want)
    return p, n


def times(p):
    p.send("times", sql="SELECT claimed_at FROM sqlery_job_attempt ORDER BY id")
    return json.loads(p.process.stdout.readline())


@pytest.mark.parametrize("use_tz", [True, False])
@pytest.mark.parametrize("zone", CITIES)
@pytest.mark.parametrize("engine", ["sqlite", "libsql"])
def test_django_zones_in_a_file(probe, tmp_path, engine, zone, use_tz):
    file = tmp_path / "jobs.db"

    def stored():
        c = sqlite3.connect(file)
        try:
            return c.execute("SELECT id, typeof(claimed_at), quote(claimed_at) FROM sqlery_job_attempt ORDER BY id").fetchall()
        finally:
            c.close()

    _, n = compare(probe, engine, str(file), file, zone, use_tz, stored)
    print(f"{engine} {zone} USE_TZ={use_tz}: {n} times stored alike, {2 * n} read alike")


def test_clock_without_zone_data(probe, tmp_path):
    """USE_TZ=False where the C library lacks the zone but Python has it: `now()` is UTC, `make_aware` is not."""
    file = tmp_path / "jobs.db"
    env = {"TZDIR": str(tmp_path / "none"), "TZ": "America/New_York"}
    compare(probe, "sqlite", str(file), file, "America/New_York", False, lambda: sqlite3.connect(file).execute("SELECT id, claimed_at FROM sqlery_job_attempt ORDER BY id").fetchall(), env)
    assert sqlite3.connect(file).execute("SELECT claimed_at FROM sqlery_job_attempt WHERE id IN (1, 1001)").fetchall() == [("2026-07-01 12:00:00",)] * 2


@pytest.mark.parametrize("use_tz", [True, False])
@pytest.mark.parametrize("zone", CITIES)
def test_django_zones_in_postgres(probe, server, zone, use_tz):
    target = {"HOST": "127.0.0.1", "PORT": server.port, "USER": "postgres", "PASSWORD": PASSWORD, "NAME": "postgres"}
    with psycopg.connect(server.dsn(), autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS sqlery_job_attempt")
        p, _ = compare(probe, "postgres", target, server.dsn(), zone, use_tz, lambda: c.execute("SELECT id, claimed_at AT TIME ZONE 'UTC' FROM sqlery_job_attempt ORDER BY id").fetchall())
        c.execute("DROP TABLE sqlery_job_attempt")
    assert p.rows("SHOW TimeZone") == [[["text", zone]]]
    p.run("SET TIME ZONE 'Asia/Tokyo'")
    p.ask("reset")
    assert p.rows("SHOW TimeZone") == [[["text", zone]]]


def test_postgres_session_zone(probe, server):
    # Django without a TIME_ZONE sets UTC; standalone mode leaves the session's own.
    dsn = server.dsn(options="-c TimeZone=Asia/Tokyo")
    assert probe("postgres", dsn, use_tz=True).rows("SHOW TimeZone") == [[["text", "UTC"]]]
    assert probe("postgres", dsn).rows("SHOW TimeZone") == [[["text", "Asia/Tokyo"]]]


SURROGATES = [{"a": "\ud800"}, {"\udc00": 1, "b": "x\udfffé\U0001f600"}, ["\ude00\ud83d"], {"a": "\ud83d😀"}, "\udbff", {"a": "\0"}]


def test_lone_surrogates_in_json(probe):
    p, rng = probe(), random.Random(SEED)
    pool = ["\\ud800", "\\udfff", "\\uD83D", "\\ude00", "\\u00e9", "a", "é", "😀", "\\\\", "\\u0000", '\\"', "\\udbff\\udfff", "\\n", "\\u"]
    texts = [json.dumps(v) for v in SURROGATES]
    for _ in range(20_000):
        one, two, three = ("".join(rng.choices(pool, k=rng.randrange(5))) for _ in range(3))
        texts.append(f'{{"{one}": "{two}", "{three}": ["{one}"]}}')
    held = 0
    for i in range(0, len(texts), 100):
        for text in texts[i : i + 100]:
            p.send("convert", what="json", text=text)
        for text in texts[i : i + 100]:
            try:
                want = json.dumps(json.loads(text))
            except ValueError:
                want = None
            assert p.receive().get("out") == want, text
            held += want is not None
    assert held > 10_000


@pytest.mark.parametrize("writer, column", [("sqlalchemy", "json"), ("django", "jsonb")])
def test_postgres_judges_surrogates_as_for_psycopg(probe, server, writer, column):
    from psycopg.types.json import Json, Jsonb

    p = probe("postgres", server.dsn(), writer=writer)
    with psycopg.connect(server.dsn(), autocommit=True) as c:
        for v in SURROGATES:
            try:
                want = c.execute(f"SELECT %s::{column}::text", [(Jsonb if column == "jsonb" else Json)(v)]).fetchone()[0]
            except psycopg.Error as e:
                want = (e.sqlstate, str(e).split("\n")[:2])
            try:
                got = p.rows(f"SELECT $1::{column}::text", ["json", json.dumps(v)])[0][0][1]
            except Failed as e:
                got = (e.code, e.message.split("\n")[:2])
            assert got == want
            assert (column == "jsonb") == isinstance(want, tuple)
