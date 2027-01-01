"""The Blood store against today's Python, one step at a time on twin databases (see conftest.py)."""

from uuid import UUID

import pytest
from conftest import ago

ME = "worker_node-a_4242"


def test_worker_row(cell):
    p = cell.begin()
    p.do("delete_worker", worker_id=ME)
    p.do("beat", worker_id=ME, status="idle", jobs_processed=0, total_busy_seconds=0.0)
    p.do("beat", worker_id=ME, status="idle", jobs_processed=0, total_busy_seconds=0.0)
    p.do("beat", worker_id=ME, status="busy", current_job_id=5, jobs_processed=1, total_busy_seconds=2.5)
    p.do("beat", worker_id=ME, status="busy", current_job_id=5)
    p.do("beat", worker_id=ME, status="idle", jobs_processed=3)
    p.do("beat", worker_id="daemon_node-a", status="busy")
    p.do("beat", worker_id="odd", status="idle")
    p.do("workers", active_only=False)
    p.do("workers", active_only=True)
    p.do("paused", worker_id=ME)
    p.do("delete_worker", worker_id=ME)
    p.do("delete_worker", worker_id=ME)


def test_deleting_a_worker_clears_its_jobs(cell):
    p = cell.begin()
    w = p.worker(1, node_id="node-a", pid=4242)
    p.job(1, worker_id=w, status="failed", termination_reason="retry_pending", ready=False)
    p.do("delete_worker", worker_id=str(w))


def test_reaping(cell):
    p = cell.begin(alive_timeout=30)
    p.worker(1, node_id="host-a", pid=2**22 + 1, last_heartbeat=ago(1))  # no such process
    p.worker(2, node_id="host-a", pid=1, last_heartbeat=ago(95), status="busy", current_job_id=9)  # alive but silent
    p.worker(3, last_heartbeat=ago(95.5))
    p.worker(4, last_heartbeat=ago(3))
    p.worker(5, last_heartbeat=ago(900), status="dead")
    p.worker(6, last_heartbeat=ago(900), pid=0)
    p.do("reap", watched_since=ago(10).isoformat())
    p.do("reap", started=[1])
    p.do("reap", started=[])
    p.do("reap")


def test_reaping_with_a_fractional_timeout(cell):
    p = cell.begin(alive_timeout=2.5)
    p.worker(3, last_heartbeat=ago(95.5))
    p.do("reap")


def test_leases(cell):
    p = cell.begin()
    p.insert("daemon_lease", queue_name="old", daemon_id="x", node_id="n", pid=1, acquired_at=ago(100), expires_at=ago(50), **({} if p.django else {"version": 3}))
    p.insert("daemon_lease", queue_name="live", daemon_id="x", node_id="n", pid=1, acquired_at=ago(100), expires_at=ago(-50), **({} if p.django else {"version": 3}))
    p.do("lease", queues=["a", "old", "live"], holder="me", ttl=20)
    p.do("lease", queues=["a", "live"], holder="me", ttl=30)
    p.do("renew", queues=["a", "live"], holder="me", ttl=90)
    p.do("renew", queues=[], holder="me", ttl=90)
    p.do("unlease", queues=["a", "live"], holder="me")
    if p.django:
        p.do("enter")
        p.do("leave")


def claim_all(p, **more):
    while p.do("claim", queues=["q", "r"], worker_id=ME, **more):
        pass


def test_claim_order(cell):
    p = cell.begin()
    p.job(1)
    p.job(2, priority=5)
    p.job(3, queue_name="r", priority=5, timeout_seconds=9, meta={"a": 1})
    p.job(4, queue_name="other")
    p.job(5, scheduled_at=ago(-100))
    p.job(6, scheduled_at=ago(5))
    p.do("claimable", queues=["q"])
    p.do("due_delay", queues=["q"])
    p.do("due_delay", queues=["r"])
    claim_all(p)
    p.do("claimable", queues=["q", "r"])
    p.do("claimable", queues=[])


def test_claim_and_finish(cell):
    p = cell.begin()
    p.job(1)
    p.job(2)
    p.do("beat", worker_id=ME, status="idle")
    p.do("claim", queues=["q"], worker_id=ME)
    p.do("can_execute")
    p.do("child_pid", child_pid=55)
    p.do("get_job", job_id=1)
    p.do("success", job_id=1, output="fine é 'x'", held=True)
    p.do("get_job", job_id=1)
    p.do("success", job_id=1, output="again", held=True)
    p.do("claim", queues=["q"], worker_id=ME)
    p.do("failed", job_id=2, error="ValueError: no", traceback="Trace\nback", reason="", held=True)
    p.do("failed", job_id=2, error="again", held=True)
    p.do("success", job_id=404, output="x")
    p.do("get_job", job_id=404)


