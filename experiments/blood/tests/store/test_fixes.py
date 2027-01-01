"""What sqlery 0.37.0 repaired in Python, number by number: the store has to behave as the repaired code."""

import time
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ago
from test_store import ME, finished_with_retry
from test_trouble import make, scene

CLAIM = {"queues": ["q"], "worker_id": ME}


# ---- #79: dependents wait until a failed job has no retry left ----------------------------------


@pytest.mark.parametrize("waiting", ["ready", "blocked"])
@pytest.mark.parametrize("end", ["success", "failed"])
def test_dependents_wait_for_the_retry(cell, waiting, end):
    p = cell.begin()
    p.job(1, max_retries=1, retry_backoff=3600)  # its retry is not due until the test says so
    p.do("claim", **CLAIM)
    child = p.job(2, dependencies=[1], ready=waiting == "ready")
    if waiting == "blocked":
        p.insert("job_blocked", job_id=2, dependency_id=1, created_at=child["created_at"], blocked_at=ago(9))
    p.job(3, dependencies=[2])
    p.do("failed", job_id=1, error="e", reason="retry_pending", held=True)
    p.do("claim", **CLAIM)
    p.do("repair")
    p.do("retry", job_id=1)
    p.do("claim", **CLAIM)
    ids = []
    for s in p.sides:
        s.db.execute("UPDATE sqlery_queued_job SET scheduled_at = NULL WHERE parent_job_id = 1")
        s.db.execute("UPDATE sqlery_job_ready SET scheduled_at = NULL")
        ids.append(s.db.execute("SELECT id FROM sqlery_queued_job WHERE parent_job_id = 1").fetchone()[0])
    p.do("claim", **CLAIM)
    more = {"output": "o"} if end == "success" else {"error": "again", "reason": ""}
    answers = [s.send({"op": end, "job_id": i, "held": True, **more}) for s, i in zip(p.sides, ids)]
    for a in answers:
        a["webhooks"] = []
    wrong = p.compare(*answers)
    assert not wrong, (wrong, answers)
    p.do("claim", **CLAIM)
    p.do("claim", **CLAIM)


STATES = {
    "done": {"status": "success"},
    "open": {"status": "queued"},
    "failed": {"status": "failed", "termination_reason": "timeout"},
    "owed": {"status": "failed", "termination_reason": "retry_pending"},
    "owed too": {"status": "failed", "termination_reason": "retry_pending:timeout"},
    "archived": {"status": "archived"},
}


@pytest.mark.parametrize("one", STATES)
@pytest.mark.parametrize("two", STATES)
def test_two_dependencies(cell, one, two):
    """A failed one decides, whatever the other is; else one that is not complete makes the job wait."""
    p = cell.begin()
    for id, state in ((1, one), (2, two)):
        p.job(id, ready=False, **STATES[state], **({} if state == "open" else {"finished_at": ago(5)}))
    p.job(3, dependencies=[1, 2])
    p.do("claim", **CLAIM)
    p.do("repair")
    p.do("claim", **CLAIM)


# ---- #82, #89: a transaction holds SQLite's write lock before it reads ---------------------------

LOCKED = [
    ("claim", CLAIM), ("success", {"job_id": 1, "output": "o", "attempt_id": 51, "token": "t1"}), ("failed", {"job_id": 2, "error": "e", "attempt_id": 52, "token": "t2"}),
    ("retry", {"job_id": 5}), ("run_due", {"queues": ["q"]}), ("repair", {}), ("release", {"job_id": 1}), ("lease", {"queues": ["new", "old"], "holder": "me"}),
    ("beat", {"worker_id": "worker_new_7", "status": "idle"}), ("zombies", {}), ("reap", {}), ("cascade", {"job_id": 5, "status": "success"}), ("delete_worker", {"worker_id": ME}),
]  # fmt: skip


