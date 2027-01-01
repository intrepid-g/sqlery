"""#85: a job without a name shows its id, not the text of its composite primary key."""

from __future__ import annotations

import pytest

from sqlery.compat.rq.job import Dependency
from sqlery.compat.rq.job import Job as RQJob
from sqlery.core.execution import RQCompatJob
from sqlery.core.scheduler_tasks import _RQCompatJob
from tests.test_attempt_fencing_138 import mode  # noqa: F401


@pytest.mark.parametrize("name", [None, "report-7"])
def test_a_callback_sees_the_name_or_the_id(mode, name):  # noqa: F811
    job = mode.new_job(job_name=name)
    live = mode.job(job.id)
    mode.backend.mark_job_failed(job.id, error="x")
    finished = mode.job(job.id)
    for row in (job, live, finished):
        for wrapper in (RQCompatJob, _RQCompatJob):
            assert wrapper(row).id == (name or str(job.id))


def test_the_rq_layer_uses_the_id(mode):  # noqa: F811
    job = mode.new_job()
    assert Dependency([job]).dependencies_ids == [str(job.id)]
    assert RQJob(mode.job(job.id)).pk == job.id


@pytest.mark.django_db(transaction=True)
def test_the_scheduler_layer_uses_the_id():
    from sqlery.compat.scheduler import JobModel, _RQJobCompat
    from sqlery.django_sqlery.models import QueuedJob

    job = QueuedJob.objects.create(task_path="operator.add")
    assert (JobModel(job).id, JobModel(job).name) == (job.id, str(job.id))
    assert _RQJobCompat(job).id == str(job.id)
