"""Today's Python behind the protocol of `store_probe`: the first line opens, each further one calls.

Runs one integration mode against one database. The process id and host name are fixed, so that the
rows it writes can be compared with those of the probe.
"""

import json
import logging
import os
import socket
import sys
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
    **opening.get("settings", {}),
}

if DJANGO:
    import django
    from django.conf import settings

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


def can_execute(r):
    from sqlery.core.claiming import queue_locked

    return not queue_locked(held, lambda q: backend.queue_lock_holders(q, exclude_job_id=held.id))


def call(r):
    global held, idle
    op, job_id, queues, who = r["op"], r.get("job_id"), r.get("queues"), r.get("worker_id")
    if op == "enter":
        idle = backend.idle_transaction()
        idle.__enter__()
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
        return backend.release_job(job_id)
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
