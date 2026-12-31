"""Races between Blood and Python workers, failures between any two statements, lost connections."""

import os
import random
import threading
import time
from collections import Counter

import pytest
from conftest import Side, ago
from test_store import ME, finished_with_retry, zombie_scene

# ---- Blood and Python on one database ----------------------------------------------------------


CROWD = os.environ.get("SQLERY_STORE_CROWD", "blood python blood python").split()


class Crowd:
    """Two Blood and two Python workers on the database of the Blood side."""

    def __init__(self, p, folder, **options):
        self.p, self.home, self.held, self.lock, self.errors = p, p.sides[1], [], threading.Lock(), []
        self.workers = []
        for n, name in enumerate(CROWD):
            side = Side(name, self.home.mode, self.home.engine, self.home.where, folder)
            side.start(options, pid=5000 + n)
            self.workers.append((side, f"worker_node-a_{5000 + n}"))
            side.send({"op": "beat", "worker_id": f"worker_node-a_{5000 + n}", "status": "idle"})

    def left(self):
        return self.home.db.execute("SELECT count(*) FROM sqlery_queued_job").fetchone()[0]

    def work(self, side, me, seed, until, fail):
        r = random.Random(seed)
        try:
            while time.monotonic() < until and time.monotonic() < self.last + 6:
                answer = side.send({"op": "claim", "queues": ["q"], "worker_id": me})["result"]
                if "error" in answer:
                    side.send({"op": "reconnect"})
                    continue
                job = answer["ok"]
                if job is None:
                    with self.lock:
                        left = self.left()
                    if not left:
                        return
                    time.sleep(0.002)
                    continue
                start = self.last = time.monotonic()
                time.sleep(r.choice([0, 0, 0.003]))
                end = time.monotonic()
                with self.lock:
                    self.held.append((job["id"], start, end, side.name))
                done = {"job_id": job["id"], "held": True}
                op = {"op": "failed", "error": "e", **done} if fail(job["id"]) else {"op": "success", "output": "", **done}
                while "error" in (result := side.send(op)["result"]):
                    assert "lock" in result["error"], result
                    side.send({"op": "reconnect"})
        except Exception as e:
            self.errors.append(repr(e))

    def run(self, seconds=60, fail=lambda id: False, stranded=False):
        self.last = time.monotonic()
        until = self.last + seconds
        threads = [threading.Thread(target=self.work, args=(s, me, n, until, fail)) for n, (s, me) in enumerate(self.workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if self.left() and stranded:
            # SQLite: a child is blocked while its parent finishes, and neither sees the other. Today's
            # Python does the same; the leader's sweep repairs it.
            assert self.home.db.execute("SELECT count(*) FROM sqlery_job_ready").fetchone()[0] == 0
            self.workers[0][0].send({"op": "repair"})
            assert self.home.db.execute("SELECT count(*) FROM sqlery_job_ready").fetchone()[0] > 0
            return self.run(seconds, fail, stranded)
        for s, _ in self.workers:
            s.stop()
        assert not self.errors, self.errors
        twice = {id: n for id, n in Counter(h[0] for h in self.held).items() if n > 1}
        assert not twice and not self.left(), (twice, self.left())
        assert self.home.db.execute("SELECT count(*) FROM sqlery_job_attempt WHERE finished_at IS NULL").fetchone()[0] == 0

    def overlaps(self, ids):
        times = sorted((a, b, id) for id, a, b, _ in self.held if id in ids)
        return [(x, y) for x, y in zip(times, times[1:]) if y[0] < x[1]]


def test_race_for_jobs(cell, tmp_path):
    p = cell.begin()
    for i in range(1, 201):
        p.job(i, priority=i % 3)
    Crowd(p, tmp_path).run()


def test_race_of_dependents(cell, tmp_path):
    """No job may be left behind blocked: a parent finishes while its child is being judged."""
    p, r = cell.begin(), random.Random(3)
    for i in range(1, 161):
        p.job(i, dependencies=[i - 1] if i % 4 else [], created_at=ago(1000 + r.random()), priority=r.randrange(3))
    Crowd(p, tmp_path).run(stranded=p.django and not p.pg)


def test_race_under_limits(cell, tmp_path):
    p = cell.begin()
    for i in range(1, 121):
        p.job(i, tags=["one"] if i % 3 else ["free"], allow_parallel=True)
    crowd = Crowd(p, tmp_path, tag_concurrency={"one": 1})
    crowd.run()
    if p.django or p.pg:  # standalone SQLite counts without a lock, in today's Python too
        assert not crowd.overlaps({i for i in range(1, 121) if i % 3})


def test_race_for_the_queue_lock(cell, tmp_path):
    p = cell.begin()
    for i in range(1, 61):
        p.job(i, allow_parallel=False)
    crowd = Crowd(p, tmp_path)
    crowd.run()
    assert not crowd.overlaps(set(range(1, 61)))


@pytest.mark.parametrize("change", ["version = version + 1", "status = 'revoked'", "priority = 7", "queue_name = 'r'"])
def test_a_job_changes_while_it_is_claimed(cell, change):
    p = cell.begin()
    p.job(1)
    p.job(2)
    answers = []
    for s in p.sides:
        s.db.execute("BEGIN" if p.pg else "BEGIN IMMEDIATE")
        s.db.execute(f"UPDATE sqlery_queued_job SET {change} WHERE id = 1")
        s.post({"op": "claim", "queues": ["q"], "worker_id": ME})
        time.sleep(0.4)
        s.db.execute("COMMIT")
        answers.append(s.answer())
    wrong = p.compare(*answers)
    assert not wrong, (wrong, answers)


# ---- a failure at any write --------------------------------------------------------------------

TABLES = ["queued_job", "job_history", "job_attempt", "job_ready", "job_blocked", "worker", "registry", "scheduled_task"]


def scene(p):
    w = p.worker(1, node_id="node-a", pid=4242, status="busy", current_job_id=1)
    for id in (1, 2):
        p.job(id, ready=False, max_retries=0, parent_job_id=None)
        p.attempt(id, id=id + 50, worker_id=w)
    p.job(3, dependencies=[1], ready=False)
    p.job(4, dependencies=[2], ready=False)
    for job, dep in ((3, 1), (4, 2)):
        p.insert("job_blocked", job_id=job, dependency_id=dep, created_at=ago(1000 - job), blocked_at=ago(50))
    finished_with_retry(p, 5, job_name="n")
    p.job(6, dependencies=[1])
    p.job(7)
    p.job(8, ready=False)
    p.task(1)
    p.worker(2, status="dead", last_heartbeat=ago(9999))
    p.job(9, ready=False)
    p.attempt(9, worker_id=p.worker(3, last_heartbeat=ago(9999), status="busy", current_job_id=9))


STEPS = [
    ("claim", {"queues": ["q"], "worker_id": ME}),
    ("success", {"job_id": 1, "output": "o", "attempt_id": 51, "token": "t1"}),
    ("failed", {"job_id": 2, "error": "e", "attempt_id": 52, "token": "t2"}),
    ("retry", {"job_id": 5}),
    ("run_due", {"queues": ["q"]}),
    ("zombies", {}),
    ("zombies", {"acks_late": True}),
    ("reap", {}),
    ("repair", {}),
    ("release", {"job_id": 1}),
]


# Standalone Python updates the ready entry it has just inserted, to the values it has. Blood does not.
REWRITES = {("retry", "UPDATE", "job_ready"), ("run_due", "UPDATE", "job_ready")}


def inject(p, table, event, what="boom"):
    for s in p.sides:
        if p.pg:
            act = "RAISE EXCEPTION 'boom'" if what == "boom" else "PERFORM pg_terminate_backend(pg_backend_pid())"
            s.db.execute(f"CREATE OR REPLACE FUNCTION boom() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {act}; RETURN NULL; END $$")
            s.db.execute(f"CREATE TRIGGER boom AFTER {event} ON sqlery_{table} FOR EACH ROW EXECUTE FUNCTION boom()")
        else:
            s.db.execute(f"CREATE TRIGGER boom AFTER {event} ON sqlery_{table} BEGIN SELECT RAISE(ABORT, 'boom'); END")


def heal(p, table):
    for s in p.sides:
        if not p.pg:  # a transaction left open would hold the lock
            try:
                s.db.execute("BEGIN IMMEDIATE")
                s.db.execute("COMMIT")
            except Exception as e:
                raise AssertionError(f"{s.name} left a transaction open, {table}: {s.last}") from e
        s.db.execute(f"DROP TRIGGER IF EXISTS boom ON sqlery_{table}" if p.pg else "DROP TRIGGER IF EXISTS boom")


@pytest.mark.parametrize("step", range(len(STEPS)), ids=[f"{n}-{op}" for n, (op, _) in enumerate(STEPS)])
def test_a_failing_write(cell, step):
    op, args = STEPS[step]
    wrong = []
    for table in TABLES:
        for event in ("INSERT", "UPDATE", "DELETE"):
            if (op, event, table) in REWRITES and not cell.django:
                continue
            p = cell.begin(alive_timeout=30)
            scene(p)
            inject(p, table, event)
            try:
                p.do(op, fails=None, **args)
                same = True
            except AssertionError as e:
                same = False
                wrong.append(f"{op}, {event} {table}: {str(e)[:1500]}")
            finally:
                for s in p.sides:  # standalone Python may still hold the session of a failure it swallowed
                    s.send({"op": "reconnect"})
                heal(p, table)
            if not same:
                p.options = None  # start afresh: a transaction may be open
                continue
            p.do(op, fails=None, **args)  # as if nothing had happened
    assert not wrong, f"{len(wrong)}\n" + "\n\n".join(wrong)


# ---- lost connections --------------------------------------------------------------------------


@pytest.mark.parametrize("step", range(len(STEPS)), ids=[f"{n}-{op}" for n, (op, _) in enumerate(STEPS)])
def test_a_lost_connection(cell, step):
    op, args = STEPS[step]
    if not cell.pg:
        pytest.skip("a file has no connection to lose")
    wrong = []
    for where in ("before", "job_history", "job_attempt", "job_ready", "queued_job"):
        p = cell.begin(alive_timeout=30)
        scene(p)
        p.do("workers")
        if where == "before":
            for s in p.sides:
                s.db.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
        else:
            inject(p, where, "INSERT OR UPDATE OR DELETE", "kill")
        answers = [s.send({"op": op, **args}) for s in p.sides]
        if where != "before":
            heal(p, where)
        for a in answers:
            a["log"] = []  # the words of a lost connection are the driver's
        found = p.compare(*answers)
        if found:
            wrong.append(f"{op}, {where}: {found[:12]}\n{str(answers)[:900]}")
        for s in p.sides:
            s.send({"op": "reconnect"})
        if not found:
            p.do(op, fails=None, **args)
    assert not wrong, "\n\n".join(wrong)


# ---- partitions --------------------------------------------------------------------------------


def make(p, table, name, low, high):
    for s in p.sides:
        s.db.execute(f"CREATE TABLE sqlery_{table}_{name} PARTITION OF sqlery_{table} FOR VALUES FROM ('{low}') TO ('{high}')")


def test_partitions(cell):
    p = cell.begin()
    if not p.pg:
        p.do("partitions")
        return
    p.do("partitions", fails=None)
    p.do("partitions", fails=None)
    make(p, "job_history", "old", "2020-01-01", "2020-01-02")
    make(p, "job_history", "older", "2019-01-01", "2019-01-02")
    make(p, "job_attempt", "old", "2020-01-01", "2020-01-02")
    make(p, "job_attempt", "older", "2019-01-01", "2019-01-02")
    make(p, "queued_job", "old", "2020-01-01", "2020-01-02")
    make(p, "queued_job", "older", "2019-01-01", "2019-01-02")
    p.job(1, created_at="2020-01-01 05:00+00")
    p.attempt(1, claimed_at="2020-01-01 05:00+00")
    p.do("partitions", fails=None)
    make(p, "queued_job", "locked", "2018-01-01", "2018-01-02")
    for s in p.sides:
        s.db.execute("BEGIN")
        s.db.execute("LOCK TABLE sqlery_queued_job_locked IN ACCESS SHARE MODE")
        try:
            s.kept = s.send({"op": "partitions"})
        finally:
            s.db.execute("COMMIT")
    wrong = p.compare(*(s.kept for s in p.sides))
    assert not wrong, wrong
    p.do("partitions", fails=None)


@pytest.mark.parametrize("held", ["table", "entry", "generation"])
def test_rotation_waits_for_others(cell, held):
    p = cell.begin(rotation=True, rotation_interval=1.0, rotation_batch=3)
    if not p.pg:
        pytest.skip("rotation is for PostgreSQL")
    for s in p.sides:
        s.db.execute("SELECT setval('sqlery_ready_gen_seq', 3, true), setval('sqlery_ready_switch_ts_seq', 5)")
    for i in range(1, 6):
        p.job(i)
        p.job(i + 10, ready=False)
        p.insert("job_ready", slot=1, job_id=i + 10, queue_name="q", priority=0, created_at=ago(1000 - i - 10), scheduled_at=None)
    lock = {
        "table": "LOCK TABLE sqlery_job_ready_1 IN ACCESS SHARE MODE",
        "entry": "SELECT 1 FROM sqlery_job_ready FOR UPDATE",
        "generation": "INSERT INTO sqlery_job_ready (slot, job_id, queue_name, priority, created_at) VALUES (0, 99, 'q', 0, now())",
    }[held]
    answers = []
    for s in p.sides:
        s.db.execute("BEGIN")
        s.db.execute(lock)
        if held == "generation":  # as every writer of an entry does
            s.db.execute("SELECT pg_advisory_xact_lock_shared(%s)", [int.from_bytes(b"SQLEROTA", "big")])
        answers.append(s.send({"op": "rotate"}))
        s.db.execute("ROLLBACK")
    wrong = p.compare(*answers)
    assert not wrong, (wrong, answers)
    p.do("rotate")


@pytest.mark.parametrize(
    "table, event, change",
    [
        ("job_ready", "DELETE", "UPDATE sqlery_queued_job SET version = version + 1 WHERE id = 2"),
        ("job_ready", "DELETE", "UPDATE sqlery_queued_job SET status = 'cancelled' WHERE id = 2"),
        ("job_blocked", "INSERT", "UPDATE sqlery_queued_job SET status = 'success', version = version + 1 WHERE id = 1"),
    ],
    ids=["version", "status", "dependency"],
)
def test_a_change_in_the_middle_of_a_claim(cell, table, event, change):
    """The job changes after it was looked at and before its row is locked; the dependency ends after
    the job was judged and before its blocked row is committed."""
    p = cell.begin()
    if not p.pg:
        pytest.skip("nobody else can write to a SQLite file in the middle of a claim")
    p.job(1, ready=False)
    p.job(2, dependencies=[1] if table == "job_blocked" else [])
    answers = []
    for s in p.sides:
        s.db.execute("CREATE OR REPLACE FUNCTION boom() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_sleep(0.8); RETURN NULL; END $$")
        s.db.execute(f"CREATE TRIGGER boom AFTER {event} ON sqlery_{table} FOR EACH ROW EXECUTE FUNCTION boom()")
        s.post({"op": "claim", "queues": ["q"], "worker_id": ME})
        time.sleep(0.4)
        s.db.execute(change)
        answers.append(s.answer())
    heal(p, table)
    wrong = p.compare(*answers)
    assert not wrong, (wrong, answers)
    p.do("claim", queues=["q"], worker_id=ME)
