"""The whole chain with the stand-in parent: launcher, parent, host, child, and the fallback.

The parity harness runs far more through the same chain (tests/native/candidate.py).
"""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from .rig import Rig, alive, ctl, environment, eventually

ENGINE = str(Path(__file__).parent / "stand_in_engine")


@pytest.fixture(params=["standalone", "django"])
def worker(request, tmp_path):
    env = environment(request.param, tmp_path, SQLERY_ENGINE_BINARY=ENGINE, SQLERY_DEBUG="1")
    ctl(env, "create")
    process = subprocess.Popen(
        [sys.executable, "-m", "sqlery.native", "--strict"], env=env, start_new_session=True
    )
    process.env = env
    yield process
    if process.poll() is None:
        process.kill()
        process.wait()


def children(pid: int) -> list[int]:
    try:
        with open(f"/proc/{pid}/task/{pid}/children") as f:
            return [int(child) for child in f.read().split()]
    except OSError:
        return []


def test_jobs_survive_the_host_and_then_the_parent(worker):
    env, folder = worker.env, Path(worker.env["NATIVE_DB"]).parent

    def jobs():
        return Rig.jobs(type("Files", (), {"env": env}))

    def job(task, **kwargs):
        ctl(env, "enqueue", job={"task_path": f"native_tasks.{task}", "kwargs": kwargs})

    job("add", a=1, b=1)
    eventually(lambda: jobs() == [("success", 0, "2", "")])

    # The host is killed while a job runs: the job ends as if nothing had happened.
    job("wait_for", path=str(folder / "one"))
    eventually(lambda: "waiting" in Path(env["NATIVE_EVENTS"]).read_text())
    (host,) = children(worker.pid)
    os.kill(host, signal.SIGKILL)
    (folder / "one").touch()
    eventually(lambda: [row[2] for row in jobs()] == ["2", "done"])

    # The child goes on without its host. Now the parent is killed too, and it stores its result.
    job("wait_for", path=str(folder / "two"))
    eventually(lambda: Path(env["NATIVE_EVENTS"]).read_text().count("waiting") == 2)
    worker.kill()
    worker.wait()
    (folder / "two").touch()
    eventually(lambda: [row[2] for row in jobs()] == ["2", "done", "done"])


def test_stop(worker):
    # The launcher may have a short-lived process beside the host for a moment.
    (host,) = eventually(lambda: len(found := children(worker.pid)) == 1 and found)
    ctl(worker.env, "enqueue", job={"task_path": "native_tasks.add", "kwargs": {"a": 1, "b": 1}})
    (child,) = eventually(lambda: children(host))
    worker.send_signal(signal.SIGTERM)
    assert worker.wait(30) == 0
    assert not alive(host) and not alive(child)
