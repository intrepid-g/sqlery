"""The scenarios. Each cites the inventory items (experiments/blood/spec/INVENTORY.md) it covers.

A scenario enqueues through sqlery's Python API, starts the engine under test as a process, and
waits for facts in the database or the task event log. It never looks inside the engine. What it
``note``s must be equal for both engines; what it ``check``s must hold for each engine alone.
Every table is compared afterwards whether the scenario mentions it or not.
"""

from __future__ import annotations

import signal
import time

from .runner import Run, kill, scenario
from .snapshot import Approx, as_time

PG = ("pg",)
FILES = ("sqlite", "libsql")
DJANGO = ("django",)

# --- running a job ------------------------------------------------------------------------------


@scenario("START-1", "LOOP-1", "LOOP-6", "CLAIM-3", "CLAIM-4", "CLAIM-7", "BODY-2", "BODY-3", "BODY-4", "DONE-1",
          "DONE-6", "DONE-7", "START-2", "START-3", "START-5", "STOP-1", "STOP-3")  # fmt: skip
def results(run: Run):
    """Every kind of return value, one worker, clean stop."""
    run.job("none", "ok")
    run.job("text", "ok", kwargs={"value": "plain é☃ text"})
    run.job("number", "ok", kwargs={"value": 12.5})
    run.job("nested", "weird_result")
    run.job("default_str", "unserializable")
    run.job("coroutine", "ok_async")
    run.job("args", "add", kwargs={"_args": [2, 3]}, tag=False)
    run.job("empty", "ok", kwargs={"value": ""})
    run.worker()
    run.wait_done()


@scenario("BODY-10", "POOL-5")
def large_payloads(run: Run):
    """Megabytes in, megabytes out, and a very long error."""
    run.job("out", "big")
    run.job("in", "echo_len", kwargs={"blob": "é" * 1_000_000})
    run.job("error", "boom_big")
    run.worker()
    run.wait_done()


@scenario("BODY-6")
def noisy_stdio(run: Run):
    """User code writes binary to stdout/stderr, closes them, and leaves a thread behind."""
    run.job("noisy", "noisy")
    run.job("after1", "ok")
    run.job("closes", "closes_fds")
    run.job("after2", "ok")
    run.job("thread", "leaves_thread")
    run.job("after3", "ok")
    run.worker()
    run.wait_done()


@scenario("BODY-1", "BODY-5", "DONE-2")
def failures(run: Run):
    """Task errors: raising, not importable, missing attribute, wrong arguments."""
    run.job("raises", "boom")
    run.job("unicode", "boom", kwargs={"message": "naïve ☃\nsecond line"})
    run.job("no_module", "no_such_module.task")
    run.job("no_attr", "parity_tasks.no_such_task")
    run.job("bad_args", "ok", kwargs={"unexpected": 1})
    run.job("bad_path", "nodots.")
    run.job("after", "ok")
    run.worker()
    run.wait_done()


@scenario("BODY-1", "START-7", config={"ALLOWED_TASK_MODULES": ["somewhere_else"]})
def allowlist(run: Run):
    """A task outside ALLOWED_TASK_MODULES is refused in the child."""
    run.job("refused", "ok")
    run.worker()
    run.wait_done()


@scenario("CLAIM-1", "CLAIM-8")
def claim_order(run: Run):
    """Priority, then age; other queues are left alone."""
    run.job("low1", "ok", priority=-5)
    run.job("mid1", "ok")
    run.job("mid2", "ok")
    run.job("high", "ok", priority=9)
    run.job("elsewhere", "ok", queue_name="other")
    run.job("second_queue", "ok", queue_name="also", priority=5)
    run.worker(queues=["default", "also"])
    run.wait_done("low1", "mid1", "mid2", "high", "second_queue")
    run.wait_idle()
    run.note("order", [e["tag"] for e in run.events("start")])


@scenario("CLAIM-1", "CLAIM-2")
def claim_order_of_due_jobs(run: Run):
    """Among jobs that are all due it is priority, then age; not who was due first."""
    run.job("a", "ok", delay=-100)
    run.job("b", "ok", delay=-300, priority=5)
    run.job("c", "ok", delay=-400)
    run.job("d", "ok", delay=-500, priority=-5)
    run.job("e", "ok", delay=-200, priority=5)
    run.job("f", "ok")
    run.worker()
    run.wait_done()
    run.note("order", [e["tag"] for e in run.events("start")])


@scenario("CLAIM-2", "WAKE-2", config={"WORKER_POLL_INTERVAL": 20})
def delayed_jobs(run: Run):
    """A job runs when it is due, not at the next poll, and not before."""
    run.job("later", "ok", delay=12)
    run.job("now", "ok")
    worker = run.worker()
    run.wait_done("later", timeout=40)
    run.wait_idle(worker)
    row = run.row("later")
    late = run.seconds_between(row["scheduled_at"], row["started_at"])
    run.check("a delayed job never starts early", late >= 0, late)
    run.check("a delayed job starts within 2s of its due time", late < 2, late)
    run.note("order", [e["tag"] for e in run.events("start")])


@scenario("CLAIM-6", "READY-1")
def stale_ready_entry(run: Run):
    """A ready entry whose job is gone is dropped by the claim that meets it."""
    run.job("gone", "ok", priority=5)
    run.job("next", "ok")
    run.db.query("DELETE FROM sqlery_queued_job WHERE id = %s", (run.jobs["gone"],))
    run.worker()
    run.wait_done("next")
    run.wait_idle()


@scenario("CLAIM-5", kinds=PG)
def claim_skips_locked_row(run: Run):
    """A row locked by someone else is skipped, not waited for, and runs once released."""
    run.job("locked", "ok", priority=5)
    run.job("free", "ok")
    job_id = run.jobs["locked"]
    with run.locked(f"SELECT 1 FROM sqlery_job_ready WHERE job_id = {job_id} FOR UPDATE"):
        run.worker()
        run.wait_done("free", timeout=8)
        run.note("while locked", [e["tag"] for e in run.events("start")])
    run.wait_done("locked")


# --- limits on running together -----------------------------------------------------------------


@scenario("QLOCK-1", "QLOCK-4", "MIX-1", multi=True, unordered=True)
def queue_lock(run: Run):
    """``allow_parallel=False`` jobs of one queue never overlap, whoever runs them."""
    for i in range(8):
        run.job(f"s{i}", "ok", kwargs={"seconds": 0.25}, allow_parallel=False)
    run.worker("w1")
    run.worker("w2")
    run.wait_done(timeout=60)
    run.wait_idle(run.workers[0])
    run.wait_idle(run.workers[1])
    _forget_split(run)
    run.check("serial jobs overlap", run.overlaps() == 0, run.intervals())


@scenario("QLOCK-2", "MIX-1", multi=True, unordered=True)
def parallel_jobs_overlap(run: Run):
    """Parallel jobs of one queue do run at the same time on two workers."""
    run.job("a", "gated")
    run.job("b", "gated")
    run.worker("w1")
    run.worker("w2")
    run.wait_event("start", "a")
    run.wait_event("start", "b")
    run.note(
        "running",
        len(
            [
                x
                for x in run.db.query("SELECT status FROM sqlery_job_all")
                if x["status"] == "running"
            ]
        ),
    )
    run.open_gate("body")
    run.wait_done()
    for w in run.workers:
        run.wait_idle(w)


@scenario("QLOCK-1", "QLOCK-2", multi=True, unordered=True)
def queue_lock_blocks_only_serial_jobs(run: Run):
    """While a parallel job runs in the queue, a serial one waits; a parallel one is not held."""
    run.job("holder", "gated", allow_parallel=True, priority=9)
    run.worker("w1")
    run.wait_event("start", "holder")
    run.job("serial", "ok", allow_parallel=False, priority=5)
    run.job("parallel", "ok", allow_parallel=True)
    run.worker("w2")
    run.wait_done("parallel", timeout=10)
    time.sleep(1.5)
    run.note("while held", sorted(e["tag"] for e in run.events("start")))
    run.open_gate("body")
    run.wait_done()
    for w in run.workers:
        run.wait_idle(w)
        w.stop()
    _forget_split(run)


def _forget_split(run: Run) -> None:
    """Which of several workers ran how many jobs is chance: check the sum, blank the parts."""
    for w in run.workers:
        w.stop()  # the last beat carries the final count
    rows = run.db.query("SELECT jobs_processed AS n FROM sqlery_worker")
    run.note("jobs processed by all workers", sum(r["n"] for r in rows))
    run.split_is_chance()


@scenario("TAG-1", "TAG-4", "MIX-1", multi=True, unordered=True,
          config={"TAG_CONCURRENCY_LIMITS": {"api": 1}})  # fmt: skip