def test_retry_pending_failure_stays_live(cell):
    p = cell.begin()
    p.job(1, max_retries=2)
    p.job(2)
    p.do("claim", queues=["q"], worker_id=ME)
    p.do("failed", job_id=1, error="e", traceback="t", reason="retry_pending:timeout", held=True)
    p.do("get_job", job_id=1)
    p.do("archived", job_id=1)
    p.do("failed", job_id=2, error="e", reason="retry_pending")
    p.do("settle_retry", job_id=2)
    p.do("settle_retry", job_id=2)


def test_fences(cell):
    p = cell.begin()
    p.job(1, version=4)
    p.attempt(1, id=70)
    p.do("success", job_id=1, output="x", version=3)
    p.do("success", job_id=1, output="x", attempt_id=71, token="t1")
    p.do("success", job_id=1, output="x", attempt_id=70, token="other")
    p.do("failed", job_id=1, error="x", version=9, attempt_id=70, token="t1")
    p.do("failed", job_id=1, error="x", version=4, attempt_id=70, token="t1")


def test_unfenced_outcomes(cell):
    p = cell.begin()
    p.job(1)
    p.do("success", job_id=1, output="never claimed")
    p.job(2)
    p.do("failed", job_id=2, error="never claimed", traceback="t", reason="r")
    p.do("failed", job_id=2, error="already there")


def test_release(cell):
    p = cell.begin()
    p.job(1)
    p.do("claim", queues=["q"], worker_id=ME)
    p.do("release", job_id=1)
    p.do("release", job_id=1)
    p.do("abandoned", job_id=1)
    p.do("release", job_id=404)
    p.do("claim", queues=["q"], worker_id=ME)


def test_stale_entries(cell):
    p = cell.begin()
    p.insert("job_ready", slot=0, job_id=1, queue_name="q", priority=9, created_at=ago(100), scheduled_at=None)  # no job
    p.job(2, priority=8)
    p.attempt(2)
    p.job(3, priority=7, status="failed")
    full = p.job(4, priority=6, ready=False)
    p.insert("job_ready", slot=1, job_id=4, queue_name="q", priority=6, created_at=ago(5000), scheduled_at=None)  # another time
    assert full
    claim_all(p)


def test_a_page_of_stale_entries(cell):
    p = cell.begin()
    for i in range(1, 12):
        p.insert("job_ready", slot=0, job_id=i, queue_name="q", priority=9, created_at=ago(100 + i), scheduled_at=None)
    p.job(20)
    p.do("claim", queues=["q"], worker_id=ME)
    p.do("claim", queues=["q"], worker_id=ME)


def test_ttl(cell):
    p = cell.begin()
    p.job(1, ttl=10, created_at=ago(100))
    p.job(2, ttl=1000, created_at=ago(100))
    p.job(3, dependencies=[1], ready=False)
    p.insert("job_blocked", job_id=3, dependency_id=1, created_at=ago(997), blocked_at=ago(50))
    claim_all(p)


def test_dependencies(cell):
    p = cell.begin()
    p.job(1)
    p.job(2, dependencies=[1], priority=9)
    p.job(3, dependencies=[1, 2], priority=9)
    p.job(4, dependencies=[404], priority=9)
    p.job(5, dependencies=[4], priority=8)
    p.do("claim", queues=["q"], worker_id=ME)
    p.do("success", job_id=1, output="", held=True)
    claim_all(p)
    p.do("failed", job_id=2, error="x")
    claim_all(p)


def test_missing_dependencies(cell):
    p = cell.begin()
    p.job(1)
    p.job(2, dependencies=[900, 1, 17, 408, 33, 1000003, 4], priority=9)
    p.job(3, dependencies=[2**61 + 5, 12, 700, 8, 16, 24, 32, 40, 48, 56, 64, 72], priority=9)
    claim_all(p)


def test_dependency_with_retries(cell):
    p = cell.begin()
    p.job(1, status="failed", termination_reason="retry_pending", ready=False)
    p.job(2, status="archived", ready=False)
    p.job(3, status="success", parent_job_id=2, ready=False)
    p.job(4, dependencies=[1], priority=9)
    p.job(5, dependencies=[2], priority=8)
    p.job(6, status="archived", ready=False)
    p.job(7, dependencies=[6], priority=7)
    claim_all(p)


