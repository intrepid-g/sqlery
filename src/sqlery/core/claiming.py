"""Framework-agnostic job claiming algorithm.

Promoted from django_sqlery/worker_claiming.py. The orchestration logic
(loop over candidates, check concurrency, check rate limits, check deps,
claim) is pure algorithm parameterized by backend calls.

All database operations are delegated to the DatabaseBackend ABC.
"""

import inspect
import logging
import os
import socket
from datetime import datetime, timezone

from sqlery.core.utils import parse_rate_limit
from sqlery.core.registry import track_job_start, track_job_finish

# Optional Django imports — only needed by the legacy release_job() helper
# which is preserved here for the django_sqlery worker_process.py runner.
try:
    from django.db import transaction as _django_transaction
    from django.db.models import F as _django_F
    from django.utils import timezone as _django_timezone
except ImportError:
    _django_transaction = None
    _django_F = None
    _django_timezone = None

logger = logging.getLogger(__name__)

__all__ = [
    "get_node_id",
    "check_tag_concurrency_limits",
    "check_tag_rate_limits",
    "check_job_dependencies",
    "dependency_state",
    "expire_ttl_jobs",
    "ttl_passed",
    "claim_next_job_with_queue_priority",
    "release_job",
]


def get_node_id():
    """Get the node identifier (hostname or NODE_ID env var)."""
    return os.environ.get("NODE_ID", socket.gethostname())


def _config_limits(name: str) -> dict:
    """Read a {tag: limit} mapping from config; tolerate missing/invalid values."""
    try:
        from sqlery.compat import get_config

        value = get_config(name, {})
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


QUEUE_LOCK_PREFIX = "__queue__:"  # tag-lock key that serializes a queue's lock check + claim


def _alive_timeout() -> float:
    try:
        from sqlery.compat import get_config

        return float(get_config("WORKER_ALIVE_TIMEOUT", 30))
    except Exception:
        return 30.0


def _locked_queue_kwargs(queue_locks: dict, fn) -> dict:
    """Tell ``get_claimable_jobs`` which queues are locked, so their non-parallel jobs are left
    out by the query instead of being read page by page (#66).

    A custom backend whose method predates the keyword gets nothing, and scans as before.
    """
    locked = sorted(queue for queue, is_locked in queue_locks.items() if is_locked)
    if not locked:
        return {}
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    return {"exclude_serial_queues": locked} if "exclude_serial_queues" in params else {}


def queue_locked(job, holders_of, cache: dict | None = None) -> bool:
    """True if ``job`` must wait for a live holder of its queue's lock (clause QL-2).

    ``holders_of(queue_name)`` returns the queue's ``Holder`` rows; ``cache`` remembers the
    locked queues for one claim scan (most jobs are non-parallel: one query per queue, not
    per candidate). A free queue is not remembered: once this candidate's transaction ends,
    another worker can take the queue (#72).
    """
    from sqlery.contract.queue_lock import must_wait

    if getattr(job, "allow_parallel", True):
        return False
    queue = job.queue_name
    # Old: if cache is not None and queue in cache: return cache[queue]
    if cache is not None and cache.get(queue):
        return True
    locked = must_wait(False, holders_of(queue), datetime.now(timezone.utc), _alive_timeout())
    if cache is not None and locked:
        cache[queue] = True
    return locked


def check_tag_concurrency_limits(job, tag_limits: dict, backend) -> bool:
    """Check if job's tags would exceed configured concurrency limits.

    Args:
        job: Job instance with tags field
        tag_limits: Dict mapping tag -> max concurrent jobs
        backend: DatabaseBackend instance

    Returns:
        True if job can run, False if tag limits would be exceeded
    """
    if not getattr(job, 'tags', None):
        return True

    if not tag_limits:
        return True

    for tag in job.tags:
        limit = tag_limits.get(tag)
        if limit is None:
            continue

        from ..contract.tag_limits import tag_at_concurrency_capacity

        running_count = backend.count_running_with_tag(tag)
        if tag_at_concurrency_capacity(running_count, limit):
            return False

    return True


def check_tag_rate_limits(job, tag_rate_limits: dict, backend) -> bool:
    """Check if job's tags would exceed configured rate limits.

    Rate limits control how many jobs can START within a time window.

    Args:
        job: Job instance with tags field
        tag_rate_limits: Dict mapping tag -> rate limit string (e.g., "60/m")
        backend: DatabaseBackend instance

    Returns:
        True if job can run, False if rate limits would be exceeded
    """
    if not getattr(job, 'tags', None):
        return True

    if not tag_rate_limits:
        return True

    # from datetime import datetime, timezone  # moved to top-level

    for tag in job.tags:
        rate_limit_str = tag_rate_limits.get(tag)
        if not rate_limit_str:
            continue

        try:
            count, time_window = parse_rate_limit(rate_limit_str)
        except ValueError as e:
            logger.error(f"Invalid rate limit for tag '{tag}': {e}")
            continue

        now = datetime.now(timezone.utc)
        threshold = now - time_window

        started_count = backend.count_started_with_tag_since(tag, threshold)

        if started_count >= count:
            logger.debug(
                f"Rate limit exceeded for tag '{tag}': {started_count}/{count} "
                f"started in last {time_window.total_seconds()}s"
            )
            return False

    return True