def tag_concurrency(run: Run):
    """At most N running jobs per tag across workers; untagged jobs are not held back."""
    for i in range(5):
        run.job(f"t{i}", "ok", kwargs={"seconds": 0.25}, tags=["api"])
    run.worker("w1")
    run.worker("w2")
    run.wait_done(timeout=60)
    for w in run.workers:
        run.wait_idle(w)
    _forget_split(run)
    run.check("jobs sharing a limited tag overlap", run.overlaps() == 0, run.intervals())


@scenario("TAG-3", multi=True, unordered=True, config={"TAG_CONCURRENCY_LIMITS": {"api": 5}})
def tag_limit_from_database(run: Run):
    """A limit stored in sqlery_tag_lock overrides the configured one."""
    run.ctl("set_tag_limit", tag="api", limit=1)
    run.job("first", "gated", tags=["api"], priority=5)
    run.job("second", "ok", tags=["api"])
    run.worker("w1")
    run.wait_event("start", "first")
    run.worker("w2")
    time.sleep(2)
    run.note("while limited", [e["tag"] for e in run.events("start")])
    run.open_gate("body")
    run.wait_done()
    for w in run.workers:
        run.wait_idle(w)
        w.stop()
    _forget_split(run)


@scenario("TAG-2", config={"TAG_RATE_LIMITS": {"slow": "2/6s"}}, time_tol=3)
def tag_rate(run: Run):
    """At most N starts per period."""
    for i in range(4):
        run.job(f"r{i}", "ok", tags=["slow"])
    run.job("free", "ok", priority=-1)
    run.worker()
    run.wait_done(timeout=40)
    starts = sorted(e["t"] for e in run.events("start") if e["tag"] != "free")
    run.check("three starts within the period", starts[2] - starts[0] >= 5, starts)


@scenario("TTL-1")
def ttl(run: Run):
    """A job that waited longer than its ttl fails instead of running."""
    run.job("expires", "ok", ttl=1)
    run.job("lives", "ok", ttl=600)
    time.sleep(2.2)
    run.worker()
    run.wait_done()


# --- dependencies -------------------------------------------------------------------------------


@scenario("DEP-1", "DEP-5", "READY-2")
def dependency_chain(run: Run):
    """Dependents wait in the blocked set and get their dependency's result."""
    ids = run.ctl("chain", paths=[["parity_tasks.add", {"_args": [1, 2]}],
                                  ["parity_tasks.add", {"y": 10}],
                                  ["parity_tasks.add", {"y": 100}]])  # fmt: skip
    run.jobs.update({f"step{i}": job_id for i, job_id in enumerate(ids)})
    run.job("join", "ok", after=["step0", "step2"], priority=9)
    run.worker()
    run.wait_done()
    run.note("order", [(e["tag"], e.get("x")) for e in run.events("start")])


@scenario("DEP-2", "DEP-3", "DEP-6")
def dependency_failures(run: Run):
    """A failed or missing dependency fails the dependents, transitively."""
    run.job("bad", "boom")
    run.job("child", "ok", after=["bad"])
    run.job("grandchild", "ok", after=["child"])
    run.job("orphan", "ok", after=[999_999_999_999_999_999])
    run.job("unrelated", "ok")
    run.worker()
    run.wait_done()


@scenario("DEP-4")
def dependency_that_retries(run: Run):
    """A dependent of a job that fails once and then succeeds."""
    run.job("flaky", "fail_until", kwargs={"succeed_at": 1}, max_retries=2, retry_backoff=1)
    run.job("waits", "ok", after=["flaky"])
    run.worker()
    run.wait_done()


# --- retries ------------------------------------------------------------------------------------


@scenario("RETRY-1", "RETRY-4", "RETRY-9", "DONE-5")
def retry_backoff(run: Run):
    """Exponential delays, everything the retry carries over, success on the third attempt."""
    run.job("flaky", "fail_until", max_retries=3, retry_backoff=2, job_name="nightly", priority=3,
            tags=["x", "y"], meta={"k": [1, {"z": None}]}, timeout_seconds=30, result_ttl=99,
            failure_ttl=77, ttl=500, on_success_path="parity_tasks.on_success",
            on_failure_path="parity_tasks.on_failure")  # fmt: skip
    run.worker()
    run.wait_done(timeout=40)


@scenario("RETRY-2", "RETRY-3")
def retry_intervals_exhausted(run: Run):
    """Fixed intervals (the last one repeats), then a final failure."""
    run.job("doomed", "boom", max_retries=3, retry_intervals=[1, 3], job_name="doomed")
    run.worker()
    run.wait_done(timeout=40)


def _nothing_ran_early(run: Run) -> None:
    rows = run.db.query(
        "SELECT scheduled_at, started_at FROM sqlery_job_all"
        " WHERE scheduled_at IS NOT NULL AND started_at IS NOT NULL"
    )
    waits = [run.seconds_between(r["scheduled_at"], r["started_at"]) for r in rows]
    run.check("a job started before it was due", waits and min(waits) >= 0, waits)


@scenario("RETRY-5", "RETRY-6", "BODY-9")
def retry_policies(run: Run):
    """Policies written in Python: autoretry_for, self.retry(countdown), raise Retry.

    Of the jobs that are due the oldest runs first. The retries are made in the order in which
    they are due (after 1, 2 and 3 s), so their order does not depend on the machine's speed."""
    run.job("listed", "only_keyerror", kwargs={"kind": "key"}, max_retries=1)
    run.job("unlisted", "only_keyerror", max_retries=1)
    run.job("raised", "retry_exception", max_retries=1, retry_backoff=60)
    run.job("bound", "bound_retry", max_retries=2, retry_backoff=60)
    run.job("no_budget", "bound_retry")
    run.worker()
    run.wait_done(timeout=40)
    _nothing_ran_early(run)


@scenario("CONF-1", "CONF-2", "RETRY-7", config={"RETRY_BACKOFF_MAX": 2})
def retry_backoff_cap(run: Run):
    """RETRY_BACKOFF_MAX caps the exponential delay."""
    run.job("capped", "boom", max_retries=2, retry_backoff=50)
    run.worker()
    run.wait_done(timeout=30)


@scenario("RETRY-8", "RETRY-9", "CRASH-6")
def lost_retry(run: Run):
    """Parent and child die after the failure is stored and before the retry exists."""
    run.job("lost", "boom", max_retries=1, on_failure_path="parity_tasks.on_failure_gated")
    victim = run.worker("w1")
    run.wait_event("on_failure")
    run.note("stored", {k: run.row("lost")[k] for k in ("status", "termination_reason")})
    child = run.events("on_failure")[0]["pid"]
    victim.kill()
    kill(child)
    run.open_gate("callback")
    run.age_job("lost", 120)  # the sweep leaves a retry_pending job alone for 60 s
    run.worker("w2")
    run.wait_done(timeout=30)
    _survivor_took_over(run)


# --- time limits, crashes, revoke ---------------------------------------------------------------


@scenario("LIMIT-1")
def hard_timeout(run: Run):
    """The child's alarm ends the body; the timeout counts as a failure that may be retried."""
    run.job("slow", "sleeper", timeout_seconds=1)
    run.job("slow_retry", "sleeper", timeout_seconds=1, max_retries=1)
    run.job("after", "ok")
    run.worker()
    run.wait_done()


@scenario("LIMIT-4", config={"DEFAULT_TIMEOUT_SECONDS": 2})
def default_timeout(run: Run):
    run.job("slow", "sleeper")
    run.worker()
    run.wait_done()


@scenario("LIMIT-2", "POOL-5", slow=True, time_tol=3)
def parent_safety_net(run: Run):
    """A child that cannot be interrupted is killed by the parent 60 s after its limit."""
    run.job("stuck", "stubborn", timeout_seconds=1, max_retries=1)
    run.job("after", "ok")
    run.worker()
    run.wait_done(timeout=90)


@scenario("LIMIT-3")
def soft_timeout(run: Run):
    run.job("caught", "soft_limited", timeout_seconds=30)
    run.job("escapes", "soft_limited", kwargs={"catch": False}, timeout_seconds=30)
    run.worker()
    run.wait_done()


@scenario("CRASH-1", "CRASH-4", "POOL-8", time_tol=8)  # a core dump may take seconds
def child_crashes(run: Run):
    """The child ends without reporting: exit codes, signals, sys.exit. None of them is retried."""
    run.job("exit3", "hard_exit", max_retries=2)
    run.job("sysexit", "system_exit", max_retries=2)
    run.job("sigkill", "kill_self", max_retries=2)
    run.job("sigsegv", "kill_self", kwargs={"sig": 11})
    run.job("after", "ok")
    run.worker()
    run.wait_done()


@scenario("CRASH-9")
def child_exits_zero(run: Run):
    """A child that ends with status 0 before it reported the job is a crash (#78, bug B1)."""
    run.job("exit0", "hard_exit", kwargs={"code": 0})
    run.job("after", "ok", priority=-1)
    run.worker()
    run.wait_done("after")
    time.sleep(1.5)
    run.note("status", run.row("exit0")["status"])


