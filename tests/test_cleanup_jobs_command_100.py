"""``manage.py cleanup_jobs`` (#100): every subcommand and option of docs/MANAGEMENT_COMMANDS.md,
on real rows. ``--dry-run`` deletes nothing, and a job that has not finished is never deleted.
"""

import os
import subprocess
import sys
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.db import connection

from sqlery.django_sqlery import timezone
from sqlery.django_sqlery.models import JobAll, JobHistory, JobRegistry, QueuedJob

pytestmark = pytest.mark.django_db

RETENTION = {
    "JOB_RETENTION": {"success_max_age_days": 7, "failed_max_age_days": 30},
    "REGISTRY_RETENTION": {"finished": 7, "failed": 30, "started": 1},
}


def add_job(name, status, days):
    """A job that finished (or, if it has not, was created) ``days`` ago."""
    when = timezone.now() - timedelta(days=days)
    job = QueuedJob.objects.create(task_path="os.getpid", job_name=name, status=status)
    QueuedJob.objects.filter(id=job.id).update(created_at=when)
    JobHistory.objects.filter(id=job.id).update(created_at=when, finished_at=when)
    return job.id


def add_entry(registry_type, days, job_id=0, exited=False):
    entry = JobRegistry.objects.create(
        job_id=job_id, registry_type=registry_type, exited_at=timezone.now() if exited else None
    )
    JobRegistry.objects.filter(id=entry.id).update(entered_at=timezone.now() - timedelta(days=days))
    return entry.id


@pytest.fixture(autouse=True)
def rows(settings):
    settings.DJANGO_SQL_JOBS = {**getattr(settings, "DJANGO_SQL_JOBS", {}), **RETENTION}
    for name, status, days in (
        ("success-5", "success", 5),
        ("success-10", "success", 10),
        ("success-40", "success", 40),
        ("failed-10", "failed", 10),
        ("failed-40", "failed", 40),
        ("failed-100", "failed", 100),
        ("queued-900", "queued", 900),
        ("running-900", "running", 900),
    ):
        add_job(name, status, days)


UNFINISHED = {"queued-900", "running-900"}
FINISHED = {"success-5", "success-10", "success-40", "failed-10", "failed-40", "failed-100"}


def cleanup(*args):
    out = StringIO()
    call_command("cleanup_jobs", *args, stdout=out, no_color=True)
    return out.getvalue()


def names():
    return set(JobAll.objects.values_list("job_name", flat=True))


@pytest.mark.parametrize(
    ("args", "deleted", "says"),
    [
        (
            ["jobs", "--days", "30"],
            {"success-40", "failed-40", "failed-100"},
            "3 jobs older than 30 days",
        ),
        (
            ["jobs", "--status", "success", "--days", "7"],
            {"success-10", "success-40"},
            "2 success jobs older than 7 days",
        ),
        (
            ["jobs", "--status", "failed", "--days", "90"],
            {"failed-100"},
            "1 failed jobs older than 90 days",
        ),
        (["jobs", "--days", "0"], FINISHED, "6 jobs older than 0 days"),
        (
            ["jobs", "--count", "3"],
            {"success-40", "failed-40", "failed-100"},
            "3 jobs (kept 3 most recent)",
        ),
        (
            ["jobs", "--status", "success", "--count", "1"],
            {"success-10", "success-40"},
            "2 success jobs (kept 1 most recent)",
        ),
        (["jobs", "--count", "0"], FINISHED, "6 jobs (kept 0 most recent)"),
        (["jobs", "--status", "running", "--days", "0"], set(), "No jobs to clean up"),
        (["jobs", "--status", "running", "--count", "0"], set(), "No jobs to clean up"),
        (["jobs", "--count", "10000"], set(), "No jobs to clean up"),
        (
            ["auto"],
            {"success-10", "success-40", "failed-40", "failed-100"},
            "2 success jobs older than 7 days",
        ),
    ],
)
def test_jobs(args, deleted, says):
    before = names()
    assert before == FINISHED | UNFINISHED
    preview = cleanup(*args, "--dry-run")
    assert names() == before
    assert "DRY RUN" in preview and says in preview
    assert "Deleted" not in preview
    done = cleanup(*args)
    assert names() == before - deleted
    assert says in done and "Would delete" not in done


