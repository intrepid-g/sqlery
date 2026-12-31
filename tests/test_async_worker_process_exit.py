"""A process that ran the standalone AsyncWorker on SQLite ends by itself (#92).

aiosqlite runs each connection on a thread. A pooled connection stays open when the worker is
done, so that thread must not keep the process alive.
"""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

SRC = Path(__file__).resolve().parent.parent / "src"
WORKER = """
import asyncio, sys
from sqlery.compat import initialize
initialize(database_url=sys.argv[1], enable_daemon=False)
from sqlery.core.async_worker import AsyncWorker
from sqlery.fastapi_sqlery.async_backend import SQLAlchemyAsyncBackend
from sqlery.fastapi_sqlery.database import get_async_session_factory

class Announcing(AsyncWorker):
    async def _idle_wait(self, timeout):  # it has polled, and its signal handlers are installed
        print("idle", flush=True)
        await super()._idle_wait(timeout)

async def main():
    get_async_session_factory(sys.argv[1])
    backend = SQLAlchemyAsyncBackend()
    polls = int(sys.argv[2]) if len(sys.argv) > 2 else None
    await Announcing(backend, queues=["default"], poll_interval=0.05).run(max_polls=polls)
    print("returned", flush=True)

asyncio.run(main())
"""


@pytest.mark.parametrize("ending", ["sigterm", "run returns"])
def test_the_process_exits(tmp_path, ending):
    args = [sys.executable, "-c", WORKER, f"sqlite:///{tmp_path / 'jobs.db'}"]
    if ending == "run returns":
        args.append("3")
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    env.pop("DJANGO_SETTINGS_MODULE", None)
    with (tmp_path / "err.txt").open("w+") as err:
        proc = subprocess.Popen(
            args, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=err, text=True
        )
        try:
            for line in proc.stdout:
                if line.strip() == "idle":
                    break
            else:
                pytest.fail((tmp_path / "err.txt").read_text()[-800:])
            if ending == "sigterm":
                proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=60)  # far longer than any machine needs
        finally:
            proc.kill()
            proc.wait()
    assert "returned" in out
    assert proc.returncode == 0