def test_cascade(cell):
    p = cell.begin()
    p.job(1, status="failed", termination_reason="retry_pending", ready=False)
    p.job(2, status="failed", parent_job_id=1, ready=False)
    p.job(3, parent_job_id=2)
    p.job(4, dependencies=[1], ready=False)
    p.insert("job_blocked", job_id=4, dependency_id=1, created_at=ago(996), blocked_at=ago(50))
    p.do("claim", queues=["q"], worker_id=ME)
    p.do("success", job_id=3, output="", held=True)
    p.do("cascade", job_id=3, status="success")
    p.do("cascade", job_id=3, status="success")


def test_serial_jobs(cell):
    p = cell.begin()
    p.job(1, allow_parallel=False)
    p.job(2, allow_parallel=False)
    p.job(3)
    p.job(4, allow_parallel=False, queue_name="r")
    for i in range(5, 18):
        p.job(i, allow_parallel=False)
    claim_all(p)
    p.do("release", job_id=1)
    if p.do("claim", queues=["q"], worker_id=ME):
        p.do("can_execute")


def test_holders(cell):
    p = cell.begin(alive_timeout=30, default_timeout=600)
    beating, silent, dead = p.worker(1), p.worker(2, last_heartbeat=ago(95)), p.worker(3, status="dead")
    cases = [("a", beating, None, 5), ("b", silent, None, 5), ("c", dead, None, 5), ("d", None, None, 500), ("e", None, None, 700), ("f", None, 10, 60), ("g", None, 10, 80), ("h", None, 0, 500), ("i", UUID(int=99), None, 700)]
    for n, (queue, worker, timeout, age) in enumerate(cases, 1):
        p.job(n, queue_name=queue, timeout_seconds=timeout, ready=False)
        p.attempt(n, worker_id=worker, claimed_at=ago(age))
        p.job(100 + n, queue_name=queue, allow_parallel=False)
    for queue, *_ in cases:
        if p.do("claim", queues=[queue], worker_id=ME):
            p.do("can_execute")


def test_tag_limits(cell):
    p = cell.begin(tag_concurrency={"gpu": 1, "cpu": 2}, tag_rates={"mail": "2/m", "bad": "x/y", "zero": "0/m", "slow": "1/10s"})
    p.insert("tag_lock", tag="cpu", concurrency_limit=1)
    p.insert("tag_lock", tag="db", concurrency_limit=0)
    for i, tags in enumerate([["gpu"], ["gpu", "cpu"], ["cpu"], ["cpu", "mail"], ["mail"], ["mail"], ["bad"], ["zero"], ["slow"], ["slow", "gpu"], ["db"], ["free"], []], 1):
        p.job(i, tags=tags)
    claim_all(p)
    p.do("success", job_id=1, output="")
    claim_all(p)


def test_webhooks(cell):
    p = cell.begin()
    if not p.django:
        return
    p.job(1, webhook_url="http://x/1", webhook_events=["success"])
    p.job(2, webhook_url="http://x/2", ttl=1, created_at=ago(100))
    p.job(3, webhook_url="http://x/3", dependencies=[2], ready=False)
    p.job(4, webhook_url="http://x/4", dependencies=[404], priority=9)
    p.do("claim", queues=["q"], worker_id=ME)
    p.do("success", job_id=1, output="", held=True)


def test_claims_by_other_names(cell):
    p = cell.begin()
    p.worker(7)
    for i in range(1, 5):
        p.job(i)
    for who in (str(UUID(int=7)), str(UUID(int=8)), "lambda-1", "trigger-2", "nonsense"):
        p.do("claim", queues=["q"], worker_id=who)


def test_claim_inside_the_idle_transaction(cell):
    p = cell.begin()
    p.job(1, ttl=1, created_at=ago(100))
    p.job(2, dependencies=[1], priority=4)
    p.job(3)
    sides = p.sides
    for s in sides:
        s.send({"op": "enter"})
        s.send({"op": "beat", "worker_id": ME, "status": "idle"})
    answers = [s.send({"op": "claim", "queues": ["q"], "worker_id": ME}) for s in sides]
    ends = [s.send({"op": "leave"}) for s in sides]
    assert not p.compare(*answers), p.compare(*answers)
    assert not p.compare(*ends), p.compare(*ends)


def finished_with_retry(p, id, **row):
    full = {"status": "failed", "termination_reason": "retry_pending", "finished_at": ago(100), "started_at": ago(110), "max_retries": 3}
    p.job(id, ready=False, **full | row)


