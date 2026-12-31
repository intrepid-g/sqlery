"""Input nobody should send, and what happens around the edges of a transaction: still as Python has it."""

import socket
import threading
import time
from urllib.parse import urlparse
from uuid import UUID

import pytest
from conftest import ago
from test_store import ME, finished_with_retry
from test_trouble import make

# ---- dependencies that are not plain integers ---------------------------------------------------

# Of the id of a job: what the `dependencies` column holds.
DEPENDENCIES = {
    "text": lambda id: [str(id)],
    "text in blanks": lambda id: [f" \t+0{id} \n"],
    "other digits": lambda id: [chr(0x660 + id)],
    "quotes": lambda id: [f"{id}'"],
    "words": lambda id: ["x"],
    "empty text": lambda id: [""],
    "both": lambda id: [id, str(id)],
    "float": lambda id: [float(id)],
    "half": lambda id: [id + 0.5],
    "true": lambda id: [True],
    "null": lambda id: [None],
    "list": lambda id: [[id]],
    "object in a list": lambda id: [{"a": id}],
    "huge": lambda id: [10**30],
    "huge text": lambda id: [str(10**30)],
    "beyond bigint": lambda id: [2**63],
    "negative": lambda id: [-id],
    "object": lambda id: {str(id): 0},
    "string": lambda id: str(id),
    "number": lambda id: id,
    "false": lambda id: False,
    "zero": lambda id: 0,
    "several gone": lambda id: [900, None, 1.5, 17, 2.25, -3.75, 1e20, 2**70, 408, 33, 0.1],
}


@pytest.mark.parametrize("kind", DEPENDENCIES)
def test_odd_dependencies(cell, kind):
    p, of = cell.begin(), DEPENDENCIES[kind]
    p.job(1, status="success", ready=False)
    p.job(2, ready=False)
    p.attempt(2, id=52)
    p.job(3, dependencies=of(1), priority=9)
    p.job(4)
    p.do("claim", fails=None, queues=["q"], worker_id=ME)
    p.do("claim", fails=None, queues=["q"], worker_id=ME)
    p = cell.begin()
    p.job(1, status="success", ready=False)
    p.job(2, ready=False)
    p.attempt(2, id=52)
    p.job(5, dependencies=of(2), priority=9)
    p.job(6, dependencies=of(2), ready=False)
    p.insert("job_blocked", job_id=6, dependency_id=2, created_at=ago(994), blocked_at=ago(50))
    p.do("claim", fails=None, queues=["q"], worker_id=ME)
    p.do("failed", fails=None, job_id=2, error="e", attempt_id=52, token="t2")
    p.do("repair", fails=None)
    p.do("claim", fails=None, queues=["q"], worker_id=ME)
    finished_with_retry(p, 7, dependencies=of(1))
    p.do("retry", fails=None, job_id=7)


TAGS = [["gpu"], "gpu", "a gpu b", "x", {"gpu": 1}, 5, 0, None, True, [5, None, "gpu"], ["x", 5], [None, None], [2.5, True, 7], [{"a": 1}, {"b": 2}], [["gpu"]], [{"gpu": 1}], [], "", ["gpu", "gpu"]]


@pytest.mark.parametrize("tags", TAGS, ids=map(repr, TAGS))
def test_odd_tags(cell, tags):
    if tags is None and (cell.django or cell.pg):
        pytest.skip("the column is NOT NULL")
    p = cell.begin(tag_concurrency={"gpu": 1, "x": 1}, tag_rates={"g": "1/m"})
    p.job(1, tags=tags, meta=7, max_retries=2)
    p.job(2, tags=["gpu"])
    p.job(3, tags=["x"])
    p.job(4)
    for _ in range(4):
        p.do("claim", fails=None, queues=["q"], worker_id=ME)
    finished_with_retry(p, 5, tags=tags, meta=1.5)
    p.do("retry", fails=None, job_id=5)
    p = cell.begin(tag_concurrency={"gpu": 1, "x": 1}, tag_rates={"g": "1/m"})
    p.job(1, tags=tags, ready=False)
    p.attempt(1, claimed_at=ago(5))
    p.job(2, tags=["gpu"])
    p.job(3, tags=["g"])
    p.do("claim", fails=None, queues=["q"], worker_id=ME)
    p.do("claim", fails=None, queues=["q"], worker_id=ME)


# ---- numbers in other scripts -------------------------------------------------------------------


