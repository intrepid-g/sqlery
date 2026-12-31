"""#85: the legacy pool's worker (``worker_process.py``) runs a serial queue one job at a time.

It claimed outside a transaction, so on SQLite another worker could take the queue between its
look at the queue's lock and its claim. The other claimers claim inside one transaction, where
SQLite lets no other writer in between.
"""

import os
import subprocess
import sys

SCRIPT = """
import subprocess, sys
from pathlib import Path

import django
from django.conf import settings

folder, script = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None
settings.configure(
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": folder + "/q.db"}},
    INSTALLED_APPS=["sqlery.django_sqlery"], USE_TZ=True, BASE_DIR=Path(folder),
    DJANGO_SQL_JOBS={"TRIGGER_MODE": "disabled", "SQLITE_BUSY_TIMEOUT_MS": 100},
)
django.setup()
from django.core.management import call_command

from sqlery.compat import get_backend
from sqlery.django_sqlery import worker_process
from sqlery.django_sqlery.models import QueuedJob

backend = get_backend()

def new(priority=0):
    QueuedJob.objects.create(
        task_path="t", queue_name="default", allow_parallel=False, priority=priority
    )


if script is None:  # the rival worker, a process of its own, takes a job that just came in
    new(priority=9)
    print("RIVAL", backend.claim_job(["default"], "trigger-rival"))
    sys.exit()

call_command("migrate", verbosity=0)
new()
real, rival = type(backend).queue_lock_holders, []


def look(self, *args, **kwargs):
    holders = real(self, *args, **kwargs)
    if not rival:
        rival.append(subprocess.run(
            [sys.executable, "-c", script, folder], capture_output=True, text=True, timeout=30
        ))
    return holders


def execute(self, job):
    print("RUNNING", QueuedJob.objects.running().count())
    worker_process.shutdown_requested = True


type(backend).queue_lock_holders = look
worker_process.TaskExecutor.execute_job = execute
worker_process.run_worker()
said = rival[0].stdout + rival[0].stderr
assert "RIVAL" in said or "database is locked" in said, said
"""


def test_a_rival_claim_during_the_check_does_not_make_two_jobs_run(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    done = subprocess.run(
        [sys.executable, "-c", SCRIPT, str(tmp_path), SCRIPT],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert "RUNNING 1" in done.stdout, done.stdout
