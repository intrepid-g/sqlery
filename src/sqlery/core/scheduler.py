"""Django-agnostic scheduled task management."""

import json
import logging
import random
import sys
import time
from datetime import datetime, timedelta, timezone

from ..compat import get_backend, get_config, is_django_mode
from ..crontab import next_cron_occurrence
from . import rotation
from .ready import Throttle

try:
    import psycopg
    from psycopg import sql as pgsql
    _PSYCOPG_AVAILABLE = True
except ImportError:
    psycopg = None
    pgsql = None
    _PSYCOPG_AVAILABLE = False

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Advisory-lock constant for the staging promotion DDL lock (D9, Phase 14).
# Derived from the 8-char ASCII tag "SQLEPROM" — fits in signed PostgreSQL int8.
# ---------------------------------------------------------------------------
ADVISORY_LOCK_PROMOTE: int = int.from_bytes(b"SQLEPROM", "big")  # staging promotion DDL lock

# How far ahead of scheduled_at to promote rows: 30 seconds covers two
# default daemon ticks so jobs are never delayed by more than one tick.
_PROMOTION_LOOKAHEAD_SECONDS: int = 30

# Upper bound on the future-clamp loop in calculate_next_run. Guards against a
# misbehaving cron expression spinning forever; 2,000,000 covers ~3.8 years of
# every-minute ticks of downtime before the cap is reached.
_MAX_CLAMP_ITERATIONS = 2_000_000


