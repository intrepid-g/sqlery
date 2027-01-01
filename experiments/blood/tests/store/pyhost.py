"""Today's Python behind the protocol of `store_probe`: the first line opens, each further one calls.

Runs one integration mode against one database. The process id and host name are fixed, so that the
rows it writes can be compared with those of the probe.
"""

import gc
import json
import logging
import os
import socket
import sys
import time
import uuid
from datetime import datetime

opening = json.loads(sys.stdin.readline())
os.getpid = lambda: opening["pid"]
socket.gethostname = lambda: opening["hostname"]
os.environ["NODE_ID"] = opening["node_id"]
DJANGO = opening["mode"] == "django"
SETTINGS = {
    "TAG_CONCURRENCY_LIMITS": opening.get("tag_concurrency", {}),
    "TAG_RATE_LIMITS": opening.get("tag_rates", {}),
    "WORKER_ALIVE_TIMEOUT": opening.get("alive_timeout", 30),
    "READY_ROTATION_ENABLED": opening.get("rotation", False),
    "READY_ROTATION_INTERVAL": opening.get("rotation_interval", 60),
    "READY_ROTATION_DRAIN_BATCH": opening.get("rotation_batch", 1000),
    "SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS": opening.get("staging_days", 1.0),
    "SQLERY_PG_NOTIFY": opening.get("pg_notify", False),
    "RETRY_BACKOFF_MAX": opening.get("retry_backoff_max"),
    "RETRY_ON_CRASH": opening.get("retry_on_crash", False),
    "SCHEDULER_JITTER_SECONDS" if DJANGO else "scheduler_jitter_seconds": opening.get("scheduler_jitter", 0),
    **{"SQLERY_" + k.upper(): opening[old] for k, old in [("live_partition_interval", "live_interval"), ("live_partition_grace", "live_grace")] if old in opening},
    **opening.get("settings", {}),
}

if DJANGO:
    import django
    from django.conf import settings

    # As a settings module does it; `configure` leaves the process in the machine's zone.
    os.environ["TZ"] = opening.get("zone") or "UTC"
    time.tzset()
    if opening.get("db_zone"):
        opening["database"]["TIME_ZONE"] = opening["db_zone"]
    if opening.get("transaction_mode"):
        opening["database"]["OPTIONS"] = {"transaction_mode": opening["transaction_mode"]}
    settings.configure(
        SECRET_KEY="x", INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth", "sqlery.django_sqlery"],
        DATABASES={"default": opening["database"]}, USE_TZ=opening.get("use_tz", True),
        TIME_ZONE=opening.get("zone") or "UTC", DJANGO_SQL_JOBS=SETTINGS,
    )
    django.setup()
    if opening.get("migrate"):
        from django.core.management import call_command

        call_command("migrate", verbosity=0)
else:
    from sqlery.compat import initialize, set_config

    initialize(database_url=opening["database"], enable_daemon=False)  # makes the tables too
    for name, value in SETTINGS.items():
        set_config(name, value)

from sqlery.compat import JobFencingError, get_backend  # noqa: E402

backend = get_backend()


class Log(logging.Handler):
    """What the operation logged, as the probe reports it."""

    lines: list = []

    def emit(self, record):
        self.lines.append([record.name, record.levelname.capitalize(), record.getMessage()])


logging.getLogger("sqlery").setLevel(logging.DEBUG)
logging.getLogger("sqlery").addHandler(Log())
logging.getLogger("sqlery").propagate = False

SENT: list = []
if DJANGO:  # a webhook is noted, not sent
    from sqlery.django_sqlery import webhooks

    webhooks.send_webhook_with_retry = lambda job, event, *a, **k: SENT.append([job.id, event])

held = None
idle = None


def iso(t):
    from datetime import UTC

    if t is None:
        return None
    if t.tzinfo is None:
        from django.utils import timezone

        t = timezone.make_aware(t)
    return t.astimezone(UTC).isoformat()


