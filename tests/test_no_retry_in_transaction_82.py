"""#82: a call inside an open transaction is not retried alone and its connection stays open."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from django.db import OperationalError, connection, transaction

from sqlery.core.db_resilience import retry_on_db_error

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def locked():
    """A call that fails with a transient error the first time; ``calls`` counts its runs."""
    calls = []

    @retry_on_db_error(backoff_base=0)
    def call():
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("database is locked")
        return "done"

    call.calls = calls
    return call


def test_inside_a_transaction_the_error_goes_to_the_caller(locked):
    with transaction.atomic():
        connection.ensure_connection()
        raw = connection.connection
        with pytest.raises(OperationalError, match="database is locked"):
            locked()
        assert connection.connection is raw and not connection.closed_in_transaction
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert cursor.fetchone()[0] == 1
    assert len(locked.calls) == 1


def test_the_whole_transaction_can_be_tried_again(locked):
    @retry_on_db_error(backoff_base=0)
    def whole():
        with transaction.atomic():
            return locked()

    assert whole() == "done"
    assert len(locked.calls) == 2


def test_without_autocommit_there_may_be_work_to_lose(locked):
    connection.ensure_connection()
    connection.set_autocommit(False)
    try:
        with pytest.raises(OperationalError):
            locked()
        assert connection.connection is not None
    finally:
        connection.rollback()
        connection.set_autocommit(True)


def test_outside_a_transaction_the_call_is_retried(locked):
    assert locked() == "done"
    assert len(locked.calls) == 2


CONFLICT = """
import sys
from pathlib import Path

import django
from django.conf import settings

engine, folder = sys.argv[1:]
settings.configure(
    DATABASES={"default": {"ENGINE": engine, "NAME": folder + "/q.db", "OPTIONS": {"timeout": 1}}},
    INSTALLED_APPS=["sqlery.django_sqlery"], USE_TZ=True, BASE_DIR=Path(folder), DJANGO_SQL_JOBS={},
)
django.setup()
from django.core.management import call_command
from django.db import OperationalError, connection, transaction

from sqlery.compat import get_backend
from sqlery.django_sqlery.models import Worker

call_command("migrate", verbosity=0)
backend = get_backend()
backend.update_worker_heartbeat("worker_n_1", "idle")
other = connection.copy("other")


def tick(conflict):
    with backend.idle_transaction():
        connection.cursor().execute("COMMIT")
        connection.cursor().execute("BEGIN")  # as a transaction that has only read so far
        list(Worker.objects.all())
        if conflict:
            with other.cursor() as cursor:
                cursor.execute("UPDATE sqlery_worker SET jobs_processed = 1")
        backend.update_worker_heartbeat("worker_n_1", "busy")


try:
    tick(conflict=True)
except OperationalError as e:
    print("FAILED", e)
tick(conflict=False)
print("STATUS", Worker.objects.get().status)
"""


@pytest.mark.parametrize(
    "engine", ["django.db.backends.sqlite3", "sqlery.django_sqlery.libsql_backend"]
)
def test_a_write_conflict_fails_the_transaction_not_the_process(engine, tmp_path):
    if "libsql" in engine:
        pytest.importorskip("libsql")
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    done = subprocess.run(
        [sys.executable, "-c", CONFLICT, engine, str(tmp_path)],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert "FAILED database is locked" in done.stdout
    assert "STATUS busy" in done.stdout


@pytest.mark.postgres
@pytest.mark.skipif(
    not os.environ.get("SQLERY_TEST_PG_URL"), reason="SQLERY_TEST_PG_URL not set"
)
def test_a_serialization_conflict_fails_the_transaction_on_postgres():
    from sqlery.compat import get_backend
    from sqlery.django_sqlery.models import Worker

    backend = get_backend()
    backend.update_worker_heartbeat("worker_n_1", "idle")
    other = connection.copy("other")
    try:
        with pytest.raises(OperationalError, match="could not serialize access"):
            with transaction.atomic():
                connection.cursor().execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                list(Worker.objects.all())
                with other.cursor() as cursor:
                    cursor.execute("UPDATE sqlery_worker SET jobs_processed = 1")
                backend.update_worker_heartbeat("worker_n_1", "busy")
    finally:
        other.close()
    backend.update_worker_heartbeat("worker_n_1", "busy")
    assert Worker.objects.get().status == "busy"
