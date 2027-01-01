"""The SQLite and libSQL drivers, alone and beside Python processes on the same file."""

import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import libsql
import pytest
from conftest import Failed

from sqlery.core.db_resilience import _is_transient_error, is_connection_lost

WRITER = str(Path(__file__).parent / "writer.py")
MODULES = {"sqlite": "sqlite3", "libsql": "libsql"}
SETUP = ["PRAGMA foreign_keys = ON", "PRAGMA journal_mode=WAL", "PRAGMA busy_timeout=5000"]


@pytest.fixture(params=["sqlite", "libsql"])
def engine(request):
    return request.param


@pytest.fixture
def file(tmp_path):
    path = tmp_path / "jobs.db"
    with sqlite3.connect(path) as c:
        c.executescript(
            "PRAGMA journal_mode=WAL; CREATE TABLE counter (n INTEGER); INSERT INTO counter VALUES (0);"
            "CREATE TABLE log (id INTEGER PRIMARY KEY, who TEXT, n INTEGER UNIQUE, at DATETIME);"
            "CREATE TABLE t (id INTEGER PRIMARY KEY, n INTEGER NOT NULL CHECK (n >= 0), up INTEGER REFERENCES t (id), s TEXT UNIQUE);"
            "INSERT INTO t VALUES (1, 0, NULL, NULL), (2, 0, NULL, NULL);"
        )
    c.close()
    return path


