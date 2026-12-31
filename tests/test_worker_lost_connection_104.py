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
import threading
from contextlib import contextmanager
from sqlery import enqueue
from sqlery.core.worker import WorkerProcess
from tests.test_worker_conn_reuse_169 import _pg_conn
from tests.test_worker_lost_connection_104 import cut
LOG, DB = os.environ["C169_LOG"], b.path.lstrip("/")
PROBE = "tests.test_worker_conn_reuse_169.probe"
worker = WorkerProcess(queues=["default"])
"""
)

# The same worker on the standalone backend.
_STANDALONE = """
import json, os, threading
os.environ.pop("DJANGO_SETTINGS_MODULE", None)  # pytest's own
from sqlery.compat import initialize
url = os.environ["C169_PG"]
initialize(database_url=url.replace("postgresql://", "postgresql+psycopg://"), enable_daemon=False)
from sqlery import enqueue
from sqlery.core.worker import WorkerProcess
from sqlery.fastapi_sqlery.database import get_engine
from tests.test_worker_lost_connection_104 import cut
LOG, DB = os.environ["C169_LOG"], url.rsplit("/", 1)[1]
worker = WorkerProcess(queues=["default"])
worker.poll_interval = 1
"""


def note(path):
    """The job: leave a line for every time it ran."""
    with open(path, "a") as f:
        f.write("ran\n")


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
def lost_env(tmp_path, request):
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
        if "standalone" not in request.node.name:  # initialize() creates that schema
            _run(_MIGRATE, env)
        yield env, name
    finally:
        admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        admin.close()


def _work(script, env, setup=_COMMON, **extra):
    r = subprocess.run(
        [sys.executable, "-c", setup + script], cwd=ROOT, env={**env, **extra},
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


NOTE = "tests.test_worker_lost_connection_104.note"

# The claim's transaction commits, then the connection is gone before the worker hears of it.
_LOSE_CONFIRMATION = {
    "django": """
from django.db import connection
inner, state = worker.backend.idle_transaction, {"depth": 0, "claimed": False, "cut": False}
claim = worker.backend.claim_job
def noted_claim(*args):
    job = claim(*args)
    state["claimed"] = job is not None
    return job
@contextmanager
def idle_transaction():
    state["depth"] += 1
    try:
        with inner():
            yield
    finally:
        state["depth"] -= 1
    if state["claimed"] and not state["cut"] and not state["depth"]:
        state["cut"] = True
        cut(DB)
        connection.cursor().execute("SELECT 1")  # raises what the lost commit would raise
worker.backend.claim_job, worker.backend.idle_transaction = noted_claim, idle_transaction
""",
    "standalone": """
claim, state = worker.backend.claim_job, {"cut": False}
def claim_job(*args):
    job = claim(*args)
    if job is not None and not state["cut"]:
        state["cut"] = True
        with get_engine().connect() as conn:
            cut(DB)
            conn.exec_driver_sql("SELECT 1")  # raises what the lost commit would raise
    return job
worker.backend.claim_job = claim_job
""",
}


@pytest.mark.parametrize("mode", ["django", "standalone"])
def test_claim_whose_confirmation_is_lost_goes_back_to_the_queue(lost_env, mode):
    """#105: the stored claim is released, and the job then runs, once."""
    env, database = lost_env
    _work(
        _LOSE_CONFIRMATION[mode]
        + """
enqueue(os.environ["NOTE"], path=LOG)
timer = threading.Timer(15, lambda: setattr(worker, "shutdown_requested", True))
timer.daemon = True
timer.start()
worker.run(max_jobs=1)
assert state["cut"]
""",
        env,
        setup=_COMMON if mode == "django" else _STANDALONE,
        NOTE=NOTE,
    )
    with _pg_conn(database) as conn:
        attempts = conn.execute("SELECT outcome FROM sqlery_job_attempt ORDER BY id").fetchall()
    assert attempts == [("abandoned",), ("success",)]
    assert [status for status, _ in _history(database)] == ["success"]
    with open(env["C169_LOG"]) as f:
        assert f.read() == "ran\n"


@pytest.mark.parametrize("mode", ["django", "standalone"])
def test_only_unstarted_claims_of_the_failed_claim_are_released(lost_env, mode):
    """#105: an older claim, a started one and another worker's stay as they are."""
    env, _ = lost_env
    _work(
        """
from datetime import datetime, timezone
backend, me = worker.backend, worker.worker_id
other = "worker_elsewhere_1"
for worker_id in (me, other):
    backend.update_worker_heartbeat(worker_id, "idle")
for _ in range(4):
    enqueue(os.environ["NOTE"], path=LOG, allow_parallel=True)
older = backend.claim_job(["default"], me)
since = datetime.now(timezone.utc)
started = backend.claim_job(["default"], me)
backend.update_job_child_pid(started.id, 4242)
foreign = backend.claim_job(["default"], other)
lost = backend.claim_job(["default"], me)
assert backend.release_unstarted_claims(me, since) == [lost.id]
assert backend.release_unstarted_claims(me, since) == []
assert set(backend.get_open_attempts([older.id, started.id, foreign.id, lost.id])) == {
    older.id, started.id, foreign.id}
assert backend.claim_job(["default"], me).id == lost.id
""",
        env,
        setup=_COMMON if mode == "django" else _STANDALONE,
        NOTE=NOTE,
    )


def cut_all(path, database):
    """The job: succeeds, but every connection to the database is cut while it runs."""
    from django.db import connection

    connection.ensure_connection()
    cut(database)
    note(path)


def on_success(job, _connection, _result):
    """The callback: note what the database says about the job at that moment."""
    with open(os.environ["C169_LOG"], "a") as f:
        f.write(f"callback, job is {_history(os.environ['C104_DB'])[0][0]}\n")


def test_on_success_runs_once_when_the_connection_is_lost_during_the_job(lost_env):
    """#107: once, and only after the outcome is stored."""
    env, database = lost_env
    _work(
        """
module = "tests.test_worker_lost_connection_104"
worker.backend.create_job(
    task_path=f"{module}.cut_all", queue_name="default", kwargs={"path": LOG, "database": DB},
    priority=0, scheduled_at=None, max_retries=0, retry_backoff=1.0, allow_parallel=True,
    timeout_seconds=30, on_success_path=f"{module}.on_success",
)
worker.run(max_jobs=1)
""",
        env,
        C104_DB=database,
    )
    assert _history(database) == [("success", "")]
    with open(env["C169_LOG"]) as f:
        assert f.read() == "ran\ncallback, job is success\n"
