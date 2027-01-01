"""User code run by both engines. Every body appends what it did to ``PARITY_EVENTS``.

The event log is how the harness sees execution itself (count, order, overlap, processes),
independently of what the engine writes to the database.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time

from sqlery import job
from sqlery.core.checkpoint import checkpoint, get_checkpoint
from sqlery.core.execution import SoftTimeLimitExceeded
from sqlery.core.retry import Retry
from sqlery.core.signals import (
    task_failure,
    task_postrun,
    task_prerun,
    task_retry,
    task_success,
)


def emit(event: str, **extra) -> None:
    record = {"event": event, "t": time.time(), "pid": os.getpid(), "ppid": os.getppid(), **extra}
    fd = os.open(os.environ["PARITY_EVENTS"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, (json.dumps(record, default=str) + "\n").encode())
    finally:
        os.close(fd)


def gate(name: str, timeout: float = 90.0) -> None:
    """Block until the harness opens ``name`` (a file), so a kill can hit an exact stage."""
    path = os.path.join(os.environ["PARITY_WORKDIR"], "gate-" + name)
    end = time.monotonic() + timeout
    while not os.path.exists(path):
        if time.monotonic() > end:
            raise RuntimeError(f"gate {name} never opened")
        time.sleep(0.01)


# --- plain bodies -----------------------------------------------------------------------------


def ok(tag="ok", value=None, seconds=0):
    emit("start", tag=tag)
    if seconds:
        time.sleep(seconds)
    emit("end", tag=tag)
    return value


async def ok_async(tag="async"):
    emit("start", tag=tag)
    await asyncio.sleep(0.01)
    emit("end", tag=tag)
    return {"async": True}


def big(tag="big", size=3_000_000):
    emit("start", tag=tag)
    emit("end", tag=tag)
    return "x" * size


def echo_len(tag="echo", blob=""):
    emit("start", tag=tag, size=len(blob))
    return len(blob)


def weird_result(tag="weird"):
    emit("start", tag=tag)
    return {"path": __name__, "none": None, "f": 1.5, "u": "é☃\n", "list": [1, True]}


def unserializable(tag="unserializable"):
    emit("start", tag=tag)
    return {"when": time.gmtime(0)[:3], "c": complex(1, 2)}


def boom(tag="boom", message="kaboom"):
    emit("start", tag=tag)
    raise ValueError(message)


def boom_big(tag="boom_big", size=200_000):
    emit("start", tag=tag)
    raise ValueError("e" * size)


@job(bind=True)
def fail_until(self, tag="fail_until", succeed_at=2):
    count = self.request.retries
    emit("start", tag=tag, retry_count=count)
    if count < succeed_at:
        raise ValueError(f"attempt {count}")
    return f"done at {count}"


def gated(tag="gated", name="body", value="passed"):
    emit("start", tag=tag)
    gate(name)
    emit("end", tag=tag)
    return value


def gated_connected(tag="gated_connected"):
    """Tells which database session this process has, and keeps it."""
    from django.db import connection

    with connection.cursor() as cur:
        cur.execute("SELECT pg_backend_pid()")
        with open(os.path.join(os.environ["PARITY_WORKDIR"], "session"), "w") as f:
            f.write(str(cur.fetchone()[0]))
    return gated(tag)


def gated_failure(tag="gated_failure", name="body"):
    gated(tag, name)
    raise ValueError("failed behind the gate")


def sleeper(tag="sleeper", seconds=60):
    emit("start", tag=tag)
    time.sleep(seconds)
    emit("end", tag=tag)
    return "slept"


def stubborn(tag="stubborn", seconds=90):
    """Blocks SIGALRM (as a C extension stuck in a call would): only the parent can stop it."""
    signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGALRM])
    emit("start", tag=tag)
    time.sleep(seconds)
    emit("end", tag=tag)


def ignores_term(tag="ignores_term", seconds=60):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    emit("start", tag=tag)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(0.1)


def with_grandchild(tag="grandchild", seconds=60):
    """Starts a subprocess in the job's process group; stopping the job must stop it too."""
    child = subprocess.Popen(["sleep", str(seconds)])
    emit("start", tag=tag, grandchild=child.pid)
    child.wait()


# --- ways to die ------------------------------------------------------------------------------


def hard_exit(tag="hard_exit", code=3):
    emit("start", tag=tag)
    os._exit(code)


def system_exit(tag="system_exit", code=0):
    emit("start", tag=tag)
    sys.exit(code)


def kill_self(tag="kill_self", sig=9):
    emit("start", tag=tag)
    os.kill(os.getpid(), sig)
    time.sleep(5)


@job(acks_late=True, reject_on_worker_lost=True, max_crash_requeues=2)
def poison(tag="poison"):
    emit("start", tag=tag)
    os._exit(9)


@job(acks_late=True)
def late_sleeper(tag="late", name="late"):
    emit("start", tag=tag)
    gate(name)
    emit("end", tag=tag)
    return "late done"


# --- stdio ------------------------------------------------------------------------------------


def noisy(tag="noisy"):
    """User code owns stdout and stderr: nothing it writes may disturb the engine."""
    emit("start", tag=tag)
    os.write(1, b"\x00\x00\x00\x10garbage-frame" + bytes(range(256)) * 300)
    print('{"type": "result", "ok": false}', flush=True)
    os.write(2, b"\xff\xfe binary noise\n")
    sys.stdin.close()
    return "still fine"