@scenario("CRASH-2", "CRASH-3")
def poison_pill(run: Run):
    """acks_late + reject_on_worker_lost: a crash requeues the job, a bounded number of times."""
    run.job("poison", "poison")
    run.worker()
    run.wait_done()
    run.note("executions", len(run.events("start", "poison")))


@scenario("CRASH-1", "CRASH-2", "RETRY-3", config={"RETRY_ON_CRASH": True}, time_tol=4)
def crashes_retried(run: Run):
    """RETRY_ON_CRASH: max_retries covers a crash, unless acks_late does (#98)."""
    run.job("exit3", "hard_exit", max_retries=1, retry_backoff=1.0, ttl=600, tags=["a"])
    run.job("sigkill", "kill_self", max_retries=1, retry_count=1)
    run.job("once", "hard_exit")
    run.job("poison", "poison", max_retries=1)
    run.job("dependent", "ok", after=["exit3"])
    run.worker()
    run.wait_done(timeout=40)
    run.note("executions", {k: len(run.events("start", k)) for k in run.jobs})


@scenario("TTL-1", "RETRY-3", time_tol=4)
def ttl_of_delayed_job(run: Run):
    """The ttl counts from when a job may run, not from when it was made (#85)."""
    run.job("delayed", "ok", delay=8, ttl=6)
    run.worker()
    run.wait_done(timeout=30)
    run.note("status", run.row("delayed")["status"])


@scenario("REVOKE-1", "READY-1")
def revoke_queued(run: Run):
    run.job("cancelled", "ok")
    run.job("dependent", "ok", after=["cancelled"])
    run.job("kept", "ok")
    run.note("revoked", run.ctl("revoke", job_id=run.jobs["cancelled"]))
    run.worker()
    run.wait_done()


@scenario("REVOKE-2", "REVOKE-3", "BEAT-2")
def revoke_running(run: Run):
    """The job's process group is stopped within the poll interval; no retry."""
    run.job("revoked", "with_grandchild", max_retries=2)
    run.job("after", "ok", priority=-1)
    run.worker()
    grandchild = run.wait_event("start", "revoked")["grandchild"]
    run.child_of("revoked")
    asked = time.time()
    run.note("accepted", run.ctl("revoke", job_id=run.jobs["revoked"], terminate=True))
    run.wait_done("revoked", timeout=10)
    run.check("revoke took longer than 4s", time.time() - asked < 4)
    run.wait_done()
    run.check("the job's subprocess survived", grandchild not in run.processes())


@scenario("REVOKE-3", time_tol=2.5)
def revoke_stubborn(run: Run):
    """A body that ignores SIGTERM is killed after five seconds."""
    run.job("stubborn", "ignores_term")
    run.worker()
    run.wait_event("start", "stubborn")
    run.child_of("stubborn")
    run.ctl("revoke", job_id=run.jobs["stubborn"], terminate=True)
    run.wait_done(timeout=20)


@scenario("PAUSE-1", modes=DJANGO)
def pause(run: Run):
    """A paused worker finishes nothing new until ``paused_until`` passes."""
    worker = run.worker()
    run.wait_idle()
    time.sleep(0.5)  # between two ticks
    until = (
        "now() + interval '15 seconds'" if run.kind == "pg" else "datetime('now', '+15 seconds')"
    )
    run.db.query(f"UPDATE sqlery_worker SET paused_until = {until} WHERE pid = %s", (worker.pid,))
    time.sleep(4)  # re-read once per heartbeat interval, which is one second
    run.job("held", "ok")
    time.sleep(3)  # three polls: a worker that ignores the pause has started the job by now
    run.note("while paused", len(run.events("start")))
    run.wait_done(timeout=25)
    row = run.row("held")
    waited = run.seconds_between(row["created_at"], row["started_at"])
    run.check("the pause was not honoured to its end", waited > 3, waited)


# --- stopping -----------------------------------------------------------------------------------


@scenario("START-6", "START-9", "STOP-1", "STOP-3", "STOP-4", "LEASE-1")
def stop_idle(run: Run):
    """SIGTERM and SIGINT both end an idle worker cleanly and quickly."""
    for label, sig in (("w1", signal.SIGTERM), ("w2", signal.SIGINT)):
        worker = run.worker(label)
        run.wait_idle(worker)
        asked = time.time()
        worker.stop(sig)
        run.check("an idle worker takes over 5s to stop", time.time() - asked < 5)
    run.no_leftovers()


@scenario("STOP-2", "STOP-3", "STOP-4", "LEASE-1")
def stop_busy(run: Run):
    """SIGTERM while a job runs: the job's process group is stopped with the worker."""
    run.job("interrupted", "sleeper", max_retries=1)
    run.job("untouched", "ok", priority=-1)
    worker = run.worker()
    run.wait_event("start", "interrupted")
    run.child_of("interrupted")
    worker.stop()
    run.no_leftovers()


# --- heartbeats and wake-ups --------------------------------------------------------------------


def _beats(run: Run, worker, seconds: float) -> int:
    seen = set()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        seen.add(str(run.worker_row(worker)["last_heartbeat"]))
        time.sleep(0.05)
    return len(seen) - 1


@scenario("BEAT-1", "BEAT-2", "DONE-6")
def heartbeats(run: Run):
    """A worker beats while it is idle and while its child runs."""
    worker = run.worker()
    run.wait_idle()
    idle = _beats(run, worker, 4)
    run.check("fewer than 2 beats in 4 idle seconds (interval 1)", idle >= 2, idle)
    run.check("more than 6 beats in 4 idle seconds (interval 1)", idle <= 6, idle)
    run.job("busy", "gated")
    run.wait_event("start", "busy")
    busy = _beats(run, worker, 4)
    run.check("fewer than 2 beats in 4 busy seconds (interval 1)", busy >= 2, busy)
    row = run.worker_row(worker)
    run.note("while busy", [row["status"], row["current_job_id"] == run.jobs["busy"]])
    run.open_gate("body")
    run.wait_done()


@scenario("BEAT-3", config={"WORKER_POLL_INTERVAL": 30, "WORKER_HEARTBEAT_INTERVAL": 30})
def heartbeat_on_signal(run: Run):
    """The daemon asks for a beat with SIGUSR1; it must not kill an idle or a busy worker."""
    worker = run.worker()
    run.wait_idle()
    time.sleep(1)
    before = run.worker_row(worker)["last_heartbeat"]
    worker.send(signal.SIGUSR1)
    run.wait("a beat after SIGUSR1", lambda: run.worker_row(worker)["last_heartbeat"] != before, 5)
    run.job("after", "ok")
    worker.send(signal.SIGUSR1)
    run.note("alive", worker.alive())


@scenario("WAKE-1", config={"WORKER_POLL_INTERVAL": 3, "WORKER_HEARTBEAT_INTERVAL": 60,
                            "SCHEDULER_RECHECK_INTERVAL": 60})  # fmt: skip
def poll_bound(run: Run):
    """Without LISTEN/NOTIFY a new job is found within the poll interval."""
    run.worker()
    run.wait_idle()
    waits = []
    for i in range(3):
        time.sleep(0.7)
        run.job(f"j{i}", "ok")
        run.wait_done(f"j{i}")
        row = run.row(f"j{i}")
        waits.append(run.seconds_between(row["created_at"], row["started_at"]))
    run.check("a job waited longer than the poll interval", max(waits) < 4, waits)


@scenario("WAKE-3", kinds=PG, config={"WORKER_POLL_INTERVAL": 25, "WORKER_HEARTBEAT_INTERVAL": 25,
                                      "SQLERY_PG_NOTIFY": True})  # fmt: skip
def notify_wakes(run: Run):
    """With SQLERY_PG_NOTIFY an idle worker starts a new job at once."""
    run.worker()
    run.wait_idle()
    waits = []
    for i in range(3):
        time.sleep(1.2)
        run.job(f"j{i}", "ok")
        run.wait_done(f"j{i}")
        row = run.row(f"j{i}")
        waits.append(run.seconds_between(row["created_at"], row["started_at"]))
    run.check("NOTIFY did not wake the worker", max(waits) < 1.5, waits)


@scenario("LOOP-4", config={"WORKER_POLL_INTERVAL": 20, "WORKER_HEARTBEAT_INTERVAL": 20})
def backlog_is_drained_without_polling(run: Run):
    """After a job the worker claims again at once: ten jobs do not take ten polls."""
    for i in range(10):
        run.job(f"b{i}", "ok")
    run.worker()
    run.wait_done(timeout=15)


# --- the pool -----------------------------------------------------------------------------------


def _distinct_children(run: Run) -> int:
    return len({e["pid"] for e in run.events("start")})