def _is_lost_race(exc: Exception) -> bool:
    """True if exc is an optimistic-lock/fencing conflict (another worker handled the job)."""
    return type(exc).__name__ in ("ConcurrentModificationError", "JobFencingError")


def _fail_waiting_job(job, error: str, termination_reason: str) -> None:
    """Fail a job that is waiting in the queue, only if it is still waiting.

    The claim no longer changes the job row, so the job's version cannot tell that another
    worker started it since it was read: a model that supports it (``idle_only``) loses that
    race instead of failing a running job (a lost race, see :func:`_is_lost_race`).
    """
    import inspect

    try:
        takes_idle_only = "idle_only" in inspect.signature(job.mark_failed).parameters
    except (TypeError, ValueError):
        takes_idle_only = False
    if takes_idle_only:
        job.mark_failed(error=error, termination_reason=termination_reason, idle_only=True)
    else:
        job.mark_failed(error=error, termination_reason=termination_reason)


def dependency_state(job) -> str:
    """Decide what a candidate's dependencies say: ``met``, ``pending``, ``failed`` or ``skip``.

    ``failed`` means a dependency failed and this job has been marked failed;
    ``pending`` means a dependency is not complete yet; ``skip`` means the job was modified
    concurrently (another worker handled it).

    Args:
        job: Job instance with dependencies field and check_dependencies_met() method
    """
    if not getattr(job, 'dependencies', None):
        return "met"

    all_met, failed_deps = job.check_dependencies_met()

    if failed_deps:
        try:
            _fail_waiting_job(
                job,
                error=f"Dependencies failed: {failed_deps}",
                termination_reason="dependency_failed",
            )
        except Exception as e:
            if not _is_lost_race(e):
                raise
            logger.debug(f"Job {job.id} was modified concurrently; skipping: {e}")
            return "skip"
        logger.info(f"Failed job {job.id} due to failed dependencies: {failed_deps}")
        return "failed"

    if not all_met:
        logger.debug(f"Skipping job {job.id} - dependencies not yet complete")
        return "pending"

    return "met"


def check_job_dependencies(job) -> bool:
    """Check if all job dependencies have completed successfully.

    If any dependency has failed, marks this job as failed.
    If dependencies are not yet complete, returns False to skip claiming.

    Args:
        job: Job instance with dependencies field and check_dependencies_met() method

    Returns:
        True if job can run (dependencies met), False if should skip
    """
    return dependency_state(job) == "met"


def ttl_passed(job, now: datetime) -> bool:
    """True if ``job`` has waited in the queue for longer than its ``ttl``.

    The wait starts when the job may first run: at ``scheduled_at`` if that is later than
    ``created_at``. Otherwise a retry with a backoff longer than its ttl would expire before
    it is due (#85).
    """
    starts = [
        at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        for at in (job.created_at, job.scheduled_at)
        if at is not None
    ]
    return bool(job.ttl and starts) and (now - max(starts)).total_seconds() > job.ttl


def expire_ttl_jobs(backend) -> int:
    """Mark queued jobs as failed if their TTL has expired.

    Args:
        backend: DatabaseBackend instance

    Returns:
        Number of expired jobs
    """
    expired_jobs = backend.get_expired_ttl_jobs()

    expired_count = 0
    for job in expired_jobs:
        error = f"Job expired after {job.ttl}s in queue"
        try:
            # The backend persists the expiry through its fenced terminal path (detached rows
            # of the standalone backend would otherwise be mutated in memory only).
            expire = getattr(backend, "expire_queued_job", None)
            if expire is not None:
                if not expire(job, error, "expired"):
                    logger.debug(f"Job {job.id} is no longer queued; skipping expiry")
                    continue
            else:
                job.mark_failed(error=error, termination_reason="expired")
        except Exception as e:
            if not _is_lost_race(e):
                raise
            logger.debug(f"Job {job.id} was modified concurrently; skipping expiry: {e}")
            continue
        expired_count += 1
        logger.info(f"Expired job {job.id} (ttl={job.ttl}s)")

    return expired_count


