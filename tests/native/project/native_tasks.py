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