@scenario("POOL-1", "POOL-7")
def prefork_reuses_child(run: Run):
    """One child runs all jobs; a failed job in between does not replace it."""
    for i in range(4):
        run.job(f"p{i}", "boom" if i == 1 else "pids")
    run.worker()
    run.wait_done()
    run.note("children", _distinct_children(run))


@scenario("POOL-2", "CONF-3", config={"WORKER_POOL": "prefork"})
def fork_pool(run: Run):
    """SQLERY_WORKER_POOL (over the setting) gives every job a process of its own."""
    for i in range(3):
        run.job(f"p{i}", "pids")
    run.worker(env={"SQLERY_WORKER_POOL": "fork"})
    run.wait_done()
    run.note("children", _distinct_children(run))


@scenario("POOL-3", config={"WORKER_MAX_TASKS_PER_CHILD": 2})
def recycle_after_tasks(run: Run):
    for i in range(5):
        run.job(f"p{i}", "pids")
    run.worker()
    run.wait_done()
    run.note("children", _distinct_children(run))


@scenario("POOL-4", config={"WORKER_MAX_MEMORY_PER_CHILD": 1000})
def recycle_after_memory(run: Run):
    """Every Python child is above 1 MB: each job gets a new one."""
    for i in range(3):
        run.job(f"p{i}", "pids")
    run.worker()
    run.wait_done()
    run.note("children", _distinct_children(run))


@scenario("POOL-8")
def idle_child_dies(run: Run):
    """The pool child is killed while idle; the next job must not be lost."""
    run.job("first", "pids")
    run.worker()
    run.wait_done()
    kill(run.events("start", "first")[0]["pid"])
    time.sleep(0.3)
    run.job("second", "pids")
    run.wait_done()


# --- what user code hooks into ------------------------------------------------------------------


@scenario("HOOK-1", "HOOK-2", "HOOK-3")
def callbacks(run: Run):
    both = {
        "on_success_path": "parity_tasks.on_success",
        "on_failure_path": "parity_tasks.on_failure",
    }
    run.job("good", "ok", kwargs={"value": "v"}, **both)
    run.job("bad", "boom", **both)
    run.job("bad_cb", "ok", on_success_path="parity_tasks.bad_callback")
    run.job("bad_cb_fail", "boom", on_failure_path="parity_tasks.bad_callback")
    run.job("no_cb", "ok", on_success_path="parity_tasks.no_such_callback")
    run.worker()
    run.wait_done()


@scenario("HOOK-4")
def lifecycle_signals(run: Run):
    """prerun, success/failure, postrun and retry receivers, in order, in the child."""
    run.job("fine", "signalled", kwargs={"signals": 1}, tag=False)
    run.job("fails", "signalled", kwargs={"signals": 1, "fail": True}, tag=False, max_retries=1)
    run.worker()
    run.wait_done()
    run.note("sequence", [(e["name"], e["state"]) for e in run.events("signal")])


@scenario("HOOK-5", modes=DJANGO)
def webhook_blocked(run: Run):
    """The child sends webhooks; one to a loopback address is refused and stays pending."""
    run.job("hooked", "ok", webhook_url="http://127.0.0.1:9/hook", webhook_events=["success"])
    run.job("last_try", "ok", webhook_url="http://127.0.0.1:9/hook", webhook_events=["success"],
            webhook_max_retries=1)  # fmt: skip
    run.job("other_event", "ok", webhook_url="http://127.0.0.1:9/hook", webhook_events=["failure"])
    run.worker()
    run.wait_done("last_try", "other_event")
    run.wait_idle()


@scenario("BODY-7")
def checkpoints(run: Run):
    """Progress saved by the body survives into the retry."""
    run.job("resumes", "resumable", max_retries=1)
    run.worker()
    run.wait_done()


@scenario("BODY-8")
def result_cache(run: Run):
    """The second job with the same cache key gets the stored result without running."""
    meta = {"_cache_key": "answer", "_cache_ttl": 300}
    run.job("computes", "ok", kwargs={"value": {"n": 42}}, meta=meta, priority=1)
    run.job("cached", "ok", kwargs={"value": "never"}, meta=meta)
    run.worker()
    run.wait_done()


# --- scheduling and leases ----------------------------------------------------------------------


def _wait_minute_margin() -> None:
    """Cron ticks are compared by minute: do not start just before one ends."""
    left = 60 - time.time() % 60
    if left < 20:
        time.sleep(left + 0.5)


@scenario("SCHED-1", "SCHED-4", "SCHED-6", "LEASE-1", "MIX-1", multi=True, unordered=True)
def cron_fires_once(run: Run):
    """A due cron task is enqueued once by whichever worker leads; a missed hour is not replayed."""
    _wait_minute_margin()
    run.scheduled("every", "pids", next_run_in=-3600)
    run.scheduled("disabled", "pids", next_run_in=-10, enabled=False)
    run.worker("w1")
    run.worker("w2")
    run.wait_event("start", "pids")
    time.sleep(2)
    for w in run.workers:
        run.wait_idle(w)
    run.note("fired", len(run.events("start")))
    _forget_split(run)


@scenario("SCHED-2", "SCHED-3", "SCHED-5", modes=DJANGO)
def interval_and_once(run: Run):
    """Interval tasks repeat; a run is skipped while one is pending; ``once`` disables itself."""
    run.scheduled("once", "ok", django_schedule_type="once")
    run.scheduled("often", "ok", django_schedule_type="interval", django_interval=300,
                  django_interval_unit="seconds")  # fmt: skip
    run.worker()
    run.wait_event("start", "ok", 2)
    time.sleep(1.5)
    run.wait_idle()


@scenario("LEASE-1", "LEASE-2", "MAINT-2", multi=True, config={"WORKER_ALIVE_TIMEOUT": 1})
def lease_takeover(run: Run):
    """The leader dies without releasing its lease; the other worker takes it once it expires."""
    first = run.worker("w1")
    run.wait("w1 to lead", lambda: _leader(run) == first.pid)
    second = run.worker("w2")
    time.sleep(1.5)
    run.note("leader keeps its lease", _leader(run) == first.pid)
    first.kill()
    run.wait("w2 to lead", lambda: _leader(run) == second.pid, 20)
    _survivor_took_over(run)


def _leader(run: Run) -> int | None:
    rows = run.db.query("SELECT pid FROM sqlery_daemon_lease WHERE queue_name = 'default'")
    return rows[0]["pid"] if rows else None


def _survivor_took_over(run: Run) -> None:
    """The last worker leads and has made its first sweep, so the final rows do not depend on
    when the test ends."""
    survivor = run.workers[-1]
    run.wait("the survivor to lead", lambda: _leader(run) == survivor.pid, 25)
    time.sleep(1.5)
    run.wait_idle(survivor)


@scenario("LEASE-3", multi=True)
def lease_kept_during_long_job(run: Run):
    """A worker renews its lease while its child runs longer than the lease (3 x poll)."""
    first = run.worker("w1")
    run.wait("w1 to lead", lambda: _leader(run) == first.pid)
    run.job("long", "gated")
    run.wait_event("start", "long")
    run.worker("w2")
    time.sleep(6)
    run.note("still leading", _leader(run) == first.pid)
    run.open_gate("body")
    run.wait_done()
    run.wait_idle(first)


@scenario("READY-3", "READY-1", config={"READY_QUEUE_SWEEP_INTERVAL": 1})
def ready_queue_repair(run: Run):
    """The leader gives a queued job its lost ready entry back."""
    run.job("lost_entry", "ok")
    run.db.query("DELETE FROM sqlery_job_ready WHERE job_id = %s", (run.jobs["lost_entry"],))
    run.worker()
    run.wait_done(timeout=20)


@scenario("READY-3", modes=DJANGO, multi=True, time_tol=15,
          config={"READY_QUEUE_SWEEP_INTERVAL": 1})  # fmt: skip
def started_entries_are_closed(run: Run):
    """The leader's sweep ends the registry entries of finished attempts, and no others (#85)."""
    run.job("done", "ok")
    run.job("fails", "boom")
    run.job("runs", "gated", queue_name="other")
    run.worker("w1", queues=["other"])
    run.wait_event("start", "runs")
    run.worker("w2")

    def open_entries():
        sql = "SELECT job_id FROM sqlery_registry WHERE exited_at IS NULL"
        return [row["job_id"] for row in run.db.query(sql)]

    run.wait("both to end", lambda: all(run.row(k)["finished_at"] for k in ("done", "fails")))
    run.wait("one open entry", lambda: open_entries() == [run.jobs["runs"]], 30)
    run.open_gate("body")
    run.wait_done()
    run.wait("no open entry", lambda: not open_entries(), 30)


@scenario(
    "READY-4", kinds=PG, config={"READY_ROTATION_ENABLED": True, "READY_ROTATION_INTERVAL": 2}
)
def ready_rotation(run: Run):
    """Rotation of the ready table while jobs flow: none is lost."""
    run.worker()
    for i in range(8):
        run.job(f"r{i}", "ok")
        time.sleep(0.6)
    run.wait_done()


