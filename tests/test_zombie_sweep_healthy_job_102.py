"""#102: the zombie sweep leaves a job alone whose worker has not beaten since it claimed it.

A claim does not write the worker row, so until the next beat the row still names the job that
the worker ran before.
"""

import os
import socket

from sqlery.core.daemon import DaemonManager
from tests.test_ready_queue_139 import mode  # noqa: F401


def _claim(m, worker):
    m.new_job(queue_name="zombies")
    return m.backend.claim_job(["zombies"], worker)


def _sweep(m):
    return DaemonManager._fail_zombie_running_jobs(m.backend, queue_names=["zombies"])


def test_a_job_just_claimed_is_not_failed_for_the_one_before_it(mode):  # noqa: F811
    m = mode
    worker = f"worker_{socket.gethostname()}_{os.getpid()}"
    m.backend.update_worker_heartbeat(worker, "busy", current_job_id=1_000_001)
    job = _claim(m, worker)

    assert _sweep(m) == 0  # the row still names the job before

    m.backend.update_worker_heartbeat(worker, "busy", current_job_id=job.id)
    assert _sweep(m) == 0

    m.backend.update_worker_heartbeat(worker, "busy", current_job_id=1_000_002)
    assert _sweep(m) == 1  # a beat after the claim that names another job: it moved on