def test_values_both_ways(probe, engine, file):
    p = probe(engine, file)
    p.run("CREATE TABLE v (a, b, c, d, e, f, g, h, i, j, k)")
    values = [["int", str(2**63 - 1)], ["int", str(-(2**63))], ["float", "0.1"], ["float", "2.0"], ["text", ""], ["text", "é😀\x00z"], ["bytes", ""], ["bytes", "00ff"],
              ["bool", "true"], None, ["uuid", "0123456789abcdef0123456789abcdef"[:8] + "-89ab-cdef-0123-456789abcdef"]]  # fmt: skip
    p.run("INSERT INTO v VALUES (" + ", ".join("?" * 11) + ")", *values)
    c = sqlite3.connect(file)
    [row] = c.execute("SELECT * FROM v").fetchall()
    assert row == (2**63 - 1, -(2**63), 0.1, 2.0, "", "é😀\x00z", b"", b"\x00\xff", 1, None, "0123456789abcdef0123456789abcdef")
    c.execute("INSERT INTO v VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    c.commit()
    a, b = p.rows("SELECT * FROM v")
    assert a == b and a[:8] == values[:8] and a[8:] == [["int", "1"], None, ["text", row[10]]]
    c.execute("DELETE FROM v")
    c.execute("INSERT INTO v (a) VALUES (CAST(x'ff' AS TEXT))")
    c.commit()
    with pytest.raises(Failed) as e:
        p.run("SELECT a FROM v")
    assert e.value.kind == "value"


def test_affected_and_scripts(probe, engine, file):
    p = probe(engine, file)
    assert p.run("UPDATE t SET n = n + ?", ["int", "1"])["affected"] == 2
    for sql in ("SELECT * FROM t", "BEGIN", "CREATE TABLE x (a)", "COMMIT", "UPDATE t SET n = 1 WHERE id = 9", "PRAGMA user_version"):
        assert p.run(sql)["affected"] == 0, sql
    assert p.run("INSERT INTO t (id, n) VALUES (?, ?) RETURNING id", ["int", "5"], ["int", "5"]) == {"columns": ["id"], "rows": [[["int", "5"]]], "affected": 1}
    assert p.run("DELETE FROM t WHERE id = 5; -- done\n; SELECT 7 AS x; ")["rows"] == [[["int", "7"]]]
    for sql, params in [("UPDATE t SET n = ?; DELETE FROM t", [["int", "9"]]), ("SELECT ?", []), ("SELECT 1", [["int", "9"]]), ("SELECT ?1, ?2", [["int", "9"]])]:
        with pytest.raises(Failed) as e:
            p.run(sql, *params)
        assert e.value.kind == "usage", sql
    assert p.rows("SELECT count(*), max(n) FROM t") == [[["int", "2"], ["int", "1"]]]


@pytest.mark.parametrize(
    "sql, kind, code",
    [
        ("INSERT INTO t VALUES (1, 1, NULL, NULL)", "unique", "1555"),
        ("INSERT INTO t VALUES (7, 1, NULL, 'x'), (8, 1, NULL, 'x')", "unique", "2067"),
        ("INSERT INTO t VALUES (8, 1, 99, NULL)", "foreign_key", "787"),
        ("INSERT INTO t VALUES (8, NULL, NULL, NULL)", "not_null", "1299"),
        ("INSERT INTO t VALUES (8, -1, NULL, NULL)", "check", "275"),
        ("INSERT INTO t VALUES ('a', 1, NULL, NULL)", None, "20"),
        ("SELEC 1", "other", "1"),
        ("SELECT * FROM nope", "other", "1"),
    ],
)
def test_errors_as_python_sees_them(probe, engine, file, sql, kind, code):
    p = probe(engine, file, setup=SETUP)
    with pytest.raises(Failed) as e:
        p.run(sql)
    if engine == "sqlite":
        c = sqlite3.connect(file)
        with pytest.raises(sqlite3.Error) as py, c:
            c.execute("PRAGMA foreign_keys = ON")
            c.execute(sql)
        theirs = py.value
        assert str(theirs.sqlite_errorcode) == code
    else:
        from sqlery.django_sqlery.libsql_backend.base import translate

        c = libsql.connect(str(file), isolation_level=None)
        with pytest.raises(ValueError) as py:
            c.execute(sql)
        theirs = translate(py.value)
    assert e.value.code == code and e.value.message == str(theirs)
    assert kind is None or e.value.kind == kind
    assert e.value.constraint == isinstance(theirs, sqlite3.IntegrityError)
    assert (e.value.transient, e.value.lost) == (_is_transient_error(theirs), is_connection_lost(theirs))
    p.run("SELECT 1")


@pytest.mark.parametrize("prepared", [False, True])
def test_busy(probe, engine, file, prepared):
    p = probe(engine, file, setup=SETUP, prepared=prepared)
    holder = sqlite3.connect(file, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    p.ask("lock_timeout", ms=300)
    started = time.monotonic()
    with pytest.raises(Failed) as e:
        p.run("UPDATE t SET n = ?", ["int", "3"])
    assert 0.25 < time.monotonic() - started < 1.5
    assert (e.value.kind, e.value.code, e.value.message, e.value.transient, e.value.lost) == ("busy", "5", "database is locked", True, False)
    for mode in ("immediate", "exclusive"):
        with pytest.raises(Failed) as e:
            p.ask("begin", mode=mode)
        assert e.value.kind == "busy" and not p.ask("in_transaction")["ok"]
    p.ask("begin", mode="deferred")
    assert p.rows("SELECT n FROM t WHERE id = 1") == [[["int", "0"]]]  # WAL: a reader does not wait
    holder.execute("UPDATE t SET n = 8")
    holder.execute("COMMIT")
    started = time.monotonic()
    with pytest.raises(Failed) as e:  # its snapshot is old: no wait can help
        p.run("UPDATE t SET n = ?", ["int", "3"])
    assert (e.value.kind, e.value.code) == ("busy", "517") and e.value.transient and time.monotonic() - started < 0.2
    p.ask("rollback")
    holder.execute("BEGIN IMMEDIATE")
    p.ask("lock_timeout", ms=5000)
    p.send("run", sql="UPDATE t SET n = ?", params=[["int", "4"]])
    time.sleep(0.4)
    holder.execute("COMMIT")
    assert p.receive()["affected"] == 2  # the lock came free within the timeout
    with pytest.raises(Failed) as e:
        p.ask("statement_timeout", ms=5)
    assert e.value.kind == "usage"


def test_transactions(probe, engine, file):
    p = probe(engine, file, setup=SETUP)
    for mode in ("", "deferred", "immediate", "exclusive"):
        p.ask("begin", mode=mode)
        p.run("UPDATE t SET n = 5")
        assert p.ask("in_transaction")["ok"]
        p.ask("rollback")
    p.ask("rollback")  # nothing open: nothing to do
    p.ask("begin")
    p.run("INSERT INTO t VALUES (3, 1, NULL, 'x')")
    with pytest.raises(Failed):  # ends the transaction by itself
        p.run("INSERT OR ROLLBACK INTO t VALUES (3, 1, NULL, 'y')")
    assert not p.ask("in_transaction")["ok"]
    p.ask("rollback")
    p.ask("begin")
    p.run("UPDATE t SET n = 6")
    p.ask("reset")
    assert p.rows("SELECT max(n), count(*) FROM t") == [[["int", "0"], ["int", "2"]]]
    p.ask("begin", mode="immediate")
    p.run("UPDATE t SET n = 6")
    p.ask("commit")
    p.ask("reconnect")
    assert p.rows("SELECT max(n) FROM t") == [[["int", "6"]]]
    assert p.rows("PRAGMA foreign_keys") == [[["int", "1"]]] and p.rows("PRAGMA busy_timeout") == [[["int", "5000"]]]
    p.ask("ping")


def test_open(probe, engine, tmp_path):
    p = probe()
    with pytest.raises(Failed) as e:
        p.open(engine, tmp_path / "no" / "dir.db")
    assert (e.value.kind, e.value.code) == ("connect", "14")
    (tmp_path / "junk.db").write_bytes(b"not a database, not at all" * 100)
    with pytest.raises(Failed) as e:
        p.open(engine, tmp_path / "junk.db", setup=SETUP)
    assert e.value.code == "26"
    p.open(engine, f"file:{tmp_path}/ro.db?mode=memory", uri=True)
    p.ask("close")
    assert not (tmp_path / "ro.db").exists()


def test_prepared_statements_survive_a_schema_change(probe, engine, file):
    p = probe(engine, file, prepared=True)
    for i in range(3):
        assert p.run("SELECT * FROM t WHERE id = ?", ["int", "1"])["columns"] == ["id", "n", "up", "s"]
    with sqlite3.connect(file) as c:
        c.execute("ALTER TABLE t ADD COLUMN more")
    c.close()
    assert p.run("SELECT * FROM t WHERE id = ?", ["int", "1"])["columns"] == ["id", "n", "up", "s", "more"]
    with pytest.raises(Failed):
        p.run("INSERT INTO t (id, n) VALUES (?, 1)", ["int", "1"])
    p.run("INSERT INTO t (id, n) VALUES (?, 1)", ["int", "10"])
    p.ask("reconnect")
    p.run("INSERT INTO t (id, n) VALUES (?, 1)", ["int", "11"])


def check(file, total, module="sqlite3"):
    """The file is sound and holds each of the `total` increments exactly once."""
    for name in {"sqlite3", module}:
        c = __import__(name).connect(str(file))
        assert c.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert c.execute("SELECT n FROM counter").fetchone() == (total,)
        assert c.execute("SELECT count(*), min(n), max(n), count(DISTINCT n) FROM log").fetchone() == (total, 1, total, total)
        c.close()


@pytest.mark.parametrize("busy_ms", [5000, 1])
@pytest.mark.parametrize("engine, module", [("sqlite", "sqlite3"), ("libsql", "libsql"), ("libsql", "sqlite3")])
def test_blood_and_python_write_the_same_file(probe, file, engine, module, busy_ms):
    each, blood, python = 1500, 3, 3
    setup = SETUP[:2] + [f"PRAGMA busy_timeout={busy_ms}"]
    probes = [probe(engine, file, setup=setup) for _ in range(blood)]
    others = [subprocess.Popen([sys.executable, WRITER, module, str(file), f"python{i}", str(each), str(busy_ms / 1000)], stdout=subprocess.PIPE, text=True) for i in range(python)]
    for i, p in enumerate(probes):
        p.send("count", times=each, who=f"blood{i}")
    refused = [p.receive()["busy"] for p in probes], [int(o.communicate(timeout=300)[0]) for o in others]
    assert all(o.returncode == 0 for o in others)
    check(file, each * (blood + python), module)
    c = sqlite3.connect(file)
    assert dict(c.execute("SELECT who, count(*) FROM log GROUP BY who")) == {f"{w}{i}": each for w in ("blood", "python") for i in range(3)}
    switches = c.execute("SELECT count(*) FROM log a JOIN log b ON b.n = a.n + 1 WHERE substr(a.who, 1, 1) <> substr(b.who, 1, 1)").fetchone()[0]
    print(f"{engine} with {module}, busy_timeout {busy_ms} ms: turned away {refused}, the turn changed sides {switches} times")
    assert switches > each / 4
    if busy_ms == 5000:
        assert refused == ([0] * 3, [0] * 3)


@pytest.mark.parametrize("engine, module", [("sqlite", "sqlite3"), ("libsql", "libsql")])
def test_killed_writers_leave_the_file_sound(probe, file, engine, module):
    total = 0
    for _ in range(12):
        p = probe(engine, file, setup=SETUP)
        other = subprocess.Popen([sys.executable, WRITER, module, str(file), "python", "1000000"], stdout=subprocess.DEVNULL)
        p.send("count", times=10**9, who="blood")
        time.sleep(random.uniform(0.15, 0.4))
        first, second = random.sample([p.process, other], 2)
        first.kill()
        time.sleep(0.05)
        second.kill()
        p.process.wait(), other.wait()
        c = sqlite3.connect(file)
        now = c.execute("SELECT n FROM counter").fetchone()[0]
        c.close()
        assert now > total
        total = now
        check(file, total, module)