@pytest.mark.parametrize("step", range(len(LOCKED)), ids=[op for op, _ in LOCKED])
@pytest.mark.parametrize("mode", [None, "EXCLUSIVE"])
def test_another_writes_first(cell, step, mode):
    """Another connection holds the lock as the step begins, and commits a change of all it will read."""
    if cell.pg or (mode and not cell.django):
        pytest.skip("this is SQLite's lock, and Django's setting")
    op, args = LOCKED[step]
    p = cell.begin(alive_timeout=30, **({"transaction_mode": mode} if mode else {}))
    scene(p)
    p.insert("daemon_lease", queue_name="old", daemon_id="x", node_id="n", pid=1, acquired_at=ago(100), expires_at=ago(50), **({} if p.django else {"version": 3}))
    answers = []
    for s in p.sides:
        s.db.execute("BEGIN IMMEDIATE")
        s.post({"op": op, **args})
        time.sleep(0.4)
        s.db.execute("UPDATE sqlery_queued_job SET priority = priority + 1")
        s.db.execute("UPDATE sqlery_worker SET jobs_processed = jobs_processed + 1")
        s.db.execute("COMMIT")
        answers.append(s.answer())
        if op in ("success", "failed"):
            answers[-1]["webhooks"] = []
    wrong = p.compare(*answers)
    assert not wrong, (wrong, answers)


@pytest.mark.parametrize("change", [None, "one", "both"])
def test_a_reader_does_not_lose_its_write(cell, change):
    """A dependent is released although others write all the time (what #89 was found by)."""
    if cell.pg:
        pytest.skip("this is SQLite's lock")
    p = cell.begin()
    p.job(1)
    p.do("claim", **CLAIM)
    for i in range(2, 12):
        child = p.job(i, dependencies=[1], ready=False)
        p.insert("job_blocked", job_id=i, dependency_id=1, created_at=child["created_at"], blocked_at=ago(9))
    answers = []
    for s in p.sides:
        s.post({"op": "success", "job_id": 1, "output": "o", "held": True})
        end = time.monotonic() + 0.5
        while change and time.monotonic() < end:
            s.db.execute("UPDATE sqlery_worker SET jobs_processed = jobs_processed + 1")
            if change == "one":
                time.sleep(0.001)
        answers.append(s.answer())
        s.db.execute("UPDATE sqlery_worker SET jobs_processed = 0")
        answers[-1]["webhooks"] = []
        assert s.db.execute("SELECT count(*) FROM sqlery_job_ready").fetchone()[0] == 10, (s.name, answers[-1])
    wrong = p.compare(*answers)
    assert not wrong, (wrong, answers)


# ---- #83: the failure of a job is recorded whatever its text holds -------------------------------


@pytest.mark.parametrize("reason", ["", "retry_pending", "timeout"])
def test_text_the_database_cannot_store(cell, reason):
    p = cell.begin()
    p.job(1, max_retries=1)
    p.job(2, dependencies=[1])
    p.do("claim", **CLAIM)
    p.do("failed", job_id=1, error="a\0b\0", traceback="\0 in line 1", reason=reason, held=True)
    p.do("get_job", job_id=1)
    p.do("claim", **CLAIM)


# ---- #81, #91: partitions -----------------------------------------------------------------------


@pytest.mark.parametrize("lock", ["ACCESS SHARE", "ROW EXCLUSIVE"])
def test_a_locked_partition_is_skipped(cell, lock):
    p = cell.begin()
    if not p.pg:
        pytest.skip("partitions are for PostgreSQL")
    p.do("partitions", fails=None)
    for day in (1, 2, 3):
        make(p, "queued_job", f"spent{day}", f"2016-01-0{day}", f"2016-01-0{day + 1}")
    answers = []
    for s in p.sides:
        s.db.execute("BEGIN")
        s.db.execute(f"LOCK TABLE sqlery_queued_job_spent2 IN {lock} MODE")
        try:
            answers.append(s.send({"op": "partitions"}))
        finally:
            s.db.execute("COMMIT")
    wrong = p.compare(*answers)
    assert not wrong, (wrong, answers)
    p.do("partitions")
    assert p.sides[1].db.execute("SELECT to_regclass('sqlery_queued_job_spent2')").fetchone() == (None,)