def claim_next_job_with_queue_priority(
    worker,
    backend,
    queues: list[str],
    queue_priorities: dict[str, int] | None = None,
    tag_concurrency_limits: dict | None = None,
    tag_rate_limits: dict | None = None,
    max_attempts: int = 10,
    enable_registries: bool = True,
):
    """Atomically claim next job with proper queue priority ordering.

    This is the core claiming algorithm, promoted from django_sqlery.
    It loops over candidates, checks concurrency limits, rate limits,
    and dependencies before claiming.

    Args:
        worker: Worker instance that will process the job
        backend: DatabaseBackend instance
        queues: List of queue names to claim from
        queue_priorities: Optional {queue_name: weight} for ordering
        tag_concurrency_limits: Optional {tag: max_concurrent} limits
        tag_rate_limits: Optional {tag: rate_limit_str} limits
        max_attempts: Page size when scanning candidates (the scan continues until exhausted)
        enable_registries: Whether to track job start in registry

    Returns:
        Job instance if claimed, None if no jobs available
    """
    # Limits come from config (TAG_CONCURRENCY_LIMITS / TAG_RATE_LIMITS) unless given.
    # Callers historically passed nothing, which silently disabled both features.
    # Dynamic DB tag concurrency limits are loaded lazily in _claim_from_candidates
    # only when a candidate actually carries tags, keeping untagged claims at 0 extra SQL.
    if tag_rate_limits is None:
        tag_rate_limits = _config_limits("TAG_RATE_LIMITS")

    # Expire TTL jobs before claiming
    expire_ttl_jobs(backend)

    # Scan in pages of ``max_attempts`` until the candidate set is exhausted. Every
    # inspected-and-skipped id is excluded from the next page, so blocked jobs (unmet
    # dependencies, tag limits) at the head of the queue can never hide runnable work.
    seen: list = []
    queue_locks: dict = {}  # queue -> holds a live non-parallel lock (QL-2), per claim scan
    while True:
        candidates = backend.get_claimable_jobs(
            queues=queues,
            priority_weights=queue_priorities,
            limit=max_attempts,
            exclude_ids=seen,
            **_locked_queue_kwargs(queue_locks, backend.get_claimable_jobs),
        )
        candidates = [job for job in candidates if job.id not in seen]
        if not candidates:
            return None
        seen.extend(job.id for job in candidates)
        job = _claim_from_candidates(
            candidates,
            worker,
            backend,
            tag_concurrency_limits,
            tag_rate_limits,
            enable_registries,
            queue_locks,
        )
        if job is not None:
            return job


def _claim_from_candidates(
    candidates, worker, backend, tag_concurrency_limits, tag_rate_limits, enable_registries,
    queue_locks: dict | None = None,
):
    """Try each candidate in order; return the first one that passes every check and claims."""
    if queue_locks is None:
        queue_locks = {}
    for job in candidates:
        # Known to be locked in this scan: ask nothing more about it (#66).
        if not getattr(job, "allow_parallel", True) and queue_locks.get(job.queue_name):
            continue

        # Acquire exclusive locks on tag coordination rows
        tags = getattr(job, 'tags', None)
        if tags:
            if tag_concurrency_limits is None:
                from .tag_limits import get_tag_concurrency_limits

                tag_concurrency_limits = get_tag_concurrency_limits(backend=backend)
            tags_with_limits = [
                tag for tag in tags
                if tag in tag_rate_limits or tag in tag_concurrency_limits
            ]
            if tags_with_limits:
                sorted_tags = sorted(tags_with_limits)
                # Non-blocking: False means another worker holds a tag lock, so treat this
                # candidate as tag-limited and move on instead of waiting.
                if backend.acquire_tag_locks(sorted_tags) is False:
                    continue

        # Check tag concurrency limits
        if not check_tag_concurrency_limits(job, tag_concurrency_limits, backend):
            continue

        # Check tag rate limits
        if not check_tag_rate_limits(job, tag_rate_limits, backend):
            continue

        # Check job dependencies. A job that has to wait leaves the ready queue for the
        # blocked set, so later claims do not examine it again until a dependency finishes.
        state = dependency_state(job)
        if state == "pending":
            backend.block_job(job)
            continue
        if state != "met":
            continue

        # Non-parallel job: skip it (it stays ready) while its queue has a live holder.
        # The queue's tag lock serializes this check with the claim on PostgreSQL.
        # SQLite takes no lock here (as with tag limits): the caller must claim inside one
        # transaction, where SQLite lets no other writer in between a read and our write (#85).
        if not getattr(job, "allow_parallel", True):
            if backend.acquire_tag_locks([QUEUE_LOCK_PREFIX + job.queue_name]) is False:
                # Another worker is claiming from this queue: it stays locked for this scan.
                queue_locks[job.queue_name] = True
                continue
            if queue_locked(job, backend.queue_lock_holders, queue_locks):
                continue

        # All checks passed — atomically claim
        if not backend.atomic_claim_job(job, worker):
            continue

        # Successfully claimed! Update worker status
        if hasattr(worker, 'status'):
            worker.status = "busy"
        # Old: if hasattr(worker, 'current_job'): worker.current_job = job
        if hasattr(worker, 'current_job_id'):
            worker.current_job_id = job.id
        if hasattr(worker, 'last_heartbeat'):
            # Refresh heartbeat on claim so an idle worker's stale pre-claim
            # heartbeat doesn't briefly trip the dashboard's stale-worker warning.
            worker.last_heartbeat = datetime.now(timezone.utc)
        if hasattr(worker, 'save'):
            # Old: worker.save(update_fields=["status", "current_job"])
            update_fields = ["status", "current_job_id"]
            if hasattr(worker, 'last_heartbeat'):
                update_fields.append("last_heartbeat")
            worker.save(update_fields=update_fields)

        # Track in registry
        if enable_registries:
            track_job_start(job)

        return job

    return None