class Scheduler:
    """Manages scheduled tasks and enqueues jobs when tasks are due.

    Works in both Django and standalone modes via backend abstraction.
    """

    def __init__(self, backend=None):
        """Initialize scheduler with optional backend.

        Args:
            backend: DatabaseBackend instance (auto-detected if not provided)
        """
        if backend is None:
            # from ..compat import get_backend  # moved to top-level
            backend = get_backend()
        self.backend = backend
        self._ready_sweep: Throttle | None = None
        self._ready_cursor = 0
        self._rotator = rotation.Rotator()

    def maintain_ready_queue(self, queue_names: list[str] | None = None) -> dict:
        """Repair the ready queue, at most once per ``READY_QUEUE_SWEEP_INTERVAL`` seconds.

        Called with the queues this scheduler leads: queued jobs that lost their ready entry
        get one back, and blocked jobs whose dependencies finished unnoticed are released.
        It is the safety net behind the entry bookkeeping of every enqueue / requeue / cancel
        path, so it never raises. ``READY_QUEUE_SWEEP_INTERVAL = 0`` disables it.
        """
        if self._ready_sweep is None:
            try:
                interval = float(get_config("READY_QUEUE_SWEEP_INTERVAL", 60))
            except (TypeError, ValueError):
                interval = 60.0
            self._ready_sweep = Throttle(interval)
        if not self._ready_sweep.due():
            return {}
        try:
            with self.backend.idle_transaction():
                result = self.backend.maintain_ready_queue(
                    list(queue_names) if queue_names else None,
                    after_job_id=self._ready_cursor,
                )
        except Exception as e:
            logger.error(f"Ready-queue maintenance failed: {e}", exc_info=True)
            return {}
        self._ready_cursor = (result or {}).get("cursor", 0) or 0
        return result or {}

    def run_due_tasks(self, queue_names: list[str] | None = None):
        """Find due scheduled tasks and enqueue jobs for them.

        Uses atomic claiming to prevent duplicate enqueueing across multiple
        scheduler instances.

        Args:
            queue_names: If provided, only process tasks in these queues.
                         None means process all queues (backwards-compatible).

        Returns:
            list: Job instances created
        """
        self._check_celery_beat()
        jobs = []
        now = datetime.now(timezone.utc)

        # Get all due tasks - we'll claim them atomically one by one
        due_tasks = self.backend.get_due_scheduled_tasks()

        if queue_names is not None:
            due_tasks = [t for t in due_tasks if t.queue_name in queue_names]

        logger.info(f"Found {len(due_tasks)} due scheduled tasks")

        # Process each task atomically to prevent duplicate enqueueing
        for task in due_tasks:
            try:
                # Atomically claim and enqueue the task. Own savepoint (#110): when the
                # caller holds a shared transaction, a failed task must not abort it.
                with self.backend.idle_transaction():
                    job = self._enqueue_for_scheduled_task(task)
                if job:
                    jobs.append(job)
            except Exception as e:
                logger.error(f"Error processing scheduled task '{task.name}': {e}")
                continue

        # The leader of these queues also keeps their ready queue consistent.
        self.maintain_ready_queue(queue_names)
        # Opt-in rotation of the ready table (#141); a no-op unless enabled on PostgreSQL.
        self._rotator.tick()

        return jobs

    def _check_celery_beat(self) -> None:
        """Log an error if a ``sqlery.compat.celery`` app loaded in this process has a beat
        schedule that is not in the database (#99). Never raises; costs a dictionary lookup
        when no such app is loaded, and one query per process when it has a schedule."""
        compat = sys.modules.get("sqlery.compat.celery._app")
        if compat is None:
            return
        try:
            with self.backend.idle_transaction():
                problem = compat.scheduler_problem()
        except Exception as e:
            problem = str(e)
        if problem:
            logger.error(f"Celery beat_schedule is not what will run. {problem}")

    def _enqueue_for_scheduled_task(self, task):
        """Enqueue a job for a scheduled task.

        For cron tasks, the next_run_at advance and the enqueue are a single
        atomic compare-and-swap (backend.advance_scheduled_task_if_due). The CAS
        winner is the only caller that enqueues, so double-fire is impossible even
        under brief two-leader overlap (CRON-01, CRON-04). The next occurrence is
        computed from the scheduled time (task.next_run_at), correcting drift
        (CRON-02), and an optional bounded jitter delay is applied before enqueue
        (CRON-03). interval/once branches keep their prior check-then-act behavior.

        Args:
            task: ScheduledTask instance

        Returns:
            Job instance if created, None if already fired / lost CAS
        """
        # Capture the scheduled due time BEFORE any advance — this is the CAS token.
        observed_due = task.next_run_at

        # Build the same job_kwargs the old create_job call used.
        kwargs = task.get_kwargs_dict() if hasattr(task, "get_kwargs_dict") else {}
        job_kwargs = {
            "task_path": task.task_path,
            "kwargs": kwargs,
            "queue_name": task.queue_name,
            "priority": task.priority,
            "scheduled_at": None,  # Run immediately
            "max_retries": getattr(task, "max_retries", 0),
            "retry_backoff": getattr(task, "retry_backoff", 1.0),
            "allow_parallel": getattr(task, "allow_parallel", False),
            "timeout_seconds": getattr(task, "timeout_seconds", None),
            "scheduled_task_id": task.id,
        }

        schedule_type = getattr(task, "schedule_type", "cron")
        is_cron = (schedule_type == "cron" and task.cron_expression) or (
            schedule_type not in ("cron", "interval", "once") and task.cron_expression
        )

        if is_cron:
            # # Old (check-then-act — replaced by the atomic CAS below; race-prone
            # # under two-leader overlap, see Phase 9 WR-01/WR-02):
            # has_pending = self.backend.has_pending_job_for_scheduled_task(task.id)
            # if has_pending:
            #     logger.info(
            #         f"Scheduled task '{task.name}' already has queued/running job, skipping"
            #     )
            #     return None
            # job = self.backend.create_job(**job_kwargs)
            # next_run = self.calculate_next_run(task.cron_expression)
            # self.backend.update_scheduled_task_next_run(task.id, next_run)

            # Drift-corrected next occurrence from the scheduled time (CRON-02).
            new_next_run = self.calculate_next_run(task.cron_expression, base_time=task.next_run_at)

            # Optional bounded jitter (CRON-03): config-only, never request-derived,
            # never fed into next_run_at. Applied before the atomic advance so a
            # crash during the sleep simply re-evaluates the tick next cycle.
            jitter = self._get_jitter_seconds()
            if jitter and jitter > 0:
                time.sleep(random.uniform(0, jitter))

            # Atomic advance+enqueue: only the CAS winner gets a job back (CRON-01/04).
            job = self.backend.advance_scheduled_task_if_due(
                task.id, observed_due, new_next_run, job_kwargs
            )
            if job is None:
                logger.info(
                    f"Scheduled task '{task.name}' already fired / lost advance CAS, skipping"
                )
                return None

            # IN-02: distinguish staged vs directly-queued jobs in log (no ORM import needed).
            _verb = "Enqueued" if hasattr(job, "status") else "Staged"
            logger.info(
                f"{_verb} job {job.id} for scheduled task '{task.name}' "
                f"in queue '{task.queue_name}'"
            )
            return job

        # Non-cron paths keep their prior check-then-act behavior (no atomic
        # advance primitive this phase). Preserve the pending-job dedup gate.
        has_pending = self.backend.has_pending_job_for_scheduled_task(task.id)
        if has_pending:
            logger.info(
                f"Scheduled task '{task.name}' already has queued/running job, skipping"
            )
            return None

        job = self.backend.create_job(**job_kwargs)

        if schedule_type == "interval":
            # from datetime import timedelta  # moved to top-level
            interval = getattr(task, "get_interval_seconds", lambda: 0)()
            if interval > 0:
                next_run = datetime.now(timezone.utc) + timedelta(seconds=interval)
                self.backend.update_scheduled_task_next_run(task.id, next_run)
        elif schedule_type == "once":
            self.backend.update_scheduled_task(task.id, enabled=False, next_run_at=None)

        # IN-02: "Staged" when create_job routed to sqlery_scheduled_job (no status attr).
        # Old: f"Enqueued job {job.id} ..."  <-- misleading when job is actually staged
        _verb = "Enqueued" if hasattr(job, "status") else "Staged"
        logger.info(
            f"{_verb} job {job.id} for scheduled task '{task.name}' in queue '{task.queue_name}'"
        )

        return job

    def _get_jitter_seconds(self) -> float:
        """Resolve the scheduler jitter delay (seconds) for the active mode.

        Uses a mode-aware key so operator overrides take effect in both modes
        (Django stores SCHEDULER_JITTER_SECONDS upper-snake; standalone stores
        scheduler_jitter_seconds lowercase). Defaults to 0 (jitter off).
        """
        jitter_key = "SCHEDULER_JITTER_SECONDS" if is_django_mode() else "scheduler_jitter_seconds"
        value = get_config(jitter_key, 0)
        try:
            return float(value) if value else 0.0
        except (TypeError, ValueError):
            return 0.0

    def calculate_next_run(self, cron_expression: str, base_time: datetime | None = None) -> datetime:
        """Calculate next run time from cron expression.

        Args:
            cron_expression: Cron expression (e.g., '0 * * * *')
            base_time: Base time to calculate from (default: now UTC)

        Returns:
            Next run datetime (UTC)
        """
        # from ..crontab import next_cron_occurrence  # moved to top-level

        if base_time is None:
            base_time = datetime.now(timezone.utc)

        # Ensure timezone-aware
        if base_time.tzinfo is None:
            base_time = base_time.replace(tzinfo=timezone.utc)

        # # Old: returned the first occurrence after base_time, even when base_time
        # # was far in the past — replaying every missed tick one-by-one (CRON-02).
        # return next_cron_occurrence(cron_expression, base_time)
        candidate = next_cron_occurrence(cron_expression, base_time)
        # Future-clamp: when base_time is stale (long downtime), advance to the
        # next FUTURE occurrence instead of replaying missed ticks. Bounded loop
        # so a misbehaving cron cannot spin forever.
        now = datetime.now(timezone.utc)
        iterations = 0
        while candidate <= now and iterations < _MAX_CLAMP_ITERATIONS:
            candidate = next_cron_occurrence(cron_expression, candidate)
            iterations += 1
        if iterations >= _MAX_CLAMP_ITERATIONS and candidate <= now:
            # # Old (CR-01): returned the past candidate, which was persisted into
            # # next_run_at and made the task re-qualify as due every cycle — a
            # # runaway enqueue-every-cycle producer. The CAS dedup does not help
            # # since each cycle the row still equals the observed value.
            # logger.warning(
            #     f"calculate_next_run hit clamp cap ({_MAX_CLAMP_ITERATIONS}) for "
            #     f"'{cron_expression}'; returning last candidate {candidate}"
            # )
            logger.warning(
                f"calculate_next_run hit clamp cap ({_MAX_CLAMP_ITERATIONS}) for "
                f"'{cron_expression}'; recomputing from now to avoid re-fire loop"
            )
            # Recompute strictly from the current time so the persisted next_run_at
            # is in the future and the task does not immediately re-qualify as due.
            candidate = next_cron_occurrence(cron_expression, now)
        return candidate

    def register_scheduled_task(
        self,
        name: str,
        task_path: str,
        cron_expression: str,
        queue_name: str = 'default',
        priority: int = 0,
        enabled: bool = True,
    ):
        """Register a new scheduled task.

        Args:
            name: Human-readable task name
            task_path: Python path to task function
            cron_expression: Cron expression for scheduling
            queue_name: Queue to enqueue jobs in
            priority: Job priority
            enabled: Whether task is enabled

        Returns:
            ScheduledTask instance
        """
        # Calculate initial next_run_at
        next_run = self.calculate_next_run(cron_expression)

        # Create scheduled task
        task = self.backend.create_scheduled_task(
            name=name,
            task_path=task_path,
            cron_expression=cron_expression,
            queue_name=queue_name,
            priority=priority,
            enabled=enabled,
            next_run_at=next_run,
        )

        logger.info(
            f"Registered scheduled task '{name}' ({cron_expression}) -> {task_path}"
        )

        return task

    def update_scheduled_task(
        self,
        task_id: int,
        name: str | None = None,
        cron_expression: str | None = None,
        enabled: bool | None = None,
        **kwargs
    ):
        """Update an existing scheduled task.

        Args:
            task_id: Task ID to update
            name: New task name
            cron_expression: New cron expression
            enabled: New enabled status
            **kwargs: Additional fields to update

        Returns:
            Updated ScheduledTask instance
        """
        updates = {}

        if name is not None:
            updates['name'] = name

        if cron_expression is not None:
            updates['cron_expression'] = cron_expression
            # Recalculate next_run_at
            updates['next_run_at'] = self.calculate_next_run(cron_expression)

        if enabled is not None:
            updates['enabled'] = enabled

        updates.update(kwargs)

        task = self.backend.update_scheduled_task(task_id, **updates)

        logger.info(f"Updated scheduled task {task_id}")

        return task

    def delete_scheduled_task(self, task_id: int):
        """Delete a scheduled task.

        Args:
            task_id: Task ID to delete

        Returns:
            True if deleted, False if not found
        """
        deleted = self.backend.delete_scheduled_task(task_id)

        if deleted:
            logger.info(f"Deleted scheduled task {task_id}")
        else:
            logger.warning(f"Scheduled task {task_id} not found")

        return deleted

    def get_scheduled_tasks(self, enabled_only: bool = False):
        """Get all scheduled tasks.

        Args:
            enabled_only: Only return enabled tasks

        Returns:
            List of ScheduledTask instances
        """
        return self.backend.get_scheduled_tasks(enabled_only=enabled_only)

    def get_scheduled_task(self, task_id: int):
        """Get a specific scheduled task.

        Args:
            task_id: Task ID

        Returns:
            ScheduledTask instance or None
        """
        return self.backend.get_scheduled_task(task_id)