def test_retries(cell):
    p = cell.begin()
    p.task(5, next_run_at=ago(-9999))
    finished_with_retry(p, 1, retry_count=1, retry_backoff=2.5, priority=4, kwargs={"b": 1, "a": [1.0, "\u00e9", None]}, tags=["x", "y"], meta={"k": 1}, timeout_seconds=7, allow_parallel=False, ttl=50, result_ttl=60, failure_ttl=70, on_success_path="a.b", on_failure_path="c.d", job_name="n:retry:1:p2", scheduled_task_id=5)
    finished_with_retry(p, 2, retry_intervals=[5, 7.5], retry_count=4, max_retries=9)
    finished_with_retry(p, 3, retry_intervals=[5, 7.5], termination_reason="retry_pending:timeout", dependencies=[1])
    finished_with_retry(p, 4, retry_intervals=[], retry_backoff=0)
    finished_with_retry(p, 5, finished_at=ago(3))
    finished_with_retry(p, 6, retry_count=3)
    p.do("pending_retry")
    p.do("pending_retry", limit=2, older_than=0)
    for id in range(1, 7):
        p.do("retry", job_id=id)
    p.do("retry", job_id=1)
    p.do("due_delay", queues=["q"])
    p.do("pending_retry", older_than=0)


def test_retry_options(cell):
    p = cell.begin(retry_backoff_max=6)
    finished_with_retry(p, 1, retry_count=2, retry_backoff=3)
    finished_with_retry(p, 2, retry_count=1, retry_backoff=3)
    finished_with_retry(p, 3, retry_count=2, retry_intervals=[9])
    p.do("retry", job_id=1)
    p.do("retry", job_id=2, backoff_max=2)
    p.do("retry", job_id=3, countdown=0.25, backoff_max=0.1)


@pytest.mark.parametrize("running", [False, "owner", "stranger"])
def test_a_retry_replaces_the_job_of_its_name(cell, running):
    p = cell.begin()
    finished_with_retry(p, 1, job_name="n", retry_count=0)
    p.job(2, job_name="n:retry:1", ready=not running)
    if running:
        busy = p.worker(1, status="busy", current_job_id=2)
        p.attempt(2, worker_id=busy if running == "owner" else p.worker(2))
    p.job(4, dependencies=[2], ready=False)
    p.insert("job_blocked", job_id=4, dependency_id=2, created_at=ago(996), blocked_at=ago(50))
    p.do("retry", job_id=1)


def test_a_far_retry_is_staged(cell):
    p = cell.begin(staging_days=1.0)
    finished_with_retry(p, 1, retry_count=0, retry_intervals=[200000], kwargs={"a": 1}, tags=["t"], meta={"m": None}, job_name="far", timeout_seconds=3)
    p.do("retry", job_id=1)
    p.do("retry", job_id=1)


def test_notify(cell):
    p = cell.begin(pg_notify=True)
    finished_with_retry(p, 1, queue_name="a-b.\u00e9")
    if not p.pg:
        p.do("retry", job_id=1)
        return
    for s in p.sides:
        s.db.execute('LISTEN "sqlery_job_a_b__"')
    p.do("retry", job_id=1)
    heard = [[n.channel for n in s.db.notifies(timeout=0.3)] for s in p.sides]
    for s in p.sides:
        s.db.execute("UNLISTEN *")
    assert heard == [["sqlery_job_a_b__"]] * 2


def test_cron_tasks(cell):
    p = cell.begin()
    p.task(1, priority=3)
    p.task(2, cron_expression="*/7 3-9 * 1,6 1-5", next_run_at=ago(86400 * 40))
    p.task(3, cron_expression="@daily", next_run_at=ago(86400 * 3))
    p.task(4, cron_expression="1 2 3", next_run_at=ago(20))
    p.task(5, enabled=False)
    p.task(6, queue_name="other")
    p.task(7, next_run_at=ago(-50))
    p.task(8, cron_expression="solar:sunset 52.5 13.4 -15m", next_run_at=ago(10))
    p.do("next_run", queues=["q", "other"])
    p.do("next_run", queues=["none"])
    p.do("next_run", queues=[])
    p.do("run_due", queues=["q"])
    p.do("run_due", queues=["q"])
    p.do("run_due", queues=[])
    p.do("claim", queues=["q"], worker_id=ME)