def test_other_digits(cell):
    """The two sides claim one after the other, so no answer may depend on the moment: each retry is due
    at once or in an hour, and no rate limit ends while the test runs."""
    p = cell.begin(tag_rates={"mail": "١/h", "wide": "１/１０h", "roman": "Ⅰ/m", "none": "٠/m"})
    for n, name in enumerate(["n:retry:١", "n:retry:1٢:x:retry:१", "n:retry:²", "n:retry:Ⅷ:retry:3"], 1):
        finished_with_retry(p, n, job_name=name, retry_intervals=[3600 * (n % 2)])
        p.do("retry", job_id=n)
    for n, tag in enumerate(["mail", "mail", "wide", "wide", "roman", "none", "accent", "many", "far"], 21):
        p.job(n, tags=[tag], queue_name="tags")
    for _ in range(9):
        p.do("claim", fails=None, queues=["tags"], worker_id=ME)
    names = ["worker_n_٤٢", "worker_n_ 42", "worker_n_4_2", "worker_n_²", "worker_n_+7", "worker_n_-7", "worker_n_", "worker_7", "worker_n_99999999999", "worker_n_" + "9" * 20]
    if cell.engine == "libsql":
        names.pop()  # its binding stores 10**20 as a float; a process id never gets there
    for n in range(41, 39 + len(names)):  # with the two retries that are due, one job for each name
        p.job(n)
    for name in names:
        p.do("beat", fails=None, worker_id=name, status="idle")
        p.do("paused", fails=None, worker_id=name)
        p.do("claim", fails=None, queues=["q"], worker_id=name)  # Django refuses some of the names
    while p.do("claim", queues=["q"], worker_id=ME):
        pass
    for s in p.sides:  # the two retries that are not due
        assert s.db.execute("SELECT count(*) FROM sqlery_job_ready WHERE queue_name = 'q'").fetchone()[0] == 2


INTERVALS = ["\u0662 hours", "\uff11\uff12.\u0665 HOURS", "\u20031\u3000hour\x1c", "2 wee\u212as", "3 hour\u017f", "3 \u017fec", "90 m\u0131n", "90 M\u0130N", "\u00b2 hours", "1 hour \u00e9", "\u00e9", "9" * 400 + " days", "30 seconds"]


@pytest.mark.parametrize("text", INTERVALS, ids=ascii)
def test_partition_intervals(cell, text):
    if not cell.pg:
        pytest.skip("partitions are for PostgreSQL")
    p = cell.begin(live_interval=text)
    live = "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = 'sqlery_queued_job'"
    before = [{name for (name,) in s.db.execute(live).fetchall()} for s in p.sides]
    try:
        p.do("partitions", fails=None)
        p.begin(live_grace=text)
        make(p, "queued_job", "old", "2020-01-01", "2020-01-02")
        p.do("partitions", fails=None)
    finally:
        for s, kept in zip(p.sides, before):
            for (name,) in s.db.execute(live).fetchall():
                if name not in kept:
                    s.db.execute(f"DROP TABLE {name}")


def test_the_maintenance_lock_is_free_after_an_error(cell):
    """#109: a DROP that fails aborts the transaction of standalone mode, and with it the unlock."""
    if not cell.pg:
        pytest.skip("partitions are for PostgreSQL")
    p = cell.begin()
    make(p, "job_history", "old", "2020-01-01", "2020-01-02")
    try:
        for s in p.sides:
            s.db.execute("CREATE VIEW kept AS SELECT id FROM sqlery_job_history_old")
        p.do("partitions", fails=not cell.django)
        for s in p.sides:  # their processes live on, and with them their connections
            for key in (b"SQLEPART", b"SQLERCLA"):
                free = s.db.execute("SELECT pg_try_advisory_lock(%s)", [int.from_bytes(key, "big")]).fetchone()[0]
                assert free, f"{s.name} keeps {key}"
    finally:
        for s in p.sides:
            s.db.execute("SELECT pg_advisory_unlock_all()")
            s.db.execute("DROP TABLE IF EXISTS sqlery_job_history_old CASCADE")


# ---- a heartbeat by UUID ------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["idle", "busy", "dead"])
def test_heartbeat_by_uuid(cell, status):
    p = cell.begin()
    me = str(p.worker(1, current_job_id=3, jobs_processed=2, last_heartbeat=ago(70)))
    for extra in ({}, {"current_job_id": 5}, {"jobs_processed": 6}, {"total_busy_seconds": 1.5}, {"jobs_processed": 7, "total_busy_seconds": 2.5}, {"current_job_id": 8, "jobs_processed": 9, "total_busy_seconds": 3.5}):
        p.do("beat", worker_id=me, status=status, **extra)
    p.do("beat", worker_id=str(UUID(int=77)), status=status, total_busy_seconds=1.0)


