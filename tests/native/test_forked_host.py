"""The host as a fork of the launcher: what each process keeps, and an engine that never starts."""

import os
import signal
import subprocess
import sys
import time
from ast import literal_eval
from pathlib import Path

import pytest

from .rig import Rig, alive, ctl, environment, eventually

ENGINE = str(Path(__file__).parent / "stand_in_engine")
WORKER_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1)


def children(pid: int) -> list[int]:
    try:
        with open(f"/proc/{pid}/task/{pid}/children") as f:
            return [int(child) for child in f.read().split()]
    except OSError:
        return []


def descriptors(pid: int) -> dict[int, str]:
    out = {}
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            out[int(fd)] = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            pass
    return out


class Project:
    def __init__(self, mode: str, folder: Path):
        self.folder, self.mode = folder, mode
        self.env = environment(mode, folder, SQLERY_ENGINE_BINARY=ENGINE, SQLERY_DEBUG="1")
        ctl(self.env, "create")
        self.workers: list[subprocess.Popen] = []

    def start(self, *options: str, hook: str = "harmless", **popen) -> subprocess.Popen:
        env = {**self.env, "NATIVE_REFUSE": hook, **popen.pop("env", {})}
        if self.mode == "standalone":
            env["SQLERY_WORKER_BOOTSTRAP"] = "native_refuse:apply"
        with open(self.folder / "err", "a") as err:
            command = [sys.executable, "-m", "sqlery.native", *options]
            worker = subprocess.Popen(
                command, env=env, stderr=err, start_new_session=True, **popen
            )
        self.workers.append(worker)
        return worker

    def result(self, task: str, **kwargs):
        done = len(self.finished())
        ctl(self.env, "enqueue", job={"task_path": f"native_tasks.{task}", "kwargs": kwargs})
        eventually(lambda: len(self.finished()) > done)
        return self.finished()[-1]

    def finished(self) -> list[str]:
        jobs = Rig.jobs(type("Files", (), {"env": self.env}))
        return [output or error for status, _, output, error in jobs if status != "queued"]

    def events(self) -> list[str]:
        path = Path(self.env["NATIVE_EVENTS"])
        return path.read_text().splitlines() if path.exists() else []

    def err(self) -> str:
        return (self.folder / "err").read_text()


@pytest.fixture(params=["standalone", "django"])
def project(request, tmp_path):
    project = Project(request.param, tmp_path)
    yield project
    for worker in project.workers:
        if worker.poll() is None:
            os.killpg(worker.pid, signal.SIGKILL)
            worker.wait()


def test_the_host_is_the_launcher_forked(project):
    """One import by launcher and host, in the process whose PID the worker keeps."""
    (project.folder / "input").touch()
    with open(project.folder / "input") as stdin:
        worker = project.start("--strict", stdin=stdin)
    seen = literal_eval(project.result("process"))
    (host,) = children(worker.pid)
    assert seen["host"] == host and seen["host_group"] == worker.pid
    assert seen["blocked"] == 0
    assert not any(seen["ignored"] >> (number - 1) & 1 for number in WORKER_SIGNALS)
    assert seen["stdin"] == str(project.folder / "input")
    assert seen["argv"][1:] == ["--strict"]
    assert not any(name.startswith("SQLERY_ENGINE_HOST") for name in seen["variables"])
    imported = [line for line in project.events() if line.startswith("imported")]
    assert f"imported {host}" not in imported
    assert imported.count(f"imported {worker.pid}") >= 1  # the stand-in imports it once more


def test_each_process_has_its_end_of_the_channel_only(project):
    worker = project.start("--strict")
    project.result("add", a=1, b=1)
    (host,) = children(worker.pid)
    sockets = {pid: [w for w in descriptors(pid).values() if w.startswith("socket:")]
               for pid in (worker.pid, host)}  # fmt: skip
    assert len(sockets[worker.pid]) == 1 and len(sockets[host]) == 1
    assert sockets[worker.pid] != sockets[host]
    assert not [name for name in descriptors(host).values() if name.endswith("jobs.db")]


def test_exit_handlers_run_once_and_only_after_a_clean_stop(project):
    worker = project.start("--strict")
    project.result("add", a=1, b=1)
    (host,) = children(worker.pid)
    worker.terminate()
    assert worker.wait(30) == 0
    eventually(lambda: not alive(host))
    # The host's; the second one is the stand-in's, which is a Python process of the project too.
    assert project.events().count("exit handler") == 2

    worker = project.start("--strict")
    eventually(lambda: len(project.err().split("starting (queues=")) == 3)
    (host,) = children(worker.pid)
    worker.kill()
    worker.wait()
    eventually(lambda: not alive(host))
    assert project.events().count("exit handler") == 2


@pytest.mark.parametrize("how", ["not a program", "foreign thread", "no thread, stuck host"])
def test_an_engine_that_does_not_start_leaves_a_python_worker(project, how, tmp_path):
    engine = tmp_path / "engine"
    engine.write_bytes(b"\x7fELF nonsense")
    engine.chmod(0o755)
    hook = "foreign_thread" if how == "foreign thread" else "harmless"
    if how == "no thread, stuck host":
        hook = "stuck_host"
    worker = project.start(hook=hook, env={"SQLERY_ENGINE_BINARY": str(engine)})
    assert project.result("add", a=2, b=3) == "5"
    assert project.err().count("Worker engine: python") == 1
    ctl(project.env, "enqueue", job={"task_path": "native_tasks.process"})
    eventually(lambda: len(project.finished()) == 2)
    seen = literal_eval(project.finished()[-1])
    assert seen["host"] == worker.pid  # no host between the worker and its children
    assert seen["blocked"] == 0
    assert children(worker.pid) == [int(c) for c in children(worker.pid)][:1]  # the pool child
    assert not [n for n in descriptors(worker.pid).values() if n.startswith("socket:")]
    worker.terminate()
    assert worker.wait(30) == 0
    if hook != "foreign_thread":
        assert project.events().count("exit handler") == 1  # not in the host that was given up


def test_a_signal_to_the_group_while_the_engine_starts(project):
    """The launcher dies of it, as the Python worker does at this point, and so does the host."""
    engine = project.folder / "slow"
    engine.write_text("#!/bin/sh\necho started >> $NATIVE_EVENTS\nexec sleep 30\n")
    engine.chmod(0o755)
    worker = project.start("--strict", env={"SQLERY_ENGINE_BINARY": str(engine)})
    eventually(lambda: "started" in project.events())
    (host,) = children(worker.pid)[:1]
    os.killpg(worker.pid, signal.SIGTERM)
    assert worker.wait(10) == -signal.SIGTERM
    eventually(lambda: not alive(host))


def test_a_fresh_host_imports_the_project_again(project):
    worker = project.start("--strict")
    first = literal_eval(project.result("process"))
    os.kill(first["host"], signal.SIGKILL)
    time.sleep(0.1)
    # The prefork child outlives its host; make the parent need a new one.
    os.killpg(literal_eval(project.result("process"))["group"], signal.SIGKILL)
    second = literal_eval(project.result("process"))
    assert second["host"] not in (first["host"], worker.pid)
    assert f"imported {second['host']}" in project.events()
    assert second["host_group"] == worker.pid
