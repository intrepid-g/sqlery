"""Django-coupled TaskExecutor implementation.

Internal module. Moved here on 2026-05-13 from sqlery.django_sqlery.executor
as part of phase 01-core-unification. Public callers should import
`TaskExecutor` from `sqlery.core.worker` (which lazily re-exports this class
when Django is installed) — NOT from this private module directly.
"""

import logging
import os
import re
import signal
import subprocess
import sys
import time
import traceback as tb
from datetime import timedelta

from django.db.models import Q
# Old: from django.utils import timezone  (naive with USE_TZ=False, #88)
from sqlery.django_sqlery import timezone

from sqlery.core.execution import (
    RQCompatJob,
    invoke_task,
    run_failure_callback,
    run_success_callback,
)
from sqlery.core.attempts import AttemptHandle
from sqlery.core.crash import recover_crashed
from sqlery.core.result import serialize_result
from sqlery.core.retry import (
    pending_reason,
    policy_allows_retry,
    retry_budget_left,
    retry_countdown,
    shape_retry_delay,
)
from sqlery.contract.zombie_sweep import pid_probe_applies
from sqlery.core.claiming import QUEUE_LOCK_PREFIX, get_node_id
from sqlery.core.ready import SLOTS
from sqlery.core.signals import task_retry
from sqlery.core.utils import describe_task_args

# Use the canonical ContextVar from sqlery.core.worker so context sharing
# across the standalone + Django code paths uses ONE instance.
from sqlery.core.worker import _current_job_var  # noqa: F401

from .db_compat import atomic_claim_job_queryset, write_atomic
from .models import JobAll, JobAttempt, JobReady, QueuedJob, ScheduledTask, Worker
from .settings import get_setting
from .subprocess_executor import get_manage_py_path, run_jobs_extra_args
from .subprocess_slots import claim_slot
from .utils import calculate_next_run, import_task

logger = logging.getLogger(__name__)


def _claimer_process_is_gone(pid: int) -> bool:
    """True only when PID is provably dead. Uncertainty always answers False.

    Deliberately NOT deadlines._pid_is_sqlery_worker: that helper reads
    /proc/<pid>/cmdline and requires the string "sqlery" in it, but a live
    claimer's cmdline is "python manage.py run_jobs" — it would be reported dead
    while it is actively executing the job, and we would reap a live job.
    Only ProcessLookupError is proof of death. A recycled PID therefore reads as
    alive (false negative), which merely defers the row to the time threshold —
    the safe direction.
    """
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False  # exists, owned by another user
    except OSError:
        return False
    return False


# Moved to sqlery.core.execution so every executor shares it; alias kept for BC.
_RQCompatJob = RQCompatJob


