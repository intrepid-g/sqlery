"""#89: on SQLite a transaction that writes takes the write lock before it reads.

SQLite cannot turn a read into a write once another connection has committed in between: the
write fails with "database is locked" at once, whatever the ``busy_timeout``. Here a rival tries
to write after every read that a transaction of ours makes. A step may shut the rival out, but
it must not fail itself.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from sqlery.django_sqlery.db_compat import write_atomic
from sqlery.django_sqlery.models import TagLock

SCRIPT = '''
import json, sys
from datetime import timedelta
from pathlib import Path

import django
from django.conf import settings

engine, folder = sys.argv[1:]
settings.configure(
    DATABASES={"default": {"ENGINE": engine, "NAME": folder + "/q.db"}}, USE_TZ=True, SECRET_KEY="x",
    INSTALLED_APPS=[
        "django.contrib.contenttypes", "django.contrib.auth", "django.contrib.messages",
        "django.contrib.admin", "sqlery.django_sqlery",
    ],
    BASE_DIR=Path(folder), DJANGO_SQL_JOBS={"TRIGGER_MODE": "disabled"},
)
django.setup()
from django.core.management import call_command
from django.db import OperationalError, connection
from django.utils import timezone

from sqlery.compat import get_backend
from sqlery.core.claiming import release_job
from sqlery.django_sqlery import ready
from sqlery.django_sqlery.async_backend import DjangoAsyncBackend
from sqlery.django_sqlery._executor_impl import TaskExecutor
from sqlery.django_sqlery.models import (
    JobAll, JobBlocked, JobReady, QueuedJob, ScheduledTask, Worker,
)

call_command("migrate", verbosity=0)
backend = get_backend()
backend.update_worker_heartbeat("worker_n_1", "idle")
worker = Worker.objects.get()


def new(**values):
    return QueuedJob.objects.create(task_path="builtins.dict", queue_name="q", **values)


def claimed(**values):
    new(**values)
    return backend.claim_job(["q"], "worker_n_1")


with connection.cursor() as cursor:
    cursor.execute("CREATE TABLE rival (n integer)")
other = connection.copy("other")  # the same SQLite library: two in one process break the locks
with other.cursor() as cursor:
    cursor.execute("PRAGMA busy_timeout=0")
let_in = []


def rival(execute, sql, params, many, context):
    result = execute(sql, params, many, context)
    if connection.in_atomic_block and sql.lstrip()[:6].upper() == "SELECT":
        try:
            with other.cursor() as cursor:
                cursor.execute("INSERT INTO rival VALUES (1)")
            let_in.append(sql)
        except OperationalError as e:
            assert "locked" in str(e), e
    return result


def with_rival(call, *args, **kwargs):
    with connection.execute_wrapper(rival):
        return call(*args, **kwargs)


def in_this_thread(coroutine_function, *args, **kwargs):
    """Run it as an async worker does, with its database work on this thread's connection."""
    from asgiref.sync import async_to_sync

    return async_to_sync(coroutine_function)(*args, **kwargs)


def request(body=None):
    from django.test import RequestFactory

    r = RequestFactory().post("/", data=body or {}, content_type="application/json")
    r.user = type("Staff", (), {"is_staff": True, "is_active": True, "is_authenticated": True})()
    return r