# ---------------------------------------------------------------------------
# Module-level staging promotion function (Phase 14, D9)
# ---------------------------------------------------------------------------


# Types a NOT NULL column without a database default is filled with when the staging row has
# nothing for it (the Django schema carries its defaults in the ORM, not in the database).
_NEUTRAL_BY_TYPE = {
    **dict.fromkeys(("int2", "int4", "int8", "numeric", "float4", "float8"), 0),
    "bool": False,
    **dict.fromkeys(("text", "varchar", "bpchar"), ""),
}


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _read_target_columns(cur) -> list[tuple[str, str, bool, bool]]:
    """Real columns of sqlery_queued_job: (name, type, not_null, has_default).

    Read from the catalog so the INSERT follows whichever schema (standalone or Django) is
    installed, instead of assuming one.
    """
    cur.execute(
        "SELECT column_name, udt_name, is_nullable = 'NO', column_default IS NOT NULL"
        " FROM information_schema.columns"
        " WHERE table_schema = current_schema() AND table_name = 'sqlery_queued_job'"
        " ORDER BY ordinal_position"
    )
    return [tuple(row) for row in cur.fetchall()]


def _orm_column_defaults() -> dict:
    """Column name -> default the normal enqueue path would give, from the active ORM.

    Django: the model field defaults (``Field.get_default()``). Standalone: the SQLModel field
    defaults, then SQLAlchemy column defaults. A column with no default anywhere is absent.
    """
    defaults: dict = {}
    try:
        if is_django_mode():
            from sqlery.django_sqlery import timezone

            model = get_backend().QueuedJob
            for field in model._meta.concrete_fields:
                if getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False):
                    defaults[field.column] = timezone.now()
                    continue
                value = field.get_default()
                if value is not None:
                    defaults[field.column] = value
        else:
            from .models import QueuedJob as SqlModelQueuedJob

            for name, info in SqlModelQueuedJob.model_fields.items():
                value = info.get_default(call_default_factory=True)
                if value is not None and not _is_undefined(value):
                    defaults[name] = value
            for column in SqlModelQueuedJob.__table__.columns:
                default = column.default
                if column.name not in defaults and default is not None and default.is_scalar:
                    defaults[column.name] = default.arg
    except Exception:
        logger.warning("promotion: could not read ORM column defaults", exc_info=True)
    return defaults