class TaskExecutor:
    """Executes scheduled tasks and processes queued jobs."""

    # ===== Scheduled Task Methods =====

    def get_due_tasks(self):
        """Get all enabled scheduled tasks that are due to run.

        Returns:
            QuerySet: Tasks where next_run_at <= now
        """
        now = timezone.now()
        return ScheduledTask.objects.filter(enabled=True, next_run_at__lte=now)

    def run_due_tasks(self):
        """Find due scheduled tasks and enqueue jobs for them with atomic claiming.

        Uses SELECT ... FOR UPDATE SKIP LOCKED to atomically claim scheduled tasks,
        preventing duplicate enqueueing across multiple scheduler instances.

        Returns:
            list: QueuedJob instances created
        """
        now = timezone.now()
        jobs = []

        # Get all due tasks - we'll claim them atomically one by one
        due_task_ids = list(
            ScheduledTask.objects.filter(
                enabled=True, next_run_at__lte=now
            ).values_list('id', flat=True)
        )

        logger.info(f"Found {len(due_task_ids)} due scheduled tasks")

        # Process each task atomically to prevent duplicate enqueueing
        for task_id in due_task_ids:
            with write_atomic():
                # Atomically claim the task using SELECT FOR UPDATE SKIP LOCKED
                try:
                    task = atomic_claim_job_queryset(
                        ScheduledTask.objects.filter(
                            id=task_id,
                            enabled=True,
                            next_run_at__lte=now
                        )
                    ).get()
                except ScheduledTask.DoesNotExist:
                    # Task was claimed by another scheduler or no longer due
                    continue

                # Within the same transaction, check and create job
                job = self._enqueue_for_scheduled_task(task)
                if job:
                    jobs.append(job)

        return jobs

    def _enqueue_for_scheduled_task(self, task):
        """Enqueue a job for a scheduled task.

        Args:
            task: ScheduledTask instance

        Returns:
            QueuedJob: The created job, or None if already queued
        """
        # Check repeat limit for interval tasks
        if task.schedule_type == "interval" and task.repeat is not None:
            total_enqueued = task.all_jobs.count()  # live and finished
            if total_enqueued >= task.repeat:
                logger.info(
                    f"Scheduled task '{task.name}' reached repeat limit ({task.repeat}), disabling"
                )
                task.enabled = False
                task.next_run_at = None
                task.save(update_fields=["enabled", "next_run_at"])
                return None

        # Check if already queued
        existing_queued = QueuedJob.objects.filter(
            scheduled_task=task, status__in=["queued", "running"]
        ).exists()

        if existing_queued:
            logger.info(
                f"Scheduled task '{task.name}' already has queued/running job, skipping"
            )
            return None

        # Create queued job with task_kwargs
        # job = QueuedJob.objects.create(
        #     task_path=task.task_path,
        #     queue_name=task.queue_name,
        #     priority=task.priority,
        #     scheduled_task=task,
        # )
        job = QueuedJob.objects.create(
            task_path=task.task_path,
            kwargs=task.get_kwargs_dict(),
            queue_name=task.queue_name,
            priority=task.priority,
            scheduled_task=task,
        )

        # Update next run time based on schedule type
        with write_atomic():
            task.refresh_from_db()
            update_fields = ["next_run_at"]

            # task.next_run_at = calculate_next_run(
            #     task.cron_expression, base_time=timezone.now()
            # )
            if task.schedule_type == "cron":
                task.next_run_at = calculate_next_run(
                    task.cron_expression, base_time=timezone.now()
                )
            elif task.schedule_type == "interval":
                # from datetime import timedelta  # moved to top-level
                task.next_run_at = timezone.now() + timedelta(
                    seconds=task.get_interval_seconds()
                )
            elif task.schedule_type == "once":
                task.enabled = False
                task.next_run_at = None
                update_fields.append("enabled")

            task.save(update_fields=update_fields)

        logger.info(
            f"Enqueued job for scheduled task '{task.name}' in queue '{task.queue_name}'"
        )
        return job

    # ===== Queue Processing Methods =====

    def get_queued_jobs(self, queue_name=None, limit=None):
        """Get queued jobs ready for execution with atomic row locking.

        Uses SELECT ... FOR UPDATE SKIP LOCKED to atomically claim jobs,
        preventing duplicate execution across multiple workers.

        Args:
            queue_name (str, optional): Filter by queue name
            limit (int, optional): Maximum number of jobs to return

        Returns:
            QuerySet: Queued jobs ordered by priority and creation time,
                     locked for update by this transaction

        Note:
            Requires Postgres for SKIP LOCKED support. On other databases,
            falls back to SELECT FOR UPDATE which may block instead of skip.
        """
        # from django.db.models import Q  # moved to top-level

        now = timezone.now()

        # Filter: status=queued AND (scheduled_at is NULL OR scheduled_at <= now)
        # Use database-appropriate locking for atomic job claiming
        # Only jobs in the ready queue (#139): a job waiting on dependencies is in the
        # blocked set instead and is picked up again once its dependencies are done.
        in_ready = JobReady.objects.filter(slot__in=SLOTS).filter(
            Q(scheduled_at__isnull=True) | Q(scheduled_at__lte=now)
        )
        if queue_name:
            in_ready = in_ready.filter(queue_name=queue_name)
        queryset = atomic_claim_job_queryset(QueuedJob.objects).waiting().filter(
            id__in=in_ready.values("job_id")
        ).order_by(
            "-priority", "created_at"
        )

        if queue_name:
            queryset = queryset.filter(queue_name=queue_name)

        if limit:
            queryset = queryset[:limit]

        return queryset

    def _has_more_queued_jobs(self, queue_name=None):
        """Non-locking existence probe for ready-to-run jobs.

        ``get_queued_jobs`` applies ``SELECT ... FOR UPDATE SKIP LOCKED`` for
        atomic claiming; calling ``.exists()`` on it outside a transaction
        raises ``TransactionManagementError`` on PostgreSQL. The "are there more
        jobs?" check needs no row lock, so it runs a plain query instead.
        """
        now = timezone.now()
        queryset = JobReady.objects.filter(slot__in=SLOTS).filter(
            Q(scheduled_at__isnull=True) | Q(scheduled_at__lte=now)
        )
        if queue_name:
            queryset = queryset.filter(queue_name=queue_name)
        return queryset.exists()

    def can_execute_job(self, job):
        """Check if job can be executed based on queue-level concurrency control.

        If job.allow_parallel is False, checks if another job in the same queue
        is currently running. This prevents concurrent execution within a queue
        while allowing parallel execution across different queues.

        Args:
            job: QueuedJob instance

        Returns:
            bool: True if job can execute
        """
        # If parallel execution allowed for this job, always allow
        if job.allow_parallel:
            return True

        # Old: any running job in the queue blocked, a dead holder too (#35); only a live
        # holder blocks now (clause QL-2).
        from sqlery.compat import get_backend
        from sqlery.core.claiming import queue_locked

        backend = get_backend()
        return not queue_locked(
            job, lambda q: backend.queue_lock_holders(q, exclude_job_id=job.id)
        )

    def _may_claim(self, job):
        """``can_execute_job`` for a caller that claims the job in the same transaction (#85).

        For a serial job it first takes its queue's lock, as every other claim does: on
        PostgreSQL two processes would else both find the queue free and run a job each.
        False also if another process holds that lock, that is, is claiming from the queue.
        """
        from sqlery.compat import get_backend

        if not job.allow_parallel:
            if get_backend().acquire_tag_locks([QUEUE_LOCK_PREFIX + job.queue_name]) is False:
                return False
        return self.can_execute_job(job)

    def execute_job(self, job):
        """Execute a single queued job.

        Args:
            job: QueuedJob instance

        Returns:
            QueuedJob: The updated job instance
        """
        # Refresh job state from database
        job.refresh_from_db()

        # Skip if already running (claimed by atomic transaction in run_queue_workers)
        if job.status == "running":
            logger.info(f"Job {job.id} already marked as running, proceeding with execution")
        else:
            # Check concurrency (for direct execute_job calls outside run_queue_workers)
            # Old: check and mark_running() each in a transaction of its own (#85)
            with write_atomic():
                if not self._may_claim(job):
                    logger.info(
                        f"Job {job.id} ({job.task_path}) already running elsewhere, skipping"
                    )
                    return job

                # Mark as running (for non-atomic direct calls)
                job.mark_running()

        try:
            # Set up timeout if specified
            if job.timeout_seconds:
                # import signal  # moved to top-level

                def timeout_handler(signum, frame):
                    raise TimeoutError(
                        f"Job {job.id} exceeded timeout of {job.timeout_seconds} seconds"
                    )

                # Set signal handler and alarm
                signal.signal(signal.SIGALRM, timeout_handler)
                signal.alarm(job.timeout_seconds)
                logger.info(f"Job {job.id} timeout set to {job.timeout_seconds} seconds")

            try:
                # Import task function
                task_func = import_task(job.task_path)

                # Execute with kwargs
                kwargs = job.kwargs if isinstance(job.kwargs, dict) else {}
                logger.info(
                    f"Executing job {job.id}: {job.task_path} with {describe_task_args((), kwargs)}"
                )
                _token = _current_job_var.set(job)
                try:
                    result = invoke_task(task_func, job, (), kwargs)
                    # Old: a returned coroutine was run here; invoke_task does it now (#80)
                finally:
                    _current_job_var.reset(_token)

                # Mark success
                job.mark_success(output=serialize_result(result))
                logger.info(f"Job {job.id} completed successfully")

                run_success_callback(job, result)
            finally:
                # Cancel alarm if it was set
                if job.timeout_seconds:
                    signal.alarm(0)

            # Update scheduled task last_run_at if applicable
            if job.scheduled_task:
                job.scheduled_task.last_run_at = job.started_at
                job.scheduled_task.save(update_fields=["last_run_at"])

        except Exception as e:
            # Mark failed with termination reason
            error_msg = str(e)
            error_traceback = tb.format_exc()

            # Determine termination reason based on exception type
            if isinstance(e, TimeoutError):
                termination_reason = f"timeout_{job.timeout_seconds}s"
                human_error = f"Job timed out after {job.timeout_seconds} seconds (SIGALRM)"
            else:
                termination_reason = "exception"
                human_error = error_msg

            # Decide BEFORE failing: a job that will be retried carries the retry_pending marker
            # so a crash before the retry exists is recoverable (recover_lost_retries).
            will_retry = retry_budget_left(job) and policy_allows_retry(job, e)
            job.mark_failed(
                error=human_error,
                traceback=error_traceback,
                termination_reason=(
                    pending_reason(termination_reason) if will_retry else termination_reason
                ),
            )
            logger.error(f"Job {job.id} failed: {human_error}")

            run_failure_callback(job, exc=e)

            # Check if job should be retried
            if will_retry:
                retry_job = self._retry_job(job, exc=e)
                logger.info(
                    f"Job {job.id} will be retried as job {retry_job.id} "
                    f"(attempt {retry_job.retry_count + 1}/{retry_job.max_retries + 1})"
                )

        return job

    def _retry_job(self, failed_job, exc=None):
        """Create a retry job for a failed job.

        Args:
            failed_job: The failed QueuedJob instance
            exc: The exception that failed it (drives Retry(countdown=) / task policy)

        Returns:
            QueuedJob: The new retry job
        """
        # from datetime import timedelta  # moved to top-level

        # Idempotent: reuse an existing retry (crash recovery, or a stale-job sweep racing the
        # worker that failed it) instead of creating a duplicate.
        existing = JobAll.objects.filter(parent_job_id=failed_job.id).order_by("-created_at").first()
        if existing is not None:
            self._settle_retry_marker(failed_job)
            return existing

        # Calculate retry delay
        delay_seconds = shape_retry_delay(
            failed_job.calculate_retry_delay(), failed_job, countdown=retry_countdown(exc)
        )
        scheduled_at = timezone.now() + timedelta(seconds=delay_seconds)

        # Name the retry "<base>:retry:<n>" (same as core/worker.py) so it stays findable by
        # name and cannot collide with the failed attempt's unique job_name.
        retry_job_name = None
        if failed_job.job_name:
            base_name = re.sub(r":retry:\d+", "", failed_job.job_name)
            retry_job_name = f"{base_name}:retry:{failed_job.retry_count + 1}"

        retry_job = QueuedJob.objects.create(
            task_path=failed_job.task_path,
            kwargs=failed_job.kwargs.copy() if isinstance(failed_job.kwargs, dict) else {},
            queue_name=failed_job.queue_name,
            priority=failed_job.priority,
            scheduled_task=failed_job.scheduled_task,
            retry_count=failed_job.retry_count + 1,
            max_retries=failed_job.max_retries,
            retry_backoff=failed_job.retry_backoff,
            retry_intervals=failed_job.retry_intervals,
            # Carry the rest of the job spec: these were silently dropped on retry.
            timeout_seconds=failed_job.timeout_seconds,
            allow_parallel=failed_job.allow_parallel,
            dependencies=failed_job.dependencies,
            tags=failed_job.tags,
            meta=failed_job.meta,
            on_success_path=failed_job.on_success_path,
            on_failure_path=failed_job.on_failure_path,
            result_ttl=failed_job.result_ttl,
            failure_ttl=failed_job.failure_ttl,
            webhook_url=failed_job.webhook_url,
            webhook_events=failed_job.webhook_events,
            webhook_max_retries=failed_job.webhook_max_retries,
            ttl=failed_job.ttl,
            parent_job_id=failed_job.id,
            scheduled_at=scheduled_at,
            runs=failed_job.runs.copy() if isinstance(failed_job.runs, list) else [],
            job_name=retry_job_name,
        )

        self._settle_retry_marker(failed_job)
        logger.info(
            f"Created retry job {retry_job.id} for failed job {failed_job.id}, "
            f"scheduled in {delay_seconds}s (attempt {retry_job.retry_count + 1}/{retry_job.max_retries + 1})"
        )

        task_retry.send(failed_job.task_path, job=failed_job, retry_job=retry_job, exc=exc)
        return retry_job

    def _settle_retry_marker(self, failed_job):
        """The retry exists: the failed job is final. It moves to history with its original
        termination_reason restored (a job already in history has nothing left to settle)."""
        from sqlery.core.retry import settled_reason

        reason = settled_reason(failed_job.termination_reason or "")
        if reason != (failed_job.termination_reason or ""):
            from .backend import DjangoBackend

            DjangoBackend().settle_retry_pending(failed_job.id)
            failed_job.termination_reason = reason

    def recover_lost_retries(self, grace_seconds=60, limit=100):
        """Create the retry for jobs whose worker died between failing them and retrying them.

        Finds failed jobs tagged ``retry_pending`` for longer than ``grace_seconds`` and calls the
        (idempotent) :meth:`_retry_job`. Returns how many were recovered. Never raises.
        """
        from sqlery.core.retry import RETRY_PENDING

        recovered = 0
        try:
            cutoff = timezone.now() - timedelta(seconds=grace_seconds)
            pending = list(
                QueuedJob.objects.filter(
                    status="failed",
                    termination_reason__startswith=RETRY_PENDING,
                    finished_at__isnull=False,
                    finished_at__lte=cutoff,
                ).order_by("finished_at")[:limit]
            )
        except Exception as e:
            logger.warning(f"Could not look for lost retries: {e}")
            return 0
        for job in pending:
            try:
                if retry_budget_left(job):
                    self._retry_job(job)
                    recovered += 1
                    logger.warning(f"Recovered lost retry for failed job {job.id}")
                else:
                    self._settle_retry_marker(job)
            except Exception as e:
                logger.error(f"Failed to recover retry for job {job.id}: {e}")
        return recovered

    def run_queue_workers(self, queue_name=None, once=False, max_jobs=None, idle_linger=0):
        """Process jobs from the queue.

        By default, processes one job then spawns another worker for memory safety.
        Use once=True to process jobs until queue is empty without spawning.
        Use max_jobs to limit the number of jobs processed.

        Args:
            queue_name (str, optional): Process specific queue only
            once (bool): If True, process jobs until empty without spawning subprocesses
            max_jobs (int, optional): Maximum number of jobs to process (None = unlimited).
                Without ``once`` it is also how many jobs this process runs before it
                hands over to a fresh one (default: 1, the memory-safe behaviour).
            idle_linger (float): Without ``once``, seconds to keep waiting for a new job
                after the queue empties while still below ``max_jobs`` (default: 0).

        Returns:
            list: List of processed QueuedJob instances
        """
        logger.info(f"Worker starting (queue={queue_name or 'all'}, once={once}, max_jobs={max_jobs})")

        # Clean up stale jobs before processing (crashed workers).
        # Guarded: mark_failed can raise (ConcurrentModificationError, dependent-job
        # fan-out, synchronous webhook). Unguarded, one bad row aborted cleanup AND
        # claiming on every single invocation — the queue would never drain again.
        try:
            self._cleanup_stale_jobs(queue_name)
        except Exception as e:
            logger.warning(f"Stale-job cleanup failed, continuing to claim: {e}")

        # In web-container-only deployments (ENABLE_DAEMON=False) this is the only
        # process that ever runs, so it must also reap the worker rows the daemon
        # would normally reap — otherwise dead workers accumulate forever.
        self._reap_dead_worker_rows()

        processed_jobs = []
        jobs_processed = 0
        # Non-once mode hands over after ``per_process`` jobs (1 unless max_jobs is given).
        per_process = max_jobs if (max_jobs and not once) else 1
        linger_deadline = None

        while True:
            # Check max_jobs limit
            if max_jobs is not None and jobs_processed >= max_jobs:
                logger.info(f"Reached max_jobs limit ({max_jobs})")
                break

            # Expire queued jobs past their ttl before claiming, as the daemon claim path
            # does; otherwise run_jobs would happily run an already-expired job.
            try:
                from sqlery.compat import get_backend
                from sqlery.core.claiming import expire_ttl_jobs

                expire_ttl_jobs(get_backend())
            except Exception as e:
                logger.warning(f"TTL expiry failed, continuing to claim: {e}")

            # Atomically claim one job
            with write_atomic():
                # Get next job (atomically locked via select_for_update)
                queued_jobs = self.get_queued_jobs(queue_name=queue_name, limit=1)

                job = queued_jobs.first() if queued_jobs.exists() else None

                # Check concurrency BEFORE marking as running
                if job is not None and not self._may_claim(job):
                    logger.info(
                        f"Job {job.id} in queue '{job.queue_name}' blocked by running job "
                        f"(allow_parallel={job.allow_parallel}) - leaving queued, worker exiting"
                    )
                    # Leave job as queued - another worker will try later
                    break

                # Mark as running within the same transaction (releases lock after commit)
                if job is not None:
                    job.mark_running()

            if job is None:
                # Queue empty. A multi-job process may linger for newcomers before exiting.
                if not once and idle_linger and jobs_processed < per_process:
                    if linger_deadline is None:
                        linger_deadline = time.monotonic() + idle_linger
                    remaining = linger_deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(0.5, remaining))
                        continue
                logger.info("No queued jobs found - worker exiting")
                break
            linger_deadline = None

            # Execute the job (outside transaction, don't hold lock during execution)
            logger.info(f"Worker processing job {job.id}: {job.task_path}")
            processed_job = self.execute_job(job)
            logger.info(
                f"Worker completed job {job.id} with status '{processed_job.status}'"
            )

            processed_jobs.append(processed_job)
            jobs_processed += 1

            # If not in "once" mode, process just one job and spawn next worker
            if not once:
                if jobs_processed < per_process:
                    continue
                # Check if more jobs exist - spawn next worker immediately if so
                # Old: get_queued_jobs(...).exists() — that queryset carries
                # SELECT FOR UPDATE SKIP LOCKED and .exists() outside a txn raised
                # TransactionManagementError on PG. Use the non-locking probe.
                more_jobs_exist = self._has_more_queued_jobs(queue_name=queue_name)
                if more_jobs_exist:
                    logger.info("More jobs exist - spawning next worker immediately")
                    self._spawn_next_worker(queue_name)
                else:
                    logger.info("No more jobs - worker exiting")
                break

        return processed_jobs

    def _reap_orphaned_running_jobs(self):
        """Fail running jobs whose claiming process is provably gone.

        REGRESSION 2026-08-13: a run_jobs child that died mid-job left its row
        'running' for 7+ hours. The only reaper waited 2x timeout_seconds (3600s
        when timeout_seconds is NULL) and never used the PID as evidence of death,
        so a web-container-only deployment (ENABLE_DAEMON=False, no daemon reaper)
        never recovered the job.

        In the run_jobs model the claiming process IS the executing process, so a
        dead PID proves nobody is executing the job. Scoped to rows with no worker
        row (worker_id IS NULL), and only to attempts claimed on this node (clause
        ZS-1a): a PID is meaningless across nodes, where the time threshold in
        _cleanup_stale_jobs remains the correct fallback. Jobs already past that
        threshold are left to the existing path so its kill-the-hung-process
        behaviour is preserved.

        # Old: assumed worker_id IS NULL meant a single container and probed every
        # such PID locally. With 2+ web containers on one PostgreSQL, container B
        # found container A's PID missing in its own PID namespace, failed A's live
        # job and ran the retry alongside it (#47).
        """
        now = timezone.now()
        # Running jobs whose attempt names no worker row: the claimer is a bare process. When it
        # started and its PID are on the attempt (the job row says neither).
        open_attempts = {
            a.job_id: a
            for a in JobAttempt.objects.filter(
                finished_at__isnull=True, worker_id__isnull=True
            ).order_by("id")
        }
        candidates = [
            job.show_running(open_attempts[job.id])
            for job in QueuedJob.objects.running().filter(id__in=list(open_attempts))
        ]
        current_node = get_node_id()

        for job in candidates:
            attempt = open_attempts[job.id]
            pid = attempt.worker_pid
            if not pid_probe_applies(pid, attempt.node_id, current_node):
                continue  # claimed on another node (or before nodes were recorded)
            threshold_seconds = job.timeout_seconds * 2 if job.timeout_seconds else 3600
            if (now - job.started_at).total_seconds() > threshold_seconds:
                continue  # already stale — the existing path handles (and kills) it
            if pid == os.getpid():
                continue  # our own row
            if _claimer_process_is_gone(pid):
                self._fail_orphaned_job(job, pid, attempt)

    def _fail_orphaned_job(self, job, pid=None, attempt=None):
        """Fail a running job whose claiming process no longer exists."""
        pid = pid if pid is not None else job.worker_pid
        try:
            # Old: retried whenever max_retries allowed it (RETRY_ON_CRASH now decides, #98)
            done = self._recover_crashed(
                job,
                error=(
                    f"Claiming process (pid {pid}) no longer exists — "
                    "container restart, OOM, or crash"
                ),
                traceback="Job stuck in 'running' with a dead owner PID and no worker row",
                reason="orphaned_claimer",
                attempt=attempt,
            )
        except Exception as e:
            # One unreapable row must never block claiming for everything else.
            logger.warning(f"Could not reap orphaned job {job.id}: {e}")
            return
        logger.warning(f"Reaped orphaned job {job.id} (dead pid {pid}): {done}")

    @staticmethod
    def _recover_crashed(job, attempt=None, **kwargs):
        """``core.crash.recover_crashed`` for ``job`` and its open ``attempt`` row, if known."""
        from .backend import DjangoBackend

        handle = AttemptHandle(attempt.id, attempt.token, job.id) if attempt is not None else None
        return recover_crashed(DjangoBackend(), job, attempt=handle, **kwargs)

    def _reap_dead_worker_rows(self):
        """Mark workers that stopped beating as dead (daemon-free deployments).

        The daemon-only reaper never runs here, so with ENABLE_DAEMON=False the
        rows of a destroyed container stay 'idle' forever and the dashboard
        reports them as active workers.

        Deliberately NOT worker_registry.cleanup_dead_workers(): that function also
        sweeps "ghost" running jobs that have no active worker row pointing at them.
        In this path jobs are claimed by a bare `manage.py run_jobs` process that
        never creates a worker row at all, so that sweep would fail every genuinely
        running job. Worker rows only — orphaned jobs are handled by
        _reap_orphaned_running_jobs(), which checks the claiming PID.
        """
        try:
            timeout_seconds = get_setting("WORKER_ALIVE_TIMEOUT", 30)
            cutoff = timezone.now() - timedelta(seconds=timeout_seconds)
            count = Worker.objects.filter(
                status__in=["idle", "busy"], last_heartbeat__lt=cutoff
            ).update(status="dead", current_job_id=None)
            if count:
                logger.info(f"Reaped {count} dead worker row(s)")
        except Exception as e:
            logger.warning(f"Dead-worker reaping failed: {e}")

    def _cleanup_stale_jobs(self, queue_name=None):
        """Reset stale jobs stuck in 'running' state (crashed workers).

        Jobs are considered stale if they've been running longer than:
        - 2x their timeout_seconds (if set)
        - 1 hour (default if no timeout)

        Stale jobs are marked as failed with crash error message.

        Args:
            queue_name (str, optional): Only check specific queue
        """
        # from datetime import timedelta  # moved to top-level

        now = timezone.now()

        # Find jobs in running state (a queued row with an open attempt)
        queryset = QueuedJob.objects.running()
        if queue_name:
            queryset = queryset.filter(queue_name=queue_name)

        # Orphan sweep runs GLOBALLY (ignores queue_name): a row orphaned in queue X
        # would otherwise stay invisible forever to a worker started with --queue Y.
        # Only the time-threshold pass below stays queue-scoped.
        self._reap_orphaned_running_jobs()
        self.recover_lost_retries()

        running = list(queryset)
        open_attempts = {
            a.job_id: a
            for a in JobAttempt.objects.filter(
                job_id__in=[j.id for j in running], finished_at__isnull=True
            ).order_by("id")
        }
        for job in running:
            job.show_running(open_attempts.get(job.id))  # started_at lives on the attempt
            if not job.started_at:
                # Job marked as running but never started - definitely stale
                self._recover_crashed(
                    job,
                    error="Worker crashed before job execution started",
                    traceback="Job was stuck in 'running' state with no started_at timestamp",
                    reason="worker_crashed_before_start",
                    attempt=open_attempts.get(job.id),
                )
                logger.warning(f"Cleaned up stale job {job.id} (no started_at)")
                continue

            # Calculate staleness threshold
            if job.timeout_seconds:
                threshold_seconds = job.timeout_seconds * 2
            else:
                threshold_seconds = 3600  # 1 hour default

            running_duration = (now - job.started_at).total_seconds()

            if running_duration > threshold_seconds:
                # Try to kill the worker process if PID is stored and process exists.
                # Only on the node that claimed the job (clause ZS-1a): elsewhere the PID
                # names an unrelated local process. Never this process itself.
                # Old: killed JobAttempt.process_ids(job)[0] on any node (#47).
                kill_method = None
                attempt = open_attempts.get(job.id)
                worker_pid = attempt.worker_pid if attempt is not None else None
                if (
                    attempt is not None
                    and pid_probe_applies(worker_pid, attempt.node_id, get_node_id())
                    and worker_pid != os.getpid()
                ):
                    kill_method = self._kill_worker_process(worker_pid)
                    if kill_method:
                        logger.warning(
                            f"Killed hung worker process {worker_pid} for job {job.id} using {kill_method}"
                        )

                # Determine termination reason based on what happened
                if kill_method == "SIGTERM":
                    termination_reason = "killed_by_sigterm"
                    error_msg = f"Job forcefully terminated with SIGTERM after exceeding threshold ({int(running_duration)}s running, {threshold_seconds}s threshold)"
                elif kill_method == "SIGKILL":
                    termination_reason = "killed_by_sigkill"
                    error_msg = f"Job forcefully killed with SIGKILL after exceeding threshold ({int(running_duration)}s running, {threshold_seconds}s threshold)"
                else:
                    termination_reason = "worker_crashed_or_oom"
                    error_msg = f"Worker process crashed or was killed by system (running for {int(running_duration)}s, threshold {threshold_seconds}s)"

                # Old: retried whenever max_retries allowed it (RETRY_ON_CRASH now decides, #98)
                done = self._recover_crashed(
                    job,
                    error=error_msg,
                    traceback="Job was stuck in 'running' state - likely worker process crashed, killed by OOM, or terminated by signal",
                    reason=termination_reason,
                    attempt=attempt,
                    may_requeue=kill_method is None,
                )
                logger.warning(
                    f"Cleaned up stale job {job.id} (running {int(running_duration)}s > {threshold_seconds}s threshold): {done}"
                )

    def _kill_worker_process(self, pid):
        """Kill a worker process by PID.

        Tries SIGTERM first (graceful), then SIGKILL after 5 seconds.

        Args:
            pid (int): Process ID to kill

        Returns:
            str|None: "SIGTERM" if killed gracefully, "SIGKILL" if force-killed,
                     None if process already dead or error
        """
        # import os  # moved to top-level
        # import signal  # moved to top-level
        # import time  # moved to top-level

        try:
            # Check if process exists
            os.kill(pid, 0)  # Signal 0 checks existence without killing
        except OSError:
            # Process doesn't exist
            return None

        try:
            # Send SIGTERM (graceful shutdown)
            os.kill(pid, signal.SIGTERM)
            logger.info(f"Sent SIGTERM to worker process {pid}")

            # Wait up to 5 seconds for graceful shutdown
            for _ in range(10):
                time.sleep(0.5)
                try:
                    os.kill(pid, 0)
                except OSError:
                    # Process terminated
                    logger.info(f"Worker process {pid} terminated gracefully with SIGTERM")
                    return "SIGTERM"

            # Process still alive after 5s, send SIGKILL
            logger.warning(f"Worker process {pid} did not terminate, sending SIGKILL")
            os.kill(pid, signal.SIGKILL)

            # Wait briefly for SIGKILL
            time.sleep(0.5)
            try:
                os.kill(pid, 0)
            except OSError:
                logger.info(f"Worker process {pid} killed with SIGKILL")
                return "SIGKILL"

            logger.error(f"Failed to kill worker process {pid}")
            return None

        except Exception as e:
            logger.error(f"Error killing worker process {pid}: {e}")
            return None

    def process_one_job(self, queue_name=None):
        """Process exactly one job from the queue (for single-worker daemon mode).

        Args:
            queue_name (str, optional): Process specific queue only

        Returns:
            QueuedJob|None: The processed job, or None if no jobs available
        """
        # Clean up stale jobs before processing
        self._cleanup_stale_jobs(queue_name)

        # Atomically claim one job
        with write_atomic():
            # Get next job (atomically locked via select_for_update)
            queued_jobs = self.get_queued_jobs(queue_name=queue_name, limit=1)

            if not queued_jobs.exists():
                return None

            job = queued_jobs.first()

            # Check concurrency BEFORE marking as running
            if not self._may_claim(job):
                logger.info(
                    f"Job {job.id} in queue '{job.queue_name}' blocked by running job "
                    f"(allow_parallel={job.allow_parallel}) - leaving queued"
                )
                return None

            # Mark as running within the same transaction
            job.mark_running()

        # Execute the job (outside transaction)
        processed_job = self.execute_job(job)
        return processed_job

    def _spawn_next_worker(self, queue_name=None):
        """Spawn another worker subprocess to process next job.

        Args:
            queue_name (str, optional): Queue name to pass to next worker
        """
        # import subprocess  # moved to top-level
        # import sys  # moved to top-level
        # import os  # moved to top-level
        # from .subprocess_executor import get_manage_py_path  # moved to top-level

        try:
            manage_py = get_manage_py_path()

            # Build command arguments
            cmd = [sys.executable, manage_py, "run_jobs", "--worker-only", *run_jobs_extra_args()]
            if queue_name:
                cmd.extend(["--queue", queue_name])

            # A chain keeps the slot it holds (MAX_SUBPROCESS_WORKERS); a run_jobs started
            # by hand takes a free one, and spawns nothing when all are busy (running
            # chains keep draining the queue).
            slot = claim_slot(inherit=True)
            if slot is None:
                logger.debug("MAX_SUBPROCESS_WORKERS reached; not spawning next worker")
                return

            # Spawn subprocess (fire-and-forget)
            try:
                subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                    **slot.popen_kwargs(),
                )
            finally:
                slot.release()

            logger.debug(f"Spawned next worker: {' '.join(cmd)}")
        except Exception as e:
            logger.error(f"Failed to spawn next worker: {e}")