@pytest.mark.parametrize("table, column", [("job_history", "created_at"), ("job_attempt", "claimed_at"), ("queued_job", "created_at")])
def test_rows_in_the_way_of_a_partition(cell, table, column):
    """A row in the default partition falls into the range of a new one: that one is left out."""
    p = cell.begin(settings={"SQLERY_PARTITION_PREMAKE": 7})
    if not p.pg:
        pytest.skip("partitions are for PostgreSQL")
    p.do("partitions", fails=None)
    parts = "SELECT inhrelid::regclass::text FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE c.relkind = 'r'"
    before = [{name for (name,) in s.db.execute(parts).fetchall()} for s in p.sides]
    day = (datetime.now(UTC) + timedelta(days=1 if table == "queued_job" else 3)).replace(hour=0, minute=0, second=0, microsecond=0)
    for s in p.sides:
        found = s.db.execute(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = %s::regclass AND pg_get_expr(c.relpartbound, c.oid) LIKE %s",
            [f"sqlery_{table}", f"%FROM ('{day:%Y-%m-%d %H:%M}%"],
        ).fetchall()
        assert found, (s.name, day)
        for (name,) in found:
            s.db.execute(f"DROP TABLE {name}")
    at = day + timedelta(minutes=30)
    if table == "job_attempt":
        p.job(1, ready=False)
        p.attempt(1, claimed_at=at)
    elif table == "queued_job":
        p.job(1, created_at=at, ready=False)
    else:
        p.job(1, ready=False)
        p.do("claim", queues=["none"], worker_id=ME)
        p.do("cascade", job_id=1, status="success")
        for s in p.sides:
            columns = [r[0] for r in s.db.execute("SELECT a.column_name FROM information_schema.columns a JOIN information_schema.columns b USING (column_name) WHERE a.table_name = 'sqlery_queued_job' AND b.table_name = 'sqlery_job_history' ORDER BY 1").fetchall()]
            names = ", ".join(f'"{c}"' for c in columns)
            values = names.replace('"created_at"', "%s").replace('"status"', "'success'").replace('"finished_at"', "now()")
            s.db.execute(f"INSERT INTO sqlery_job_history ({names}) SELECT {values} FROM sqlery_queued_job", [at])
    p.do("partitions")
    p.do("partitions")
    for s, old in zip(p.sides, before):  # the hours made in place of the day: the next start makes the day again
        s.db.execute("TRUNCATE sqlery_queued_job, sqlery_job_history, sqlery_job_attempt CASCADE")
        for (name,) in s.db.execute(parts).fetchall():
            if name not in old:
                s.db.execute(f"DROP TABLE {name} CASCADE")


# ---- #90: tag limits are counted again under SQLite's write lock ---------------------------------