def closes_fds(tag="closes_fds"):
    """Closes stdin, stdout and stderr, as daemonizing libraries do."""
    emit("start", tag=tag)
    for fd in (0, 1, 2):
        try:
            os.close(fd)
        except OSError:
            pass
    return "closed"


def leaves_thread(tag="thread"):
    emit("start", tag=tag)
    threading.Thread(target=time.sleep, args=(0.2,), daemon=True).start()
    return "threaded"


def pids(tag="pids"):
    emit("start", tag=tag)
    return "ok"


# --- retry policy -----------------------------------------------------------------------------


@job(autoretry_for=(KeyError,))
def only_keyerror(tag="only", kind="value"):
    emit("start", tag=tag)
    raise KeyError("k") if kind == "key" else ValueError("not retried")


@job(bind=True)
def bound_retry(self, tag="bound"):
    emit("start", tag=tag, retries=self.request.retries, max_retries=self.request.max_retries)
    if self.request.retries < 1:
        self.retry(countdown=3)
    return {"retries": self.request.retries, "queue": self.request.queue}


def retry_exception(tag="retry_exc"):
    emit("start", tag=tag)
    raise Retry(countdown=2, message="come back")


# --- hooks ------------------------------------------------------------------------------------


def on_success(job, connection, result, *args, **kwargs):
    emit("on_success", job=str(job.id), result=str(result)[:50])


def on_failure(job, connection, exc_type, exc_value, tb):
    emit(
        "on_failure",
        job=str(job.id),
        exc_type=getattr(exc_type, "__name__", None),
        exc=str(exc_value) if exc_value is not None else None,
    )


def on_failure_gated(job, connection, exc_type, exc_value, tb):
    emit("on_failure", job=str(job.id))
    gate("callback")


def on_failure_cut_others(job, connection, exc_type, exc_value, tb):
    """The first attempt ends the worker parent's database connections; this process keeps its own."""
    from django.db import connection as own

    if job.retry_count == 0:
        with own.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE datname = current_database() AND pid <> pg_backend_pid()"
                " AND application_name <> 'parity-harness'"
            )
    emit("on_failure", job=str(job.id))


def on_failure_cut_all(job, connection, exc_type, exc_value, tb):
    """Ends the connection of this process too."""
    from django.db import DatabaseError
    from django.db import connection as own

    on_failure_cut_others(job, connection, exc_type, exc_value, tb)
    if job.retry_count == 0:
        try:
            with own.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(pg_backend_pid())")
        except DatabaseError:
            pass


def on_success_gated(job, connection, result, *args, **kwargs):
    emit("on_success", job=str(job.id))
    gate("callback")


def bad_callback(*args, **kwargs):
    emit("bad_callback")
    raise RuntimeError("callback failed")


def _record(name):
    def receiver(sender, **kwargs):
        if kwargs.get("job") is not None and "signals" in (kwargs["job"].kwargs or {}):
            emit("signal", name=name, sender=sender, state=kwargs.get("state"))

    return receiver


for _signal in (task_prerun, task_success, task_failure, task_postrun, task_retry):
    _signal.connect(_record(_signal.name))


def signalled(signals=1, fail=False):
    emit("start", tag="signalled")
    if fail:
        raise ValueError("signalled failure")
    return "signalled"


@job(soft_time_limit=0.5)
def soft_limited(tag="soft", catch=True):
    emit("start", tag=tag)
    try:
        time.sleep(20)
    except SoftTimeLimitExceeded:
        emit("soft", tag=tag)
        if not catch:
            raise
        return "cleaned up"


def resumable(tag="resumable"):
    """Saves a checkpoint, fails once, and resumes from it on the retry."""
    seen = get_checkpoint()
    emit("start", tag=tag, checkpoint=seen)
    if seen is None:
        checkpoint({"step": 3})
        raise ValueError("interrupted")
    return {"resumed_from": seen["step"]}


def add(x, y=0):
    emit("start", tag="add", x=x, y=y)
    return x + y


def session_limits(tag="session"):
    """The PostgreSQL session settings of the connection user code gets."""
    emit("start", tag=tag)
    names = ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout")
    if "DJANGO_SETTINGS_MODULE" in os.environ:
        from django.db import connection

        with connection.cursor() as cur:
            values = []
            for name in names:
                cur.execute(f"SHOW {name}")
                values.append(cur.fetchone()[0])
        return dict(zip(names, values))
    from sqlalchemy import text

    from sqlery.fastapi_sqlery.database import get_engine

    with get_engine().connect() as conn:
        return {name: conn.execute(text(f"SHOW {name}")).scalar() for name in names}


# --- today's oddities, pinned because parity includes them ----------------------------------------


@job(soft_time_limit=0.5)
def outlives_limits(tag="outlives", seconds=4):
    """Catches the soft limit and carries on past the default hard limit."""
    emit("start", tag=tag)
    try:
        time.sleep(20)
    except SoftTimeLimitExceeded:
        emit("soft", tag=tag)
    time.sleep(seconds)
    emit("end", tag=tag)
    return "outlived"


async def signalled_async(signals=1):
    emit("start", tag="signalled_async")
    await asyncio.sleep(0.01)
    raise ValueError("async failure")


def odd_text(tag="odd", kind="nul"):
    emit("start", tag=tag)
    if kind == "error":
        raise ValueError("bad \0 error")
    return "a\0b" if kind == "nul" else "a\ud800b"
