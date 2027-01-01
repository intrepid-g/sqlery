"""What existing tests ask of a worker process, asked of the native engine.

``test_worker_conn_reuse_169`` and ``test_idle_worker_commits_110`` build a ``WorkerProcess``
themselves, so WORKER_ENGINE does not reach them; here the same tests start the worker through its
launcher. The chaos tests look for a finished job in the live table, which it has left, and then
skip; here they look at every job, and a skip fails.

    SQLERY_ENGINE_BINARY=<binary> SQLERY_TEST_PG_URL=<url> pytest tests/native/test_worker_promises.py
"""

import os

import pytest

from tests import test_idle_worker_commits_110 as idle
from tests import test_worker_conn_reuse_169 as reuse
from tests.chaos import test_subprocess_chaos as chaos
from tests.chaos.conftest import chaos_db_url  # noqa: F401
from tests.chaos.test_subprocess_chaos import chaos_pg_url  # noqa: F401
from tests.test_idle_worker_commits_110 import (  # noqa: F401
    database,
    test_idle_worker_commits_at_most_two_transactions_per_poll,
    test_idle_worker_keeps_lease_and_fires_due_task,
    test_idle_worker_survives_database_errors_in_idle_poll,
)
from tests.test_worker_conn_reuse_169 import (  # noqa: F401
    env,
    test_broken_connection_is_replaced_and_jobs_keep_running,
    test_job_leaving_autocommit_off_does_not_leak_its_connection,
    variant,
)

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("SQLERY_ENGINE_BINARY"), reason="SQLERY_ENGINE_BINARY not set"
    ),
    pytest.mark.skipif(
        not os.environ.get("SQLERY_TEST_PG_URL"), reason="SQLERY_TEST_PG_URL not set"
    ),
]

DIRECT = 'WorkerProcess(queues=["default"]).run()\n'
LAUNCHED = "from sqlery.core.worker_runner import run_worker\nrun_worker(strict_engine=True)\n"

#: The engine's later hosts must find the settings again: a module, not ``settings.configure``.
MODULE = """
import os, re, sys, tempfile
folder = tempfile.mkdtemp()
code = {setup!r}.replace("django.setup()", "").replace("import django\\n", "")
code = code.replace("from django.conf import settings", "configure = globals().update")
with open(os.path.join(folder, "promise_settings.py"), "w") as f:
    f.write(code.replace("settings.configure(", "configure(") + f"BASE_DIR = {{folder!r}}\\n")
sys.path.insert(0, folder)
os.environ["PYTHONPATH"] = folder + os.pathsep + os.environ["PYTHONPATH"]
os.environ["DJANGO_SETTINGS_MODULE"] = "promise_settings"
import django
django.setup()
"""


def launched(script: str, setup: str) -> str:
    assert script.startswith(setup) and script.endswith(DIRECT)
    return MODULE.format(setup=setup) + script[len(setup) : -len(DIRECT)] + LAUNCHED


@pytest.fixture(autouse=True)
def native(monkeypatch):
    monkeypatch.setenv("SQLERY_WORKER_ENGINE", "native")
    monkeypatch.setattr(reuse, "_WORKER", launched(reuse._WORKER, reuse._SETUP))
    monkeypatch.setattr(idle, "_WORKER", launched(idle._WORKER, idle._DJANGO_SETUP))


def test_connections_do_not_grow_with_the_jobs(variant):  # noqa: F811
    """As ``test_worker_opens_a_constant_number_of_connections_at_conn_max_age_0``, but by backend.

    Its probe, a temporary table, is gone after every job since #67, on any engine."""
    base, name, pool = variant
    if name is None:
        pytest.skip("SQLite counts no sessions")
    jobs = 30
    reuse._run(reuse._ENQUEUE, base, C169_COUNT=str(jobs))
    with reuse._pg_conn("postgres") as admin:
        with reuse._Worker(base):
            before = reuse._sessions(admin, name)
            records = reuse._wait_for(base, jobs)
            opened = reuse._sessions(admin, name) - before
    children, backends = ({r[k] for r in records} for k in ("pid", "backend"))
    if pool == "fork":
        assert len(children) == jobs
        assert opened <= 2 * jobs + 4, f"{opened} sessions opened for {jobs} jobs"
    else:
        assert (len(children), len(backends)) == (1, 1)
        assert opened <= 6, f"{opened} sessions opened for {jobs} jobs"


def _wait_for_any(db_url, job_id, statuses, timeout=30.0):
    """``wait_for_status`` over live and finished jobs."""
    import time
    from types import SimpleNamespace

    import sqlalchemy as sa

    engine = sa.create_engine(db_url)
    try:
        end = time.time() + timeout
        while time.time() < end:
            with engine.connect() as c:
                row = c.execute(
                    sa.text("SELECT status, retry_count FROM sqlery_job_all WHERE id = :i"),
                    {"i": job_id},
                ).first()
            if row and row.status in statuses:
                return SimpleNamespace(status=row.status, retry_count=row.retry_count)
            time.sleep(0.25)
    finally:
        engine.dispose()
    return None


@pytest.fixture
def every_job(monkeypatch):
    monkeypatch.setattr(chaos, "wait_for_status", _wait_for_any)
    # a job that is retried is archived
    monkeypatch.setattr(chaos, "TERMINAL", chaos.TERMINAL | {"archived"})

    def fail(reason=""):
        raise AssertionError(reason)

    monkeypatch.setattr(chaos.pytest, "skip", fail)


CHAOS = [
    (chaos.TestTimeoutBehavior, "test_sleep_job_exceeds_timeout", "chaos_db_url"),
    (chaos.TestCrashRecovery, "test_non_zero_child_exit", "chaos_db_url"),
    (chaos.TestSIGKILLRecovery, "test_sigkill_during_execution", "chaos_db_url"),
    (chaos.TestRetryExponentialBackoff, "test_flaky_task_records_retry_count", "chaos_db_url"),
    (chaos.TestConcurrentClaimRace, "test_single_execution_under_three_workers", "chaos_db_url"),
    (chaos.TestTimeoutBehaviorPostgres, None, "chaos_pg_url"),
    (chaos.TestConcurrentClaimRacePostgres, None, "chaos_pg_url"),
]


@pytest.mark.timeout(300)
@pytest.mark.parametrize("cls,name,url", CHAOS, ids=lambda x: getattr(x, "__name__", None))
def test_chaos(every_job, request, tmp_path_factory, cls, name, url):
    name = name or next(n for n in vars(cls) if n.startswith("test_"))
    test = getattr(cls(), name)
    known = {url: request.getfixturevalue(url), "tmp_path_factory": tmp_path_factory}
    import inspect

    test(**{k: v for k, v in known.items() if k in inspect.signature(test).parameters})