def release_job(worker, job, status, **kwargs):
    """Release a job after processing (legacy Django-mode helper), then re-check the jobs
    that were waiting on it.

    See :func:`_release_job` for the arguments.
    """
    _release_job(worker, job, status, **kwargs)
    if status in ("success", "failed"):
        try:
            from sqlery.compat import get_backend

            get_backend().release_dependents(job.id, getattr(job, "parent_job_id", None))
        except Exception as e:
            # The scheduler leader's periodic sweep repairs a missed release.
            logger.warning(f"Releasing dependents of job {job.id} failed: {e}")


def _release_job(worker, job, status, **kwargs):
    """Release a job after processing (legacy Django-mode helper).

    Promoted verbatim from django_sqlery/worker_claiming.py so the Django
    worker_process.py runner can keep using it via sqlery.core.claiming.
    Requires Django to be installed; raises RuntimeError if Django is missing.

    Args:
        worker: Worker instance that processed the job
        job: QueuedJob instance to release
        status: Final status ('success' or 'failed')
        **kwargs: Additional fields to update (output, error, traceback, etc.)
    """
    if _django_transaction is None or _django_F is None or _django_timezone is None:
        raise RuntimeError(
            "release_job() requires Django; install django to use this helper or "
            "switch to DatabaseBackend.release_job(job_id) for framework-agnostic code."
        )

    # Lazy import to keep core import-clean when Django is absent.
    from sqlery.core.attempts import OUTCOME_ABANDONED, OUTCOME_SUCCESS
    from sqlery.django_sqlery.db_compat import write_atomic
    from sqlery.django_sqlery.models import JobAttempt, QueuedJob
    from sqlery.django_sqlery.settings import get_setting

    with write_atomic():
        # When it started is on its attempt (the claim writes nothing to the job row).
        open_attempt = JobAttempt.open_for(job.id)
        started_at = open_attempt.claimed_at if open_attempt is not None else job.started_at
        # Unfenced by design: the executor already closed the attempt when it recorded the
        # outcome; this only sweeps anything still open (a crash between the two writes).
        JobAttempt.close_open(
            job.id, OUTCOME_SUCCESS if status == "success" else OUTCOME_ABANDONED
        )
        expected_version = job.version
        finished_at = datetime.now(timezone.utc)  # Old: Django's, naive with USE_TZ=False (#88)
        duration_seconds = None
        if started_at:
            duration_seconds = (finished_at - started_at).total_seconds()

        update_fields = {
            'status': status,
            'worker': None,
            'finished_at': finished_at,
            'duration_seconds': duration_seconds,
            'version': _django_F('version') + 1,
        }

        for key, value in kwargs.items():
            if hasattr(job, key) and key != 'version':
                update_fields[key] = value

        rows_updated = QueuedJob.objects.filter(
            id=job.id,
            version=expected_version,
        ).update(**update_fields)

        if rows_updated == 0:
            logger.warning(
                f"Job {job.id} version conflict in release_job - another process modified it"
            )

        try:
            job.refresh_from_db()
        except QueuedJob.DoesNotExist:
            worker.status = "idle"
            # Old: worker.current_job = None
            worker.current_job_id = None
            worker.jobs_processed += 1
            # Old: worker.save(update_fields=["status", "current_job", "jobs_processed"])
            worker.save(update_fields=["status", "current_job_id", "jobs_processed"])
            return

        if get_setting('ENABLE_REGISTRIES', True):
            track_job_finish(job, status=status)

        worker.status = "idle"
        # Old: worker.current_job = None
        worker.current_job_id = None
        worker.jobs_processed += 1
        # Old: worker.save(update_fields=["status", "current_job", "jobs_processed"])
        worker.save(update_fields=["status", "current_job_id", "jobs_processed"])
