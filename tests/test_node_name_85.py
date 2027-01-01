"""#85: with NODE_ID set, everything calls this node by that one name.

Then a dead process is found by asking for its PID, not only by its silence.
"""

from __future__ import annotations

import asyncio

import pytest

from sqlery.core import liveness
from sqlery.core.async_worker import AsyncWorker
from sqlery.core.daemon import DaemonManager
from sqlery.core.worker_pool import WorkerPoolManager
from tests.test_attempt_fencing_138 import mode  # noqa: F401

PID = 999_999


@pytest.fixture(autouse=True)
def _node(monkeypatch):
    monkeypatch.setenv("NODE_ID", "web-2")


def _worker_that_just_beat(mode, monkeypatch):  # noqa: F811
    with monkeypatch.context() as m:
        m.setattr("os.getpid", lambda: PID)  # the standalone row takes the caller's PID
        mode.backend.update_worker_heartbeat(f"worker_web-2_{PID}", status="idle")
    return f"worker_web-2_{PID}"


def _rows(mode):  # noqa: F811
    return [
        (w.node_id, w.pid, w.status) for w in mode.backend.get_worker_heartbeats(active_only=False)
    ]


@pytest.mark.parametrize("alive", [True, False])
def test_the_dead_worker_sweep_asks_for_the_pid(mode, monkeypatch, alive):  # noqa: F811
    _worker_that_just_beat(mode, monkeypatch)
    monkeypatch.setattr(liveness, "pid_exists", lambda pid: alive)
    pool = WorkerPoolManager(max_workers=1, queues=["default"], backend=mode.backend)

    assert pool.count_active_workers() == 1
    assert pool.cleanup_dead_workers() == (0 if alive else 1)
    assert _rows(mode) == [("web-2", PID, "idle" if alive else "dead")]


@pytest.mark.parametrize("alive", [True, False])
def test_the_zombie_sweep_asks_for_the_pid(mode, monkeypatch, alive):  # noqa: F811
    worker_id = _worker_that_just_beat(mode, monkeypatch)
    job = mode.new_job()
    with monkeypatch.context() as m:
        m.setattr("os.getpid", lambda: PID)
        assert mode.backend.claim_job(["default"], worker_id).id == job.id
        mode.backend.update_worker_heartbeat(worker_id, status="busy", current_job_id=job.id)
    monkeypatch.setattr(liveness, "pid_exists", lambda pid: alive)

    DaemonManager._fail_zombie_running_jobs(mode.backend, ["default"])

    assert mode.job(job.id).status == ("running" if alive else "failed")


def test_the_daemon_and_the_async_worker_use_it_too(mode):  # noqa: F811
    assert DaemonManager.node_id.fget(None) == "web-2"

    class Backend:
        async def aregister_worker(self, worker_id, metadata):
            self.node_id = metadata["node_id"]

    backend = Backend()
    asyncio.run(AsyncWorker(backend)._register())
    assert backend.node_id == "web-2"
