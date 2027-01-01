"""Settings for sqlery."""

import logging

from django.conf import settings


DEFAULTS = {
    # Scheduler settings
    "ENABLE_MIDDLEWARE_TRIGGER": True,
    "CHECK_INTERVAL_SECONDS": 60,  # Check for due tasks every 60 seconds
    # CRON-03: bounded random enqueue delay in seconds. Default 0 = jitter off
    # (PROJECT.md locked). Plan 03 applies random.uniform(0, jitter) before
    # enqueue. NOTE: read via get_config (DjangoConfig reads DJANGO_SQL_JOBS
    # directly, NOT DEFAULTS) — Plan 03 must pass get_config's default (0).
    "SCHEDULER_JITTER_SECONDS": 0,
    # Max seconds an idle worker waits before re-reading the scheduled-task table (tasks
    # created/changed by other processes are noticed within this bound; known due times are
    # still honoured exactly).
    "SCHEDULER_RECHECK_INTERVAL": 10,

    # #127: keep an idle PostgreSQL connection open across the per-job fork (the child
    # disowns it without closing it and opens its own). PostgreSQL only; SQLite/libSQL are
    # always closed before the fork. Needs CONN_MAX_AGE != 0 to save a reconnect.
    "KEEP_PG_CONNECTION_ACROSS_FORK": False,

    # Queue settings
    "DEFAULT_QUEUE": "default",
    "DEFAULT_PRIORITY": 0,
    "AUTO_TRIGGER_WORKER": False,  # Auto-trigger worker after enqueue

    # Execution settings
    "USE_DJANGO_TASKS": True,  # Use django-tasks for async execution
    "EXECUTION_MODE": "auto",  # 'auto', 'subprocess', 'thread', 'django-tasks'
    "MAX_JOBS_PER_RUN": 100,  # For --once mode

    # HTTP trigger settings (for ASGI/async deployments)
    "TRIGGER_MODE": "middleware",  # 'middleware', 'http', 'subprocess', 'daemon', 'eventbridge', or 'disabled'
    # Where a subprocess-trigger child writes stdout/stderr. None = BASE_DIR/tmp/
    # sqlery_subprocess_trigger.log. Set to "" to discard output (the old DEVNULL
    # behaviour) — not recommended: in subprocess mode this file is the only place
    # a crashed run_jobs child leaves a traceback.
    "SUBPROCESS_TRIGGER_LOG": None,
    # Jobs one spawned run_jobs child processes before exiting (1 = one job per
    # process, the memory-safe default) and how long (seconds) it lingers for a new
    # job once the queue is empty while it is still below that cap (0 = exit at once).
    "SUBPROCESS_JOBS_PER_PROCESS": 1,
    "SUBPROCESS_IDLE_LINGER_S": 0,
    # Most run_jobs processes alive at once from the subprocess trigger (middleware
    # spawns plus the run_jobs successor chain); 0 = unbounded. Enforced with
    # flock slot files in SUBPROCESS_SLOT_DIR (None = per-project dir under the
    # system temp dir); not enforced where fcntl is unavailable (Windows).
    "MAX_SUBPROCESS_WORKERS": 2,
    "SUBPROCESS_SLOT_DIR": None,
    "INTERNAL_BASE_URL": None,  # e.g., 'http://127.0.0.1:8000' (required for http mode)
    "INTERNAL_SECRET": None,  # Shared secret for HMAC signatures (required for http mode)
    "SIGNATURE_MAX_AGE": 5,  # Signature validity in seconds
    # Defense-in-depth IP allowlist for the internal trigger endpoints. Source
    # IP is matched against the socket peer (REMOTE_ADDR), never X-Forwarded-For.
    # Default: loopback only. Sentinel ["*"] (or None) disables the check to
    # allow external access for deployments that genuinely require it.
    "INTERNAL_ALLOWED_IPS": ["127.0.0.1", "::1"],

    # EventBridge trigger settings (for serverless/Lambda deployments)
    "EVENTBRIDGE_LAMBDA_ARN": None,  # ARN of Lambda worker function (required for eventbridge mode)
    "EVENTBRIDGE_BUS_NAME": "default",  # EventBridge bus name
    "AWS_REGION": None,  # AWS region (uses boto3 defaults if not set)

    # Daemon settings (for background worker mode)
    "ENABLE_DAEMON": False,  # Enable background daemon worker
    "DAEMON_CHECK_INTERVAL": 10,  # Daemon checks for jobs every 10 seconds

    # Worker pool settings
    # Number of worker processes per node. None = the number of CPUs (Celery's
    # worker_concurrency default), capped to the container's CPU quota.
    "MAX_WORKERS_PER_NODE": None,
    "WORKER_HEARTBEAT_INTERVAL": 5,  # Worker heartbeat interval in seconds
    "WORKER_POLL_INTERVAL": 5,  # Seconds between job polls when idle
    "WORKER_ALIVE_TIMEOUT": 30,  # Worker is considered dead after this many seconds without heartbeat
    "WORKER_QUEUES": ["high", "default", "low"],  # Queue priority order for workers
    # #161: how a worker runs jobs. "prefork" (Celery's default) sends them to one
    # long-lived child; "fork" (RQ) forks a child per job. Defaults follow Celery.
    "WORKER_POOL": "prefork",
    "WORKER_MAX_TASKS_PER_CHILD": None,  # Recycle the prefork child after N jobs (None = never)
    "WORKER_MAX_MEMORY_PER_CHILD": None,  # ... or once its max RSS exceeds N KiB (None = never)
    # Force-close DB connections every N jobs; None = WORKER_MAX_TASKS_PER_CHILD (the
    # recycle rate). Neither set: close only unusable ones (CONN_MAX_AGE is ignored by workers).
    "WORKER_DB_REUSE_MAX": None,
    # "python", or "native" for the engine in sqlery.native (falls back to python, with a log
    # line, for what it cannot run). SQLERY_WORKER_ENGINE overrides it.
    "WORKER_ENGINE": "python",
    # After this many crashes of the native engine on one node within the window, its workers go
    # back to Python until a reset or another engine version (0 = never). SQLERY_<name> overrides.
    "NATIVE_ENGINE_CRASH_LIMIT": 10,
    "NATIVE_ENGINE_CRASH_WINDOW_HOURS": 24,
    # #163: "fork" (Celery) forks daemon workers from a launcher that preloaded the task
    # modules, so they share that memory; "spawn" starts each as a fresh interpreter.
    "WORKER_START_METHOD": "fork",
    # Modules the launcher imports first. None = each installed app's tasks module
    # (Celery's autodiscover_tasks); [] = none.
    "WORKER_PRELOAD_MODULES": None,
    # Crash recovery (Celery parity, #64): opt-in requeue on worker loss with poison-pill cap.
    "TASK_ACKS_LATE": False,
    "TASK_REJECT_ON_WORKER_LOST": False,
    "MAX_CRASH_REQUEUES": 3,
    # Does max_retries also cover a job whose process died? Off: such a job fails, because
    # nobody knows how far it got (#98).
    "RETRY_ON_CRASH": False,
    # A lost DB connection is reopened after a random delay up to BASE * 2**attempt seconds,
    # capped at MAX (exponential backoff, full jitter). The worker claims nothing meanwhile.
    "DB_RECONNECT_BACKOFF_BASE": 0.5,
    "DB_RECONNECT_BACKOFF_MAX": 30,
    "QUEUE_PRIORITIES": {  # Queue priority weights (higher = processed first)
        "high": 100,
        "default": 50,
        "low": 10,
    },

    # Registry settings (RQ-compatible)
    "ENABLE_REGISTRIES": True,  # Enable job lifecycle tracking with registries
    "REGISTRY_RETENTION": {  # Retention periods for each registry type (days)
        "finished": 7,
        "failed": 30,
        "started": 1,
        "canceled": 7,
        "scheduled": 30,
        "deferred": 30,
    },
    "AUTO_CLEANUP_REGISTRIES": True,  # Automatically cleanup old registry entries

    # Job retention & cleanup settings
    "JOB_RETENTION": {
        # Age-based retention (delete jobs older than N days)
        "success_max_age_days": 7,  # Keep successful jobs for 7 days
        "failed_max_age_days": 30,  # Keep failed jobs for 30 days (for debugging)

        # Count-based retention (keep only N most recent jobs)
        "success_max_count": 10000,  # Keep last 10k successful jobs
        "failed_max_count": 5000,  # Keep last 5k failed jobs

        # Default fallbacks
        "default_max_age_days": 30,
        "default_max_count": 10000,
    },
    "AUTO_CLEANUP_JOBS": True,  # Automatically cleanup old jobs (runs in daemon)
    "CLEANUP_INTERVAL_HOURS": 24,  # How often to run auto-cleanup (in hours)

    # Timeout settings
    "DEFAULT_TIMEOUT_SECONDS": 600,  # Default job timeout: 10 minutes

    # Retry settings
    "DEFAULT_MAX_RETRIES": 0,  # Default number of retries for failed jobs
    "DEFAULT_RETRY_BACKOFF": 1.0,  # Default backoff multiplier for retries
    "DEFAULT_ALLOW_PARALLEL": False,  # enqueue() default; False serializes a queue (#35)

    # Tag-based concurrency limits
    "TAG_CONCURRENCY_LIMITS": {},  # e.g., {"acme-api": 1, "legacy-db": 2, "image-processing": 5}

    # Tag-based rate limits (throttling)
    "TAG_RATE_LIMITS": {},  # e.g., {"acme-api": "60/m", "stripe-api": "100/s", "slow-api": "1/10s"}

    # Security: SEC-04 opt-in allowlist for task module imports.
    # None / empty list = allow all (backward-compatible default).
    # Configured = enforce prefix-with-dot-boundary match before importlib.
    "ALLOWED_TASK_MODULES": None,

    # Scheduled job staging threshold (D1 — Phase 14)
    # Days ahead — jobs scheduled further out than this go to sqlery_scheduled_job
    # instead of sqlery_queued_job (D1).
    "SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS": 1,

    # DB resilience settings
    "DB_RETRY_MAX_ATTEMPTS": 3,       # Retries on transient DB errors
    "DB_RETRY_BACKOFF_BASE": 0.1,     # Base seconds for exponential backoff
    "SQLITE_BUSY_TIMEOUT_MS": 5000,   # SQLite busy_timeout pragma (ms)
    "SQLITE_WAL_MODE": True,          # Enable WAL journal mode for SQLite
    "PG_STATEMENT_TIMEOUT_MS": 30000, # PostgreSQL statement_timeout (ms), 0=disabled
    "PG_LOCK_TIMEOUT_MS": 10000,      # PostgreSQL lock_timeout (ms), 0=disabled
    # xmin-horizon guard (see docs/TROUBLESHOOTING.md): sqlery's own worker/daemon
    # sessions are killed by PostgreSQL if idle inside a transaction this long.
    "PG_IDLE_IN_TRANSACTION_TIMEOUT_MS": 60000,  # ms, 0=disabled
    # Health reports "degraded" past these (0 disables a check).
    "PG_XMIN_AGE_DEGRADED_SECONDS": 300,   # oldest xmin-holding transaction age
    "PG_DEAD_TUPLE_RATIO_DEGRADED": 0.5,   # sqlery_queued_job dead/live tuples
    "PG_DEAD_TUPLE_MIN": 10000,            # ...but only with at least this many dead
    "PG_SLOT_XID_AGE_DEGRADED": 5000000,   # replication slot / standby xmin age (xids)
    # A drained live partition (#156) that stays undroppable this many seconds past its
    # grace (SQLERY_LIVE_PARTITION_GRACE, default "1 hour") degrades health.
    "PG_LIVE_PARTITION_STUCK_DEGRADED_SECONDS": 900,

    # Opt-in rotation of the PostgreSQL ready queue (#141, docs/design/queue-robustness.md).
    "READY_ROTATION_ENABLED": False,
    "READY_ROTATION_INTERVAL": 60,          # seconds between generation switches
    "READY_ROTATION_DRAIN_BATCH": 1000,     # entries moved per drain transaction
    "READY_ROTATION_LAG_DEGRADED_SECONDS": 0,  # 0 = 3 x interval + 60

    # Opt-in PG LISTEN/NOTIFY dispatch (Phase 18 — D1/D8).
    # Default False = byte-identical polling behaviour when off.
    # This is the ONLY feature flag in the listen-notify milestone.
    "SQLERY_PG_NOTIFY": False,
}