def shown(job):
    if job is None:
        return None
    from sqlery.core.attempts import attempt_of

    attempt = attempt_of(job)
    text = lambda x: str(x) if x is not None else None  # noqa: E731
    return {
        "id": job.id, "created_at": iso(job.created_at), "task_path": job.task_path, "queue_name": job.queue_name,
        "priority": job.priority, "status": job.status, "version": job.version or 0, "parent_job_id": job.parent_job_id,
        "retry_count": job.retry_count, "worker_id": text(job.worker_id), "worker_pid": job.worker_pid,
        "child_pid": job.child_pid, "started_at": iso(job.started_at), "finished_at": iso(job.finished_at),
        "duration_seconds": job.duration_seconds, "output": job.output or "", "error": job.error or "",
        "traceback": job.traceback or "", "termination_reason": job.termination_reason or "",
        "history": bool(getattr(job, "_in_history", False)) or type(job).__name__ == "JobHistory",
        "attempt": attempt.id if attempt else None,
    }  # fmt: skip


def fence(r):
    from sqlery.core.attempts import AttemptHandle, attempt_of

    if r.get("held") and held is not None:
        return {"expected_version": held.version, "attempt": attempt_of(held)}
    out = {"expected_version": r.get("version")}
    if "attempt_id" in r:
        out["attempt"] = AttemptHandle(r["attempt_id"], r["token"], r["job_id"], None, None, None)
    return out


def finish(call):
    try:
        job = call()
    except JobFencingError as e:
        return {"fenced": str(e)}
    return {"done": shown(job)} if job is not None else None


def reap(r):
    from sqlery.core.worker_pool import WorkerPoolManager

    pool = WorkerPoolManager(1, ["default"])
    pool.started_pids = lambda: set(r.get("started", []))
    pool.watched_since = datetime.fromisoformat(r["watched_since"]) if r.get("watched_since") else None
    return pool.cleanup_dead_workers()


def retry(r):
    """Today's worker, with a task that declares the retry options of the request."""
    from types import SimpleNamespace

    from sqlery.core import retry as policy
    from sqlery.core.worker import JobExecutor

    task = SimpleNamespace(retry_backoff_max=r.get("backoff_max"), retry_jitter=r.get("jitter"))
    policy._load_task = lambda job: task
    before = backend.get_latest_retry(r["job_id"])
    return made(JobExecutor(backend)._retry_job(backend.get_job_by_id(r["job_id"]), countdown=r.get("countdown")), before is not None)


def made(job, existed=False):
    return {"id": job.id, "created_at": iso(job.created_at), "staged": not hasattr(job, "status"), "existed": existed}


def run_due(queues):
    from sqlery.core.scheduler import Scheduler

    scheduler = Scheduler(backend)
    scheduler.maintain_ready_queue = lambda queues: {}
    scheduler._rotator.tick = lambda: {}
    return [made(job) for job in scheduler.run_due_tasks(queues)]


def repair(r):
    with backend.idle_transaction():
        return backend.maintain_ready_queue(r.get("queues") or None, after_job_id=r.get("after", 0))


def zombies(r):
    from types import SimpleNamespace

    from sqlery.core import crash, daemon, retry

    retry._load_task = lambda job: SimpleNamespace(retry_backoff_max=r.get("backoff_max"), retry_jitter=r.get("jitter"))
    crash.resolve_crash_policy = daemon.liveness.resolve_crash_policy = lambda path: (r.get("acks_late", False), False, r.get("max_requeues", 3))
    count = daemon.DaemonManager._fail_zombie_running_jobs(backend, queue_names=r.get("queues"), concurrent_workers=True)
    Log.lines[:] = [x for x in Log.lines if not x[2].startswith("Cleaned up")]  # the caller's line
    return count


def schema():
    from sqlery.core import attempts, history, ready

    attempts.require_attempt_table(backend)
    ready.require_ready_tables(backend)
    history.require_history_table(backend)


def can_execute(r):
    from sqlery.core.claiming import queue_locked

    return not queue_locked(held, lambda q: backend.queue_lock_holders(q, exclude_job_id=held.id))


