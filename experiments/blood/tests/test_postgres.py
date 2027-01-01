"""The PostgreSQL driver against real servers, versions 15 and 18."""

import json
import subprocess
import threading
import time
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
import pytest
from conftest import PASSWORD, Failed

from sqlery.core.db_resilience import _is_transient_error, is_connection_lost


@pytest.fixture
def table(server):
    with psycopg.connect(server.dsn(), autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS t; CREATE TABLE t (id int PRIMARY KEY, n int NOT NULL CHECK (n >= 0), up int REFERENCES t)")
        c.execute("INSERT INTO t VALUES (1, 0), (2, 0)")
        yield c


def test_values_both_ways(pg, server):
    now, u = datetime(2026, 1, 2, 3, 4, 5, 60, timezone.utc), uuid4()
    values = [
        ("int8", ["int", str(-(2**63))]), ("int8", ["int", str(2**63 - 1)]), ("int2", ["int", "7"]), ("bool", ["bool", "true"]), ("bool", ["bool", "false"]),
        ("float8", ["float", "1e-05"]), ("float8", ["float", "0.30000000000000004"]), ("float8", ["float", "Infinity"]), ("float8", ["float", "NaN"]),
        ("text", ["text", ""]), ("text", ["text", "é😀\n'\"\\"]), ("bytea", ["bytes", bytes(range(256)).hex()]), ("bytea", ["bytes", ""]),
        ("timestamptz", ["time", now.isoformat()]), ("uuid", ["uuid", str(u)]), ("json", ["json", '{"b": 1,  "a": [null]}']), ("jsonb", ["json", '{"a": 1}']), ("int4", None),
    ]  # fmt: skip
    sent = [["float", {"Infinity": "inf", "NaN": "nan"}.get(v[1], v[1])] if v and v[0] == "float" else v for _, v in values]
    got = pg.rows("SELECT " + ", ".join(f"${i + 1}::{t}" for i, (t, _) in enumerate(values)), *sent)
    assert got == [[v for _, v in values]]
    # Whatever the session's formats are.
    pg.run("SET TIME ZONE 'Asia/Kolkata'; SET bytea_output = 'escape'")
    assert pg.rows("SELECT $1::timestamptz, $2::bytea", ["time", now.isoformat()], ["bytes", "00ff5c41"]) == [[["time", now.isoformat()], ["bytes", "00ff5c41"]]]
    pg.run("SET DateStyle = 'German'")  # psycopg refuses it too
    with pytest.raises(Failed) as e:
        pg.rows("SELECT now()")
    assert e.value.kind == "value"
    # The same types as psycopg gives its parameters.
    pg.run("SET DateStyle = 'ISO'")
    types = pg.rows("SELECT " + ", ".join(f"pg_typeof(${i + 1})::text" for i in range(9)), ["int", "1"], ["int", "40000"], ["int", str(2**40)], ["bool", "true"],
                    ["float", "1"], ["time", str(now)], ["uuid", str(u)], ["json", "1"], ["bytes", "00"])[0]  # fmt: skip
    with psycopg.connect(server.dsn()) as c:
        from psycopg.types.json import Json

        want = c.execute("SELECT " + ", ".join(["pg_typeof(%s)::text"] * 9), [1, 40000, 2**40, True, 1.0, now, u, Json(1), b"\0"]).fetchone()
    assert [t[1] for t in types] == list(want)


def test_affected_and_scripts(pg, table):
    assert pg.run("UPDATE t SET n = n + $1", ["int", "1"])["affected"] == 2
    assert pg.run("UPDATE t SET n = 1 WHERE id = 99")["affected"] == 0
    assert pg.run("SELECT * FROM t")["affected"] == 0
    r = pg.run("INSERT INTO t VALUES (3, $1) RETURNING id, n", ["int", "4"])
    assert (r["affected"], r["rows"], r["columns"]) == (1, [[["int", "3"], ["int", "4"]]], ["id", "n"])
    assert pg.rows("SELECT 1; SELECT 2") == [[["int", "2"]]]
    with pytest.raises(Failed) as e:
        pg.run("SELECT $1; SELECT 2", ["int", "1"])
    assert e.value.code == "42601"
    with pytest.raises(Failed) as e:
        pg.run("SELECT $1", ["text", "a\0b"])
    assert e.value.kind == "value"


def test_transactions(pg, table):
    pg.ask("begin")
    pg.run("UPDATE t SET n = 5")
    assert pg.ask("in_transaction")["ok"]
    pg.ask("rollback")
    assert not pg.ask("in_transaction")["ok"]
    pg.ask("begin")
    pg.run("UPDATE t SET n = 6 WHERE id = 1")
    pg.ask("commit")
    assert table.execute("SELECT n FROM t ORDER BY id").fetchall() == [(6,), (0,)]
    pg.ask("begin")
    pg.run("UPDATE t SET n = 7")
    with pytest.raises(Failed):
        pg.run("SELECT 1/0")
    with pytest.raises(Failed) as e:
        pg.ask("commit")
    assert e.value.kind == "rolled_back" and not pg.ask("in_transaction")["ok"]
    assert table.execute("SELECT max(n) FROM t").fetchone() == (6,)
    with pytest.raises(Failed) as e:
        pg.ask("begin", mode="immediate")
    assert e.value.kind == "usage"


@pytest.mark.parametrize(
    "sql, kind, code",
    [
        ("INSERT INTO t VALUES (1, 1)", "unique", "23505"),
        ("INSERT INTO t VALUES (8, 1, 99)", "foreign_key", "23503"),
        ("INSERT INTO t VALUES (8, NULL)", "not_null", "23502"),
        ("INSERT INTO t VALUES (8, -1)", "check", "23514"),
        ("SELEC 1", "other", "42601"),
        ("SELECT * FROM nope", "other", "42P01"),
        ("DO $$ BEGIN RAISE deadlock_detected; END $$", "deadlock", "40P01"),
    ],
)
def test_errors_as_psycopg_sees_them(pg, table, sql, kind, code):
    with pytest.raises(Failed) as e:
        pg.run(sql)
    with pytest.raises(psycopg.Error) as p:
        table.execute(sql)
    assert (e.value.kind, e.value.code) == (kind, code)
    assert e.value.message.strip() == str(p.value).strip() and p.value.sqlstate == code
    same_verdict(e.value, p.value)
    assert e.value.constraint == isinstance(p.value, psycopg.IntegrityError)


def same_verdict(ours, theirs):
    assert (ours.transient, ours.lost) == (_is_transient_error(theirs), is_connection_lost(theirs)), (ours.message, str(theirs))


def failing(connection, sql):
    with pytest.raises(psycopg.Error) as e:
        connection.execute(sql)
    return e.value


def test_timeouts(pg, table):
    pg.ask("lock_timeout", ms=200)
    pg.ask("statement_timeout", ms=600)
    with table.transaction():
        table.execute("UPDATE t SET n = 1 WHERE id = 1")
        started = time.monotonic()
        with pytest.raises(Failed) as e:
            pg.run("UPDATE t SET n = 2 WHERE id = 1")
        assert 0.15 < time.monotonic() - started < 0.6
        assert (e.value.kind, e.value.code) == ("lock_timeout", "55P03")
        with pytest.raises(Failed) as nowait:
            pg.run("SELECT * FROM t WHERE id = 1 FOR UPDATE NOWAIT")
        assert nowait.value.kind == "lock_timeout"
        with psycopg.connect(pg.server.dsn(), autocommit=True) as other:
            other.execute("SET lock_timeout = 200")
            same_verdict(e.value, failing(other, "UPDATE t SET n = 2 WHERE id = 1"))
            other.execute("SET statement_timeout = 200")
            slow = failing(other, "SELECT pg_sleep(5)")
    with pytest.raises(Failed) as e:
        pg.run("SELECT pg_sleep(5)")
    assert (e.value.kind, e.value.code) == ("canceled", "57014")
    same_verdict(e.value, slow)
    assert e.value.transient
    pg.ask("statement_timeout", ms=0)
    pg.run("SELECT pg_sleep(0.7)")


def test_deadlock_and_serialization(pg, probe, server, table):
    other = probe("postgres", server.dsn())
    pg.ask("begin"), other.ask("begin")
    pg.run("UPDATE t SET n = 1 WHERE id = 1"), other.run("UPDATE t SET n = 1 WHERE id = 2")
    pg.send("run", sql="UPDATE t SET n = 2 WHERE id = 2")
    time.sleep(0.05)
    other.send("run", sql="UPDATE t SET n = 2 WHERE id = 1")
    failures = []
    for p in (pg, other):
        try:
            p.receive()
        except Failed as e:
            failures.append(e)
        p.ask("rollback")
    [e] = failures
    assert (e.kind, e.code, e.transient, e.lost) == ("deadlock", "40P01", True, False)
    pg.run("BEGIN ISOLATION LEVEL REPEATABLE READ; SELECT * FROM t")
    table.execute("UPDATE t SET n = 9")
    with pytest.raises(Failed) as e:
        pg.run("UPDATE t SET n = 3")
    assert (e.value.kind, e.value.code, e.value.transient) == ("serialization", "40001", True)


def test_server_killed_mid_transaction(pg, server, table):
    table.close()
    pg.ask("begin")
    pg.run("UPDATE t SET n = 42")
    server.kill()
    with pytest.raises(Failed) as e:
        pg.run("UPDATE t SET n = 43")
    assert e.value.kind == "lost" and e.value.lost
    with pytest.raises(Failed) as e:
        pg.ask("ping")
    assert e.value.lost
    with pytest.raises(Failed) as e:
        pg.ask("reconnect")
    assert e.value.kind == "connect" and e.value.lost
    with pytest.raises(Failed) as e:  # and it stays closed
        pg.run("SELECT 1")
    assert (e.value.kind, e.value.message) == ("lost", "the connection is closed")
    server.restart()
    pg.ask("reconnect")
    assert pg.rows("SELECT max(n) FROM t") == [[["int", "0"]]]


def test_backend_terminated(pg, table):
    pid = pg.rows("SELECT pg_backend_pid()")[0][0][1]
    victim = psycopg.connect(pg.server.dsn(), autocommit=True)
    table.execute(f"SELECT pg_terminate_backend({pid}), pg_terminate_backend({victim.info.backend_pid})")
    time.sleep(0.2)
    with pytest.raises(Failed) as e:
        pg.run("SELECT 1")
    assert e.value.kind == "lost"
    same_verdict(e.value, failing(victim, "SELECT 1"))
    pg.ask("reconnect")
    pg.ask("ping")


def test_setup_and_reset(probe, server, table):
    setup = ["SET lock_timeout = '10000'", "SET statement_timeout = '30000'", "SET idle_in_transaction_session_timeout = '60000'"]
    p = probe("postgres", server.dsn(), setup=setup)
    shown = "SELECT current_setting('lock_timeout'), current_setting('statement_timeout'), current_setting('idle_in_transaction_session_timeout'), current_setting('search_path')"
    fresh = p.rows(shown)
    assert [c[1] for c in fresh[0][:3]] == ["10s", "30s", "1min"]
    pid = p.rows("SELECT pg_backend_pid()")
    p.run("SET search_path = nowhere; SET lock_timeout = 1; CREATE TEMP TABLE left_over (x int); SELECT pg_advisory_lock(5); LISTEN a")
    p.ask("reset")
    assert p.rows(shown) == fresh and p.rows("SELECT pg_backend_pid()") == pid
    assert p.rows("SELECT to_regclass('left_over')::text, (SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'), (SELECT count(*) FROM pg_listening_channels())") == [
        [None, ["int", "0"], ["int", "0"]]
    ]
    p.ask("begin")
    p.run("UPDATE t SET n = 77")
    p.ask("reset")  # inside a transaction: a new session
    assert p.rows("SELECT pg_backend_pid()") != pid and p.rows(shown) == fresh
    assert p.rows("SELECT max(n) FROM t") == [[["int", "0"]]]
    # A setup statement that fails is the connection's failure.
    with pytest.raises(Failed):
        probe().open("postgres", server.dsn(), setup=["SET nonsense = 1"])


def test_listen_beside_another_descriptor(pg, table):
    pg.ask("listen", channel='Jobs "x"')
    assert pg.ask("wait", ms=100) == {"woke": "timeout"}
    threading.Timer(0.3, lambda: table.execute("SELECT pg_notify('Jobs \"x\"', 'é1')")).start()
    started = time.monotonic()
    assert pg.ask("wait", ms=5000) == {"woke": "socket", "notes": [['Jobs "x"', "é1"]]}
    assert 0.2 < time.monotonic() - started < 2
    # One that comes with another statement's answer is found before sleeping.
    table.execute("SELECT pg_notify('Jobs \"x\"', '2')")
    time.sleep(0.1)
    pg.run("SELECT 1")
    assert pg.ask("wait", ms=5000)["notes"] == [['Jobs "x"', "2"]]
    # The other descriptor, the probe's stdin, wakes it as well.
    pg.send("wait", ms=5000)
    time.sleep(0.2)
    started = time.monotonic()
    pg.send("ping")
    assert pg.receive() == {"woke": "stdin"} and time.monotonic() - started < 1
    pg.receive()
    # A reconnect listens again; a lost connection wakes the sleeper with an error.
    pg.ask("reconnect")
    pg.ask("notify", channel='Jobs "x"', payload="own")
    assert pg.ask("wait", ms=2000)["notes"] == [['Jobs "x"', "own"]]
    pid = pg.rows("SELECT pg_backend_pid()")[0][0][1]
    pg.send("wait", ms=5000)
    table.execute(f"SELECT pg_terminate_backend({pid})")
    with pytest.raises(Failed) as e:
        pg.receive()
        pg.ask("wait", ms=1000)
    assert e.value.lost


def test_connection_options(probe, server, tmp_path):
    s = server
    uri = f"127.0.0.1:{s.port}/postgres"
    ok = {
        "uri": f"postgresql://postgres:s3cret%2Fp%40ss%20word@{uri}",
        "keywords": s.dsn(),
        "socket": f"host={s.sockets} user=postgres",
        "socket uri": f"postgresql://postgres@/postgres?host={s.sockets}",
        "ipv6": f"postgresql://postgres:s3cret%2Fp%40ss%20word@[::1]:{s.port}/postgres",
        "two hosts": s.dsn(host="127.0.0.1,127.0.0.1", port=f"1,{s.port}"),
        "read-write host": s.dsn(target_session_attrs="read-write"),
        "md5": s.dsn(user="md5_user", password="md5"),
        "tls": s.dsn(user="tls_user", password="tls", sslmode="require"),
        "no tls": s.dsn(sslmode="disable"),
        "verify-ca": s.dsn(sslmode="verify-ca", sslrootcert=str(s.sockets.parent / f"init_{s.name}" / "server.crt")),
        "verify-full": s.dsn(host="localhost", sslmode="verify-full", sslrootcert=str(s.sockets.parent / f"init_{s.name}" / "server.crt")),
        "channel binding": s.dsn(sslmode="require", channel_binding="require"),
        "options": s.dsn(options="-c search_path=nowhere", application_name="blood"),
        "latin1": s.dsn(client_encoding="LATIN1"),
    }
    for name, dsn in ok.items():
        with psycopg.connect(dsn) as c:
            tls = c.execute("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()").fetchone()[0]
        p = probe("postgres", dsn)
        assert p.rows("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()") == [[["bool", str(tls).lower()]]], name
        assert p.rows("SELECT 'é'") == [[["text", "é"]]], name
        p.end()
    service = tmp_path / "service.conf"
    service.write_text(f"[mine]\nhost=127.0.0.1\nport={s.port}\nuser=postgres\ndbname=postgres\n")
    passfile = tmp_path / "pass"
    passfile.write_text(f"127.0.0.1:{s.port}:*:postgres:{PASSWORD}\n")
    passfile.chmod(0o600)
    p = probe("postgres", "service=mine", env={"PGSERVICEFILE": str(service), "PGPASSFILE": str(passfile)})
    p.ask("ping")
    probe("postgres", "", env={"PGHOST": "127.0.0.1", "PGPORT": str(s.port), "PGUSER": "postgres", "PGPASSWORD": PASSWORD}).ask("ping")


def test_refused_connections_tell_no_secret(probe, server):
    s, uri = server, f"127.0.0.1:{server.port}/postgres"
    bad = {
        "wrong password": s.dsn(password="hunter2hunter2"),
        "tls required": s.dsn(user="tls_user", password="tls-hunter2", sslmode="disable"),
        "nobody listens": s.dsn(port=1, password="hunter2"),
        "unknown host": s.dsn(host="no.such.host.invalid", password="hunter2"),
        "not verified": s.dsn(sslmode="verify-full", sslrootcert="system", password="hunter2"),
        "bad option": f"host=127.0.0.1 hunter2=1 password=hunter2",
        "unquoted": "host=127.0.0.1 password=a hunter2",
        "at in uri": f"postgresql://postgres:x@hunter2@{uri}",
        "slash in uri": f"postgresql://postgres:hunter2/y@{uri}",
        "space in uri": f"postgresql://postgres:hunter2 y@{uri}?hunter2",
        "percent in uri": f"postgresql://postgres:hunter2%zz@{uri}",
        "question in uri": f"postgresql://postgres:hunter2?y@{uri}",
        "at and slash in uri": f"postgresql://postgres:x@hunter2/y@{uri}",
        "slash, then name": f"postgresql://localhost:{s.port}/hunter2@{uri}",
        "hash": f"postgresql://postgres:1/hunter2@{uri}",
    }
    for name, dsn in bad.items():
        with pytest.raises(Failed) as e:
            probe("postgres", dsn, env={"PGCONNECT_TIMEOUT": "3"})
        assert e.value.kind == "connect" and e.value.lost, name
        assert "hunter2" not in e.value.message and "s3cret" not in e.value.message, (name, e.value.message)
        assert e.value.message, name
        print(f"{name}: {e.value.message}")
        if name == "wrong password":
            assert 'password authentication failed for user "postgres"' in e.value.message
        if name == "tls required":
            assert "no encryption" in e.value.message


def test_prepared_only_on_request(probe, server, table):
    names = "SELECT count(*) FROM pg_prepared_statements"
    p, q = probe("postgres", server.dsn()), probe("postgres", server.dsn(), prepared=True)
    for x in (p, q):
        for i in range(3):
            assert x.rows("SELECT $1::int8 + 1", ["int", str(i)]) == [[["int", str(i + 1)]]]
        assert x.rows("SELECT $1::int8 + 1", ["int", str(2**40)]) == [[["int", str(2**40 + 1)]]]
    assert p.rows(names) == [[["int", "0"]]] and q.rows(names) == [[["int", "2"]]]
    q.ask("reconnect")
    assert q.rows("SELECT $1::int8 + 1", ["int", "1"]) == [[["int", "2"]]]
    for _ in range(3):  # a statement whose runs fail is prepared once
        with pytest.raises(Failed):
            q.run("INSERT INTO t VALUES ($1, 1)", ["int", "1"])
    assert q.rows(names) == [[["int", "2"]]]
    assert len(q.run("SELECT * FROM t WHERE id = $1", ["int", "1"])["columns"]) == 3
    table.execute("ALTER TABLE t ADD COLUMN more int")
    with pytest.raises(Failed) as e:
        q.run("SELECT * FROM t WHERE id = $1", ["int", "1"])
    assert e.value.code == "0A000"
    assert len(q.run("SELECT * FROM t WHERE id = $1", ["int", "1"])["columns"]) == 4


def test_notices_stay_quiet(probe, server):
    p = probe("postgres", server.dsn())
    p.run("DO $$ BEGIN RAISE WARNING 'loud'; END $$; ROLLBACK")
    p.process.stdin.close()
    assert p.process.wait(5) == 0 and p.process.stderr.read() == ""


def test_copy_is_refused(pg):
    with pytest.raises(Failed) as e:
        pg.run("COPY (SELECT 1) TO STDOUT")
    assert e.value.kind == "usage"
    pg.ask("reconnect")
    pg.ask("ping")


def test_large_results(pg):
    r = pg.rows("SELECT i, repeat('x', 1000) FROM generate_series(1, 5000) i")
    assert len(r) == 5000 and r[4999][0] == ["int", "5000"] and len(r[0][1][1]) == 1000
    assert pg.rows("SELECT length($1)", ["text", "y" * 5_000_000]) == [[["int", "5000000"]]]
