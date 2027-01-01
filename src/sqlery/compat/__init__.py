"""Compatibility layer for Django and standalone modes.

Auto-detects the running mode and provides unified interfaces for:
- Database backend (Django ORM vs SQLAlchemy)
- Configuration (Django settings vs standalone config)
"""

import os
import sys
from abc import ABC, abstractmethod
from typing import Any
from datetime import datetime

try:
    from django.conf import settings as _django_settings
except ImportError:
    _django_settings = None


# Global backend instance (initialized once)
_backend = None
_config = None


class JobFencingError(Exception):
    """Raised when a job completion write is rejected by version fencing.

    A worker captures the job's `version` before executing it. If the
    completion write (mark_job_success/mark_job_failed) finds the row's
    current version no longer matches, another worker has already
    reclaimed the job (e.g. after this worker's lease/heartbeat went
    stale and the daemon's zombie detector requeued it). This worker is
    superseded — its result must not clobber the reclaiming worker's
    outcome. Mirrors DjangoBackend's ConcurrentModificationError but is
    framework-agnostic so standalone/SQLAlchemy mode raises the same type.
    """


class DatabaseBackend(ABC):
    """Abstract database backend interface.

    Implementations provide database operations for either Django ORM or SQLAlchemy.
    """

    def get_raw_cursor(self):
        """Return a raw DB-API cursor for the daemon's PG-only maintenance loop.

        Partition maintenance (promote_due_scheduled_jobs / reclaim_drained_
        partitions / ensure_future_partitions) needs a live psycopg cursor.
        Concrete backends override this to return a real cursor on partitioned
        PostgreSQL. The default returns None so any backend that does not
        implement it (or runs on SQLite / non-partitioned PG) causes the daemon
        to skip PG-only maintenance cleanly instead of raising AttributeError.
        Callers must close the cursor (and its underlying connection) themselves.
        """
        return None

    @abstractmethod
    def create_job(
        self,
        task_path: str,
        kwargs: dict,
        queue_name: str,
        priority: int,
        scheduled_at: datetime | None,
        max_retries: int,
        retry_backoff: float,
        allow_parallel: bool,
        timeout_seconds: int | None,
        # # Original ABC had only 9 params + parent_job_id.
        # # DjangoBackend proved these additional params necessary in production.
        retry_count: int | None = None,
        scheduled_task_id: int | None = None,
        job_name: str | None = None,
        retry_intervals: list | None = None,
        meta: dict | None = None,
        dependencies: list | None = None,
        on_success_path: str = "",
        on_failure_path: str = "",
        ttl: int | None = None,
        result_ttl: int | None = None,
        failure_ttl: int | None = None,
        parent_job_id: int | None = None,
    ):
        """Create a new job in the database.

        Returns:
            Job instance (Django QueuedJob or SQLAlchemy Job)
        """
        pass

    def next_due_delay(self, queues: list[str]) -> float | None:
        """Seconds until the earliest queued-but-not-yet-due job on ``queues``.

        Lets an idle worker wake for a retry or delayed job instead of sleeping a
        whole poll interval. ``None`` means "nothing scheduled" (or "unknown"), so
        the caller keeps its normal poll interval.
        """
        return None

    def next_scheduled_run_at(self, queue_names: list[str]) -> datetime | None:
        """Earliest ``next_run_at`` of an enabled scheduled task on ``queue_names``.

        Lets an idle worker skip the due-task lookup until something is due. ``None``
        means "no scheduled task" (or "unknown"); the caller still re-checks at a
        bounded interval (``SCHEDULER_RECHECK_INTERVAL``).
        """
        return None

    def idle_transaction(self):
        """Context manager that runs an idle worker's housekeeping in one transaction.

        An idle poll renews the scheduler lease, looks for due tasks, sends a heartbeat
        and reads the next delayed job; inside this block a backend may commit them
        together rather than once each. The default is a no-op (one commit per statement).
        """
        from contextlib import nullcontext

        return nullcontext()

    def has_claimable_ready(self, queues: list[str]) -> bool:
        """True if a due ready entry exists in ``queues`` (a plain read, no locks).

        Asked only after an empty claim that followed work: ready entries then mean the
        claim lost a race or skipped locked/stale entries, so retrying at once is right.
        The default answers True (retry); backends narrow it.
        """
        return True

    @abstractmethod
    def claim_job(self, queues: list[str], worker_id: str):
        """Atomically claim next available job from specified queues.

        Uses SELECT FOR UPDATE SKIP LOCKED.

        Returns:
            Job instance if found, None otherwise
        """
        pass

    def request_job_revoke(self, job_id: int) -> bool:
        """Ask the worker running ``job_id`` to terminate it. True if the job was running.

        Cooperative: the owning worker polls ``is_job_revoke_requested`` and kills the job's
        process group, so it works across hosts.
        """
        raise NotImplementedError

    def is_job_revoke_requested(self, job_id: int) -> bool:
        """Whether a terminate request is pending for the running job."""
        return False

    def get_jobs_pending_retry(self, older_than_seconds: float = 60, limit: int = 100) -> list:
        """Failed jobs marked ``retry_pending`` (see ``sqlery.core.retry``) that failed more than
        ``older_than_seconds`` ago, i.e. whose retry was never created (worker died in between)."""
        return []

    def settle_retry_pending(self, job_id: int) -> None:
        """Clear the ``retry_pending`` marker once the retry exists (restores the original
        ``termination_reason``)."""
        return None

    def get_latest_retry(self, job_id: int):
        """Return the newest retry attempt created for ``job_id`` (child via
        ``parent_job_id``), or ``None``. Used by ``AsyncResult`` and to make retry creation
        idempotent. Backends that do not implement it return ``None`` (retries are then simply not
        de-duplicated or followed)."""
        return None

    def claim_job_by_id(self, job_id: int, worker_id: str):
        """Atomically claim one specific *queued* job (queued -> running).

        Used by trigger/serverless paths that execute a named job. Returns the claimed
        job, or ``None`` if it does not exist or is not claimable (already running,
        finished, cancelled, or claimed by another caller).
        """
        raise NotImplementedError

    def is_worker_paused(self, worker_id: str) -> bool:
        """Check if worker is currently paused (paused_until is in the future).

        Django mode only: the standalone backend has no pause and always returns False.
        """
        return False

    def get_worker_paused_until(self, worker_id: str):
        """The worker's ``paused_until`` (aware datetime) or ``None``; a plain read, no write.

        Django mode only: the standalone backend has no pause column and returns ``None``.
        """
        return None

    def update_job_child_pid(self, job_id: int, child_pid: int, created_at=None, attempt=None):
        """Store the forked child PID on the job's open execution attempt.

        Used by WorkerProcess to record which child process is running a job,
        enabling admin "Stop Job" to target the correct process. The PID is written to
        the attempt (``sqlery_job_attempt``), not the job row.

        Args:
            job_id: Job ID
            child_pid: PID of the forked child process
            created_at: Accepted for call compatibility; the attempt table has no
                partition key, so it is not needed.
            attempt: Handle of the attempt the caller holds. When given, only that exact
                attempt is updated (a superseded worker cannot stamp a newer attempt).
        """
        pass

    def release_unstarted_claims(self, worker_id: str, since: datetime) -> list:
        """Put back the jobs ``worker_id`` claimed at or after ``since`` and never started.

        For a claim that was stored although the worker got an error instead of the job (its
        connection was lost while the claim committed, #105). Only open attempts of that very
        worker without a child PID count, and each is closed by its own id, so a job that
        another worker holds by now is left alone. Returns the ids of the released jobs.
        Backends without attempts return ``[]``.
        """
        return []

    def attempt_table_exists(self) -> bool:
        """Whether the execution attempt table exists (workers refuse to start without it).

        Backends that do not record attempts return True (nothing to require).
        """
        return True

    def get_open_attempts(self, job_ids: list) -> dict:
        """Open (unfinished) execution attempts for ``job_ids``, as ``{job_id: AttemptInfo}``.

        Readers that used ``queued_job.worker_pid`` / ``child_pid`` (kill, zombie detection,
        dashboard) read the open attempt instead. Backends without attempts return ``{}``.
        """
        return {}

    def abandon_attempts(self, job_id: int) -> int:
        """Close every open attempt of ``job_id`` with outcome ``abandoned`` (recovery).

        A late completion from an abandoned attempt is rejected with ``JobFencingError``.
        Returns the number of attempts closed. Recovery paths that also change the job row
        close the attempt in the same transaction as that write.
        """
        return 0

    def ready_tables_exist(self) -> bool:
        """Whether the ready-queue tables exist (workers refuse to start without them).

        Backends that do not use a ready queue return True (nothing to require).
        """
        return True

    def block_job(self, job) -> bool:
        """Move a claim candidate whose dependencies are unmet out of the ready queue.

        The job waits in the blocked set and is not examined again until a dependency
        reaches a terminal state (``release_dependents``). Returns False when the backend
        keeps no blocked set (the claim algorithm then just skips the candidate, as before).
        """
        return False

    def release_dependents(self, job_id: int, parent_job_id: int | None = None) -> int:
        """Re-check the jobs blocked on ``job_id``, which reached a terminal state.

        A dependent whose dependencies are all met becomes claimable again; one with a
        failed dependency fails. ``parent_job_id`` (the retry chain parent) lets callers
        that know it skip a lookup. Returns how many dependents became claimable.
        """
        return 0

    def maintain_ready_queue(
        self, queue_names: list[str] | None = None, limit: int = 200, after_job_id: int = 0
    ) -> dict:
        """Periodic repair of the ready queue (run by the scheduler leader).

        Queued jobs with neither a ready nor a blocked entry get a ready entry, and a page of
        blocked jobs is re-judged. Returns counters and the cursor for the next page.
        """
        return {}

    def history_table_exists(self) -> bool:
        """Whether ``sqlery_job_history`` (finished jobs, insert-only) exists. Workers
        refuse to start without it. Custom backends without a history report True."""
        return True

    def delete_worker_registration(self, worker_id: str) -> int:
        """Delete stale Worker row from a previous crash.

        Called once at worker startup so subsequent heartbeat creates a fresh row.

        Args:
            worker_id: Worker identifier string

        Returns:
            Number of rows deleted (0 or 1)
        """
        return 0

    def release_claimed_job(
        self, job, worker_id: str, status: str, jobs_processed: int = 0, **kwargs
    ):
        """Release a job after processing and update worker state.

        Args:
            job: Job instance
            worker_id: Worker identifier string
            status: Final job status ('success' or 'failed')
            jobs_processed: Total jobs processed by this worker
            **kwargs: Additional fields to update on the job
        """
        pass

    def claim_queue_leases(
        self,
        queues: list[str],
        daemon_id: str,
        node_id: str,
        pid: int,
        lease_secs: int,
    ) -> list[str]:
        """Claim scheduler leases for the given queues.

        Returns the subset of queues successfully claimed. Expired leases are
        taken over atomically; live leases held by other daemons are skipped.

        Args:
            queues: List of queue names to claim
            daemon_id: Unique daemon identifier
            node_id: Node/host identifier
            pid: Daemon process ID
            lease_secs: Lease duration in seconds

        Returns:
            List of queue names successfully claimed
        """
        return list(queues)

    def renew_queue_leases(
        self,
        owned_queues: list[str],
        daemon_id: str,
        lease_secs: int,
    ) -> None:
        """Extend expires_at for all owned leases by lease_secs from now.

        Args:
            owned_queues: List of owned queue names
            daemon_id: Daemon identifier that owns the leases
            lease_secs: New lease duration from now
        """
        pass

    def release_queue_leases(
        self,
        owned_queues: list[str],
        daemon_id: str,
    ) -> None:
        """Delete lease rows for all owned queues on clean shutdown.

        Args:
            owned_queues: List of owned queue names
            daemon_id: Daemon identifier that owns the leases
        """
        pass

    # ===== Claiming query primitives (used by core claiming algorithm) =====

    def count_running_with_tag(self, tag: str) -> int:
        """Count currently running jobs that have the given tag.

        Args:
            tag: Tag string to check

        Returns:
            Number of running jobs with this tag
        """
        return 0

    def count_started_with_tag_since(self, tag: str, threshold: datetime) -> int:
        """Count jobs with the given tag that started since threshold.

        Includes running, success, and failed jobs (all states that sent requests).

        Args:
            tag: Tag string to check
            threshold: Only count jobs started after this time

        Returns:
            Number of jobs started with this tag since threshold
        """
        return 0

    def get_expired_ttl_jobs(self) -> list:
        """Get queued jobs whose TTL has expired.

        Returns:
            List of job instances that waited longer than their ttl (counted from
            scheduled_at if that is later than created_at)
        """
        return []

    def expire_queued_job(
        self, job, error: str, termination_reason: str = "expired"
    ) -> bool:
        """Fail a still-queued job (a TTL expiry) through the backend's fenced terminal path.

        Returns True if the job was expired, False if it was no longer queued. The default
        marks the job through its own ``mark_failed`` (which persists on Django models);
        backends whose rows are detached override it.
        """
        job.mark_failed(error=error, termination_reason=termination_reason)
        return True

    def acquire_tag_locks(self, tags: list[str]) -> bool | None:
        """Acquire exclusive locks on tag coordination rows.

        Used to serialize workers checking concurrency/rate limits for the same tags.
        Must be called within a transaction.

        Args:
            tags: Sorted list of tag strings to lock

        Returns:
            False if a lock is held by another transaction (never waits; the caller
            skips the candidate as tag-limited). None/True means the locks are held.
        """
        pass

    def get_claimable_jobs(
        self,
        queues: list[str],
        priority_weights: dict[str, int] | None = None,
        limit: int = 1,
        exclude_ids: list | None = None,
        exclude_serial_queues: list[str] | None = None,
    ) -> list:
        """Get next claimable jobs ordered by queue priority, job priority, age.

        Uses database-appropriate locking (SELECT FOR UPDATE SKIP LOCKED on Postgres).

        Args:
            queues: List of queue names
            priority_weights: Optional {queue_name: weight} for ordering
            limit: Max jobs to return
            exclude_ids: Job ids to leave out (already inspected and skipped)
            exclude_serial_queues: Queues whose ``allow_parallel=False`` jobs to leave out,
                because a live holder has the queue's lock (#66). Optional for custom backends.

        Returns:
            List of claimable job instances
        """
        return []

    def atomic_claim_job(self, job, worker) -> bool:
        """Atomically claim a specific job for a worker.

        Handles both Postgres (already locked by SELECT FOR UPDATE) and
        SQLite (optimistic locking with version field).

        Args:
            job: Job instance to claim
            worker: Worker instance claiming the job

        Returns:
            True if successfully claimed, False if lost race
        """
        return False

    def claim_due_scheduled_task(self, task_id: int):
        """Atomically claim a scheduled task for processing.

        Uses SELECT FOR UPDATE SKIP LOCKED to prevent duplicate enqueueing.

        Args:
            task_id: Scheduled task ID

        Returns:
            ScheduledTask instance if claimed, None if already claimed
        """
        return None

    @abstractmethod
    def get_queue_stats(self, queue_name: str | None = None) -> dict:
        """Get queue statistics (counts by status)."""
        pass

    @abstractmethod
    def cancel_job(self, job_id: int) -> bool:
        """Cancel a queued job.

        Returns:
            True if cancelled, False if not found or already running
        """
        pass

    @abstractmethod
    def retry_failed_jobs(self, queue_name: str | None = None, max_jobs: int | None = None) -> int:
        """Retry failed jobs by resetting them to queued status.

        Returns:
            Number of jobs retried
        """
        pass

    @abstractmethod
    def get_due_scheduled_tasks(self):
        """Get scheduled tasks that are due to run.

        Returns:
            List of scheduled task instances
        """
        pass

    @abstractmethod
    def create_scheduled_task(
        self,
        name: str,
        task_path: str,
        cron_expression: str,
        queue_name: str,
        priority: int,
        enabled: bool = True,
        next_run_at: datetime | None = None,
    ):
        """Create a new scheduled task.

        Args:
            next_run_at: Initial next run time (defaults to next cron occurrence)

        Returns:
            ScheduledTask instance
        """
        pass

    @abstractmethod
    def get_worker_heartbeats(self, active_only: bool = True):
        """Get worker heartbeats.

        Args:
            active_only: Only return workers active in last 60 seconds

        Returns:
            List of worker heartbeat records
        """
        pass

    @abstractmethod
    def update_worker_heartbeat(
        self, worker_id: str, status: str, current_job_id: int | None = None
    ):
        """Update or create worker heartbeat.

        Args:
            worker_id: Unique worker identifier
            status: Worker status (idle, busy, stopping)
            current_job_id: ID of job currently being processed
        """
        pass

    def refresh_worker_heartbeat(self, worker_id):
        """Update only last_heartbeat for a worker, without touching status or current_job."""
        pass

    @abstractmethod
    def cleanup_jobs(
        self,
        status: str | None = None,
        max_age_days: int | None = None,
        max_count: int | None = None,
        queue_name: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Clean up old jobs based on retention policy.

        Args:
            status: Filter by job status
            max_age_days: Delete jobs older than this many days
            max_count: Maximum number of jobs to delete
            queue_name: Filter by queue name
            dry_run: If True, return count without deleting

        Returns:
            Dict with cleanup statistics
        """
        pass

    @abstractmethod
    def cleanup_jobs_by_count(
        self,
        status: str | None = None,
        keep_count: int = 1000,
        queue_name: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Clean up jobs by keeping only the most recent N jobs.

        Args:
            status: Filter by job status
            keep_count: Number of recent jobs to keep
            queue_name: Filter by queue name
            dry_run: If True, return count without deleting

        Returns:
            Dict with cleanup statistics
        """
        pass

    @abstractmethod
    def get_database_stats(self) -> dict:
        """Get database statistics (job counts, registry counts, etc.).

        Returns:
            Dict with database statistics
        """
        pass

    @abstractmethod
    def vacuum_database(self) -> dict:
        """Run database vacuum/optimize (PostgreSQL VACUUM).

        Returns:
            Dict with vacuum results
        """
        pass

    @abstractmethod
    def add_job_to_registry(
        self,
        job_id: int,
        registry_type: str,
        metadata: dict | None = None,
    ):
        """Add job to a registry for lifecycle tracking.

        Args:
            job_id: Job ID
            registry_type: Registry type (started/finished/failed/etc)
            metadata: Additional metadata
        """
        pass

    @abstractmethod
    def remove_job_from_registry(self, job_id: int, registry_type: str):
        """Remove job from a registry.

        Args:
            job_id: Job ID
            registry_type: Registry type
        """
        pass

    @abstractmethod
    def get_registry_jobs(
        self,
        registry_type: str,
        queue_name: str | None = None,
        limit: int | None = None,
    ) -> list:
        """Get jobs in a specific registry.

        Args:
            registry_type: Registry type (started/finished/failed/etc)
            queue_name: Optional queue name filter
            limit: Maximum number of jobs to return

        Returns:
            List of job instances
        """
        pass

    @abstractmethod
    def cleanup_registry(
        self,
        registry_type: str | None = None,
        max_age_days: int | None = None,
    ) -> dict:
        """Clean up old registry entries.

        Returns:
            Dict with cleanup statistics
        """
        pass

    @abstractmethod
    def get_job_by_id(self, job_id: int):
        """Get job by ID.

        Returns:
            Job instance or None if not found
        """
        pass

    @abstractmethod
    def mark_job_success(
        self,
        job_id: int,
        output: str = "",
        expected_version: int | None = None,
        attempt=None,
    ):
        """Mark job as successful.

        Args:
            job_id: Job ID
            output: Job output/result
            expected_version: If given, fences the write with optimistic
                locking against this version (the version the caller
                observed before executing the job). Raises JobFencingError
                if the row's current version has moved on — another worker
                already reclaimed and possibly re-ran this job.
            attempt: ``sqlery.core.attempts.AttemptHandle`` of the claim being completed.
                The attempt is closed in the same transaction as the job update; if it is
                no longer open (already finished, or abandoned by recovery) the completion
                is stale and the job row is left untouched. Without a handle, every open
                attempt of the job is closed.

        Returns:
            Updated job instance

        Raises:
            JobFencingError: expected_version no longer current, or attempt no longer open
        """
        pass

    @abstractmethod
    def mark_job_failed(
        self,
        job_id: int,
        error: str,
        traceback: str = "",
        expected_version: int | None = None,
        attempt=None,
    ):
        """Mark job as failed.

        Args:
            job_id: Job ID
            error: Error message
            traceback: Full traceback
            expected_version: See mark_job_success.
            attempt: See mark_job_success (outcome ``failed``; without a handle the open
                attempts are ``abandoned``).

        Returns:
            Updated job instance

        Raises:
            JobFencingError: expected_version no longer current, or attempt no longer open
        """
        pass

    @abstractmethod
    def mark_job_archived(self, job_id: int):
        """Mark a failed job as archived (a retry has been created for it).

        Args:
            job_id: Job ID
        """
        pass

    @abstractmethod
    def cascade_ancestor_status(self, job_id: int, status: str):
        """Walk parent_job_id chain and set all ancestors to the given status.

        Args:
            job_id: Starting job ID (walks upward from this job's parent)
            status: Status to set on ancestors (e.g. 'success')
        """
        pass

    @abstractmethod
    def has_pending_job_for_scheduled_task(self, task_id: int) -> bool:
        """Check if scheduled task has pending jobs.

        Args:
            task_id: Scheduled task ID

        Returns:
            True if has pending jobs, False otherwise
        """
        pass

    @abstractmethod
    def update_scheduled_task_next_run(self, task_id: int, next_run_at: datetime):
        """Update scheduled task's next run time.

        Args:
            task_id: Scheduled task ID
            next_run_at: Next run datetime
        """
        pass

    @abstractmethod
    def advance_scheduled_task_if_due(
        self,
        task_id: int,
        observed_next_run_at: datetime,
        new_next_run_at: datetime,
        job_kwargs: dict,
    ) -> Any:
        """Atomically advance a scheduled task and enqueue its job in one transaction.

        Conditionally advances the task's ``next_run_at`` to ``new_next_run_at``
        ONLY when the row's ``next_run_at`` still equals ``observed_next_run_at``
        (a compare-and-swap on the observed due time). ScheduledTask has no
        ``version`` column, so the observed ``next_run_at`` is itself the
        idempotency token. On a winning advance, the queued job is created from
        ``job_kwargs`` in the SAME transaction so the advance and the enqueue
        commit (or roll back) together. When another caller already advanced the
        row (the CAS is lost), no job is created and ``None`` is returned.

        This folds CRON-01 (atomic enqueue + next_run_at advance — a crash cannot
        double-fire or skip a tick) and CRON-04 (idempotency under two-leader
        overlap — only the caller whose advance wins enqueues) into a single
        primitive, replacing the prior non-atomic check-then-act sequence.

        Args:
            task_id: Scheduled task ID.
            observed_next_run_at: The ``next_run_at`` value observed when the task
                was found due; the CAS predicate compares against this.
            new_next_run_at: The value to advance ``next_run_at`` to when the CAS wins.
            job_kwargs: Keyword arguments passed through to create the queued job
                (e.g. ``task_path``, ``kwargs``, ``queue_name``, ``priority``,
                ``scheduled_task_id``) within the same transaction.

        Returns:
            The created job instance when this caller won the CAS, otherwise ``None``.
        """
        pass

    @abstractmethod
    def update_scheduled_task(self, task_id: int, **updates) -> Any:
        """Update scheduled task fields.

        Args:
            task_id: Scheduled task ID
            **updates: Fields to update

        Returns:
            Updated scheduled task instance
        """
        pass

    @abstractmethod
    def delete_scheduled_task(self, task_id: int) -> bool:
        """Delete scheduled task.

        Args:
            task_id: Scheduled task ID

        Returns:
            True if deleted, False if not found
        """
        pass

    @abstractmethod
    def get_scheduled_tasks(self, enabled_only: bool = False) -> list:
        """Get all scheduled tasks.

        Args:
            enabled_only: Only return enabled tasks

        Returns:
            List of scheduled task instances
        """
        pass

    @abstractmethod
    def get_scheduled_task(self, task_id: int):
        """Get scheduled task by ID.

        Args:
            task_id: Scheduled task ID

        Returns:
            Scheduled task instance or None if not found
        """
        pass

    @abstractmethod
    def get_running_jobs(self, queue_name: str | None = None) -> list:
        """Get currently running jobs.

        Args:
            queue_name: Optional queue name filter

        Returns:
            List of running job instances
        """
        pass

    @abstractmethod
    def get_running_jobs_for_liveness(self, queue_names: list[str] | None = None) -> list:
        """Return liveness snapshots for every running job (mode-agnostic).

        Each element is a ``sqlery.core.liveness.RunningJobLiveness`` record
        describing a ``status='running'`` job and its assigned worker. The
        daemon's zombie-detection logic consumes these instead of touching the
        ORM directly, so it works in both Django and standalone modes.

        Args:
            queue_names: If provided, only include jobs in these queues.
                         None means all queues.

        Returns:
            List of RunningJobLiveness records (datetimes tz-aware UTC).
        """
        pass

    @abstractmethod
    def fail_zombie_job(self, job_id: int, reason: str) -> bool:
        """Mark a running job failed because it was detected as a zombie.

        Sets error=reason and termination_reason="zombie_job".

        Args:
            job_id: Job to fail.
            reason: Human-readable reason recorded as the job error.

        Returns:
            True if the job was found and marked failed, else False.
        """
        pass

    @abstractmethod
    def has_running_jobs_in_queue(self, queue_name: str, exclude_job_id: int | None = None) -> bool:
        """Check if queue has running jobs.

        Args:
            queue_name: Queue name
            exclude_job_id: Exclude this job ID from check

        Returns:
            True if has running jobs, False otherwise
        """
        pass

    def queue_lock_holders(self, queue_name: str, exclude_job_id: int | None = None) -> list:
        """The running jobs of a queue as ``contract.queue_lock.Holder`` rows (clause QL-1).

        Default for backends that do not report holder liveness: every running job is a
        live holder (the old queue-wide behavior; a dead holder blocks until a sweep).
        """
        from datetime import UTC, datetime

        from sqlery.contract.queue_lock import Holder

        if not self.has_running_jobs_in_queue(queue_name, exclude_job_id=exclude_job_id):
            return []
        now = datetime.now(UTC)
        return [Holder("busy", now, now, 0)]

    @abstractmethod
    def release_job(self, job_id: int):
        """Release a claimed job back to queued status.

        Args:
            job_id: Job ID
        """
        pass

    def count_abandoned_attempts(self, job_id: int) -> int:
        """Count prior abandoned execution attempts for ``job_id`` (crash requeue cap)."""
        return 0

    @abstractmethod
    def get_jobs(
        self,
        status: str | None = None,
        queue_name: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list:
        """Get jobs with optional filtering and pagination.

        Args:
            status: Filter by status (queued/running/success/failed)
            queue_name: Filter by queue name
            limit: Maximum number of jobs to return
            offset: Number of jobs to skip (for pagination)

        Returns:
            List of job instances
        """
        pass

    @abstractmethod
    def count_jobs(
        self,
        status: str | None = None,
        queue_name: str | None = None,
    ) -> int:
        """Count jobs with optional filtering.

        Args:
            status: Filter by status
            queue_name: Filter by queue name

        Returns:
            Total count of matching jobs
        """
        pass


class AsyncDatabaseBackend(ABC):
    """Abstract async database backend interface.

    Hot-path async analog of :class:`DatabaseBackend`. Only the methods the
    AsyncWorker (ASYN-04) and serverless async paths actually await are
    declared here -- daemon/scheduler internals remain on the sync ABC.

    Method signatures mirror their sync counterparts (same args, awaitable
    return). Concrete implementations live in DjangoAsyncBackend (ASYN-02)
    and SQLAlchemyAsyncBackend (ASYN-03).
    """

    async def anext_due_delay(self, queues: list[str]) -> float | None:
        """Async analog of DatabaseBackend.next_due_delay.

        ``None`` (the default) means "nothing scheduled" or "unknown", so the
        AsyncWorker keeps its normal poll interval.
        """
        return None

    async def aready_tables_exist(self) -> bool:
        """Whether the ready-queue tables exist (the AsyncWorker refuses to start without
        them). Backends that keep no ready queue return True."""
        return True

    async def ahistory_table_exists(self) -> bool:
        """Whether the job history table exists (the AsyncWorker refuses to start without
        it). Backends that keep no history return True."""
        return True

    async def arelease_dependents(self, job_id, parent_job_id=None) -> int:
        """Re-check the jobs blocked on ``job_id``, which reached its final state (the worker
        calls this after it has decided on the retry). Backends without a blocked set
        return 0."""
        return 0

    async def aattempt_table_exists(self) -> bool:
        """Whether the execution attempt table exists (the AsyncWorker refuses to start
        without it). Backends that do not record attempts return True."""
        return True

    @abstractmethod
    async def aclaim_job(self, queues: list[str], worker_id: str):
        """Async analog of DatabaseBackend.claim_job."""
        pass

    @abstractmethod
    async def amark_running(self, job_id, worker_id) -> None:
        """Async analog of DatabaseBackend.update_worker_heartbeat (running)."""
        pass

    @abstractmethod
    async def amark_success(self, job_id, result, attempt=None) -> None:
        """Async analog of DatabaseBackend.mark_job_success (``attempt`` fences the write)."""
        pass

    @abstractmethod
    async def amark_failed(
        self, job_id, error: str, traceback: str | None = None, attempt=None
    ) -> None:
        """Async analog of DatabaseBackend.mark_job_failed (``attempt`` fences the write)."""
        pass

    @abstractmethod
    async def amark_shutting_down(self, job_id) -> None:
        """Mark a job as transitioning to shutting-down (ASYN-05 transient state)."""
        pass

    @abstractmethod
    async def aget_status(self, job_id) -> str | None:
        """Async fetch of a job's current status string. Returns None if missing."""
        pass

    @abstractmethod
    async def aget_job(self, job_id):
        """Async analog of DatabaseBackend.get_job_by_id."""
        pass

    @abstractmethod
    async def aupdate_heartbeat(self, worker_id) -> None:
        """Async analog of DatabaseBackend.refresh_worker_heartbeat."""
        pass

    async def aget_paused_until(self, worker_id):
        """Async analog of ``DatabaseBackend.get_worker_paused_until``; ``None`` = not paused."""
        return None

    @abstractmethod
    async def aregister_worker(self, worker_id, metadata: dict) -> None:
        """Async analog of DatabaseBackend.update_worker_heartbeat (register)."""
        pass

    @abstractmethod
    async def aunregister_worker(self, worker_id) -> None:
        """Async analog of DatabaseBackend.delete_worker_registration."""
        pass

    @abstractmethod
    async def aclaim_lease(self, queue_name: str, worker_id: str, ttl_seconds: int) -> bool:
        """Async analog of DatabaseBackend.claim_queue_leases (single queue)."""
        pass

    @abstractmethod
    async def arenew_lease(self, queue_name: str, worker_id: str) -> bool:
        """Async analog of DatabaseBackend.renew_queue_leases (single queue)."""
        pass

    @abstractmethod
    async def arelease_lease(self, queue_name: str, worker_id: str) -> None:
        """Async analog of DatabaseBackend.release_queue_leases (single queue)."""
        pass

    @abstractmethod
    async def aget_due_scheduled_tasks(self, now) -> list:
        """Async analog of DatabaseBackend.get_due_scheduled_tasks."""
        pass

    @abstractmethod
    async def arequeue_retry(self, failed_job) -> None:
        """Insert a fresh ``queued`` row carrying the retry chain from a failed job.

        Async analog of the sync worker's ``_retry_job`` requeue step. Must be
        implemented by every concrete async backend so retries are never
        silently dropped -- see ``AsyncWorker._requeue_for_retry``.
        """
        pass

    @abstractmethod
    async def aregistry_add(self, registry_name: str, job_id) -> None:
        """Async analog of DatabaseBackend.add_job_to_registry."""
        pass

    @abstractmethod
    async def aregistry_remove(self, registry_name: str, job_id) -> None:
        """Async analog of DatabaseBackend.remove_job_from_registry."""
        pass


class Config(ABC):
    """Abstract configuration interface."""

    @abstractmethod
    def get(self, key: str, default: Any = None) -> Any:
        """Get configuration value."""
        pass

    @abstractmethod
    def set(self, key: str, value: Any):
        """Set configuration value (standalone mode only)."""
        pass

    @abstractmethod
    def all(self) -> dict:
        """Get all configuration values."""
        pass


def _detect_mode() -> str:
    """Detect if running in Django or standalone mode.

    Returns:
        'django' or 'standalone'
    """
    # Explicit standalone override: honored even when Django happens to be
    # importable/configured in the same process (e.g. the parity CI rail and
    # the no-Django subprocess launchers that already set this env var).
    if os.environ.get("SQLERY_FORCE_STANDALONE") == "1":
        return "standalone"

    # Check if Django is configured and available
    if "django" in sys.modules:
        try:
            # from django.conf import settings  # moved to top-level
            # Check if Django settings are configured
            if _django_settings is not None and _django_settings.configured:
                return "django"
        except ImportError:
            pass

    return "standalone"


def _initialize_backend():
    """Initialize the appropriate backend based on detected mode."""
    global _backend

    if _backend is not None:
        return _backend

    mode = _detect_mode()

    if mode == "django":
        # from .django_sqlery.backend import DjangoBackend  # Wrong: looks in compat/django_sqlery/
        from sqlery.django_sqlery.backend import (
            DjangoBackend,
        )  # Inline to avoid circular import: compat -> backend -> compat

        _backend = DjangoBackend()
    else:
        # from .fastapi_sqlery.backend import SQLAlchemyBackend  # Wrong: looks in compat/fastapi_sqlery/
        from sqlery.fastapi_sqlery.backend import (
            SQLAlchemyBackend,
        )  # Inline to avoid circular import: compat -> backend -> compat

        _backend = SQLAlchemyBackend()

    return _backend


def _initialize_config():
    """Initialize the appropriate config based on detected mode."""
    global _config

    if _config is not None:
        return _config

    mode = _detect_mode()

    if mode == "django":
        # from .django_sqlery.config import DjangoConfig  # Wrong: looks in compat/django_sqlery/
        from sqlery.django_sqlery.config import (
            DjangoConfig,
        )  # Inline to avoid circular import: compat -> backend -> compat

        _config = DjangoConfig()
    else:
        # from .fastapi_sqlery.config import StandaloneConfig  # Wrong: looks in compat/fastapi_sqlery/
        from sqlery.fastapi_sqlery.config import (
            StandaloneConfig,
        )  # Inline to avoid circular import: compat -> backend -> compat

        _config = StandaloneConfig()

    return _config


def _reset_backend():
    """Reset the cached backend + config singletons.

    Intended for tests that rebuild process-wide state between cases (e.g. the
    `tests/integration/` matrix that switches integration modes per parametrize
    cell). Not a public API — callers outside the test suite should not depend
    on this function.
    """
    global _backend, _config
    _backend = None
    _config = None


def get_backend() -> DatabaseBackend:
    """Get the active database backend.

    Auto-detects Django vs standalone mode and returns appropriate backend.

    Returns:
        DatabaseBackend instance (DjangoBackend or SQLAlchemyBackend)
    """
    return _initialize_backend()


def get_config(key: str, default: Any = None) -> Any:
    """Get configuration value.

    Works in both Django and standalone modes.

    Args:
        key: Configuration key (e.g., 'DEFAULT_QUEUE', 'MAX_WORKERS_PER_NODE')
        default: Default value if key not found

    Returns:
        Configuration value

    Example:
        >>> get_config('DEFAULT_QUEUE', 'default')
        'default'
        >>> get_config('MAX_WORKERS_PER_NODE', 3)
        5
    """
    config = _initialize_config()
    return config.get(key, default)


def set_config(key: str, value: Any):
    """Set configuration value (standalone mode only).

    In Django mode, this is a no-op (use Django settings instead).

    Args:
        key: Configuration key
        value: Configuration value
    """
    config = _initialize_config()
    config.set(key, value)


def get_all_config() -> dict:
    """Get all configuration values as a dictionary.

    Returns:
        Dict of all config values
    """
    config = _initialize_config()
    return config.all()


def is_django_mode() -> bool:
    """Check if running in Django mode.

    Returns:
        True if Django mode, False if standalone
    """
    return _detect_mode() == "django"


def is_standalone_mode() -> bool:
    """Check if running in standalone mode.

    Returns:
        True if standalone mode, False if Django
    """
    return _detect_mode() == "standalone"


def initialize(
    database_url: str | None = None,
    # max_workers: int = 3,
    # Old: max_workers: int = 1,
    max_workers: int | None = None,
    worker_queues: list[str] | None = None,
    # Old: enable_daemon: bool = True, daemon_check_interval: int = 10, pool_size: int = 5,
    #      max_overflow: int = 10, pool_timeout: int = 30, pool_recycle: int = 1800  (#85)
    enable_daemon: bool | None = None,
    daemon_check_interval: int | None = None,
    pool_size: int | None = None,
    max_overflow: int | None = None,
    pool_timeout: int | None = None,
    pool_recycle: int | None = None,
    create_schema: bool = True,
    **kwargs,
):
    """Initialize sqlery in standalone mode.

    This is only needed in standalone mode. Django mode auto-configures from settings.

    An option that is not given keeps its value: the one set earlier with ``set_config()`` or
    by an environment variable, else the default.

    Args:
        database_url: Database URL (PostgreSQL or SQLite, e.g. sqlite:///jobs.db)
        max_workers: Worker processes per node (default: the number of CPUs, like Celery)
        worker_queues: List of queue names to process (default: ``['default']``)
        enable_daemon: Enable daemon mode (default: True)
        daemon_check_interval: Seconds between daemon checks (default: 10)
        pool_size: Connection pool size (default: 5)
        max_overflow: Max overflow connections beyond pool_size (default: 10)
        pool_timeout: Seconds to wait for a connection from the pool (default: 30)
        pool_recycle: Seconds before recycling connections (prevents stale connections;
            default: 1800)
        create_schema: False configures only and opens no connection; the tables must exist
        **kwargs: Additional configuration options

    Example:
        >>> from sqlery import initialize
        >>> initialize(
        ...     database_url='postgresql://localhost/jobs',
        ...     max_workers=5,
        ...     worker_queues=['high', 'default', 'low'],
        ...     enable_daemon=True,
        ...     pool_size=10,
        ...     max_overflow=20,
        ...     pool_timeout=60,
        ... )
    """
    if is_django_mode():
        raise RuntimeError(
            "initialize() is only for standalone mode. "
            "In Django mode, configure via settings.py instead."
        )

    # Set core configuration
    if database_url:
        set_config("DATABASE_URL", database_url)

    # Unset: keep the config/env value (for MAX_WORKERS_PER_NODE else one per CPU).
    # Old: only max_workers did; the others wrote their default over it (#85)
    given = {
        "MAX_WORKERS_PER_NODE": max_workers,
        "WORKER_QUEUES": worker_queues if worker_queues is None else worker_queues or ["default"],
        "ENABLE_DAEMON": enable_daemon,
        "DAEMON_CHECK_INTERVAL": daemon_check_interval,
        "POOL_SIZE": pool_size,
        "MAX_OVERFLOW": max_overflow,
        "POOL_TIMEOUT": pool_timeout,
        "POOL_RECYCLE": pool_recycle,
    }
    for key, value in given.items():
        if value is not None:
            set_config(key, value)

    # Set any additional config
    for key, value in kwargs.items():
        set_config(key, value)

    # Initialize database (creates tables)
    # from .fastapi_sqlery.database import init_database  # Wrong: looks in compat/fastapi_sqlery/
    from sqlery.fastapi_sqlery.database import (
        init_database,
    )  # Inline to avoid circular import: compat -> backend -> compat

    # init_database(database_url or get_config('DATABASE_URL'))
    init_database(
        database_url or get_config("DATABASE_URL"),
        pool_size=get_config("POOL_SIZE", 5),
        max_overflow=get_config("MAX_OVERFLOW", 10),
        pool_timeout=get_config("POOL_TIMEOUT", 30),
        pool_recycle=get_config("POOL_RECYCLE", 1800),
        create_schema=create_schema,
    )


# Export main API
__all__ = [
    "DatabaseBackend",
    "AsyncDatabaseBackend",
    "Config",
    "get_backend",
    "get_config",
    "set_config",
    "get_all_config",
    "is_django_mode",
    "is_standalone_mode",
    "initialize",
]