# --- crashes at every stage ---------------------------------------------------------------------
#
# import   claimed, the child is alive, user code has not started
# body     user code is running
# commit   user code has returned, the completion waits for a database lock
# callback the completion is committed, the child is still busy (success callback)


# Standalone rows carried the host name, not NODE_ID, until #85 (bug B7): a sweep could not see that
# the process was gone and went by silence, 3 x WORKER_ALIVE_TIMEOUT. Still waited for, so that
# older versions compare too.
SILENCE = {"standalone": {"WORKER_ALIVE_TIMEOUT": 1}}


def _until_silent(run: Run) -> None:
    if run.mode == "standalone":
        time.sleep(4)


def _crash(run: Run, stage: str, victim: str) -> None:
    task = "parity_gated_import.run" if stage == "import" else "gated"
    extra = {"on_success_path": "parity_tasks.on_success_gated"} if stage == "callback" else {}
    run.job("hit", task, max_retries=1, allow_parallel=False, **extra)
    worker = run.worker("w1")
    run.wait_event("importing" if stage == "import" else "start")
    child = run.child_of("hit")
    run.wait("w1 to be busy", lambda: run.worker_row(worker)["status"] == "busy")
    row_lock = f"SELECT 1 FROM sqlery_job_attempt WHERE job_id = {run.jobs['hit']} FOR UPDATE"

    def strike():
        if victim in ("parent", "both"):
            worker.kill()
        if victim in ("child", "both"):
            kill(child)

    if stage == "commit":
        with run.locked(row_lock):
            run.open_gate("body")
            run.wait_event("end", "hit")
            if run.kind == "pg":
                run.wait("the completion to wait for the lock", run.blocked_backends, 10)
            else:
                # Enough to hand the outcome over; little enough that the duration of a job that
                # ends then (native engine) or at the kill (today's) stays within the tolerance.
                time.sleep(1)
            strike()
            time.sleep(0.3)
    elif stage == "callback":
        run.open_gate("body")
        run.wait_event("on_success")
        strike()
    else:
        strike()
    for name in ("import", "body", "callback"):
        run.open_gate(name)
    if victim == "parent":
        # nobody watches the child any more: it still finishes and stores its result
        run.wait_done("hit", timeout=20)
        run.wait("the orphaned child to end", lambda: child not in run.processes(), 10)
    run.job("next", "ok", allow_parallel=False)
    if victim == "both":
        _until_silent(run)
    if victim != "child":
        run.worker("w2")
    run.wait_done(timeout=30)
    _survivor_took_over(run)
    run.note("bodies started", len(run.events("start", "hit")))


def _register_crashes() -> None:
    for stage in ("import", "body", "commit", "callback"):
        for victim in ("parent", "child", "both"):

            def crash(run: Run, stage=stage, victim=victim):
                _crash(run, stage, victim)

            crash.__name__ = f"crash_{stage}_{victim}"
            crash.__doc__ = f"kill -9 of {victim} at stage {stage}."
            covers = {"parent": ("CRASH-5",), "child": ("CRASH-1",), "both": ("CRASH-6", "MAINT-1")}
            scenario(*covers[victim], "MIX-1", multi=victim != "child", config=SILENCE)(crash)


_register_crashes()


@scenario("CLAIM-3", "CRASH-7", kinds=PG, multi=True)
def crash_inside_claim(run: Run):
    """kill -9 of the parent between taking the ready entry and committing the claim."""
    first = run.worker("w1")
    run.wait_idle(first)
    with run.locked("LOCK TABLE sqlery_job_attempt IN SHARE MODE"):
        run.job("hit", "ok")
        run.wait("the claim to wait for the lock", run.blocked_backends, 10)
        first.kill()
        time.sleep(0.3)
    run.note("after the crash", [len(run.attempts("hit")), run.row("hit")["status"]])
    run.worker("w2")
    run.wait_done()
    _survivor_took_over(run)


@scenario("CRASH-2", "MAINT-1", multi=True, config=SILENCE)
def acks_late_worker_loss(run: Run):
    """acks_late: the job of a dead worker is run again by another one."""
    run.job("late", "late_sleeper", kwargs={"name": "late"})
    first = run.worker("w1")
    run.wait_event("start", "late")
    child = run.child_of("late")
    first.kill()
    kill(child)
    run.open_gate("late")
    _until_silent(run)
    run.worker("w2")
    run.wait_done()
    _survivor_took_over(run)


@scenario("CRASH-6", "MAINT-1", multi=True, time_tol=4,
          config={"RETRY_ON_CRASH": True, "WORKER_ALIVE_TIMEOUT": 1})  # fmt: skip
def worker_loss_retried(run: Run):
    """RETRY_ON_CRASH: the job of a dead worker is retried by another one (#98)."""
    run.job("hit", "gated", max_retries=1, retry_backoff=1.0)
    first = run.worker("w1")
    run.wait_event("start", "hit")
    child = run.child_of("hit")
    first.kill()
    kill(child)
    run.open_gate("body")
    _until_silent(run)
    run.worker("w2")
    run.wait_done(timeout=40)
    _survivor_took_over(run)
    run.note("bodies started", len(run.events("start", "hit")))


@scenario(
    "MAINT-1", "MAINT-2", "QLOCK-3", multi=True, config={"WORKER_ALIVE_TIMEOUT": 1}, time_tol=6
)
def remote_worker_lost(run: Run):
    """A worker of another node goes silent: its job fails once the beat is 3 x the timeout old.

    The job's duration contains the start of the second worker's process, hence the tolerance.
    """
    run.job("hit", "gated", allow_parallel=False)
    first = run.worker("w1", env={"NODE_ID": "another-node"})
    run.wait_event("start", "hit")
    child = run.child_of("hit")
    first.kill()
    kill(child)
    time.sleep(3.5)
    run.job("next", "ok", allow_parallel=False)
    run.worker("w2")
    run.wait_done(timeout=30)
    _survivor_took_over(run)


@scenario("DONE-3", "CRASH-8")
def stale_completion_is_rejected(run: Run):
    """The job is taken away while its body runs: the late result is thrown away."""
    run.job("fenced", "gated", kwargs={"value": "stale"})
    run.worker("w1")
    run.wait_event("start", "fenced")
    run.child_of("fenced")
    run.note("released", run.ctl("release_job", job_id=run.jobs["fenced"]))
    run.open_gate("body")
    run.wait_done()
    run.note("executions", len(run.events("start", "fenced")))


# --- the database misbehaves --------------------------------------------------------------------


@scenario("DBCON-1", "WAKE-4", kinds=PG, config={"SQLERY_PG_NOTIFY": True})
def connections_cut_while_idle(run: Run):
    run.worker()
    run.job("before", "ok")
    run.wait_done()
    time.sleep(1.2)
    run.cut_connections()
    run.job("after", "ok")
    run.wait_done(timeout=40)


@scenario("DBCON-2", "DONE-8", kinds=PG)
def connections_cut_while_running(run: Run):
    """The connections die during the body; the result must still be stored, once."""
    run.job("hit", "gated")
    run.worker()
    run.wait_event("start", "hit")
    run.child_of("hit")
    run.cut_connections()
    run.open_gate("body")
    run.wait_done(timeout=40)
    run.note("executions", len(run.events("start", "hit")))


@scenario("DBCON-1", kinds=PG)
def claim_whose_answer_is_lost(run: Run):
    """#105: the claim is stored, but the worker only sees its connection die."""
    run.job("hit", "ok")
    with run.lost_claim_answer() as proxy:
        worker = run.worker()
        run.wait("the answer to the claim to be lost", proxy.lost.is_set, 20)
        run.wait_done(timeout=20)
        worker.stop()
    run.note("executions", len(run.events("start")))


@scenario("DBCON-1", modes=DJANGO, kinds=PG)
def child_connection_cut_before_its_next_job(run: Run):
    """#104: the server ends the child's session just before the child gets its second job."""
    run.db.query(
        "CREATE FUNCTION parity_cut() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN"
        " IF NEW.child_pid IS NOT NULL AND EXISTS"
        " (SELECT 1 FROM sqlery_job_attempt WHERE finished_at IS NOT NULL) THEN"
        " PERFORM pg_terminate_backend(pid, 5000) FROM pg_stat_activity"
        " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        " AND application_name <> 'parity-harness' AND backend_type = 'client backend';"
        " END IF; RETURN NEW; END $$"
    )
    run.db.query(
        "CREATE TRIGGER parity_cut BEFORE UPDATE OF child_pid ON sqlery_job_attempt"
        " FOR EACH ROW EXECUTE FUNCTION parity_cut()"
    )
    run.job("first", "gated_connected")
    run.job("second", "gated_connected")
    run.open_gate("body")
    run.worker()
    run.wait_done(timeout=40)
    run.note("executions", len(run.events("start")))