def _is_undefined(value) -> bool:
    return type(value).__name__ in ("PydanticUndefinedType", "UndefinedType")


def _promotion_insert_parts(
    target_columns, staged: dict, defaults: dict | None = None
) -> tuple[str, str, list]:
    """Column list, placeholders and params for promoting one staged row.

    A column is written when the staged row has a value for it. A column the staged row lacks
    gets the default the normal enqueue path would give (``defaults``, from the ORM models);
    failing that it is left to its database default; a NOT NULL column with neither gets a
    neutral value for its type, with a warning. A staged value with no such column is dropped.
    """
    defaults = defaults or {}
    names: list[str] = []
    placeholders: list[str] = []
    params: list = []
    for name, udt, not_null, has_default in target_columns:
        is_json = udt in ("json", "jsonb")
        cast = f"::{udt}" if is_json else ""
        if name in staged:
            value = staged[name]
        elif name in defaults:
            value = defaults[name]
            if is_json and not isinstance(value, (str, bytes)):
                value = json.dumps(value)
        elif not_null and not has_default:
            logger.warning(
                f"promotion: column {name} has no default in the ORM or the database;"
                " using a neutral value"
            )
            if is_json:
                value = "[]"
            elif udt in _NEUTRAL_BY_TYPE:
                value = _NEUTRAL_BY_TYPE[udt]
            elif udt in ("timestamptz", "timestamp"):
                names.append(_quote_ident(name))
                placeholders.append("now()")
                continue
            else:
                continue
        else:
            continue
        names.append(_quote_ident(name))
        placeholders.append("%s" + cast)
        params.append(value)
    return ", ".join(names), ", ".join(placeholders), params