@pytest.mark.parametrize("limits", [{"tag_concurrency": {"gpu": 1}}, {"tag_rates": {"gpu": "1/h"}}])
def test_a_tag_fills_up_while_the_claim_waits(cell, limits):
    """The claim has counted, and waits for the lock of another worker, whose claim takes the tag."""
    if cell.pg:
        pytest.skip("PostgreSQL locks the tag")
    p = cell.begin(**limits)
    p.job(1, tags=["gpu"])
    p.job(2, tags=["gpu"])
    p.job(3)
    answers = []
    for s in p.sides:
        s.db.execute("BEGIN IMMEDIATE")
        s.post({"op": "claim", **CLAIM})
        time.sleep(0.6)
        s.db.execute("DELETE FROM sqlery_job_ready WHERE job_id = 1")
        s.db.execute("INSERT INTO sqlery_job_attempt (job_id, token, worker_pid, claimed_at, node_id) VALUES (1, 't', 77, ?, 'node-b')", [datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")])
        s.db.execute("COMMIT")
        answers.append(s.answer())
        assert answers[-1]["result"]["ok"]["id"] == 3, (s.name, answers[-1])
    wrong = p.compare(*answers)
    assert not wrong, (wrong, answers)


# ---- #88: USE_TZ=False --------------------------------------------------------------------------


@pytest.mark.parametrize("zone", ["America/New_York", "Europe/Berlin", "Australia/Lord_Howe", "Asia/Kolkata"])
@pytest.mark.parametrize("use_tz", [False, True])
def test_the_hour_that_comes_twice(cell, zone, use_tz):
    """Around each change of the clock near now: what is read back, shown in JSON and compared."""
    if not cell.django:
        pytest.skip("standalone mode has no such settings")
    from zoneinfo import ZoneInfo

    p = cell.begin(use_tz=use_tz, **{"db_zone" if use_tz else "zone": zone}, alive_timeout=30)
    z, now, n = ZoneInfo(zone), datetime.now(UTC).replace(minute=0, second=0, microsecond=0), 0
    for h in range(-420 * 24, 420 * 24):
        t = now + timedelta(hours=h)
        if t.astimezone(z).utcoffset() == (t + timedelta(hours=1)).astimezone(z).utcoffset():
            continue
        for m in range(-120, 181, 30):
            n += 1
            at = t + timedelta(minutes=m, microseconds=n)
            p.job(n, ready=False, created_at=at)
            p.attempt(n, claimed_at=at)
            p.do("get_job", job_id=n)
            if h < 0:
                p.do("success" if n % 2 else "failed", job_id=n, **({"output": "o"} if n % 2 else {"error": "e"}))
            p.task(n, next_run_at=at, enabled=h > 0, name=f"t{n}")
            p.do("next_run", queues=["q"])
    p.do("zombies")


@pytest.mark.parametrize("zone", ["America/New_York", "Asia/Kolkata", "UTC"])
@pytest.mark.parametrize("use_tz", [False, True])
@pytest.mark.parametrize("cron", ["30 2 * * *", "*/7 9-17 * * 1-5", "solar:sunset 40.7 -74.0 -15m"])
def test_cron_in_a_zone(cell, zone, use_tz, cron):
    """Python reads the wall time of a stored time as if it were UTC, but the sun's as what it is."""
    if not cell.django:
        pytest.skip("standalone mode has no such settings")
    p = cell.begin(use_tz=use_tz, **{"db_zone" if use_tz else "zone": zone})
    for i, days in enumerate((0.01, 0.4, 0.8, 1.7, 40)):
        p.task(i + 1, cron_expression=cron, next_run_at=ago(86400 * days))
    p.do("run_due", queues=["q"])
    p.do("next_run", queues=["q"])


def test_a_naive_project_at_work(cell):
    """The six steps that failed, with the settings that need them."""
    if not cell.django:
        pytest.skip("standalone mode has no such settings")
    p = cell.begin(use_tz=False, zone="America/New_York", alive_timeout=30, tag_rates={"mail": "5/m"})
    w = p.worker(1, last_heartbeat=ago(9999), status="busy", current_job_id=3)
    p.job(1, allow_parallel=False)
    p.job(2, allow_parallel=False)
    p.do("claim", **CLAIM)
    p.do("can_execute")
    p.do("claim", **CLAIM)
    p.job(3, ready=False)
    p.attempt(3, worker_id=w)
    p.job(4, ready=False)
    p.attempt(4, claimed_at=ago(9999))
    p.do("zombies")
    p.do("reap")
    p.job(5, tags=["mail"])
    p.do("claim", **CLAIM)
    finished_with_retry(p, 6)
    p.do("retry", job_id=6)
    p.do("partitions")
    p.task(1)
    p.task(2, schedule_type="interval", interval=5, interval_unit="minutes", cron_expression="")
    p.do("run_due", queues=["q"])
    p.do("next_run", queues=["q"])


# ---- #85, #98: what sqlery 0.38 repaired ---------------------------------------------------------


def running(p, id, **row):
    job = p.job(id, ready=False, created_at=ago(900), **row)
    p.attempt(id, id=50 + id)
    return job


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_a_crash_is_retried_if_the_setting_says_so(cell, on, late):
    p = cell.begin(alive_timeout=30, retry_on_crash=on)
    running(p, 1, max_retries=2, retry_count=1, retry_backoff=10.0)
    running(p, 2, max_retries=1, retry_count=1)
    running(p, 3)
    child = p.job(4, dependencies=[1], ready=False)
    p.insert("job_blocked", job_id=4, dependency_id=1, created_at=child["created_at"], blocked_at=ago(9))
    p.do("zombies", acks_late=late)
    p.do("zombies", acks_late=late)
    p.do("zombies", queues=["q"])
    p.do("repair")


@pytest.mark.parametrize("queues", [None, ["q"]])
def test_a_retried_zombie_of_a_worker_without_a_row(cell, queues):
    p = cell.begin(alive_timeout=30, retry_on_crash=True)
    w = p.worker(1, status="dead")
    p.job(1, ready=False, max_retries=1)
    p.attempt(1, id=51, worker_id=w)
    p.do("zombies", queues=queues)


def test_only_the_given_attempt_is_released(cell):
    p = cell.begin()
    running(p, 1)
    p.do("release", job_id=1, attempt_id=51, token="other")
    p.do("release", job_id=1, attempt_id=50, token="t1")
    p.do("release", job_id=1, attempt_id=51, token="t1")
    p.do("release", job_id=1, attempt_id=51, token="t1")


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("hook", [False, True])
def test_a_retry_keeps_ttl_task_and_webhook(cell, staged, hook):
    p = cell.begin()
    p.task(7, next_run_at=ago(-9999))
    more = {"webhook_url": "http://hook/", "webhook_events": ["failure"], "webhook_max_retries": 5} if hook and p.django else {}
    p.job(1, ready=False, status="failed", termination_reason="retry_pending", finished_at=ago(5), max_retries=2, ttl=500, scheduled_task_id=7, **more)
    p.do("retry", job_id=1, countdown=3 * 86400 if staged else 5)


@pytest.mark.parametrize("zone", [{}, {"use_tz": False, "zone": "America/New_York"}])
def test_the_ttl_counts_from_when_the_job_may_run(cell, zone):
    if zone and not cell.django:
        pytest.skip("Django only")
    p = cell.begin(**zone)
    for id, ttl, created, due in ((1, 60, 500, 30), (2, 60, 500, 90), (3, 60, 50, None), (4, 60, 500, None), (5, 0, 500, None), (6, 60, 50, 500)):
        p.job(id, ttl=ttl, created_at=ago(created), scheduled_at=ago(due) if due else None)
    for _ in range(5):
        p.do("claim", **CLAIM)


def test_started_entries_end_with_the_attempt(cell):
    if not cell.django:
        pytest.skip("Django only")
    p = cell.begin()
    for id in (1, 2, 3, 4):
        p.job(id, ready=False)
        for kind in ("started", "finished"):
            p.insert("registry", id=10 * id + (kind == "started"), job_id=id, registry_type=kind, entered_at=ago(70), metadata={})
    p.attempt(1, id=51, finished_at=ago(40), outcome="abandoned")
    p.attempt(1, id=52, token="u", finished_at=ago(20), outcome="success")
    p.attempt(2, id=53, finished_at=ago(40), outcome="abandoned")
    p.attempt(2, id=54, token="v")
    p.attempt(3, id=55)
    p.do("repair")
    p.do("repair")


def test_a_live_row_names_no_worker_that_is_gone(cell):
    p = cell.begin()
    running(p, 1, max_retries=1, **({"webhook_url": "http://hook/", "webhook_events": ["failure"]} if p.django else {}))
    for s in p.sides:  # as on PostgreSQL after the worker's row went: the attempt has no foreign key
        s.db.execute("UPDATE sqlery_job_attempt SET worker_id = " + ("%s" if p.pg else "?"), ["00000000-0000-0000-0000-000000000009" if p.pg else "0" * 31 + "9"])
    p.do("failed", job_id=1, error="e", reason="retry_pending", attempt_id=51, token="t1")