@scenario("DBCON-1", modes=DJANGO, kinds=PG)
def new_child_after_the_parent_lost_its_connection(run: Run):
    """#104: what closed the parent's connection probably closed the child's too."""
    run.worker()
    run.job("before", "ok")
    run.wait_done()
    run.wait_idle()
    run.cut_connections()
    run.job("after", "ok")
    run.wait_done(timeout=40)
    pids = [e["pid"] for e in run.events("start")]
    run.note("children", len(set(pids)))


def _cut_and_call_back(run: Run, **fields):
    """Each job loses the connections during its body. ``late``: a beat notices before it ends."""
    run.worker()
    for ending, task in (("success", "gated"), ("failure", "gated_failure")):
        for moment, wait in (("early", 0), ("late", 2.5)):
            name = f"{moment}_{ending}"
            run.job(
                name, task, kwargs={"name": name}, on_success_path="parity_tasks.on_success",
                on_failure_path="parity_tasks.on_failure", **fields,
            )  # fmt: skip
            run.wait_event("start", name)
            run.child_of(name)
            run.cut_connections()
            time.sleep(wait)
            run.open_gate(name)
            run.wait_done(name, timeout=40)
            run.wait_idle(timeout=40)


@scenario("DBCON-2", "DONE-8", kinds=PG)
def callbacks_after_cut_connections(run: Run):
    """The child's own connection decides whether callbacks run, whoever notices the loss."""
    _cut_and_call_back(run)


@scenario("DBCON-2", "DONE-8", kinds=PG, config={"WORKER_POOL": "fork"})
def callbacks_after_cut_connections_fork(run: Run):
    _cut_and_call_back(run)


@scenario("DBCON-2", "DONE-8", "HOOK-1", modes=DJANGO, kinds=PG, config={"PARITY_HOOKS": True})  # fmt: skip
def webhooks_after_cut_connections(run: Run):
    """The webhook is sent even when the callbacks are not."""
    hook = {"webhook_url": "http://hook.parity/", "webhook_events": ["success", "failure"]}
    _cut_and_call_back(run, **hook)


@scenario("DBCON-2", "RETRY-3", modes=DJANGO, kinds=PG)
def retry_after_parent_lost_connection(run: Run):
    """Only the parent's connection dies, during ``on_failure``: the retry is made at once."""
    run.job(
        "hit", "boom", max_retries=1, retry_backoff=1,
        on_failure_path="parity_tasks.on_failure_cut_others",
    )  # fmt: skip
    run.worker()
    run.wait_done(timeout=20)


@scenario("DBCON-2", "RETRY-3", modes=DJANGO, kinds=PG)
def retry_after_both_lost_connection(run: Run):
    """The child's connection dies too: the retry is left to the sweep, a minute later."""
    run.job("hit", "boom", max_retries=1, on_failure_path="parity_tasks.on_failure_cut_all")
    run.worker()
    run.wait_event("on_failure")
    run.wait_idle(timeout=20)
    time.sleep(2)
    retries = run.db.query("SELECT count(*) AS n FROM sqlery_queued_job WHERE parent_job_id > 0")
    run.note("retries", retries[0]["n"])


@scenario("DBCON-2", "DONE-8", "HOOK-1", modes=DJANGO, kinds=PG, config={"PARITY_HOOKS": True})  # fmt: skip
def parent_killed_while_a_webhook_is_sent(run: Run):
    """Only the child still had a connection when the job ended. The webhook is sent once."""
    hook = {"webhook_url": "http://hook.parity/gated", "webhook_events": ["success"]}
    run.job("hit", "gated_connected", on_success_path="parity_tasks.on_success", **hook)
    victim = run.worker()
    run.wait_event("start", "hit")
    run.child_of("hit")
    with run.outage(spare=int((run.workdir / "session").read_text())):
        run.open_gate("body")
        run.wait_event("end", "hit")
        time.sleep(1)
    run.wait_event("webhook", timeout=40)
    victim.kill()
    time.sleep(3)
    for pid in run.processes():  # whoever sent it still waits for the answer
        kill(pid)
    # Python's parent has no connection to beat with before the job has ended, the native one had
    # to open one to store the outcome: whether a last beat was written is not the subject.
    run.db.query("DELETE FROM sqlery_worker")
    run.note("webhooks", len(run.events("webhook")))


@scenario("DBCON-1", "DBCON-4", "DONE-8", kinds=PG, time_tol=8)
def database_outage(run: Run):
    """The database is away for seconds: while a job completes, and while the worker is idle."""
    run.job("hit", "gated", on_success_path="parity_tasks.on_success")
    worker = run.worker()
    run.wait_event("start", "hit")
    run.child_of("hit")
    with run.outage():
        run.open_gate("body")
        run.wait_event("end", "hit")
        time.sleep(3)
    run.wait_done(timeout=60)
    with run.outage():
        time.sleep(5)
        run.note("alive", worker.alive())
    run.job("after", "ok")
    run.wait_done(timeout=60)
    run.note("executions", len(run.events("start")))


@scenario("DONE-8", "LEASE-3", kinds=PG)
def callback_does_not_wait_for_the_parent(run: Run):
    """Storing takes a while, and then the lease cannot be renewed: the callback runs all the same."""
    run.job("hit", "gated", on_success_path="parity_tasks.on_success")
    run.worker()
    run.wait_event("start", "hit")
    run.child_of("hit")
    row = f"SELECT 1 FROM sqlery_job_attempt WHERE job_id = {run.jobs['hit']} FOR UPDATE"
    with run.locked(row) as storing:
        run.open_gate("body")
        run.wait("the outcome to wait for the lock", run.blocked_backends, 10)
        with run.locked("SELECT 1 FROM sqlery_daemon_lease FOR UPDATE"):
            time.sleep(1.5)  # longer than the parent waits between two looks at the database
            storing.rollback()
            run.wait_event("on_success", timeout=5)  # the parent gives the lease up after 10 s
    run.wait_done()


@scenario("DBCON-3", "DBCON-4", "DONE-8", kinds=PG, exclusive=True, time_tol=6)
def database_restart(run: Run):
    """The server restarts while a job runs and again while the worker is idle."""
    run.job("hit", "gated")
    worker = run.worker()
    run.wait_event("start", "hit")
    run.child_of("hit")
    run.restart_database()
    run.open_gate("body")
    run.wait_done("hit", timeout=60)
    # Neither the server's absence nor the start of the child is in this one: how long the engine
    # needs to find the server again and store the outcome.
    stored = run.db.query(
        "SELECT finished_at FROM sqlery_job_all WHERE id = %s", (run.jobs["hit"],)
    )[0]["finished_at"]
    ended = next(e["t"] for e in run.events("end") if e.get("tag") == "hit")
    run.note("body end to outcome", Approx(as_time(stored).timestamp() - ended, 2))
    run.wait_idle(timeout=60)
    run.restart_database()
    run.job("after", "ok")
    run.wait_done("after", timeout=60)
    run.note("alive", worker.alive())
    run.note("executions", len(run.events("start")))


@scenario("DBCON-5", kinds=PG)
def completion_waits_for_lock(run: Run):
    """Someone holds the attempt row while the job completes: it completes afterwards."""
    run.job("hit", "gated")
    run.worker()
    run.wait_event("start", "hit")
    run.child_of("hit")
    with run.locked(
        f"SELECT 1 FROM sqlery_job_attempt WHERE job_id = {run.jobs['hit']} FOR UPDATE"
    ):
        run.open_gate("body")
        run.wait("the completion to wait for the lock", run.blocked_backends, 10)
        time.sleep(1)
    run.wait_done()


@scenario("DBCON-5", kinds=FILES)
def database_file_locked(run: Run):
    """Another process holds the write lock (below the busy timeout) during claim and completion."""
    run.worker()
    run.wait_idle()
    run.job("hit", "gated")
    run.wait_event("start", "hit")
    run.child_of("hit")
    with run.locked():
        run.open_gate("body")
        time.sleep(2.5)
    run.wait_done()


@scenario("DBCON-5", "BEAT-4", kinds=FILES, time_tol=6)
def file_lock_outlasts_busy_timeout(run: Run):
    """The write lock is held longer than the busy timeout while the worker is idle."""
    worker = run.worker()
    run.wait_idle()
    time.sleep(1.2)
    with run.locked():
        time.sleep(8)
    run.job("after", "ok")
    time.sleep(12)
    run.note("alive", worker.alive())
    run.note("job", run.row("after")["status"])