def promote_due_scheduled_jobs(cur) -> int:
    """Atomically move due rows from sqlery_scheduled_job into sqlery_queued_job.

    Single transaction: CTE locks due rows with SELECT FOR UPDATE SKIP LOCKED,
    then DELETE WHERE id IN (locked ids) RETURNING *, then INSERT INTO
    sqlery_queued_job for each row. Wrapped in pg_try_advisory_lock
    (ADVISORY_LOCK_PROMOTE) so concurrent daemons skip rather than race (D9).

    The payload column in sqlery_scheduled_job carries the full job-creation
    spec as {"kwargs": {...}, "job_spec": {...all execution params...}} so the
    promoted row is field-for-field identical to a directly-queued job.

    Payload schema stored in sqlery_scheduled_job.payload:
        {
          "kwargs": dict,          # task function kwargs
          "job_spec": {
            "retry_backoff": float,
            "allow_parallel": bool,
            "timeout_seconds": int | None,
            "retry_count": int,
            "scheduled_task_id": int | None,
            "job_name": str | None,
            "retry_intervals": list | None,
            "meta": dict | None,
            "dependencies": list,
            "on_success_path": str,
            "on_failure_path": str,
            "ttl": int | None,
            "result_ttl": int | None,
            "failure_ttl": int | None,
            "parent_job_id": int | None,
            "webhook_url": str, "webhook_events": list,   # optional (Django schema)
            "webhook_max_retries": int,                    # optional (Django schema)
          }
        }

    Args:
        cur: Raw psycopg cursor (must NOT be in autocommit mode — this function
             issues BEGIN/COMMIT/ROLLBACK explicitly to ensure the DELETE and
             all INSERTs are atomic). No Django or SQLAlchemy imports used here.

    Returns:
        Number of rows promoted.
    """
    if not _PSYCOPG_AVAILABLE:
        logger.warning(
            "promote_due_scheduled_jobs: psycopg not available — staging promotion skipped"
        )
        return 0

    # Step 1: Acquire advisory lock; skip tick if another daemon is running this.
    cur.execute("SELECT pg_try_advisory_lock(%s)", [ADVISORY_LOCK_PROMOTE])
    (lock_acquired,) = cur.fetchone()
    if not lock_acquired:
        return 0

    try:
        # Step 2: Explicit transaction so DELETE and all INSERTs are atomic.
        # If any INSERT fails the ROLLBACK returns all rows to sqlery_scheduled_job.
        cur.execute("BEGIN")
        try:
            # Step 2a: CTE locks due rows with SKIP LOCKED (valid PG syntax) then
            # DELETEs the locked ids — avoids the invalid DELETE ... FOR UPDATE form.
            # Old: "DELETE FROM sqlery_scheduled_job"
            #      " WHERE scheduled_at <= now() + make_interval(secs => %s)"
            #      " FOR UPDATE SKIP LOCKED"   <-- invalid PostgreSQL syntax
            #      " RETURNING id, queue_name, task_path, payload,"
            #      "           scheduled_at, priority, max_retries, created_at"
            cur.execute(
                "WITH locked AS ("
                "  SELECT id FROM sqlery_scheduled_job"
                "  WHERE scheduled_at <= now() + make_interval(secs => %s)"
                "  FOR UPDATE SKIP LOCKED"
                ")"
                " DELETE FROM sqlery_scheduled_job"
                " WHERE id IN (SELECT id FROM locked)"
                " RETURNING id, queue_name, task_path, payload,"
                "           scheduled_at, priority, max_retries, created_at",
                [_PROMOTION_LOOKAHEAD_SECONDS],
            )
            rows = cur.fetchall()

            # Step 2b: Nothing to promote this tick.
            if not rows:
                cur.execute("COMMIT")
                return 0

            # Rotation (#141): the shared generation lock lives until this transaction ends;
            # slot 0 and no lock when rotation is off.
            def _read_one(sql):
                cur.execute(sql)
                return cur.fetchone()[0]

            ready_slot = rotation.writer_slot(
                _read_one, rotation.rotation_enabled(get_config), "postgresql"
            )

            # Step 2c: INSERT each promoted row into sqlery_queued_job with full
            # field fidelity from payload["job_spec"] (WR-01/WR-02). All non-nullable
            # JSON columns are supplied explicitly rather than relying on DB defaults.
            # payload column in staging stores {"kwargs": {...}, "job_spec": {...}}.
            target_columns = _read_target_columns(cur)
            orm_defaults = _orm_column_defaults()

            for row in rows:
                (job_id, queue_name, task_path, raw_payload,
                 scheduled_at, priority, max_retries, created_at) = row

                # Deserialise payload if the cursor returns bytes/str instead of dict.
                if isinstance(raw_payload, (bytes, str)):
                    payload_dict = json.loads(raw_payload)
                else:
                    payload_dict = raw_payload or {}

                # Extract kwargs and job_spec with safe fallbacks for legacy rows
                # that were staged before the full-fidelity payload format was introduced.
                if isinstance(payload_dict, dict) and "kwargs" in payload_dict:
                    kwargs = payload_dict.get("kwargs", {})
                    spec = payload_dict.get("job_spec", {})
                else:
                    # Legacy staging row — payload IS the kwargs dict.
                    kwargs = payload_dict
                    spec = {}

                retry_backoff = spec.get("retry_backoff", 1.0)
                allow_parallel = spec.get("allow_parallel", False)
                timeout_seconds = spec.get("timeout_seconds", None)
                retry_count = spec.get("retry_count", 0)
                scheduled_task_id = spec.get("scheduled_task_id", None)
                job_name = spec.get("job_name", None)
                retry_intervals = spec.get("retry_intervals", None)
                meta = spec.get("meta", None)
                dependencies = spec.get("dependencies", [])
                on_success_path = spec.get("on_success_path", "")
                on_failure_path = spec.get("on_failure_path", "")
                ttl = spec.get("ttl", None)
                result_ttl = spec.get("result_ttl", None)
                failure_ttl = spec.get("failure_ttl", None)
                parent_job_id = spec.get("parent_job_id", None)
                tags = spec.get("tags") or []

                staged = {
                    "id": job_id,
                    "queue_name": queue_name,
                    "task_path": task_path,
                    "kwargs": json.dumps(kwargs),
                    "scheduled_at": scheduled_at,
                    "priority": priority,
                    "max_retries": max_retries,
                    "status": "queued",
                    "version": 0,
                    "retry_count": retry_count,
                    "retry_backoff": retry_backoff,
                    "allow_parallel": allow_parallel,
                    "timeout_seconds": timeout_seconds,
                    "scheduled_task_id": scheduled_task_id,
                    "job_name": job_name,
                    "retry_intervals": (
                        json.dumps(retry_intervals) if retry_intervals is not None else None
                    ),
                    "meta": json.dumps(meta) if meta is not None else None,
                    "dependencies": json.dumps(dependencies),
                    "on_success_path": on_success_path,
                    "on_failure_path": on_failure_path,
                    "ttl": ttl,
                    "result_ttl": result_ttl,
                    "failure_ttl": failure_ttl,
                    "parent_job_id": parent_job_id,
                    "tags": json.dumps(tags),
                    "created_at": created_at,
                }
                # Webhook settings staged with the job (Django schema) are carried through.
                for key in ("webhook_url", "webhook_events", "webhook_max_retries"):
                    if spec.get(key) is not None:
                        staged[key] = (
                            json.dumps(spec[key]) if key == "webhook_events" else spec[key]
                        )
                columns, placeholders, params = _promotion_insert_parts(
                    target_columns, staged, orm_defaults
                )
                cur.execute(
                    f"INSERT INTO sqlery_queued_job ({columns}) VALUES ({placeholders})",
                    params,
                )

                # The promoted job is claimable: its ready entry joins the same transaction
                # (#139), in the slot writers use now (#141).
                cur.execute(
                    "INSERT INTO sqlery_job_ready"
                    " (slot, job_id, queue_name, priority, created_at, scheduled_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT DO NOTHING",
                    [ready_slot, job_id, queue_name, priority, created_at, scheduled_at],
                )

            cur.execute("COMMIT")
            return len(rows)

        except Exception:
            cur.execute("ROLLBACK")
            raise

    finally:
        # Step 3: Always release the advisory lock even if INSERT raised.
        cur.execute("SELECT pg_advisory_unlock(%s)", [ADVISORY_LOCK_PROMOTE])
