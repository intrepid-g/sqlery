"""#88: Django mode works with ``USE_TZ = False``, whatever ``TIME_ZONE`` is.

Django then hands out naive datetimes in ``TIME_ZONE``; sqlery's core works with aware ones.
Every step below runs in a project of its own (the settings cannot change in a running one).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import pytest

from sqlery.django_sqlery import timezone as sqlery_timezone

PG_URL = os.environ.get("SQLERY_TEST_PG_URL")

SCRIPT = '''
import asyncio, json, os, sys, traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import django
from django.conf import settings

folder, zone, database = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
settings.configure(
    DATABASES={"default": database}, USE_TZ=False, TIME_ZONE=zone, SECRET_KEY="x",
    INSTALLED_APPS=[
        "django.contrib.contenttypes", "django.contrib.auth", "django.contrib.sessions",
        "django.contrib.messages", "django.contrib.admin", "sqlery.django_sqlery",
    ],
    MIDDLEWARE=[
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ],
    TEMPLATES=[{
        "BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True,
        "OPTIONS": {"context_processors": [
            "django.template.context_processors.request",
            "django.contrib.auth.context_processors.auth",
            "django.contrib.messages.context_processors.messages",
        ]},
    }],
    ROOT_URLCONF="urls", ALLOWED_HOSTS=["*"], BASE_DIR=Path(folder),
    DJANGO_SQL_JOBS={
        "TRIGGER_MODE": "disabled", "TAG_RATE_LIMITS": {"mail": "5/m"}, "WORKER_ALIVE_TIMEOUT": 30,
        "WORKER_POLL_INTERVAL": 0.1,
    },
)
Path(folder, "urls.py").write_text(
    "from django.contrib import admin\\nfrom django.urls import include, path\\n"
    "urlpatterns = [path('', include('sqlery.django_sqlery.urls')), path('admin/', admin.site.urls)]"
)
sys.path.insert(0, folder)
django.setup()
from django.core.management import call_command
from django.db import connection

call_command("migrate", verbosity=0)

from sqlery.compat import get_backend, get_config
from sqlery.core.daemon import DaemonManager
from sqlery.core.scheduler import Scheduler
from sqlery.core.worker import JobExecutor, WorkerProcess
from sqlery.core.worker_pool import WorkerPoolManager
from sqlery.django_sqlery.async_backend import DjangoAsyncBackend
from sqlery.django_sqlery.models import (
    JobAll, JobAttempt, JobHistory, JobReady, QueuedJob, ScheduledTask, Worker,
)

backend = get_backend()
PG = connection.vendor == "postgresql"
ME = f"worker_here_{os.getpid()}"


def ago(**delta):
    """A time as the application and the versions before the fix write it: naive and local."""
    return datetime.now(ZoneInfo(zone)).replace(tzinfo=None) - timedelta(**delta)


def raw(sql, *params):
    with connection.cursor() as cursor:
        cursor.execute(sql, [str(p) if isinstance(p, datetime) and not PG else p for p in params])
        return cursor.fetchall() if cursor.description else cursor.rowcount


def seconds_old(value):
    assert value.tzinfo is not None, value
    return (datetime.now(UTC) - value).total_seconds()


def new(queue="q", **options):
    values = dict(
        task_path="builtins.dict", kwargs={}, queue_name=queue, priority=0, scheduled_at=None,
        max_retries=0, retry_backoff=1.0, allow_parallel=True, timeout_seconds=None,
    )
    return backend.create_job(**{**values, **options})


def silent_worker(pid, queue):
    """A worker on another machine that claimed a job and has not been heard of for an hour."""
    name = f"worker_elsewhere_{pid}"
    backend.update_worker_heartbeat(name, "idle")
    job = new(queue)
    assert backend.claim_job([queue], name)
    raw("UPDATE sqlery_worker SET last_heartbeat = %s WHERE pid = %s", ago(hours=1), pid)
    return job


class Steps:
    def serial_queue(self):
        new(allow_parallel=False), new(allow_parallel=False)
        assert backend.claim_job(["q"], ME)
        assert backend.claim_job(["q"], ME) is None

    def zombie_sweep(self):
        silent_worker(900001, "q")
        assert DaemonManager._fail_zombie_running_jobs(backend, queue_names=["q"]) == 1

    def dead_worker_sweep(self):
        silent_worker(900002, "q")
        assert WorkerPoolManager(1, ["q"]).cleanup_dead_workers() == 1

    def a_live_worker_is_left_alone(self):
        backend.update_worker_heartbeat("worker_elsewhere_900003", "idle")
        new()
        assert backend.claim_job(["q"], "worker_elsewhere_900003")
        assert DaemonManager._fail_zombie_running_jobs(backend, queue_names=["q"]) == 0
        assert WorkerPoolManager(1, ["q"]).cleanup_dead_workers() == 0

    def heartbeat(self):
        backend.update_worker_heartbeat(ME, "idle")
        assert 0 <= seconds_old(Worker.objects.get().last_heartbeat) < 60
        (beat,) = backend.get_worker_heartbeats(active_only=True)
        (stored,), = raw("SELECT last_heartbeat FROM sqlery_worker")
        if not PG:  # the format of the versions before the fix
            assert abs(ago() - stored) < timedelta(minutes=1), stored

    def retry(self):
        job = new(max_retries=2)
        claimed = backend.claim_job(["q"], ME)
        backend.mark_job_failed(claimed.id, error="boom", termination_reason="retry_pending")
        again = JobExecutor(backend)._retry_job(backend.get_job_by_id(job.id))
        assert again.retry_count == 1
        assert -60 < seconds_old(again.scheduled_at) < 60

    def lost_retry(self):
        new(max_retries=2)
        claimed = backend.claim_job(["q"], ME)
        backend.mark_job_failed(claimed.id, error="boom", termination_reason="retry_pending")
        raw("UPDATE sqlery_queued_job SET finished_at = %s", ago(minutes=5))
        assert len(backend.get_jobs_pending_retry()) == 1
        JobExecutor(backend).recover_lost_retries()
        assert QueuedJob.objects.filter(status="queued", retry_count=1).count() == 1

    def rate_limit(self):
        for _ in range(6):
            new(tags=["mail"])
        assert [bool(backend.claim_job(["q"], ME)) for _ in range(6)] == [True] * 5 + [False]
        raw("UPDATE sqlery_job_attempt SET claimed_at = %s", ago(minutes=2))
        assert backend.claim_job(["q"], ME)

    def cron(self):
        ScheduledTask.objects.create(
            name="t", task_path="builtins.dict", schedule_type="cron", queue_name="q",
            cron_expression="0 0 1 1 *",
        )
        raw("UPDATE sqlery_scheduled_task SET next_run_at = %s", ago(seconds=5))
        assert len(Scheduler(backend).run_due_tasks(["q"])) == 1
        assert Scheduler(backend).run_due_tasks(["q"]) == []
        assert seconds_old(ScheduledTask.objects.get().next_run_at) < 0

    def interval_and_once(self):
        ScheduledTask.objects.create(
            name="i", task_path="builtins.dict", schedule_type="interval", interval=1,
            interval_unit="hours", queue_name="q",
        )
        ScheduledTask.objects.create(
            name="o", task_path="builtins.dict", schedule_type="once", queue_name="q",
            scheduled_time=ago(seconds=-1800),
        )
        ages = {t.name: seconds_old(t.next_run_at) for t in ScheduledTask.objects.all()}
        assert -3601 < ages["i"] < -3500 and -1801 < ages["o"] < -1700, ages

    def delayed_job(self):
        for when in (ago(hours=-1), datetime.now(UTC) + timedelta(hours=1)):
            new(scheduled_at=when)
        assert backend.claim_job(["q"], ME) is None
        assert 3500 < backend.next_due_delay(["q"]) < 3601
        for table in ("sqlery_queued_job", "sqlery_job_ready"):
            raw(f"UPDATE {table} SET scheduled_at = %s", ago(seconds=1))
        assert backend.claim_job(["q"], ME) and backend.claim_job(["q"], ME)

    def pause(self):
        backend.update_worker_heartbeat(ME, "idle")
        assert not backend.is_worker_paused(ME)
        Worker.objects.update(paused_until=ago(minutes=-5))
        assert backend.is_worker_paused(ME)
        assert -301 < seconds_old(backend.get_worker_paused_until(ME)) < -200
        Worker.objects.update(paused_until=ago(minutes=5))
        assert not backend.is_worker_paused(ME)

    def leases(self):
        assert backend.claim_queue_leases(["q"], "one", "n", 1, 60) == ["q"]
        assert backend.claim_queue_leases(["q"], "two", "n", 2, 60) == []
        backend.renew_queue_leases(["q"], "one", 60)
        raw("UPDATE sqlery_daemon_lease SET expires_at = %s", ago(seconds=1))
        assert backend.claim_queue_leases(["q"], "two", "n", 2, 60) == ["q"]

    def async_leases(self):
        there = DjangoAsyncBackend()

        async def claim(owner):
            return await there.aclaim_lease("q", owner, 60)

        assert asyncio.run(claim("one")) and not asyncio.run(claim("two"))
        raw("UPDATE sqlery_daemon_lease SET expires_at = %s", ago(seconds=1))
        assert asyncio.run(claim("two"))
        assert asyncio.run(there.arenew_lease("q", "two"))

    def legacy_worker_registry(self):
        from sqlery.django_sqlery.worker_registry import cleanup_dead_workers

        silent_worker(900004, "q")
        backend.update_worker_heartbeat("worker_elsewhere_900005", "idle")
        cleanup_dead_workers("elsewhere", timeout_seconds=60)
        assert [w.pid for w in Worker.objects.exclude(status="dead")] == [900005]

    def ttl(self):
        fresh, old = new(ttl=600), new(ttl=600)
        for table, key in (("sqlery_queued_job", "id"), ("sqlery_job_ready", "job_id")):
            raw(f"UPDATE {table} SET created_at = %s WHERE {key} = %s", ago(minutes=11), old.id)
        assert backend.claim_job(["q"], ME).id == fresh.id
        assert JobHistory.objects.get().id == old.id

    def dependents(self):
        parent = new()
        child = new(dependencies=[parent.id])
        got = backend.claim_job(["q"], ME)
        assert backend.claim_job(["q"], ME) is None
        backend.mark_job_success(got.id, output="1")
        assert backend.claim_job(["q"], ME).id == child.id

    def history(self):
        new()
        got = backend.claim_job(["q"], ME)
        raw("UPDATE sqlery_job_attempt SET claimed_at = %s", ago(seconds=100))
        got = backend.get_job_by_id(got.id)
        assert 99 < seconds_old(got.started_at) < 160
        backend.mark_job_success(got.id, output="1")
        done = JobHistory.objects.get()
        assert 99 < done.duration_seconds < 160
        assert 99 < (done.finished_at - done.started_at).total_seconds() < 160
        assert 0 <= seconds_old(done.finished_at) < 60

    def cleanup(self):
        for _ in range(2):
            new()
            backend.mark_job_success(backend.claim_job(["q"], ME).id, output="1")
        old = JobHistory.objects.first().id
        raw("UPDATE sqlery_job_history SET finished_at = %s WHERE id = %s", ago(days=40), old)
        from sqlery.django_sqlery.cleanup import CleanupManager

        CleanupManager().cleanup_per_job_ttl()
        assert JobHistory.objects.count() == 2
        CleanupManager().cleanup_old_jobs(max_age_days=30)
        assert [j.id for j in JobHistory.objects.all()] != [] and not JobHistory.objects.filter(
            id=old).exists()

    def cached_result(self):
        backend.set_result_cache("k", "1", expires_at=datetime.now(UTC) + timedelta(minutes=5))
        assert -301 < seconds_old(backend.get_result_cache("k").expires_at) < -200

    def queue_health(self):
        from sqlery.django_sqlery.queue_health import compute_queue_health

        new()
        raw("UPDATE sqlery_queued_job SET created_at = %s", ago(minutes=11))
        assert compute_queue_health()

    def pages(self):
        from django.contrib.auth.models import User
        from django.test import Client

        ScheduledTask.objects.create(name="t", task_path="t", cron_expression="* * * * *")
        backend.update_worker_heartbeat(ME, "idle")
        new(), new(scheduled_at=ago(days=-1))
        done = backend.claim_job(["q"], ME)
        backend.mark_job_success(done.id, output="1")
        running = new()
        backend.claim_job(["q"], ME)
        User.objects.all().delete()
        client = Client()
        client.force_login(User.objects.create_superuser("root", "", "x"))
        task, worker = ScheduledTask.objects.get().id, Worker.objects.get().id
        api = "/admin/api/sqlery/"
        for url in (
            api + "stats/", api + "tasks/", f"{api}tasks/{task}/", f"{api}tasks/{task}/jobs/",
            f"{api}workers/{worker}/", f"{api}jobs/{done.id}/detail/", api + "jobs/",
            f"{api}jobs/{running.id}/detail/", api + "queues/q/jobs/", api + "feed/",
            api + "queue-health/", "/_internal/health",
            "/admin/sqlery/scheduledtask/", f"/admin/sqlery/scheduledtask/{task}/change/",
            "/admin/sqlery/", f"/admin/sqlery/task/{task}/",
        ):
            answer = client.get(url, follow=True)
            assert answer.status_code == 200, (url, answer.status_code, answer.content[-300:])

    def worker(self):
        for _ in range(3):
            new()
        new(max_retries=1, task_path="builtins.int", kwargs={"no": 1}, retry_backoff=0.01)
        worker = WorkerProcess(queues=["q"])
        look = worker._maybe_run_maintenance

        def until_done():
            if JobHistory.objects.exclude(status="archived").count() >= 4:
                worker.shutdown_requested = True
            look()

        worker._maybe_run_maintenance = until_done
        worker.run()
        assert JobHistory.objects.filter(status="success").count() == 3
        assert JobHistory.objects.filter(status="failed", retry_count=1).count() == 1

    def async_worker(self):
        from sqlery.core.async_worker import AsyncWorker

        for _ in range(3):
            new(allow_parallel=False)
        backend.claim_queue_leases(["q"], "old", "n", 1, 60)
        raw("UPDATE sqlery_daemon_lease SET expires_at = %s", ago(seconds=1))
        asyncio.run(AsyncWorker(DjangoAsyncBackend(), queues=["q"], poll_interval=0.05).run(
            max_jobs=3))
        assert JobHistory.objects.filter(status="success").count() == 3

    def partitions(self):
        if not PG:
            return
        from sqlery.core import horizon, maintenance

        raw("CREATE TABLE sqlery_queued_job_old PARTITION OF sqlery_queued_job"
            " FOR VALUES FROM ('2020-01-01') TO ('2020-01-02')")
        in_txn = horizon._txn_runner_django()
        for found in (
            horizon.check_live_partitions(get_config, in_txn), horizon.check_horizon(get_config)
        ):
            assert found["status"] != "unknown", found
        maintenance.partition_tick(backend)
        assert raw("SELECT to_regclass('sqlery_queued_job_old')") == [(None,)]
        with backend.raw_cursor() as cursor:
            cursor.execute("SELECT now()")
            assert abs(seconds_old(cursor.fetchone()[0])) < 60

    def staged_job(self):
        if not PG:
            return
        from sqlery.core.scheduler import promote_due_scheduled_jobs

        assert new(scheduled_at=ago(days=-3))._meta.db_table == "sqlery_scheduled_job"
        raw("UPDATE sqlery_scheduled_job SET scheduled_at = %s", ago(seconds=1))
        from django.db import transaction

        with transaction.atomic(), backend.raw_cursor() as cursor:
            assert promote_due_scheduled_jobs(cursor) == 1
        assert backend.claim_job(["q"], ME)

    def no_new_migration(self):
        call_command("makemigrations", "sqlery", check=True, dry_run=True, verbosity=0)

    def forms_and_filters_take_local_times(self):
        from django.forms import modelform_factory

        task = ScheduledTask.objects.create(
            name="o", task_path="builtins.dict", schedule_type="once", queue_name="q",
            scheduled_time=datetime(2020, 1, 2, 3, 4),
        )
        task.refresh_from_db()
        assert task.scheduled_time.strftime("%Y-%m-%d %H:%M") == "2020-01-02 03:04"
        form = modelform_factory(ScheduledTask, fields=["scheduled_time"])
        assert form(instance=task).initial == {"scheduled_time": datetime(2020, 1, 2, 3, 4)}
        assert not form({"scheduled_time": "2020-01-02 03:04"}, instance=task).has_changed()
        found = ScheduledTask.objects.filter(scheduled_time=datetime(2020, 1, 2, 3, 4))
        assert found.count() == 1
        aware = datetime(2020, 1, 2, 3, 4, tzinfo=ZoneInfo(zone)).astimezone(UTC)
        assert ScheduledTask.objects.filter(scheduled_time=aware).count() == 1
        assert list(found.values_list("scheduled_time", flat=True)) == [aware]


results = {}
for name in [n for n in vars(Steps) if not n.startswith("_")]:
    with connection.cursor() as cursor:
        for table in connection.introspection.table_names():
            if table.startswith("sqlery_") and table != "sqlery_job_all":
                cursor.execute(f"DELETE FROM {table}")
    try:
        getattr(Steps(), name)()
        results[name] = "ok"
    except Exception as e:
        at = traceback.extract_tb(e.__traceback__)[-1]
        results[name] = f"{type(e).__name__}: {e} ({at.filename}:{at.lineno})"
print(json.dumps(results))
'''


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "pg",
            marks=[
                pytest.mark.postgres,
                pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set"),
            ],
        ),
    ]
)
def database(request, tmp_path):
    if request.param == "sqlite":
        yield {"ENGINE": "django.db.backends.sqlite3", "NAME": str(tmp_path / "q.db")}
        return
    import psycopg

    name, p = f"tz88_{uuid.uuid4().hex[:8]}", urlparse(PG_URL)
    with psycopg.connect(PG_URL, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    yield {
        "ENGINE": "django.db.backends.postgresql", "NAME": name, "USER": p.username,
        "HOST": p.hostname, "PORT": p.port or 5432,
    }
    with psycopg.connect(PG_URL, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.mark.parametrize("zone", ["UTC", "America/Sao_Paulo", "Asia/Kolkata", "Europe/Berlin"])
def test_every_step_works(database, tmp_path, zone):
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    env["TZ"] = "Pacific/Auckland"  # of the machine: nothing may depend on it
    env["PGPASSWORD"] = urlparse(PG_URL or "").password or ""
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", SCRIPT, str(tmp_path), zone, json.dumps(database)],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=180,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    results = json.loads(done.stdout.splitlines()[-1])
    assert len(results) > 20
    assert {step: said for step, said in results.items() if said != "ok"} == {}


# ---------------------------------------------------------------------------------------------
# Clock changes: Berlin set its clocks back at 01:00 UTC on 2025-10-26, and 02:30 came twice.
# ---------------------------------------------------------------------------------------------

FIRST = datetime(2025, 10, 26, 0, 30, tzinfo=UTC)
SECOND = FIRST + timedelta(hours=1)
TWICE = datetime(2025, 10, 26, 2, 30)


@pytest.fixture
def berlin(settings):
    settings.USE_TZ = False
    settings.TIME_ZONE = "Europe/Berlin"


def _at(monkeypatch, moment):
    monkeypatch.setattr(sqlery_timezone, "now", lambda: moment)


def test_an_hour_that_comes_twice_is_the_latest_one_so_far(berlin, monkeypatch):
    _at(monkeypatch, FIRST + timedelta(minutes=1))
    assert sqlery_timezone.to_aware(TWICE) == FIRST
    _at(monkeypatch, SECOND)
    assert sqlery_timezone.to_aware(TWICE) == SECOND


def test_a_database_that_knows_the_hour_is_believed(berlin):
    assert sqlery_timezone.to_aware(TWICE, exact=True) == FIRST
    assert sqlery_timezone.to_aware(TWICE.replace(fold=1), exact=True) == SECOND


def test_a_difference_across_a_clock_change_is_the_real_one(berlin):
    before = sqlery_timezone.to_aware(datetime(2025, 10, 26, 1, 30))
    after = sqlery_timezone.to_aware(datetime(2025, 10, 26, 3, 30))
    assert after - before == timedelta(hours=3)
    assert after.strftime("%H:%M") == "03:30"  # shown as before
    spring = [sqlery_timezone.to_aware(datetime(2025, 3, 30, hour, 30)) for hour in (1, 3)]
    assert spring[1] - spring[0] == timedelta(hours=1)


def test_local_and_aware_times_convert_both_ways(berlin):
    noon = datetime(2025, 7, 1, 12, 0)
    aware = sqlery_timezone.to_aware(noon)
    assert aware == datetime(2025, 7, 1, 10, 0, tzinfo=UTC)
    assert sqlery_timezone.to_local(aware) == noon
    assert sqlery_timezone.to_aware(aware) is aware
    assert sqlery_timezone.to_aware(None) is None
    assert sqlery_timezone.now().tzinfo is not None


def test_nothing_changes_with_use_tz(settings):
    settings.USE_TZ = True
    assert sqlery_timezone.to_aware(TWICE) is TWICE
    assert sqlery_timezone.to_local(FIRST) is FIRST


@pytest.mark.postgres
@pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set")
@pytest.mark.django_db(transaction=True)
def test_postgres_keeps_both_passes_of_the_hour_apart(berlin):
    from django.db import connection

    from sqlery.django_sqlery.models import Worker

    connection.close()  # the session's time zone follows the settings
    try:
        for pid, moment in enumerate((FIRST, SECOND)):
            Worker.objects.create(node_id="n", pid=pid)
            Worker.objects.filter(pid=pid).update(last_heartbeat=moment)
        got = list(Worker.objects.order_by("pid").values_list("last_heartbeat", flat=True))
        assert got == [FIRST, SECOND]
    finally:
        connection.close()