@scenario("START-4")
def schema_missing(run: Run):
    """Without the attempt table the worker refuses to start (standalone creates it first)."""
    cascade = " CASCADE" if run.kind == "pg" else ""
    if run.kind != "pg":
        run.db.query("DROP VIEW IF EXISTS sqlery_job_all")
    run.db.query(f"DROP TABLE sqlery_job_attempt{cascade}")
    worker = run.worker(wait=False)
    if run.mode == "standalone":
        run.wait("w1 to register", lambda: run.worker_row(worker), 30)
        return
    code = worker.wait_exit(30)
    run.note("exit w1", code)
    run.note("tables", run.db.tables())
    run.skip_snapshot()


@scenario("CONF-4", kinds=PG, config={"PG_STATEMENT_TIMEOUT_MS": 4321, "PG_LOCK_TIMEOUT_MS": 1234,
                                      "PG_IDLE_IN_TRANSACTION_TIMEOUT_MS": 5678})  # fmt: skip
def session_settings(run: Run):
    """The session limits the user's code sees in the child."""
    run.job("reads", "session_limits")
    run.worker()
    run.wait_done()


# --- further behavior --------------------------------------------------------------------------


@scenario("CLAIM-8", "START-2")
def queue_filter(run: Run):
    """A worker serves its own queues only, by priority across them (not by queue order)."""
    run.job("low9", "ok", queue_name="low", priority=9)
    run.job("high1", "ok", queue_name="high", priority=1)
    run.job("high5", "ok", queue_name="high", priority=5)
    run.job("other", "ok", queue_name="other", priority=99)
    run.worker(queues=["high", "low"])
    run.wait_done("low9", "high1", "high5")
    time.sleep(1.5)
    run.note("order", [e["tag"] for e in run.events("start")])


@scenario("LIMIT-5", config={"DEFAULT_TIMEOUT_SECONDS": 2})
def soft_limit_drops_default_limit(run: Run):
    """A soft limit on a job without a timeout of its own replaces the default hard limit."""
    run.job("outlives", "outlives_limits")
    run.worker()
    run.wait_done()


@scenario("BODY-3", "BODY-8")
def cached_coroutine(run: Run):
    """The result cache of a coroutine task."""
    meta = {"_cache_key": "async-answer", "_cache_ttl": 300}
    run.job("computes", "ok_async", meta=meta, priority=1)
    run.job("cached", "ok_async", meta=meta)
    run.worker()
    run.wait_done()
    run.note("bodies", len(run.events("start")))


@scenario("HOOK-4", "BODY-3")
def coroutine_signals(run: Run):
    """Lifecycle signals of a coroutine task that fails."""
    run.job("fails", "signalled_async", kwargs={"signals": 1}, tag=False)
    run.worker()
    run.wait_done()
    run.note("sequence", [(e["name"], e["state"]) for e in run.events("signal")])


@scenario("BODY-4", "DONE-2")
def unstorable_results(run: Run):
    """Text the database refuses (a NUL on PostgreSQL, a lone surrogate): what is stored then."""
    run.job("nul", "ok", kwargs={"value": "a\0b"} if run.kind != "pg" else {}, tag=True)
    run.job("nul_made", "odd_text", kwargs={"kind": "nul"}, max_retries=1)
    run.job("surrogate", "odd_text", kwargs={"kind": "surrogate"}, max_retries=1)
    run.job("bad_error", "odd_text", kwargs={"kind": "error"})
    run.worker()
    run.wait_event("start", "bad_error")
    time.sleep(5)  # a retry of any of them comes first, so that the order below is not a race
    run.wait_idle()
    run.job("after", "ok")
    run.wait_done("after")
    run.note("statuses", {k: run.row(k)["status"] for k in run.jobs})


@scenario("DONE-4")
def version_moved_on(run: Run):
    """The job row's version changes while the body runs: the version fence refuses the result."""
    run.job("fenced", "gated")
    run.job("after", "ok", priority=-1)
    run.worker()
    run.wait_event("start", "fenced")
    run.child_of("fenced")
    run.db.query(
        "UPDATE sqlery_queued_job SET version = version + 1 WHERE id = %s", (run.jobs["fenced"],)
    )
    run.open_gate("body")
    run.wait_done("after")
    time.sleep(1.5)
    run.note("status", run.row("fenced")["status"])


@scenario("READY-5", config={"READY_QUEUE_SWEEP_INTERVAL": 1, "HISTORY_SETTLE_GRACE_SECONDS": 1})
def stranded_finished_job(run: Run):
    """A finished job left in the live table by raw SQL is moved to history by the leader."""
    run.job("stranded", "ok")
    job = (run.jobs["stranded"],)
    run.db.query("DELETE FROM sqlery_job_ready WHERE job_id = %s", job)
    run.db.query(
        "UPDATE sqlery_queued_job SET status = 'success', finished_at = created_at WHERE id = %s",
        job,
    )
    run.worker()
    run.wait_done(timeout=30)


PARTITIONS = (
    "SELECT p.relname AS parent, c.relname FROM pg_inherits i"
    " JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent"
    " WHERE p.relkind = 'p' ORDER BY 1, 2"
)


def _drop_last_partition(run: Run) -> list[dict]:
    """After the start (standalone makes partitions when it starts, too)."""
    run.worker()
    run.wait_idle()
    time.sleep(1)
    before = run.db.query(PARTITIONS)
    dated = [r["relname"] for r in before if not r["relname"].endswith("_default")]
    run.db.query(f"DROP TABLE {[n for n in dated if n.startswith('sqlery_job_history')][-1]}")
    return before


@scenario(
    "MAINT-3",
    "MAINT-1",
    kinds=PG,
    modes=DJANGO,
    config={"PARTITION_MAINTENANCE_INTERVAL_MINUTES": 0.05},
)
def partitions_premade(run: Run):
    """The leader creates a missing future partition within the maintenance interval."""
    before = _drop_last_partition(run)
    run.wait("the partition to be made again", lambda: run.db.query(PARTITIONS) == before, 20)
    run.note("partitions", [[r["parent"], r["relname"]] for r in before])


@scenario(
    "MAINT-3",
    kinds=PG,
    modes=("standalone",),
    slow=True,
    config={"PARTITION_MAINTENANCE_INTERVAL_MINUTES": 1},  # the least it accepts
)
def partitions_standalone(run: Run):
    """Standalone: the same step fails on every pass and makes none (bug B17)."""
    before = _drop_last_partition(run)
    time.sleep(70)
    run.note("made again", run.db.query(PARTITIONS) == before)


@scenario("SCHED-7", time_tol=4, delay_tol=4,
          config={"SCHEDULER_JITTER_SECONDS": 3, "scheduler_jitter_seconds": 3})  # fmt: skip
def scheduler_jitter(run: Run):
    """The scheduled job is delayed by a random part of the jitter."""
    _wait_minute_margin()
    run.scheduled("every", "pids", next_run_in=-3600)
    run.worker()
    run.wait_event("start", "pids")
    finished = "SELECT id FROM sqlery_job_history"
    run.wait("the scheduled job to finish", lambda: run.db.query(finished))
    run.wait_idle()
    row = run.db.query("SELECT * FROM sqlery_job_all")[0]
    if row["scheduled_at"] is not None:
        delay = run.seconds_between(row["created_at"], row["scheduled_at"])
        run.check("the jitter is out of range", -0.5 <= delay <= 3.5, delay)


@scenario("RETRY-7", time_tol=5, delay_tol=9, config={"RETRY_JITTER": True})
def retry_jitter(run: Run):
    """Full jitter: the delay lies between 0 and the exponential one."""
    run.job("jittered", "boom", max_retries=2, retry_backoff=2)
    run.worker()
    run.wait_done()


@scenario("STOP-2", "CRASH-2", "STOP-4")
def stop_busy_acks_late(run: Run):
    """SIGTERM while an acks_late job runs."""
    run.job("late", "late_sleeper", kwargs={"name": "late"})
    worker = run.worker()
    run.wait_event("start", "late")
    run.child_of("late")
    worker.stop()
    run.no_leftovers()
    run.note("status", run.row("late")["status"])


# --- many jobs, several workers -----------------------------------------------------------------


@scenario(
    "MIX-1",
    "CLAIM-3",
    "RETRY-1",
    "DEP-1",
    multi=True,
    unordered=True,
    time_tol=6,
)
def crowd(run: Run):
    """Four workers, forty jobs of every kind: each runs exactly as often as it must."""
    for i in range(24):
        run.job(f"plain{i}", "ok", kwargs={"seconds": 0.02})
    for i in range(6):
        run.job(
            f"serial{i}", "ok", kwargs={"seconds": 0.05}, queue_name="serial", allow_parallel=False
        )
    for i in range(4):
        run.job(f"flaky{i}", "fail_until", kwargs={"succeed_at": 1}, max_retries=1)
    for i in range(6):
        run.job(f"dep{i}", "ok", after=[f"plain{i}"])
    for i in range(4):
        run.worker(f"w{i + 1}", queues=["default", "serial"], wait=i == 3)
    run.wait_done(timeout=90)
    for w in run.workers:
        run.wait_idle(w)
    _forget_split(run)
    serial = [s for s in run.intervals() if s[2].startswith("serial")]
    run.check("serial jobs overlap", all(a[1] <= b[0] for a, b in zip(serial, serial[1:])), serial)


