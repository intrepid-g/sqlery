"""A bare parent for tests: starts the real host and speaks the protocol frame by frame."""

from __future__ import annotations

import json
import os
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from sqlery.native import wire

PROJECT = Path(__file__).parent / "project"
ROOT = Path(__file__).parents[2]
WORKER = "worker_native-test_1"
WAIT = 30  # seconds; a loaded machine imports slowly


def environment(mode: str, folder: Path, **extra: str) -> dict[str, str]:
    """What a project of this mode runs with, and nothing of the test's own environment."""
    database = str(folder / "jobs.db")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(PROJECT), str(ROOT)]),
        "NATIVE_DB": database,
        "NATIVE_EVENTS": str(folder / "events"),
        "NODE_ID": "native-test",
    }
    if mode == "django":
        env["DJANGO_SETTINGS_MODULE"] = "native_settings"
    else:
        env["SQLERY_DATABASE_URL"] = f"sqlite:///{database}"
    return {**env, **extra}


def ctl(env: dict, command: str, **options):
    out = subprocess.run(
        [sys.executable, str(PROJECT / "native_ctl.py"), command],
        input=json.dumps(options),
        env=env,
        capture_output=True,
        text=True,
        timeout=WAIT * 2,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.rsplit("=>", 1)[1])


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] not in "ZX"
    except OSError:
        return False


def eventually(check, seconds: float = WAIT):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    raise AssertionError("did not happen in time")


class Child:
    def __init__(self, rig: Rig, kind: str):
        self.rig = rig
        read_end, self.write_fd = os.pipe()
        self.read_fd, write_end = os.pipe()
        number = rig.next_id()
        data = b"".join(rig.encoder.encode(wire.SPAWN, {"id": number, "kind": kind}))
        socket.send_fds(rig.socket, [data], [read_end, write_end])
        os.close(read_end)
        os.close(write_end)
        self.pid = rig.answer(wire.SPAWNED, number)["pid"]
        rig.children.append(self)
        self.encoder = wire.Encoder()
        self.decoder = wire.Decoder(wire.CHILD_TO_PARENT)
        self.ready: list = []
        self.open = True

    def send(self, kind: int, body: dict) -> None:
        self.send_raw(b"".join(self.encoder.encode(kind, body)))

    def send_raw(self, data: bytes) -> None:
        while data:
            data = data[os.write(self.write_fd, data) :]

    def receive(self) -> tuple[int, dict] | None:
        """The next frame; None at end-of-file."""
        while not self.ready:
            assert select.select([self.read_fd], [], [], WAIT)[0], "the child is silent"
            data = os.read(self.read_fd, 65536)
            if not data:
                return None
            self.ready += self.decoder.feed(data)
        return self.ready.pop(0)

    def close(self) -> None:
        if self.open:
            self.open = False
            os.close(self.write_fd)
            os.close(self.read_fd)


class Rig:
    """The parent's side of one host."""

    def __init__(self, env: dict[str, str], logging: bool = False, stderr=None):
        self.env = env
        ours, theirs = socket.socketpair()
        self.socket = ours
        self.encoder = wire.Encoder()
        self.decoder = wire.Decoder(wire.HOST_TO_PARENT)
        self.ready: list = []
        self.children: list[Child] = []
        self._id = 0
        fd = theirs.fileno()
        self.process = subprocess.Popen(
            [sys.executable, "-m", "sqlery.native.host"],
            env={
                **env,
                "SQLERY_ENGINE_FDS": f"{fd},{fd}",
                "SQLERY_ENGINE_LOGGING": "1" if logging else "0",
                "SQLERY_ENGINE_HOST_ARGV": "[]",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            pass_fds=[fd],
        )
        theirs.close()

    def open(self) -> dict:
        """Up to and including ``config``."""
        self.hello = self.expect(wire.HELLO)
        self.send(wire.WELCOME, {"protocol": [1, 0], "pid": os.getpid()})
        self.config = self.expect(wire.CONFIG)
        return self.config

    def next_id(self) -> int:
        self._id += 1
        return self._id

    def send(self, kind: int, body: dict) -> None:
        self.socket.sendall(b"".join(self.encoder.encode(kind, body)))

    def receive(self) -> tuple[int, dict] | None:
        while not self.ready:
            assert select.select([self.socket], [], [], WAIT)[0], "the host is silent"
            data = self.socket.recv(65536)
            if not data:
                return None
            self.ready += self.decoder.feed(data)
        return self.ready.pop(0)

    def expect(self, kind: int) -> dict:
        frame = self.receive()
        assert frame is not None, "the host closed its channel"
        assert frame[0] == kind, frame
        return frame[1]

    def answer(self, kind: int, number: int) -> dict:
        """The answer to question ``number``; keeps what came before it."""
        early = []
        while True:
            frame = self.receive()
            assert frame is not None, "the host closed its channel"
            if frame[0] == kind and frame[1]["id"] == number:
                self.ready = early + self.ready
                return frame[1]
            early.append(frame)

    def spawn(self, kind: str = "prefork") -> Child:
        return Child(self, kind)

    def claim(self, task: str, kwargs: dict | None = None, **fields) -> dict:
        """Create a job, claim it, and return the body of its ``job`` frame."""
        job = {
            "task_path": f"native_tasks.{task}",
            "kwargs": kwargs or {},
            "queue_name": "default",
            "priority": 0,
            "scheduled_at": None,
            "max_retries": 0,
            "retry_backoff": 1.0,
            "allow_parallel": True,
            "timeout_seconds": None,
            **fields,
        }
        return ctl(self.env, "claim", worker_id=WORKER, job=job)

    def store(self, job: dict, outcome: dict, retry: bool = False) -> dict:
        return ctl(self.env, "store", job=job, outcome=outcome, retry=retry)

    def jobs(self) -> list[tuple]:
        """``(status, retry_count, output, error)`` of every job, by age."""
        columns = "status, retry_count, output, error, id"
        with sqlite3.connect(self.env["NATIVE_DB"], timeout=10) as db:
            rows = [
                row
                for table in ("sqlery_queued_job", "sqlery_job_history")
                for row in db.execute(f"SELECT {columns} FROM {table}")
            ]
        return [row[:4] for row in sorted(rows, key=lambda row: row[1])]

    def events(self) -> list[str]:
        path = Path(self.env["NATIVE_EVENTS"])
        return path.read_text().splitlines() if path.exists() else []

    def die(self) -> None:
        """What the end of the parent process does: every descriptor closes at once."""
        self.socket.close()
        for child in self.children:
            child.close()

    def close(self) -> None:
        self.die()
        try:
            self.process.wait(5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()
        for child in self.children:
            if alive(child.pid):
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except OSError:
                    pass