# ---- the zombie sweep with USE_TZ off -----------------------------------------------------------


def test_zombies_with_and_without_a_dead_worker(cell):
    """Before #88 Python handled the jobs of dead workers and then failed, in the same sweep."""
    if not cell.django:
        pytest.skip("standalone mode has no such setting")
    p = cell.begin(use_tz=False, zone="America/New_York", alive_timeout=30)
    dead, silent = p.worker(1, status="dead"), p.worker(2, last_heartbeat=ago(9999))
    for n, worker in enumerate([dead, dead, silent, dead], 1):
        p.job(n, ready=False)
        p.attempt(n, worker_id=worker)
    p.do("zombies")
    p.do("zombies")
    p.job(5, ready=False, priority=9)
    p.attempt(5, worker_id=dead)
    p.do("zombies", acks_late=True)


# ---- limits that change, or cannot be read ------------------------------------------------------


@pytest.mark.parametrize("change", ["RENAME TO gone", "RENAME COLUMN concurrency_limit TO gone"])
def test_unreadable_tag_limits(cell, change):
    """As before the migration that adds them: the static limits count."""
    p = cell.begin(tag_concurrency={"gpu": 1})
    p.job(1, tags=["gpu"])
    p.job(2, tags=["gpu"])
    p.job(3)
    for s in p.sides:
        s.db.execute(f"ALTER TABLE sqlery_tag_lock {change}")
    try:
        for _ in range(3):
            p.do("claim", fails=None, queues=["q"], worker_id=ME)
    finally:
        back = "ALTER TABLE gone RENAME TO sqlery_tag_lock" if "TO gone" in change[:14] else "ALTER TABLE sqlery_tag_lock RENAME COLUMN gone TO concurrency_limit"
        for s in p.sides:
            s.db.execute(back)


@pytest.mark.parametrize(
    "change",
    ["INSERT INTO sqlery_tag_lock (tag, concurrency_limit) VALUES ('gpu', 1)", "UPDATE sqlery_tag_lock SET concurrency_limit = NULL",
     "UPDATE sqlery_tag_lock SET concurrency_limit = 5", "DELETE FROM sqlery_tag_lock"],
)  # fmt: skip
def test_tag_limits_change_during_a_claim(cell, change):
    """A limit set, changed or removed after the claim has begun and before it reads the limits, together
    with another worker's claim of the same tag: the claim must see both, on either connection."""
    p = cell.begin()
    if not p.pg:
        pytest.skip("a reader of a SQLite file waits for nobody")
    p.job(1, tags=["gpu"])
    p.job(2, tags=["gpu"], ready=False)
    p.job(3)
    if "INSERT" not in change:
        p.insert("tag_lock", tag="gpu", concurrency_limit=1)
    answers = []
    for s in p.sides:
        s.db.execute("BEGIN")
        s.db.execute("LOCK TABLE sqlery_tag_lock IN ACCESS EXCLUSIVE MODE")
        s.post({"op": "claim", "queues": ["q"], "worker_id": ME})
        for _ in range(200):
            if s.db.execute("SELECT count(*) FROM pg_locks WHERE NOT granted").fetchone()[0]:
                break
            time.sleep(0.02)
        else:
            raise AssertionError(f"the claim of {s.name} did not wait")
        s.db.execute(change)
        s.db.execute("INSERT INTO sqlery_job_attempt (job_id, token, worker_pid, claimed_at, node_id) VALUES (2, 't2', 7, now(), 'node-b')")
        s.db.execute("COMMIT")
        answers.append(s.answer())
    wrong = p.compare(*answers)
    assert not wrong, (wrong, answers)
    p.do("claim", queues=["q"], worker_id=ME)


# ---- webhooks of a claim that is rolled back ----------------------------------------------------


def test_webhook_of_a_claim_that_rolls_back(cell):
    """The one place where Blood must not do as Python: a defect. Python posts the webhook of an expired
    job before its claim commits. While a job that cannot be judged makes every claim fail, the expired
    one stays queued in the database and its receiver is told that it failed, again at every claim."""
    if not cell.django:
        pytest.skip("standalone mode has no webhooks")
    p = cell.begin()
    p.job(1, ttl=1, created_at=ago(100), webhook_url="http://x/1", priority=9)
    p.job(2, dependencies=["x"])
    for _ in range(3):
        python, blood = (s.send({"op": "claim", "queues": ["q"], "worker_id": ME}) for s in p.sides)
        assert "error" in python["result"] and "error" in blood["result"]
        assert python["webhooks"] == [[1, "failure"]]
        assert blood["webhooks"] == []
        for s in p.sides:
            assert s.db.execute("SELECT status FROM sqlery_queued_job WHERE id = 1").fetchone()[0] == "queued"
    for s in p.sides:
        s.db.execute("UPDATE sqlery_queued_job SET dependencies = '[]' WHERE id = 2")
    p.do("claim", queues=["q"], worker_id=ME)  # it commits: one webhook on both sides