# --- refusals, webhooks and zones ----------------------------------------------------------------


def _refuse(run: Run, table: str, when: str) -> None:
    """The database refuses each new row of ``table`` for which ``when`` holds."""
    if run.kind == "pg":
        run.db.query(
            "CREATE FUNCTION parity_no() RETURNS trigger AS $$ BEGIN "
            "RAISE check_violation USING MESSAGE = 'parity: not this one', DETAIL = 'By rule.'; "
            "END $$ LANGUAGE plpgsql"
        )
        run.db.query(
            f"CREATE TRIGGER parity_no BEFORE INSERT ON {table} FOR EACH ROW WHEN ({when}) "
            "EXECUTE FUNCTION parity_no()"
        )
    else:
        run.db.query(
            f"CREATE TRIGGER parity_no BEFORE INSERT ON {table} WHEN {when} "
            "BEGIN SELECT RAISE(ABORT, 'parity: not this one'); END"
        )


@scenario("BODY-4", "DONE-2")
def outcome_refused_by_server(run: Run):
    """The database server itself refuses to store a success: the job fails with its words."""
    _refuse(run, "sqlery_job_history", "NEW.output = 'forbidden'")
    run.job("refused", "ok", kwargs={"value": "forbidden"})
    run.job("after", "ok", priority=-1)
    run.worker()
    run.wait_done()


@scenario("TTL-1", "HOOK-5", modes=DJANGO,
          config={"WORKER_POLL_INTERVAL": 12, "PARITY_HOOKS": True})  # fmt: skip
def expired_webhook_of_failed_claim(run: Run):
    """A job expires in a claim that then fails: whom does its webhook tell, and how often?

    Every post to hook.parity is logged. Only the first claim fails."""
    hook = {"webhook_url": "http://hook.parity/", "webhook_events": ["failure"]}
    run.job("expires", "ok", ttl=1, priority=9, **hook)
    run.job("lives", "ok")
    _refuse(run, "sqlery_job_attempt", "NEW.job_id > 0")
    time.sleep(1.5)
    run.worker()
    time.sleep(5)  # the next claim is 12 s after the first
    run.note("posts of the failed claim", len(run.events("webhook")))
    run.note("after the failed claim", {k: run.row(k)["status"] for k in run.jobs})
    run.db.query("DROP TRIGGER parity_no" + (" ON sqlery_job_attempt" if run.kind == "pg" else ""))
    run.wait_done()


@scenario("TAG-1", "MIX-1", modes=("standalone",), kinds=("sqlite",), multi=True, unordered=True,
          config={"TAG_CONCURRENCY_LIMITS": {"api": 1}, "WORKER_POLL_INTERVAL": 0.05})  # fmt: skip
def tag_limit_race(run: Run):
    """SQLite has no lock for a tag: workers that claim at the same moment keep to its limit."""
    for i in range(60):
        run.job(f"t{i}", "ok", kwargs={"seconds": 0.05}, queue_name=f"q{i % 4}", tags=["api"])
    for i in range(4):
        run.worker(f"w{i + 1}", queues=[f"q{i}"], wait=i == 3)
    run.wait_done(timeout=90)
    for w in run.workers:
        run.wait_idle(w)
    _forget_split(run)
    run.check("jobs sharing a limited tag overlap", run.overlaps() == 0, run.intervals())


NAIVE = {"DJANGO_SETTINGS": {"USE_TZ": False, "TIME_ZONE": "America/New_York"}}


@scenario("CLAIM-1", "RETRY-3", "SCHED-1", "TAG-2", "TTL-1", modes=DJANGO, time_tol=4,
          config={**NAIVE, "TAG_RATE_LIMITS": {"slow": "1/4s"}})  # fmt: skip
def naive_times(run: Run):
    """USE_TZ=False: a serial queue, a delay, a retry, a rate limit, a ttl and a cron task.

    What waits for a time comes one after the other: else the machine's speed decides the order."""
    run.job("expires", "ok", ttl=1)
    run.job("serial1", "ok", queue_name="serial", allow_parallel=False)
    run.job("serial2", "ok", queue_name="serial", allow_parallel=False)
    run.job("flaky", "fail_until", kwargs={"succeed_at": 1}, max_retries=1, retry_backoff=1.0)
    run.scheduled("cron", "ok", cron_expression="0 0 1 1 *")
    time.sleep(1.5)
    run.worker(queues=["default", "serial"])
    run.wait_event("start", "ok")
    run.wait_done(timeout=40)
    run.job("rate1", "ok", tags=["slow"])
    run.job("rate2", "ok", tags=["slow"])
    run.wait_done(timeout=40)
    run.job("later", "ok", delay=3)
    run.wait_done(timeout=40)
    _nothing_ran_early(run)
    starts = sorted(e["t"] for e in run.events("start") if e["tag"].startswith("rate"))
    run.check("the rate limit holds", starts[1] - starts[0] >= 3.5, starts)


@scenario("MAINT-1", "CRASH-6", modes=DJANGO, config={**NAIVE, "WORKER_ALIVE_TIMEOUT": 3},
          multi=True)  # fmt: skip
def naive_times_sweep(run: Run):
    """USE_TZ=False: a worker and its child die; the next worker finds the job by its silence."""
    run.job("hit", "gated")
    first = run.worker("w1")
    run.wait_event("start", "hit")
    child = run.child_of("hit")
    first.kill()
    kill(child)
    time.sleep(4)
    run.open_gate("body")
    run.worker("w2")
    run.wait_done(timeout=40)


def _held(run: Run, label: str, number: int, beat: int | None = None, status: str = "busy"):
    """Job ``label`` is claimed by a worker of another node whose row names the job "other".

    The row's last beat is put ``beat`` seconds after the claim, so no clock decides anything.
    """
    run.job(label, "ok")
    other = run.jobs["other"]
    claimed = run.ctl(
        "claim_as", worker=f"worker_elsewhere_{number}", queue="default", current_job_id=other
    )
    assert claimed == run.jobs[label]
    run.db.query(
        "UPDATE sqlery_worker SET node_id = 'elsewhere', pid = %s, status = %s, current_job_id = %s"
        " WHERE id = (SELECT worker_id FROM sqlery_job_attempt WHERE job_id = %s)",
        (number, status, other, claimed),
    )
    _beat_at_claim(run, label, beat or 0)


def _beat_at_claim(run: Run, label: str, seconds: int) -> None:
    value = "claimed_at"
    if seconds and run.kind == "pg":
        value = f"claimed_at + interval '{seconds} seconds'"
    elif seconds:
        value = f"strftime('%Y-%m-%d %H:%M:%f', claimed_at, '{seconds} seconds')"
    run.db.query(
        f"UPDATE sqlery_worker SET last_heartbeat = (SELECT {value} FROM sqlery_job_attempt"
        " WHERE job_id = %s) WHERE id = (SELECT worker_id FROM sqlery_job_attempt WHERE job_id = %s)",
        (run.jobs[label], run.jobs[label]),
    )


@scenario("MAINT-1", config={"WORKER_ALIVE_TIMEOUT": 3600}, time_tol=60)
def sweep_after_claim(run: Run):
    """A sweep meets a job just claimed, whose worker's row still names the job before (#102).

    A worker's own sweep does not go by the job that a row names at all; the daemon's does, once
    the row was written at or after the claim. The jobs of dead workers on both sides show that
    the sweep has been there. No body runs: a duration is only how long this test took to start a
    worker process, hence the tolerance.
    """
    run.job("other", "ok", queue_name="unserved")
    _held(run, "dead1", 1, status="dead")
    _held(run, "claimed", 2, beat=-1)
    _held(run, "moved", 3, beat=1)
    _held(run, "dead2", 4, status="dead")
    worker = run.worker()
    run.wait_done("dead1", "dead2")
    worker.stop()  # it ends its sweep first
    held = ("claimed", "moved")
    run.note("after the worker's sweep", {k: run.row(k)["status"] for k in held})
    run.note("open attempts", {k: run.attempts(k)[-1]["finished_at"] is None for k in held})
    run.note("daemon's sweep", run.ctl("daemon_sweep", queue="default"))
    run.note("after it", {k: run.row(k)["status"] for k in held})
    _beat_at_claim(run, "claimed", 0)
    run.note("daemon's sweep, beat at the claim", run.ctl("daemon_sweep", queue="default"))
    run.check("the daemon's sweeps", [run.outcome.notes[k] for k in (
        "daemon's sweep", "daemon's sweep, beat at the claim")] == [1, 1])  # fmt: skip