class Steps:
    def claim(self):
        job = new(allow_parallel=False, tags=["t"])
        assert with_rival(backend.claim_job, ["q"], "worker_n_1").id == job.id

    def claim_in_the_idle_transaction(self):
        job = new()

        def tick():
            with backend.idle_transaction():
                backend.has_claimable_ready(["q"])
                return backend.claim_job(["q"], "worker_n_1")

        assert with_rival(tick).id == job.id

    def claim_by_id(self):
        job = new()
        assert with_rival(backend.claim_job_by_id, job.id, "worker_n_1").id == job.id

    def async_claim(self):
        job = new()
        got = with_rival(in_this_thread, DjangoAsyncBackend().aclaim_job, ["q"], str(worker.id))
        assert got.id == job.id

    def async_mark_running(self):
        job = new()
        with_rival(in_this_thread, DjangoAsyncBackend().amark_running, job.id, str(worker.id))
        assert QueuedJob.objects.running().count() == 1

    def async_success(self):
        job = claimed()
        with_rival(in_this_thread, DjangoAsyncBackend().amark_success, job.id, "ok")
        assert JobAll.objects.get(id=job.id).status == "success"

    def async_register(self):
        import uuid

        with_rival(in_this_thread, DjangoAsyncBackend().aregister_worker, uuid.uuid4(), {})
        assert Worker.objects.count() == 2

    def release_of_a_dependent(self):
        parent = new()
        child = new(dependencies=[parent.id])
        got = backend.claim_job(["q"], "worker_n_1")
        assert backend.claim_job(["q"], "worker_n_1") is None
        assert JobBlocked.objects.filter(job_id=child.id).exists()
        with_rival(backend.mark_job_success, got.id, output="done")
        assert JobReady.objects.filter(job_id=child.id).exists()

    def failure_of_a_dependent(self):
        parent = new()
        child = new(dependencies=[parent.id])
        got = backend.claim_job(["q"], "worker_n_1")
        assert backend.claim_job(["q"], "worker_n_1") is None
        with_rival(got.mark_failed, error="boom")
        assert JobAll.objects.get(id=child.id).status == "failed"

    def ready_queue_repair(self):
        job = new()
        JobReady.objects.all().delete()
        assert with_rival(ready.maintain)["restored"] == 1

    def release_back_to_the_queue(self):
        job = claimed()
        assert with_rival(backend.release_job, job.id)
        assert JobReady.objects.count() == 1

    def release_after_processing(self):
        job = claimed()
        with_rival(backend.release_claimed_job, job, "worker_n_1", "success")
        assert JobAll.objects.get(id=job.id).status == "success"

    def legacy_release(self):
        job = claimed()
        with_rival(release_job, worker, job, "success")
        assert JobAll.objects.get(id=job.id).status == "success"

    def mark_running(self):
        job = new()
        with_rival(job.mark_running)
        assert QueuedJob.objects.running().count() == 1

    def bulk_edit(self):
        new()
        assert with_rival(QueuedJob.objects.filter(queue_name="q").update, priority=5) == 1
        assert JobReady.objects.get().priority == 5

    def bulk_final_state(self):
        job = new()
        assert with_rival(QueuedJob.objects.filter(id=job.id).update, status="failed") == 1
        assert JobAll.objects.get(id=job.id).status == "failed"

    def bulk_recovery(self):
        claimed()
        assert with_rival(QueuedJob.objects.all().fail_running, error="gone") == 1

    def cancel(self):
        assert with_rival(backend.cancel_job, new().id)

    def delete(self):
        with_rival(new().delete)
        assert not JobAll.objects.exists()

    def replace_a_named_job(self):
        def named():
            return backend.create_job(
                task_path="t", kwargs={}, queue_name="q", priority=0, scheduled_at=None,
                max_retries=0, retry_backoff=1.0, allow_parallel=True, timeout_seconds=None,
                job_name="one",
            )

        named()
        kept = with_rival(named)
        assert [j.id for j in QueuedJob.objects.all()] == [kept.id]

    def retry_failed(self):
        task = ScheduledTask.objects.create(name="t", task_path="t", cron_expression="* * * * *")
        new(scheduled_task=task).mark_failed(error="boom")
        assert with_rival(backend.retry_failed_jobs) == 1

    def due_task(self):
        due = timezone.now() - timedelta(minutes=5)
        task = ScheduledTask.objects.create(
            name="t", task_path="builtins.dict", cron_expression="* * * * *", queue_name="q",
        )
        ScheduledTask.objects.update(next_run_at=due)
        from sqlery.core.scheduler import Scheduler

        assert len(with_rival(Scheduler(backend).run_due_tasks, ["q"])) == 1

    def legacy_due_task(self):
        due = timezone.now() - timedelta(minutes=5)
        ScheduledTask.objects.create(
            name="t", task_path="builtins.dict", cron_expression="* * * * *", queue_name="q",
        )
        ScheduledTask.objects.update(next_run_at=due)
        assert len(with_rival(TaskExecutor().run_due_tasks)) == 1

    def legacy_worker(self):
        new()
        assert len(with_rival(TaskExecutor().run_queue_workers, once=True)) == 1

    def archive_view(self):
        from sqlery.django_sqlery import api_views

        job = new(scheduled_at=timezone.now() + timedelta(days=1))
        body = json.dumps({"job_ids": [job.id]})
        answer = with_rival(api_views.api_archive_scheduled_jobs, request(body))
        assert answer.status_code == 200, answer.content

    def admin_cancel(self):
        from django.contrib import admin

        from sqlery.django_sqlery.admin import QueuedJobAdmin

        job = new()
        page = QueuedJobAdmin(QueuedJob, admin.site)
        page.message_user = lambda *args, **kwargs: None
        with_rival(page.cancel_queued, request(), QueuedJob.objects.all())
        assert JobAll.objects.get(id=job.id).status == "failed"

    def register_a_worker(self):
        with_rival(backend.update_worker_heartbeat, "worker_n_2", "idle")
        assert Worker.objects.count() == 2

    def store_a_tag_limit(self):
        backend.set_tag_concurrency_limit("t", 1)
        with_rival(backend.set_tag_concurrency_limit, "t", 2)
        assert backend.get_tag_concurrency_limits() == {"t": 2}

    def store_a_result(self):
        backend.set_result_cache("k", "1")
        with_rival(backend.set_result_cache, "k", "2")
        assert backend.get_result_cache("k").output == "2"