def test_auto_applies_count_and_per_job_ttl(settings):
    settings.DJANGO_SQL_JOBS = {
        **settings.DJANGO_SQL_JOBS,
        "JOB_RETENTION": {"success_max_count": 1},
    }
    JobHistory.objects.filter(job_name="failed-10").update(failure_ttl=60)
    preview = cleanup("auto", "--dry-run")
    assert names() == FINISHED | UNFINISHED
    for out, verb in ((preview, "Would delete"), (cleanup("auto"), "Deleted")):
        assert f"{verb} 2 success jobs (kept 1 most recent)" in out
        assert f"{verb} 1 jobs past their own result_ttl or failure_ttl" in out
    assert names() == {"success-5", "failed-40", "failed-100"} | UNFINISHED


def test_auto_with_nothing_to_do(settings):
    JobHistory.objects.all().delete()
    assert "No cleanup needed" in cleanup("auto")


def test_registries():
    running = QueuedJob.objects.get(status="running").id
    kept = {
        add_entry("finished", 5),
        add_entry("failed", 20),
        add_entry("started", 900, job_id=running),  # it is still running
    }
    old = {
        add_entry("finished", 10),
        add_entry("failed", 40),
        add_entry("started", 2),
        add_entry("started", 900, job_id=running, exited=True),
    }

    def entries():
        return set(JobRegistry.objects.values_list("id", flat=True))

    preview = cleanup("registries", "--dry-run")
    assert entries() == kept | old
    for out, verb in ((preview, "Would delete"), (cleanup("registries"), "Deleted")):
        assert f"{verb} 1 finished registry entries" in out
        assert f"{verb} 1 failed registry entries" in out  # 30 days in the settings, not 7
        assert f"{verb} 2 started registry entries" in out
    assert entries() == kept
    assert names() == FINISHED | UNFINISHED
    assert "No registry entries" in cleanup("registries")


def test_registries_by_type_and_age():
    for registry_type in ("finished", "failed"):
        for days in (10, 70):
            add_entry(registry_type, days)

    def left():
        return set(JobRegistry.objects.values_list("registry_type", flat=True)), (
            JobRegistry.objects.count()
        )

    cleanup("registries", "--registry-type", "failed", "--days", "60", "--dry-run")
    assert left()[1] == 4
    cleanup("registries", "--registry-type", "failed", "--days", "60")
    assert left() == ({"finished", "failed"}, 3)
    cleanup("registries", "--registry-type", "finished")
    assert left() == ({"failed"}, 1)
    cleanup("registries", "--days", "5")
    assert left()[1] == 0


def test_stats():
    add_entry("finished", 1)
    add_entry("finished", 2)
    out = cleanup("stats")
    for line in (
        "success: 3",
        "failed: 3",
        "queued: 1",
        "running: 1",
        "Total: 8",
        "finished: 2",
        "Total: 2",
    ):
        assert line in out
    assert ("Table sizes" in out) == (connection.vendor == "postgresql")


@pytest.mark.django_db(transaction=True)
def test_vacuum():
    if connection.vendor == "postgresql":
        assert "vacuumed successfully" in cleanup("vacuum")
    else:
        with pytest.raises(CommandError, match="only supported on PostgreSQL"):
            cleanup("vacuum")
    assert names() == FINISHED | UNFINISHED


@pytest.mark.parametrize(
    "args",
    [
        ["jobs"],
        ["jobs", "--days", "1", "--count", "1"],
        ["jobs", "--days", "-1"],
        ["jobs", "--count", "-1"],
        ["registries", "--days", "-1"],
        ["registries", "--registry-type", "nope"],
        ["nope"],
    ],
)
def test_wrong_use_is_an_error_and_deletes_nothing(args):
    with pytest.raises(CommandError):
        cleanup(*args)
    assert names() == FINISHED | UNFINISHED


@pytest.mark.parametrize("app", ["sqlery.django_sqlery", "sqlery"])
def test_django_finds_and_loads_every_command(app):
    """With the documented app, and with a bare ``sqlery``, where Django looks in
    ``sqlery/management``."""
    code = f"""
import django
from django.conf import settings
settings.configure(INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth", {app!r}])
django.setup()
from django.core.management import get_commands, load_command_class
for name, owner in get_commands().items():
    if owner == {app!r}:
        load_command_class(owner, name)
        print(name)
"""
    env = {**os.environ, "SQLERY_DASHBOARD_API_KEY": "k"}
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )
    assert out.returncode == 0, out.stderr[-1500:]
    assert {"cleanup_jobs", "daemon", "workers", "run_jobs"} <= set(out.stdout.split())
