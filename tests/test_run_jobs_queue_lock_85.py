"""#85: two run_jobs processes on PostgreSQL do not run two jobs of a serial queue at once."""

from __future__ import annotations

import threading

import pytest
from django.db import connection, connections, transaction

from sqlery.core.claiming import QUEUE_LOCK_PREFIX
from sqlery.django_sqlery.models import QueuedJob, TagLock
from sqlery.executor import TaskExecutor

pytestmark = pytest.mark.django_db(transaction=True)

WAYS = {
    "run_queue_workers": lambda job: TaskExecutor().run_queue_workers("serial", once=True),
    "process_one_job": lambda job: TaskExecutor().process_one_job("serial"),
    "execute_job": lambda job: TaskExecutor().execute_job(job),
}
every_way = pytest.mark.parametrize("way", WAYS.values(), ids=WAYS)


def _job(**kw):
    return QueuedJob.objects.create(
        task_path="operator.add", kwargs={"_args": [1, 2]}, queue_name="serial", **kw
    )


def _in_another_process(way, job):
    """Run ``way`` on a connection of its own while this thread's transaction is open."""
    errors = []

    def run():
        try:
            way(job)
        except Exception as e:
            errors.append(e)
        finally:
            connections.close_all()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=60)
    assert not thread.is_alive() and errors == []


@every_way
@pytest.mark.parametrize("allow_parallel", [False, True], ids=["serial", "parallel"])
def test_a_claim_in_progress_blocks_a_serial_job(way, allow_parallel):
    if connection.vendor != "postgresql":
        pytest.skip("SQLite has one writer at a time")
    # The queue's lock row exists already: only its very first INSERT waits for another claim.
    TagLock.objects.create(tag=QUEUE_LOCK_PREFIX + "serial")
    first = _job(priority=1, allow_parallel=allow_parallel)
    second = _job(allow_parallel=allow_parallel)

    with transaction.atomic():  # process 1 has chosen the first job and not committed yet
        claimed = TaskExecutor().get_queued_jobs("serial", limit=1).first()
        assert claimed.id == first.id and TaskExecutor()._may_claim(claimed)
        claimed.mark_running()
        _in_another_process(way, second)

    waits = QueuedJob.objects.waiting().filter(id=second.id).exists()
    assert waits is not allow_parallel


@every_way
def test_a_free_serial_queue_is_claimed(way):
    way(_job(allow_parallel=False))
    assert not QueuedJob.objects.filter(queue_name="serial").exists()  # it has finished
