"""A worker whose DB connections are cut at an exact, forced moment (#104, #105, #107).

Each test runs a real prefork worker in a subprocess, on its own database, and cuts
connections from inside the worker at one fixed point, so nothing depends on timing.
Needs SQLERY_TEST_PG_URL (a superuser that may CREATE DATABASE).
"""

import json
import os
import subprocess
import sys
import uuid

import pytest

from tests.test_worker_conn_reuse_169 import _MIGRATE, _SETUP, PG_URL, ROOT, _pg_conn, _run

pytestmark = pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set")

# Runs in the worker subprocess, before the part of each test.
_COMMON = (
    _SETUP
    + """
import time
from sqlery import enqueue
from sqlery.core.worker import WorkerProcess
from tests.test_worker_conn_reuse_169 import _pg_conn
from tests.test_worker_lost_connection_104 import cut
LOG, DB = os.environ["C169_LOG"], b.path.lstrip("/")
PROBE = "tests.test_worker_conn_reuse_169.probe"
worker = WorkerProcess(queues=["default"])
"""
)


def cut(database, only=None):
    """Terminate the backends of ``database`` (or only those in ``only``); return once gone."""
    with _pg_conn("postgres") as admin:
        pids = [
            r[0]
            for r in admin.execute(
                "SELECT pid FROM pg_stat_activity WHERE datname = %s", (database,)
            )
            if only is None or r[0] in only
        ]
        assert pids, "no connection to cut"
        for pid in pids:
            assert admin.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,)).fetchone()[0]


@pytest.fixture
def lost_env(tmp_path):
    name = f"sqlery_c104_{uuid.uuid4().hex[:8]}"
    admin = _pg_conn("postgres")
    admin.execute(f"CREATE DATABASE {name}")
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{ROOT}",
        "C169_LOG": str(tmp_path / "log.jsonl"),
        "C169_PG": PG_URL.rsplit("/", 1)[0] + f"/{name}",
    }
    try:
        _run(_MIGRATE, env)
        yield env, name
    finally:
        admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        admin.close()


def _work(script, env, **extra):
    r = subprocess.run(
        [sys.executable, "-c", _COMMON + script], cwd=ROOT, env={**env, **extra},
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr[-3000:]
    return r.stderr


def _history(database):
    with _pg_conn(database) as conn:
        return conn.execute("SELECT status, error FROM sqlery_job_history ORDER BY id").fetchall()


@pytest.mark.parametrize("which", ["all", "child"])
def test_job_after_a_cut_does_not_run_on_the_childs_dead_connection(lost_env, which):
    """#104: the cut comes after the second claim, just before the child gets the job."""
    env, database = lost_env
    _work(
        """
for _ in range(2):
    enqueue(PROBE, path=LOG)
record, calls = worker._record_child_pid, []
def cut_then_record(job, pid):
    calls.append(pid)
    if len(calls) == 2:
        backend = json.loads(open(LOG).readline())["backend"]
        cut(DB, None if os.environ["CUT"] == "all" else {backend})
    record(job, pid)
worker._record_child_pid = cut_then_record
worker.run(max_jobs=2)
""",
        env,
        CUT=which,
    )
    assert _history(database) == [("success", ""), ("success", "")]