def migrate_settings(
    scheduler_config: dict | None = None,
    scheduler_queues: dict | None = None,
    **overrides,
) -> dict:
    """Convert RQ / Django-Tasks-Scheduler settings into DJANGO_SQL_JOBS.

    Reads old-style config dicts and produces a ready-to-use DJANGO_SQL_JOBS
    dict with sensible defaults for everything not specified.

    Usage in settings.py::

        # Option A — migrate from existing RQ/Scheduler config:
        DJANGO_SQL_JOBS = migrate_settings(SCHEDULER_CONFIG, SCHEDULER_QUEUES)

        # Option B — migrate with overrides:
        DJANGO_SQL_JOBS = migrate_settings(
            SCHEDULER_CONFIG, SCHEDULER_QUEUES,
            MAX_WORKERS_PER_NODE=3,
        )

        # Option C — fresh project, just use defaults:
        DJANGO_SQL_JOBS = migrate_settings()

    Args:
        scheduler_config: Old SCHEDULER_CONFIG dict, e.g.::

            {
                'SCHEDULER_INTERVAL': 10,
                'DEFAULT_RESULT_TTL': 500,
                'DEFAULT_TIMEOUT': 600,
            }

        scheduler_queues: Old RQ-style SCHEDULER_QUEUES / RQ_QUEUES dict, e.g.::

            {
                'priority': {'HOST': '...', 'PORT': 6379, 'DB': 0},
                'default':  {'HOST': '...', 'PORT': 6379, 'DB': 0},
            }

        **overrides: Any DJANGO_SQL_JOBS keys to set explicitly.

    Returns:
        A complete DJANGO_SQL_JOBS dict (merged with DEFAULTS).
    """
    result = dict(DEFAULTS)
    scheduler_config = scheduler_config or {}
    scheduler_queues = scheduler_queues or {}

    # -- Queues: extract names and auto-assign priorities --------------------
    if scheduler_queues:
        queue_names = list(scheduler_queues.keys())
        result["WORKER_QUEUES"] = queue_names
        # Auto-assign descending priorities (first queue = highest)
        total = len(queue_names)
        result["QUEUE_PRIORITIES"] = {
            name: max(10, 100 - idx * (90 // max(total - 1, 1)))
            for idx, name in enumerate(queue_names)
        }
        if "default" in queue_names:
            result["DEFAULT_QUEUE"] = "default"
        else:
            result["DEFAULT_QUEUE"] = queue_names[0] if queue_names else "default"

    # -- Scheduler config mappings ------------------------------------------
    if "SCHEDULER_INTERVAL" in scheduler_config:
        result["DAEMON_CHECK_INTERVAL"] = scheduler_config["SCHEDULER_INTERVAL"]

    if "DEFAULT_TIMEOUT" in scheduler_config:
        result["DEFAULT_TIMEOUT_SECONDS"] = scheduler_config["DEFAULT_TIMEOUT"]

    if "DEFAULT_RESULT_TTL" in scheduler_config:
        ttl_seconds = scheduler_config["DEFAULT_RESULT_TTL"]
        ttl_days = max(1, ttl_seconds // 86400)
        retention = dict(result.get("JOB_RETENTION", {}))
        retention["success_max_age_days"] = ttl_days
        result["JOB_RETENTION"] = retention

    # Enable daemon mode by default (replaces RQ workers)
    result["TRIGGER_MODE"] = "daemon"
    result["ENABLE_DAEMON"] = True

    # -- Explicit overrides always win --------------------------------------
    result.update(overrides)

    return result


def get_setting(name, default=None):
    """Get a sqlery setting with fallback protection.

    Looks in Django settings.DJANGO_SQL_JOBS dict, then DEFAULTS.

    Self-healing: If user config fails to load or is invalid, falls back to defaults.
    This ensures SQLery continues working even with misconfigured settings.
    """
    # import logging  # moved to top-level
    logger = logging.getLogger(__name__)

    try:
        user_settings = getattr(settings, "DJANGO_SQL_JOBS", {})

        # Validate that user_settings is a dict
        if not isinstance(user_settings, dict):
            logger.warning(
                f"DJANGO_SQL_JOBS is not a dict (got {type(user_settings).__name__}), "
                f"falling back to defaults"
            )
            user_settings = {}

        if name in user_settings:
            value = user_settings[name]

            # Validate the value isn't None when we have a default
            if value is None and name in DEFAULTS and DEFAULTS[name] is not None:
                logger.warning(
                    f"DJANGO_SQL_JOBS['{name}'] is None, using default: {DEFAULTS[name]}"
                )
                return DEFAULTS[name]

            return value

    except Exception as e:
        logger.error(
            f"Failed to load user setting '{name}': {e}, falling back to defaults"
        )
        # Continue to fallback logic below

    if default is not None:
        return default

    return DEFAULTS.get(name)