def clean():
    global worker
    with connection.cursor() as cursor:
        for table in connection.introspection.table_names():
            if table.startswith("sqlery_") and table != "sqlery_job_all":
                cursor.execute(f"DELETE FROM {table}")
    backend.update_worker_heartbeat("worker_n_1", "idle")
    worker = Worker.objects.get()
    let_in.clear()


results = {}
for name in [n for n in vars(Steps) if not n.startswith("_")]:
    clean()
    try:
        getattr(Steps(), name)()
        assert not let_in, f"written to after this read: {let_in[0]}"
        results[name] = "ok"
    except Exception as e:
        results[name] = f"{type(e).__name__}: {e}"
print(json.dumps(results))
'''


@pytest.mark.parametrize(
    "engine", ["django.db.backends.sqlite3", "sqlery.django_sqlery.libsql_backend"]
)
def test_a_rival_write_after_our_read_does_not_fail_our_write(engine, tmp_path):
    if "libsql" in engine:
        pytest.importorskip("libsql")
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    done = subprocess.run(
        [sys.executable, "-c", SCRIPT, engine, str(tmp_path)],
        env=env, capture_output=True, text=True, timeout=300,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    results = json.loads(done.stdout.splitlines()[-1])
    assert len(results) > 25
    assert {step: said for step, said in results.items() if said != "ok"} == {}


@pytest.mark.django_db(transaction=True)
def test_the_write_lock_costs_no_statement():
    """BEGIN IMMEDIATE takes the place of BEGIN; inside a transaction it is a savepoint."""
    if connection.vendor != "sqlite":
        pytest.skip("only SQLite locks the database for a writer")
    with CaptureQueriesContext(connection) as seen:
        with write_atomic():
            assert connection.in_atomic_block
            with write_atomic(savepoint=False):
                pass
        with transaction.atomic():
            pass
    said = [q["sql"] for q in seen.captured_queries]
    assert said == ["BEGIN IMMEDIATE", "COMMIT", "BEGIN", "COMMIT"]


@pytest.mark.django_db(transaction=True)
def test_an_error_rolls_back_as_in_any_atomic_block():
    with pytest.raises(KeyError), write_atomic():
        TagLock.objects.create(tag="t")
        raise KeyError
    assert not TagLock.objects.exists()
    with write_atomic():
        TagLock.objects.create(tag="t")
        transaction.set_rollback(True)
    assert not TagLock.objects.exists()
