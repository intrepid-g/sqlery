"""Celery programs on ``sqlery.compat.celery`` that differ in the import lines only (#99).

The programs in ``tests/celery_programs`` are written for Celery. They are copied, ``from celery``
becomes ``from sqlery.compat.celery``, and a real ``sqlery`` worker process runs their tasks.
Each ``expected.json`` was recorded by running that program with Celery 5.5.3 itself.

SQLite by default; PostgreSQL when ``SQLERY_TEST_PG_URL`` is set.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest

from tests.pg_url import sqlalchemy_pg_url

PROGRAMS = Path(__file__).parent / "celery_programs"
PG_URL = os.environ.get("SQLERY_TEST_PG_URL")
WAIT = 240  # seconds before a hung run counts as failed; nothing waits for it otherwise


@contextmanager
def database(tmp_path):
    """URL of an empty database."""
    if not PG_URL:
        yield f"sqlite:///{tmp_path}/jobs.db"
        return
    import psycopg

    name = f"celery_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(PG_URL, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    try:
        yield urlparse(PG_URL)._replace(path=f"/{name}").geturl()
    finally:
        with psycopg.connect(PG_URL, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


def port(program, target):
    """Copy a program and change its import lines, and nothing else."""
    shutil.copytree(PROGRAMS / program, target, dirs_exist_ok=True)
    changed = 0
    for path in target.rglob("*.py"):
        text, count = re.subn(
            r"^from celery\b", "from sqlery.compat.celery", path.read_text(), flags=re.MULTILINE
        )
        path.write_text(text)
        changed += count
    assert changed


def run(code, env, cwd):
    out = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=WAIT,
    )
    assert out.returncode == 0, out.stderr[-3000:]
    lines = [line for line in out.stdout.splitlines() if line.startswith("OUT")]
    return json.loads(lines[-1][3:]) if lines else None


@contextmanager
def worker(queues, env, cwd):
    """A worker as the daemon starts it; it is stopped by its own PID."""
    with open(cwd / "worker.log", "w") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "sqlery.core.worker_runner"],
            env={**env, "SQLERY_WORKER_QUEUES": json.dumps(queues)},
            cwd=cwd,
            stdout=log,
            stderr=log,
        )
        try:
            yield process
        finally:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@pytest.fixture
def standalone(tmp_path):
    """The standalone program and its empty database, with a function that runs code in it."""
    pytest.importorskip("sqlmodel")
    port("standalone", tmp_path)
    with database(tmp_path) as url:
        env = {
            **os.environ,
            "SQLERY_FORCE_STANDALONE": "1",
            "SQLERY_DATABASE_URL": sqlalchemy_pg_url(url),
            "SQLERY_DASHBOARD_API_KEY": "k",
            "PYTHONPATH": str(tmp_path),
            "NOTES": str(tmp_path / "notes"),
        }
        env.pop("DJANGO_SETTINGS_MODULE", None)
        init = "import os\nfrom sqlery.compat import initialize\n"
        init += "initialize(database_url=os.environ['SQLERY_DATABASE_URL'])\n"

        def execute(code):
            return run(init + code, env, tmp_path)

        execute("")
        execute.env, execute.cwd = env, tmp_path
        yield execute


def worker_output(cwd):
    """What the worker wrote to its stderr and to sqlery's log file."""
    [log] = (cwd / "tmp").glob("sqlery_worker_*.log")
    return (cwd / "worker.log").read_text(), log.read_text()


@pytest.mark.timeout(300)  # the slowest test: two to three minutes in CI
def test_standalone_program(standalone):
    tmp_path = standalone.cwd
    with worker(["default", "mail", "other"], standalone.env, tmp_path):
        out = standalone("import main")
    expected = json.loads((tmp_path / "expected.json").read_text())
    assert out == expected["out"]
    # What the signal receivers and the task class's handlers wrote, in any order.
    notes = (tmp_path / "notes").read_text()
    notes = re.sub(r"(on_success tasks\.flaky \[2), .*\]", r"\1, ID]", notes)
    assert sorted(notes.splitlines()) == expected["notes"]


def test_control_and_beat(standalone):
    """``revoke`` and ``inspect`` act on a real worker; ``beat_schedule`` runs without Django."""
    with worker(["default"], standalone.env, standalone.cwd):
        out = standalone("""
import json, time
from datetime import UTC, datetime, timedelta
import tasks
from sqlery.compat import get_backend
from sqlery.compat.celery.exceptions import TaskRevokedError, TimeoutError
from sqlery.compat.celery.schedules import crontab

app, out = tasks.app, {}

def until(check):
    end = time.monotonic() + 120
    while not check():
        assert time.monotonic() < end
        time.sleep(0.05)

running = tasks.progress.delay("/no/such/gate")
until(lambda: running.state == "PROGRESS")
waiting = tasks.add.delay(1, 1)
app.control.revoke(waiting.id)
out["revoked"] = waiting.state
inspect = app.control.inspect()
[(name, active)] = inspect.active().items()
out["active"] = [[t["name"], t["args"], t["id"] == running.id] for t in active]
out["ping"] = [inspect.ping() == {name: {"ok": "pong"}}, len(app.control.ping())]
out["other"] = app.control.inspect([name + "x"]).ping()
try:
    running.get(timeout=0)
except TimeoutError:
    out["timeout"] = True
app.control.revoke([str(running.id)], terminate=True)
try:
    running.get(timeout=120, interval=0.05)
except TaskRevokedError:
    out["terminated"] = running.state

app.conf.beat_schedule = {
    "a": {
        "task": "tasks.routed", "schedule": crontab(minute="*/5"),
        "options": {"queue": "default"},
    },
    "b": {"task": "tasks.glob_routed", "schedule": 3600.0},
}
from sqlery.compat.celery._beat import not_synced
out["before"] = not_synced(app) is not None
out["synced"] = sorted(app.sync_beat_schedule())
out["after"] = not_synced(app)
del app.conf.beat_schedule["b"]
app.sync_beat_schedule()
from sqlery.core.scheduler import Scheduler
rows = {t.name: t for t in Scheduler().get_scheduled_tasks()}
out["rows"] = sorted([t.name, t.cron_expression, t.queue_name, t.enabled] for t in rows.values())
Scheduler().update_scheduled_task(
    rows["celery:a"].id, next_run_at=datetime.now(UTC) - timedelta(minutes=1)
)
from sqlery.fastapi_sqlery.database import get_engine
from sqlalchemy import text

def ran():
    with get_engine().connect() as db:
        return db.execute(text(
            "SELECT count(*) FROM sqlery_job_history WHERE task_path = 'tasks.routed' "
            "AND status = 'success' AND output = 'default'"
        )).scalar()

until(ran)
print("OUT" + json.dumps(out))
""")
    assert out == {
        "revoked": "REVOKED",
        "active": [["tasks.progress", ["/no/such/gate"], True]],
        "ping": [True, 1],
        "other": None,
        "timeout": True,
        "terminated": "REVOKED",
        "before": True,
        "synced": ["a", "b"],
        "after": None,
        "rows": [
            ["celery:a", "*/5 * * * *", "default", True],
            ["celery:b", "0 * * * *", "mail", False],
        ],
    }


