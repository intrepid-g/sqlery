"""#85: the ``started`` registry lists the running jobs, not every job that ever ran (Django)."""

from __future__ import annotations

import pytest

from sqlery.core.worker import JobExecutor
from sqlery.django_sqlery.backend import DjangoBackend
from sqlery.django_sqlery.models import JobAttempt, JobRegistry
from sqlery.django_sqlery.registries import RegistryManager
from tests.test_attempt_fencing_138 import DjangoMode

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def mode():
    return DjangoMode(DjangoBackend())


def _claim(mode):
    job = mode.new_job()
    claimed = mode.backend.claim_job(["default"], "worker_node_1")
    assert claimed.id == job.id
    return claimed


def _started(mode):
    """What each reader of the registry lists."""
    seen = {
        frozenset(j.id for j in mode.backend.get_registry_jobs("started")),
        frozenset(RegistryManager().get_started_jobs().values_list("job_id", flat=True)),
    }
    assert len(seen) == 1
    return set(seen.pop())


def _exits(job_id):
    entries = JobRegistry.objects.filter(job_id=job_id, registry_type="started")
    return list(entries.order_by("id").values_list("exited_at", flat=True))


def test_a_job_is_listed_while_it_runs(mode):
    job = _claim(mode)
    assert _started(mode) == {job.id}
    JobExecutor(backend=mode.backend).execute_job(job)
    assert _started(mode) == set()


def test_the_sweep_closes_the_entry_when_the_attempt_ended(mode):
    done = _claim(mode)
    JobExecutor(backend=mode.backend).execute_job(done)
    running = _claim(mode)

    mode.backend.maintain_ready_queue()

    assert _exits(done.id) == [JobAttempt.objects.get(job_id=done.id).finished_at]
    assert _exits(running.id) == [None]


def test_a_released_job_leaves_and_enters_again(mode):
    job = _claim(mode)
    mode.backend.release_job(job.id)
    assert _started(mode) == set()
    mode.backend.maintain_ready_queue()

    assert mode.backend.claim_job(["default"], "worker_node_1").id == job.id
    assert _started(mode) == {job.id}
    first, second = _exits(job.id)
    assert first is not None and second is None


def test_an_entry_of_a_job_that_was_never_claimed_stays(mode):
    job = mode.new_job()
    mode.backend.add_job_to_registry(job.id, "started")
    mode.backend.maintain_ready_queue()
    assert _started(mode) == {job.id}
