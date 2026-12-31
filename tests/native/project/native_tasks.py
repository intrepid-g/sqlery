"""Tasks of the host tests. ``NATIVE_EVENTS`` names a file that records what ran."""

import os
import subprocess
import sys
import time

from sqlery.core.signals import task_retry


def event(text: str) -> None:
    with open(os.environ["NATIVE_EVENTS"], "a") as f:
        f.write(text + "\n")


@task_retry.connect
def on_retry(sender, retry_job=None, **kwargs):
    event(f"task_retry {retry_job.retry_count}")


def on_success(job, connection, result, *args, **kwargs):
    event(f"on_success {job.status} {result}")


def on_failure(job, connection, *args, **kwargs):
    event(f"on_failure {job.status} {job.error}")


def add(a, b):
    event("add")
    return a + b


def mark(n):
    event(f"mark {n}")


def slow_mark(n):
    event(f"start {n}")
    time.sleep(0.05)
    event(f"mark {n}")


def boom():
    event("boom")
    raise ValueError("no luck")


def wait_for(path, then="done"):
    """Run until ``path`` exists."""
    event("waiting")
    while not os.path.exists(path):
        time.sleep(0.02)
    if then == "fail":
        raise ValueError("no luck")
    return then


def big(size):
    return "é" * size


def surrogate():
    return "a\ud800b"


def leave():
    sys.exit(7)


def environment():
    return {k: v for k, v in os.environ.items() if k.startswith("SQLERY_ENGINE_")}


def process():
    """How this process stands: its relatives, signals and input."""
    with open("/proc/self/status") as f:
        status = dict(line.split(":\t", 1) for line in f if ":\t" in line)
    return {
        "host": os.getppid(),
        "group": os.getpgrp(),
        "host_group": os.getpgid(os.getppid()),
        "blocked": int(status["SigBlk"], 16),
        "ignored": int(status["SigIgn"], 16),
        "stdin": os.readlink("/proc/self/fd/0"),
        "argv": sys.argv,
        "variables": sorted(name for name in os.environ if name.startswith("SQLERY_")),
    }


def descriptors():
    """What this job, and a program it starts carelessly, can see of the engine."""
    code = (
        "import os\n"
        "for fd in os.listdir('/proc/self/fd'):\n"
        "    try: print(fd, os.readlink('/proc/self/fd/' + fd))\n"
        "    except OSError: pass"
    )
    ours = {}
    for fd in os.listdir("/proc/self/fd"):
        try:
            ours[int(fd)] = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            pass
    out = subprocess.run([sys.executable, "-c", code], close_fds=False, capture_output=True)
    theirs = [line.split(" ", 1) for line in out.stdout.decode().splitlines()]
    return {"own": ours, "program": {int(fd): what for fd, what in theirs}}


def close_pipes(path):
    """Close every pipe above 2 and open ``path``, which takes their numbers.

    Not the database's descriptors: closing those breaks a job on any engine.
    """
    for fd in map(int, os.listdir("/proc/self/fd")):
        try:
            if fd > 2 and os.readlink(f"/proc/self/fd/{fd}").startswith("pipe:"):
                os.close(fd)
        except OSError:  # the listing's own descriptor
            pass
    for _ in range(20):
        os.open(path, os.O_RDWR | os.O_CREAT)
    return "closed"


def noise():
    print("to stdout")
    sys.stdout.flush()
    os.write(1, b"raw stdout\n")
    os.write(2, b"raw stderr\n")


def pragmas():
    """How this child's own session on SQLite is set up (Django)."""
    from django.db import connection

    with connection.cursor() as cursor:
        out = {}
        for name in ("journal_mode", "busy_timeout", "foreign_keys"):
            cursor.execute(f"PRAGMA {name}")
            out[name] = cursor.fetchone()[0]
    return out


def unstorable_error():
    raise ValueError("nul \x00 and half \ud800 a character")


async def later():
    event("coroutine")
    return "ran"


def leave_with_0():
    os._exit(0)


def moments():
    """The times of this job as its object has them, and as a query of the project reads them."""
    from sqlery.core.worker import _current_job_var
    from sqlery.django_sqlery.models import JobAttempt, QueuedJob

    job = _current_job_var.get()
    stored = QueuedJob.objects.get(id=job.id)
    attempt = JobAttempt.objects.get(job_id=job.id)
    return [
        [repr(job.created_at), repr(job.started_at)],
        [repr(stored.created_at), repr(attempt.claimed_at)],
    ]