@pytest.fixture
def project(tmp_path):
    """The Django project, migrated, with a function that runs code in it."""
    port("django", tmp_path)
    with database(tmp_path) as url:
        if PG_URL:
            u = urlparse(url)
            config = {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": u.path[1:],
                "PORT": u.port,
                "USER": u.username,
                "PASSWORD": unquote(u.password or ""),
                "HOST": u.hostname,
            }
        else:
            config = {"ENGINE": "django.db.backends.sqlite3", "NAME": str(tmp_path / "jobs.db")}
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "proj.settings",
            "DATABASE": json.dumps(config),
            "EXTRA_APPS": '["sqlery.django_sqlery"]',
            "PYTHONPATH": str(tmp_path),
        }
        env.pop("SQLERY_FORCE_STANDALONE", None)

        def execute(code):
            return run("import json, django\ndjango.setup()\n" + code, env, tmp_path)

        execute(
            "from django.core.management import call_command\n"
            "call_command('migrate', verbosity=0)"
        )
        execute.env, execute.cwd = env, tmp_path
        yield execute


def test_django_project(project):
    with worker(["default", "mail"], project.env, project.cwd):
        out = project("from shop.main import run\nprint('OUT' + json.dumps(run()))")
        [mail] = project("""
from sqlery.django_sqlery.models import JobAll
jobs = JobAll.objects.filter(task_path="shop.tasks.send_mail")
print("OUT" + json.dumps(sorted({(j.queue_name, j.timeout_seconds) for j in jobs})))
""")
    assert out == json.loads((project.cwd / "expected.json").read_text())["out"]
    assert mail == ["mail", 50]  # CELERY_TASK_ROUTES, CELERY_TASK_TIME_LIMIT
    # proj/celery.py has a beat schedule, and nobody has called app.sync_beat_schedule().
    # The worker says so where it starts, and in its log.
    entries = "for: pears, report-monday-morning, restock-every-30s. Call app.sync_beat_schedule()"
    for text in worker_output(project.cwd):
        assert text.count(entries) == 1


def test_django_beat_schedule(project):
    synced = project("""
from proj import celery_app
from sqlery.django_sqlery.models import ScheduledTask
print("OUT" + json.dumps([
    sorted(celery_app.sync_beat_schedule()),
    [[t.name, t.task_path, t.schedule_type, t.cron_expression, t.interval, t.queue_name,
      t.task_kwargs] for t in ScheduledTask.objects.order_by("name")],
]))
""")
    assert synced == [
        ["pears", "report-monday-morning", "restock-every-30s"],
        [
            [
                "celery:pears",
                "shop.tasks.restock",
                "cron",
                "*/10 * * * *",
                None,
                "default",
                {"_args": ["pear"]},
            ],
            [
                "celery:report-monday-morning",
                "shop.tasks.weekly_report",
                "cron",
                "30 7 * * 1",
                None,
                "default",
                {},
            ],
            [
                "celery:restock-every-30s",
                "shop.tasks.restock",
                "interval",
                None,
                30,
                "beat",
                {"_args": ["apple"], "count": 3},
            ],
        ],
    ]
    # Make two entries due, whatever the clock says, and let the worker's scheduler run them.
    project("""
from datetime import timedelta
from django.utils import timezone
from sqlery.django_sqlery.models import ScheduledTask
past = timezone.now() - timedelta(minutes=1)
ScheduledTask.objects.filter(name="celery:restock-every-30s").update(next_run_at=past)
ScheduledTask.objects.filter(name="celery:report-monday-morning").update(
    next_run_at=past, task_path="shop.tasks.retried_from_beat")
""")
    with worker(["default", "beat"], project.env, project.cwd):
        out = project("""
import time
from sqlery.django_sqlery.models import JobAll
done = {}
end = time.monotonic() + 120
while len(done) < 2 and time.monotonic() < end:
    for job in JobAll.objects.filter(status="success"):
        done.setdefault(job.task_path, job.output)
    time.sleep(0.05)
print("OUT" + json.dumps(done))
""")
    assert out == {"shop.tasks.restock": "3 apple", "shop.tasks.retried_from_beat": "2"}
    # The test has changed one of the rows, so that one is reported and the others are not.
    for text in worker_output(project.cwd):
        assert text.count("or an old one, for: report-monday-morning. Call") == 1