def test_interval_and_once_tasks(cell):
    p = cell.begin()
    if not p.django:
        return
    p.task(1, schedule_type="interval", interval=5, interval_unit="minutes", task_kwargs={"x": 1}, cron_expression="")
    p.task(2, schedule_type="once", cron_expression="")
    p.task(3, schedule_type="interval", interval=0, interval_unit="hours", cron_expression="")
    p.task(4, schedule_type="interval", interval=2, interval_unit="fortnights", cron_expression="")
    p.do("run_due", queues=["q"])
    p.do("run_due", queues=["q"])


def test_repair(cell):
    p = cell.begin()
    p.job(1, ready=False)
    p.job(2, ready=False, queue_name="r")
    p.job(3, ready=False)
    p.attempt(3)
    p.job(4)
    p.attempt(4)
    p.insert("job_ready", slot=1, job_id=77, queue_name="q", priority=0, created_at=ago(9), scheduled_at=None)
    p.job(5, status="success", ready=False, finished_at=ago(100))
    p.job(6, status="failed", ready=False, finished_at=ago(100), error="e")
    p.job(7, status="failed", ready=False, finished_at=ago(100), termination_reason="retry_pending")
    p.job(8, status="failed", ready=False, finished_at=ago(100), termination_reason="timeout")
    p.job(9, parent_job_id=8)
    p.job(10, status="archived", ready=False, finished_at=ago(10))
    p.job(11, status="success", ready=False)
    p.job(12, dependencies=[5], ready=False)
    p.job(13, dependencies=[404], ready=False)
    p.job(14, dependencies=[1], ready=False)
    for job, dep in ((12, 5), (13, 404), (14, 1)):
        p.insert("job_blocked", job_id=job, dependency_id=dep, created_at=ago(1000 - job), blocked_at=ago(50))
    if p.django:
        p.job(15, status="success", ready=False, finished_at=ago(100), webhook_url="http://x")
        p.job(16, status="success", ready=False, finished_at=ago(100), webhook_url="http://x", webhook_retries=3)
    p.do("repair", queues=["q"])
    p.do("repair")
    p.do("repair", after=13)


def test_repair_by_pages(cell):
    p = cell.begin()
    p.job(1)
    for i in range(1000, 1205):
        p.job(i, ready=False, dependencies=[1], created_at=ago(50))
        p.insert("job_blocked", job_id=i, dependency_id=1, created_at=ago(50), blocked_at=ago(50))
    first = p.do("repair")
    assert first["cursor"] == 1199
    p.do("repair", after=first["cursor"])


def zombie_scene(p):
    gone = 2**22 + 1
    here, dead = p.worker(1, node_id="node-a", pid=gone), p.worker(2, status="dead")
    silent, fine = p.worker(3, last_heartbeat=ago(95.5)), p.worker(4, current_job_id=999, status="busy")
    for n, (worker, pid, age) in enumerate([(here, gone, 5), (here, 1, 5), (dead, 7, 5), (silent, 7, 5), (fine, 7, 500), (None, 7, 500), (None, 7, 5), (UUID(int=99), 7, 500)], 1):
        p.job(n, ready=False, max_retries=2, version=n, **({"webhook_url": "http://x"} if p.django and n == 3 else {}))
        p.attempt(n, worker_id=worker, worker_pid=pid, claimed_at=ago(age))
    p.job(9, dependencies=[3], ready=False)
    p.insert("job_blocked", job_id=9, dependency_id=3, created_at=ago(991), blocked_at=ago(50))
    p.job(10, queue_name="r", ready=False)
    p.attempt(10, worker_id=dead)
    for k in range(3):
        p.attempt(3, token=f"old{k}", claimed_at=ago(900 + k), finished_at=ago(800), outcome="abandoned")


def test_zombies_fail(cell):
    p = cell.begin(alive_timeout=30)
    zombie_scene(p)
    p.do("zombies", queues=["q"])
    p.do("zombies")
    p.do("zombies")


def test_zombies_are_requeued(cell):
    p = cell.begin(alive_timeout=30)
    zombie_scene(p)
    p.do("zombies", acks_late=True, max_requeues=3)
    p.do("claim", queues=["q"], worker_id=ME)


def test_old_attempts_are_abandoned_with_the_job(cell):
    p = cell.begin()
    p.job(1)
    p.attempt(1, id=70, token="a", claimed_at=ago(50))
    p.attempt(1, id=71, token="b", claimed_at=ago(40))
    p.do("success", job_id=1, output="", attempt_id=71, token="b")
    p.job(2)
    p.attempt(2, id=72, token="a", claimed_at=ago(50))
    p.attempt(2, id=73, token="b", claimed_at=ago(40))
    p.do("failed", job_id=2, error="x", attempt_id=73, token="b")