# ---- a connection that is dead when it is needed ------------------------------------------------


class Proxy:
    """Between a side and its server. Cuts a connection once it has passed on the answer to the COMMIT of a
    transaction that wrote a job."""

    def __init__(self, url):
        self.url, self.cuts, self.armed = urlparse(url), 0, False
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.where = self.url._replace(netloc=f"{self.url.username}:{self.url.password}@127.0.0.1:{self.listener.getsockname()[1]}").geturl()
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                near, _ = self.listener.accept()
            except OSError:
                return
            far = socket.create_connection((self.url.hostname, self.url.port))
            state = {"wrote": False}
            threading.Thread(target=self.pump, args=(near, far, state, True), daemon=True).start()
            threading.Thread(target=self.pump, args=(far, near, state, False), daemon=True).start()

    def pump(self, a, b, state, asks):
        try:
            while data := a.recv(1 << 16):
                b.sendall(data)
                if asks and b"INSERT INTO" in data and b"sqlery_queued_job" in data:
                    state["wrote"] = True
                if not asks and self.armed and state["wrote"] and b"COMMIT\0" in data:
                    self.armed, self.cuts = False, self.cuts + 1
                    break
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def test_notify_after_the_connection_died(cell):
    """The connection dies between the commit of a retry and its NOTIFY. Standalone Python takes another
    one from its pool and the waiting workers wake up; Django has only the one, and says so in the log."""
    p = cell.begin(pg_notify=True)
    if not p.pg:
        pytest.skip("NOTIFY is for PostgreSQL")
    finished_with_retry(p, 1)
    answers, heard = [], []
    for s in p.sides:
        proxy, direct = Proxy(s.where), s.where
        s.where = proxy.where
        try:
            s.start(p.options)
            s.db.execute('LISTEN "sqlery_job_q"')
            proxy.armed = True
            answers.append(s.send({"op": "retry", "job_id": 1}))
            heard.append([n.channel for n in s.db.notifies(timeout=0.5)])
            s.db.execute("UNLISTEN *")
            assert proxy.cuts == 1
        finally:
            s.where = direct
            s.stop()
            proxy.listener.close()
    for a in answers:
        a["log"] = [line[:2] for line in a["log"]]
    p.options = None
    assert heard[0] == ([] if p.django else ["sqlery_job_q"])
    assert heard[0] == heard[1], (heard, answers)
    assert [a["log"] for a in answers][0] == answers[1]["log"]


READS = [
    ("paused", {"worker_id": ME}), ("workers", {}), ("due_delay", {"queues": ["q"]}), ("claimable", {"queues": ["q"]}), ("next_run", {"queues": ["q"]}),
    ("get_job", {"job_id": 1}), ("revoked", {"job_id": 1}), ("pending_retry", {}), ("can_execute", {"job_id": 1}), ("schema", {}), ("lease", {"queues": ["q"], "holder": "h", "ttl": 9}),
    ("renew", {"queues": ["q"], "holder": "h", "ttl": 9}), ("unlease", {"queues": ["q"], "holder": "h"}), ("beat", {"worker_id": ME, "status": "idle"}), ("child_pid", {"job_id": 1, "child_pid": 5}),
    ("partitions", {}), ("rotate", {}), ("delete_worker", {"worker_id": ME}), ("cascade", {"job_id": 1, "status": "failed"}), ("archived", {"job_id": 1}), ("settle_retry", {"job_id": 1}),
    ("abandoned", {"job_id": 1}),
]  # fmt: skip


@pytest.mark.parametrize("op, args", READS, ids=[op for op, _ in READS])
def test_an_idle_connection_died(cell, op, args):
    p = cell.begin(rotation=op == "rotate")
    if not p.pg:
        pytest.skip("a file has no connection to lose")
    p.job(1)
    p.do("claim", queues=["q"] if op in ("can_execute", "child_pid") else ["none"], worker_id=ME)
    answers = []
    for s in p.sides:
        s.db.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
        answers.append(s.send({"op": op, **args}))
    for a in answers:
        a["log"] = [[*line[:2], ""] for line in a["log"]]  # the words are the driver's
    wrong = p.compare(*answers)
    for s in p.sides:
        s.send({"op": "reconnect"})
    assert not wrong, (wrong, answers)