def call(r):
    global held, idle
    op, job_id, queues, who = r["op"], r.get("job_id"), r.get("queues"), r.get("worker_id")
    if op == "enter":
        idle = backend.idle_transaction()
        idle.__enter__()
    elif op == "reconnect":
        from sqlery.core.db_resilience import discard_connections

        discard_connections()
        gc.collect()  # a session caught in the traceback of a swallowed error
    elif op == "leave":
        idle.__exit__(None, None, None)
    elif op == "claim":
        held = backend.claim_job(queues, who)
        return shown(held)
    elif op == "can_execute":
        return can_execute(r)
    elif op == "child_pid":
        from sqlery.core.attempts import attempt_of

        backend.update_job_child_pid(held.id, r["child_pid"], created_at=held.created_at, attempt=attempt_of(held))
        if DJANGO:
            held.child_pid = r["child_pid"]  # as the child does before it runs the job (core/worker.py)
    elif op == "claimable":
        return backend.has_claimable_ready(queues)
    elif op == "due_delay":
        return backend.next_due_delay(queues)
    elif op == "success":
        own = {"job": held} if DJANGO and held is not None and held.id == job_id else {}
        return finish(lambda: backend.mark_job_success(job_id, r["output"], **fence(r), **own))
    elif op == "failed":
        return finish(lambda: backend.mark_job_failed(
            job_id, r["error"], r.get("traceback", ""), termination_reason=r.get("reason", ""), **fence(r)))  # fmt: skip
    elif op == "cascade":
        backend.cascade_ancestor_status(job_id, r["status"])
    elif op == "archived":
        backend.mark_job_archived(job_id)
    elif op == "settle_retry":
        backend.settle_retry_pending(job_id)
    elif op == "get_job":
        return shown(backend.get_job_by_id(job_id))
    elif op == "revoked":
        return backend.is_job_revoke_requested(job_id)
    elif op == "abandoned":
        return backend.count_abandoned_attempts(job_id)
    elif op == "release":
        return backend.release_job(job_id, attempt=fence(r).get("attempt"))
    elif op == "delete_worker":
        return backend.delete_worker_registration(who)
    elif op == "beat":
        backend.update_worker_heartbeat(
            who, r["status"], r.get("current_job_id"), r.get("jobs_processed"), r.get("total_busy_seconds"))  # fmt: skip
    elif op == "paused":
        read = getattr(backend, "get_worker_paused_until", None)
        return iso(read(who)) if read else None
    elif op == "workers":
        return [
            {"node_id": w.node_id, "pid": w.pid, "status": w.status, "current_job_id": w.current_job_id, "jobs_processed": w.jobs_processed}
            for w in backend.get_worker_heartbeats(active_only=r.get("active_only", False))
        ]  # fmt: skip
    elif op == "reap":
        return reap(r)
    elif op == "retry":
        return retry(r)
    elif op == "pending_retry":
        return [j.id for j in backend.get_jobs_pending_retry(r.get("older_than", 60), r.get("limit", 100))]
    elif op == "run_due":
        return run_due(queues)
    elif op == "next_run":
        return iso(backend.next_scheduled_run_at(queues))
    elif op == "repair":
        return repair(r)
    elif op == "zombies":
        return zombies(r)
    elif op == "rotate":
        from sqlery.core.rotation import Rotator

        Rotator().tick()
    elif op == "partitions":
        from sqlery.core.maintenance import partition_tick

        return partition_tick(backend)
    elif op == "schema":
        schema()
    elif op == "settle_webhook":
        job = backend.QueuedJob.objects.get(id=job_id)
        return bool(job.settle_finished())
    elif op == "lease":
        return backend.claim_queue_leases(queues, r["holder"], opening["node_id"], opening["pid"], r.get("ttl", 10))
    elif op == "renew":
        backend.renew_queue_leases(queues, r["holder"], r.get("ttl", 10))
    elif op == "unlease":
        backend.release_queue_leases(queues, r["holder"])
    else:
        raise ValueError(op)


def plain(x):
    return str(x) if isinstance(x, uuid.UUID) else x


print("null", flush=True)
for line in sys.stdin:
    request = json.loads(line)
    try:
        result = {"ok": call(request)}
    except Exception as e:
        result = {"error": str(e), "type": type(e).__name__}
    print(json.dumps({"result": result, "log": Log.lines, "webhooks": SENT}, default=plain), flush=True)
    Log.lines, SENT[:] = [], []
