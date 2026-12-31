"""The Blood store against today's Python, one step at a time on twin databases (see conftest.py)."""

from uuid import UUID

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
