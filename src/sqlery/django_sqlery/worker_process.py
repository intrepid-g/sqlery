"""Individual worker subprocess that processes jobs from the queue."""

import logging
import os
import signal
import sys
import time
import traceback

import django

# Setup Django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")
django.setup()

# Old: from django.utils import timezone  (naive with USE_TZ=False, #88)
from sqlery.django_sqlery import timezone

from sqlery.core.worker import TaskExecutor
from sqlery.core.claiming import claim_next_job_with_queue_priority, release_job
from sqlery.core.utils import storable_result
from sqlery.compat import get_backend
from sqlery.contract import worker as worker_contract
from .worker_registry import register_worker, unregister_worker, update_heartbeat
from .settings import get_setting
from .deadlines import write_deadline, clear_deadline

logger = logging.getLogger(__name__)

# Global flag for shutdown
shutdown_requested = False


def signal_handler(signum, frame):
    """Handle shutdown signals gracefully."""
    global shutdown_requested
    shutdown_requested = True
    # print(f"Worker {os.getpid()}: Shutdown signal received, finishing current job...")
    logger.info(f"Worker {os.getpid()}: Shutdown signal received, finishing current job...")


def run_worker():
    """Main worker loop.

    1. Register worker in database
    2. Enter main loop:
       - Send heartbeat
       - Claim next job atomically
       - If job found: execute it
       - If no job: sleep briefly
       - Check for shutdown signal
    3. Unregister on exit
    """
    # Setup signal handlers
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Register this worker
    worker = register_worker()
    # print(f"Worker {worker.id.hex[:8]} started (PID: {os.getpid()})")
    logger.info(f"Worker {worker.id.hex[:8]} started (PID: {os.getpid()})")

    executor = TaskExecutor()
    heartbeat_interval = get_setting("WORKER_HEARTBEAT_INTERVAL", 5)
    last_heartbeat = time.time()

    # Resolve backend + queues once for the lifetime of this worker loop
    # (Phase 04-01: fix arity bug — claim_next_job_with_queue_priority requires
    # `(worker, backend, queues)` per src/sqlery/core/claiming.py:178).
    backend = get_backend()
    queues = get_setting("WORKER_QUEUES", ["default"])

    try:
        while not shutdown_requested:
            # Send heartbeat if interval elapsed
            # Old: time.time() - last_heartbeat >= heartbeat_interval  (clause WRK-2)
            if worker_contract.beat_owed(time.time() - last_heartbeat, heartbeat_interval):
                update_heartbeat(worker)
                last_heartbeat = time.time()
                worker.refresh_from_db(fields=["paused_until"])  # WRK-6: per heartbeat

            # Try to claim a job (not while paused, WRK-6)
            if not worker_contract.may_claim(worker.paused_until, timezone.now()):
                time.sleep(1)
                continue
            # Old: claimed outside a transaction, so another worker could take a serial queue
            # between the look at its lock and the claim (#85).
            with backend.idle_transaction():
                job = claim_next_job_with_queue_priority(worker, backend, queues)

            if job:
                # Execute the job
                # print(f"Worker {worker.id.hex[:8]}: Processing job {job.id} [{job.task_path}]")
                logger.info(f"Worker {worker.id.hex[:8]}: Processing job {job.id} [{job.task_path}]")

                # Write deadline file so daemon can enforce timeout externally
                worker_id_str = str(worker.id)
                write_deadline(worker_id_str, job)

                try:
                    result = executor.execute_job(job)

                    # Mark as success
                    release_job(
                        worker,
                        job,
                        status="success",
                        output=storable_result(str(result)) if result else ""
                    )

                    # print(f"Worker {worker.id.hex[:8]}: Job {job.id} completed successfully")
                    logger.info(f"Worker {worker.id.hex[:8]}: Job {job.id} completed successfully")

                except Exception as e:
                    # import traceback  # moved to top-level
                    error_msg = str(e)
                    error_traceback = traceback.format_exc()

                    # Mark as failed
                    release_job(
                        worker,
                        job,
                        status="failed",
                        error=error_msg,
                        traceback=error_traceback
                    )

                    # print(f"Worker {worker.id.hex[:8]}: Job {job.id} failed: {error_msg}")
                    logger.error(f"Worker {worker.id.hex[:8]}: Job {job.id} failed: {error_msg}")

                finally:
                    # Clear deadline file — job is done (success or failure)
                    clear_deadline(worker_id_str)

                # Update heartbeat after job completes
                update_heartbeat(worker)
                last_heartbeat = time.time()

            else:
                # No jobs available - sleep briefly
                time.sleep(1)

    finally:
        # Cleanup on exit
        # print(f"Worker {worker.id.hex[:8]}: Shutting down...")
        logger.info(f"Worker {worker.id.hex[:8]}: Shutting down...")
        unregister_worker(worker)


if __name__ == "__main__":
    run_worker()