def test_settling_a_webhook(cell):
    p = cell.begin()
    if not p.django:
        return
    p.job(1, status="success", ready=False, finished_at=ago(5), webhook_url="http://x", webhook_status="delivered")
    p.job(2)
    p.do("settle_webhook", job_id=1)
    p.do("settle_webhook", job_id=2)


def test_schema(cell):
    p = cell.begin()
    p.do("schema")
    for table in ("job_history", "job_ready", "job_blocked", "job_attempt"):
        for s in p.sides:
            s.db.execute(f"ALTER TABLE sqlery_{table} RENAME TO hidden_{table}")
        try:
            answers = [s.send({"op": "schema"})["result"] for s in p.sides]
        finally:
            for s in p.sides:
                s.db.execute(f"ALTER TABLE hidden_{table} RENAME TO sqlery_{table}")
        assert answers[0]["error"] == answers[1]["error"] and answers[0]["type"] == answers[1]["code"]


def test_rotation(cell):
    p = cell.begin(rotation=True, rotation_interval=1.0, rotation_batch=3)
    for i in range(1, 9):
        p.job(i)
    for _ in range(3):
        p.do("rotate")
        p.do("release", job_id=404)
        for s in p.sides if p.pg else ():
            s.db.execute("SELECT setval('sqlery_ready_switch_ts_seq', 5)")
    finished_with_retry(p, 20, retry_backoff=3600)  # not due before the last claim, however slow
    p.do("retry", job_id=20)
    claim_all(p)


@pytest.mark.parametrize("count", [40, 2000])
def test_a_delay_beyond_the_calendar(cell, count):
    p = cell.begin()
    finished_with_retry(p, 1, retry_count=count, max_retries=9999)
    answers = [s.send({"op": "retry", "job_id": 1})["result"] for s in p.sides]
    assert all("error" in a for a in answers), answers
    p.do("pending_retry")


@pytest.mark.parametrize("use_tz", [True, False])
@pytest.mark.parametrize("zone", ["America/New_York", "Asia/Kolkata", "UTC"])
def test_time_zones(cell, use_tz, zone):
    """Every step in Django's other time settings."""
    if not cell.django:
        pytest.skip("standalone mode has no such settings")
    p = cell.begin(use_tz=use_tz, zone=zone, alive_timeout=30)
    p.job(1, ttl=5000)
    p.job(2, ttl=5)
    p.job(3, scheduled_at=ago(-50))
    p.job(4, scheduled_at=ago(50), allow_parallel=False)
    p.job(5, ready=False)
    finished_with_retry(p, 6)
    p.job(7, ready=False)
    p.attempt(7, worker_id=p.worker(3, last_heartbeat=ago(9999), status="busy", current_job_id=7))
    p.job(8, ready=False, status="success", finished_at=ago(100))
    p.task(1)
    p.task(2, cron_expression="30 2 * * *", next_run_at=ago(86400 * 2))
    p.task(3, schedule_type="interval", interval=5, interval_unit="minutes", cron_expression="")
    p.worker(4, last_heartbeat=ago(9999))
    p.worker(5, paused_until=ago(-60), node_id="node-a", pid=4242)
    wrong = []
    for op, args in [
        ("beat", {"worker_id": ME, "status": "idle", "jobs_processed": 2}), ("paused", {"worker_id": ME}), ("workers", {}), ("due_delay", {"queues": ["q"]}),
        ("lease", {"queues": ["q"], "holder": "h", "ttl": 9}), ("renew", {"queues": ["q"], "holder": "h", "ttl": 90}), ("next_run", {"queues": ["q"]}),
        ("claim", {"queues": ["q"], "worker_id": ME}), ("success", {"job_id": 1, "output": "o"}), ("claim", {"queues": ["q"], "worker_id": ME}),
        ("claim", {"queues": ["q"], "worker_id": ME}), ("failed", {"job_id": 4, "error": "e"}), ("pending_retry", {}), ("retry", {"job_id": 6}),
        ("run_due", {"queues": ["q"]}), ("repair", {}), ("zombies", {}), ("reap", {}),
    ]:  # fmt: skip
        try:
            p.do(op, **args)
        except AssertionError as e:
            wrong.append(str(e))
    assert not wrong, '\n\n'.join(wrong)
