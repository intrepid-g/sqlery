"""Django-agnostic daemon process management."""

from sqlery.core.pool import worker_concurrency
import inspect
import os
import re
import subprocess
import sys
import time
import signal
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

# from typing import Optional  # Replaced with X | None (Python 3.10+)

from ..compat import get_backend, get_config, is_django_mode
from . import history as history_core
from . import crash, engine_watch, liveness
from .attempts import AttemptHandle, attach_attempt, attempt_kwargs
from .claiming import get_node_id
from sqlery.contract import dead_worker_reaper, zombie_sweep
from sqlery.contract.config import ALIVE_TIMEOUT_DEFAULT
from .cleanup import CleanupManager
# Old: from . import partitioning as _partitioning
try:
    from . import partitioning as _partitioning
except ImportError:
    _partitioning = None  # psycopg not installed; partition maintenance unavailable
from .log_config import is_debug_mode, log_in_signal_handler
# Old: from .scheduler import Scheduler
from .scheduler import Scheduler, promote_due_scheduled_jobs
from .worker_pool import WorkerPoolManager
from sqlery.core.db_resilience import configure_connection_resilience

try:
    from django.conf import settings as django_settings
except ImportError:
    django_settings = None

try:
    from django.utils import timezone as django_timezone
except ImportError:
    django_timezone = None

try:
    # Old: from ..django_sqlery.models import QueuedJob
    # Add ScheduledJob for staging_depth metric (Task 2, plan 16-03).
    from ..django_sqlery.models import JobAttempt, QueuedJob, ScheduledJob
except Exception:
    JobAttempt = None
    QueuedJob = None
    ScheduledJob = None

logger = logging.getLogger(__name__)


def _takes_will_retry(fn) -> bool:
    """Whether this backend's ``fail_zombie_job`` knows ``will_retry`` (custom ones may not)."""
    return "will_retry" in inspect.signature(fn).parameters


@contextmanager
def _nullable_cursor_cm(cur):
    """Fallback context manager for backends exposing only get_raw_cursor() (WR-03).

    Wraps a raw cursor (or None) so the daemon's `with ... as cur` blocks release the
    underlying pooled connection on exit even for backends that predate the
    SQLAlchemyBackend.raw_cursor() context manager (e.g. DjangoBackend). On exit it
    closes the cursor and its connection; if cur is None it is a no-op.
    """
    try:
        yield cur
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
            try:
                cur.connection.close()
            except Exception:
                pass


def _should_run_cleanup(last_run: datetime | None, interval_hours: int = 6) -> bool:
    """Return True if enough time has passed since last cleanup run."""
    if last_run is None:
        return True
    elapsed = (datetime.now(timezone.utc) - last_run).total_seconds()
    return elapsed >= interval_hours * 3600


def _should_run_partition_maintenance(
    last_run: datetime | None, interval_minutes: int
) -> bool:
    """Return True if enough time has passed since last partition maintenance run.

    Args:
        last_run: UTC datetime of the last successful maintenance tick, or None
        interval_minutes: Minimum minutes between ticks (PARTITION_MAINTENANCE_INTERVAL_MINUTES)

    Returns:
        True if maintenance should run now
    """
    if last_run is None:
        return True
    elapsed = (datetime.now(timezone.utc) - last_run).total_seconds()
    return elapsed >= interval_minutes * 60


def _validate_partition_maintenance_interval(
    interval_minutes: int, partition_interval_str: str
) -> None:
    """Raise ValueError if maintenance interval exceeds the partition interval.

    Per D1/constraints.md: PARTITION_MAINTENANCE_INTERVAL_MINUTES must be <=
    SQLERY_PARTITION_INTERVAL to ensure partitions are provisioned ahead of time.

    Args:
        interval_minutes: Configured PARTITION_MAINTENANCE_INTERVAL_MINUTES value
        partition_interval_str: Configured SQLERY_PARTITION_INTERVAL string (e.g. '1 day')

    Raises:
        ValueError: If interval_minutes > partition_interval_str expressed in minutes
    """
    m = re.match(r'(\d+)\s*(day|hour|minute)', partition_interval_str, re.IGNORECASE)
    if m is None:
        return  # Unknown format — skip validation (fail safe)
    count, unit = int(m.group(1)), m.group(2).lower()
    partition_minutes = count * {'day': 1440, 'hour': 60, 'minute': 1}[unit]
    if interval_minutes > partition_minutes:
        raise ValueError(
            f"PARTITION_MAINTENANCE_INTERVAL_MINUTES={interval_minutes} exceeds "
            f"SQLERY_PARTITION_INTERVAL={partition_interval_str} "
            f"({partition_minutes} min). Partitions would not be provisioned ahead of time."
        )


def _validate_staging_config(threshold_days: float, retention_str: str) -> None:
    """Raise ValueError if SQLERY_PARTITION_RETENTION <= staging threshold.

    Config invariant (D1): the partition retention must exceed the staging
    threshold so promoted jobs expire before the partition is reclaimed.

    Args:
        threshold_days: Configured SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS value
            (accepts float so env-var strings coerced with float() work safely).
        retention_str: Configured SQLERY_PARTITION_RETENTION string (e.g. '30 days').

    Raises:
        ValueError: If retention_days <= threshold_days.
    """
    m = re.match(r'(\d+)\s*(day|hour|minute)', retention_str, re.IGNORECASE)
    if m is None:
        return  # Unknown format — skip validation (fail safe)
    count, unit = int(m.group(1)), m.group(2).lower()
    retention_days_value = count * {'day': 1, 'hour': 1 / 24, 'minute': 1 / 1440}[unit]
    if retention_days_value <= threshold_days:
        raise ValueError(
            f"SQLERY_PARTITION_RETENTION={retention_str} ({retention_days_value:.4g} days) "
            f"must be greater than SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS={threshold_days}. "
            f"Retention must exceed the staging threshold to ensure promoted jobs expire "
            f"before the partition is reclaimed."
        )


class DaemonManager:
    """Manages daemon process lifecycle for background job processing.

    Works in both Django and standalone modes.
    """

    def __init__(self, pid_dir: Path | None = None):
        """Initialize daemon manager.

        Args:
            pid_dir: Directory for PID and heartbeat files (default: /tmp or BASE_DIR/tmp)
        """
        if pid_dir is None:
            pid_dir = self._get_default_pid_dir()

        self.pid_dir = Path(pid_dir)
        self.pid_dir.mkdir(parents=True, exist_ok=True)

        self.pid_file = self.pid_dir / "sqlery_daemon.pid"
        self.heartbeat_file = self.pid_dir / "sqlery_daemon.heartbeat"
        # Operator metrics dict: populated after each successful partition maintenance
        # tick. Keys: partition_count, default_rows, oldest_undrained_age_days,
        # staging_depth, last_tick_duration_s, last_tick_at. Empty until first tick.
        self._last_partition_stats: dict = {}

    def _get_default_pid_dir(self) -> Path:
        """Get default PID directory based on mode."""
        # from ..compat import is_django_mode  # moved to top-level

        if is_django_mode():
            # from django.conf import settings  # moved to top-level (try/except as django_settings)
            return Path(django_settings.BASE_DIR) / "tmp"
        else:
            return Path("/tmp/sqlery")

    def read_pid(self) -> int | None:
        """Read PID from file.

        Returns:
            PID as integer, or None if file doesn't exist or is invalid
        """
        if not self.pid_file.exists():
            return None

        try:
            with open(self.pid_file, "r") as f:
                pid = int(f.read().strip())
                return pid
        except (ValueError, OSError) as e:
            logger.warning(f"Failed to read PID file: {e}")
            return None

    def write_pid(self, pid: int):
        """Write PID to file.

        Args:
            pid: Process ID to write
        """
        with open(self.pid_file, "w") as f:
            f.write(str(pid))

    def remove_pid(self):
        """Remove PID file."""
        try:
            self.pid_file.unlink(missing_ok=True)
        except Exception as e:
            logger.error(f"Failed to remove PID file: {e}")

    def is_process_running(self, pid: int) -> bool:
        """Check if a process with given PID is running.

        Args:
            pid: Process ID to check

        Returns:
            True if process exists, False otherwise
        """
        if not pid or pid <= 0:
            return False  # os.kill(0 or -n, 0) would test a process group, not a process
        # Old: os.kill(pid, 0) with `except OSError: return False` read another user's live
        # process (EPERM) as gone, so the heartbeat cycle marked its worker dead (#40).
        return liveness.pid_exists(pid)

    def is_running(self) -> bool:
        """Check if daemon is currently running.

        Returns:
            True if daemon process is active, False otherwise
        """
        pid = self.read_pid()

        if pid is None:
            return False

        return self.is_process_running(pid)

    def status(self) -> dict:
        """Get detailed daemon status information.

        Returns:
            Dictionary with status information
        """
        pid = self.read_pid()
        running = False
        heartbeat_age = None
        stale = False

        if pid is not None:
            running = self.is_process_running(pid)

        # Check heartbeat
        if self.heartbeat_file.exists():
            try:
                with open(self.heartbeat_file, "r") as f:
                    heartbeat_ts = int(f.read().strip())
                    heartbeat_age = int(time.time()) - heartbeat_ts

                    # Consider stale if no heartbeat for 5 minutes
                    if heartbeat_age > 300:
                        stale = True
            except (ValueError, OSError) as e:
                logger.warning(f"Failed to read heartbeat file: {e}")

        # Get worker count if running
        worker_count = 0
        if running:
            # from ..compat import get_backend  # moved to top-level
            backend = get_backend()
            workers = backend.get_worker_heartbeats(active_only=True)
            worker_count = len(workers)

        return {
            "running": running,
            "pid": pid,
            "heartbeat_age": heartbeat_age,
            "stale": stale,
            "worker_count": worker_count,
        }

    def spawn_daemon(self, daemon_script_path: Path | None = None):
        """Spawn daemon as subprocess (for use by middleware/frameworks).

        This is the recommended way to start the daemon from Django/FastAPI middleware.
        Uses subprocess instead of fork() for better compatibility.

        Args:
            daemon_script_path: Optional path to daemon runner script
                              Defaults to core/daemon_runner.py

        Returns:
            subprocess.Popen instance, or None if already running
        """
        # import subprocess  # moved to top-level

        # Check if already running
        if self.is_running():
            logger.info("Daemon already running")
            return None

        # Clean up stale files
        self.cleanup_stale()

        # Determine daemon script
        if daemon_script_path is None:
            # Use core daemon runner
            daemon_script_path = Path(__file__).parent / "daemon_runner.py"

        # Debug mode: redirect stdout/stderr to raw log file (grows forever).
        # Normal mode: subprocess configures its own RotatingFileHandler; parent
        # sends stdout/stderr to DEVNULL since the child manages its own logging.
        if is_debug_mode():
            log_file_path = self.pid_dir / "sqlery_daemon.log"
            try:
                log_file = open(log_file_path, "a")
            except Exception as e:
                logger.warning(f"Failed to open log file {log_file_path}: {e}")
                log_file = subprocess.DEVNULL
        else:
            log_file = subprocess.DEVNULL

        # # Old: always redirect to raw log file (grows forever)
        # log_file_path = self.pid_dir / 'sqlery_daemon.log'
        # try:
        #     log_file = open(log_file_path, 'a')
        # except Exception as e:
        #     logger.warning(f"Failed to open log file {log_file_path}: {e}")
        #     log_file = subprocess.DEVNULL

        # Spawn subprocess
        try:
            process = subprocess.Popen(
                [sys.executable, str(daemon_script_path)],
                stdout=log_file,
                stderr=log_file,
                stdin=subprocess.DEVNULL,
                env=os.environ.copy(),
                start_new_session=True,
                close_fds=True,
            )

            logger.info(f"Spawned daemon process: PID {process.pid}")
            return process

        except Exception as e:
            logger.error(f"Failed to spawn daemon: {e}")
            if log_file != subprocess.DEVNULL:
                log_file.close()
            raise

    def start(self, detach: bool = True):
        """Start the daemon process.

        Args:
            detach: If True, run as background daemon. If False, run in foreground.
        """
        if self.is_running():
            pid = self.read_pid()
            raise RuntimeError(f"Daemon is already running (PID: {pid})")

        # Clean up stale files
        self.cleanup_stale()

        if detach:
            # Fork and detach
            self._daemonize()
        else:
            # Run in foreground
            self._run_daemon()

    def _daemonize(self):
        """Fork and run daemon in background."""
        # First fork
        try:
            pid = os.fork()
            if pid > 0:
                # Parent process - exit
                sys.exit(0)
        except OSError as e:
            raise RuntimeError(f"Fork failed: {e}")

        # Decouple from parent environment
        os.chdir("/")
        os.setsid()
        os.umask(0)

        # Second fork
        try:
            pid = os.fork()
            if pid > 0:
                # First child - exit
                sys.exit(0)
        except OSError as e:
            raise RuntimeError(f"Second fork failed: {e}")

        # Redirect standard file descriptors
        sys.stdout.flush()
        sys.stderr.flush()

        with open("/dev/null", "r") as devnull_r:
            os.dup2(devnull_r.fileno(), sys.stdin.fileno())

        with open("/dev/null", "a+") as devnull_w:
            os.dup2(devnull_w.fileno(), sys.stdout.fileno())
            os.dup2(devnull_w.fileno(), sys.stderr.fileno())

        # Write PID file
        self.write_pid(os.getpid())

        # Run daemon
        self._run_daemon()

    def _run_daemon(self, max_workers: int | None = None, once: bool = False):
        """Main daemon loop - manages worker pool and scheduler.

        Runs continuously, performing these tasks each cycle:
        1. Update daemon heartbeat in database
        2. Renew / acquire DB-backed queue leases
        3. Run scheduler for owned queues (create jobs from scheduled tasks)
        4. Manage worker pool (ensure desired number of workers are running)
        5. Sleep until next cycle

        Args:
            max_workers: Number of worker subprocess processes to maintain.
                None falls back to config then default of 1.
            once: If True, run a single cycle and exit. Intended for tests and
                one-shot harnesses. Skips the inter-cycle sleep so the daemon
                returns immediately after performing one round of work.

        Supports graceful shutdown on SIGTERM/SIGINT.
        """
        # import fcntl  # Removed: replaced with DB-backed queue leases

        # #CLEANUP 2026-05-14: dead code below — Remove after 2027-05-14.
        # from ..compat import get_config, get_backend  # moved to top-level
        # from .scheduler import Scheduler  # moved to top-level
        # from .worker_pool import WorkerPoolManager  # moved to top-level

        # Configure DB resilience (WAL mode, busy_timeout, statement_timeout, etc.)
        # from sqlery.core.db_resilience import configure_connection_resilience  # moved to top-level
        configure_connection_resilience()

        # Foreground starts (`manage.py daemon start`, rqworker) have no other PID writer;
        # without it `daemon status` says "not running" while this loop runs (#182).
        self.write_pid(os.getpid())

        # Get configuration
        check_interval = get_config("DAEMON_CHECK_INTERVAL", 10)
        if max_workers is None:
            max_workers = worker_concurrency()
        queues = get_config("WORKER_QUEUES", ["default"])

        # Initialize components
        backend = get_backend()
        scheduler = Scheduler(backend=backend)

        # --- DB-backed queue leases (replaces file lock) ---
        # Unique daemon identifier: format daemon_{node_id}_{pid}
        daemon_id = f"daemon_{self.node_id}_{os.getpid()}"
        # A lease lives for 3 missed heartbeats before it's considered dead
        lease_secs = check_interval * 3

        owned_queues = set(
            backend.claim_queue_leases(queues, daemon_id, self.node_id, os.getpid(), lease_secs)
        )
        unowned = set(queues) - owned_queues
        if unowned:
            logger.info(f"Queues {sorted(unowned)} held by live daemons — will retry each cycle.")
        logger.info(
            f"Daemon starting (workers: {max_workers}, queues: {queues}). "
            f"Scheduler responsibility: {sorted(owned_queues) or 'none yet'}"
        )

        worker_pool = WorkerPoolManager(max_workers, queues, backend)

        # On startup: Clean up stale workers from ALL nodes (handles container restarts)
        # Workers with heartbeats older than the alive timeout are considered dead
        self._cleanup_stale_workers_all_nodes(backend)

        # Track when we last purged dead worker rows
        dead_worker_purge_interval = 120  # Keep dead workers visible for 2 minutes

        # Auto-cleanup config
        auto_cleanup = get_config("AUTO_CLEANUP_JOBS", True)
        last_cleanup_at: datetime | None = None

        # Partition maintenance config (D1, R8)
        partition_maintenance_enabled = get_config("PARTITION_MAINTENANCE_ENABLED", True)
        partition_maintenance_interval = get_config("PARTITION_MAINTENANCE_INTERVAL_MINUTES", 5)
        partition_interval_str = get_config("SQLERY_PARTITION_INTERVAL", "1 day")
        partition_retention_str = get_config("SQLERY_PARTITION_RETENTION", "30 days")
        partition_premake = get_config("SQLERY_PARTITION_PREMAKE", 7)
        partition_archive_hook = get_config("SQLERY_PARTITION_ARCHIVE_HOOK", None)
        partition_table = "sqlery_queued_job"  # literal table name (D1)
        # Staging threshold (D1, Phase 14): jobs scheduled further out land in
        # sqlery_scheduled_job; daemon promotes them once within the lookahead window.
        staging_threshold_days = get_config("SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS", 1)

        # Gate partition maintenance on psycopg availability (CR-01)
        _partition_maint_available = _partitioning is not None
        if not _partition_maint_available:
            logger.info(
                "psycopg not installed — partition maintenance unavailable (SQLite-only mode)"
            )

        # Validate the maintenance interval invariant at startup
        if partition_maintenance_enabled and _partition_maint_available:
            try:
                _validate_partition_maintenance_interval(
                    partition_maintenance_interval, partition_interval_str
                )
            except ValueError as e:
                logger.error(f"Partition maintenance config error: {e} — maintenance disabled")
                partition_maintenance_enabled = False

        # #156: drained live partitions are dropped by this tick, so a cadence slower than the
        # live partition width delays the drop. Advisory only: never disables maintenance.
        if partition_maintenance_enabled and _partition_maint_available:
            try:
                live_width = _partitioning.parse_interval(
                    get_config(
                        "SQLERY_LIVE_PARTITION_INTERVAL",
                        _partitioning.DEFAULT_LIVE_PARTITION_INTERVAL,
                    )
                )
                if live_width is not None and partition_maintenance_interval * 60 > (
                    live_width.total_seconds()
                ):
                    logger.warning(
                        f"PARTITION_MAINTENANCE_INTERVAL_MINUTES={partition_maintenance_interval}"
                        f" is longer than SQLERY_LIVE_PARTITION_INTERVAL: drained live "
                        f"partitions are dropped later than necessary"
                    )
            except Exception:
                logger.debug("live partition cadence check failed", exc_info=True)

        # Validate staging threshold vs partition retention unconditionally (WR-04).
        # Old: nested inside the partition_maintenance_enabled and _partition_maint_available
        #      block — never ran on SQLite; a string SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS
        #      caused TypeError (float vs str comparison) on PostgreSQL.
        try:
            _validate_staging_config(float(staging_threshold_days), partition_retention_str)
        except (ValueError, TypeError) as e:
            logger.error(
                f"Staging config error: {e} — check SQLERY_PARTITION_RETENTION "
                f"and SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS"
            )
            # Not fatal: log and continue. Staging still works; only the invariant
            # check is advisory.

        last_partition_maintenance_at: datetime | None = None

        # When this daemon last regained the database (clause DWR-4): worker silence counts
        # only from then, so a database outage does not read as every worker hanging (#48).
        db_watched_since: datetime | None = None

        # Track shutdown state
        shutdown_requested = False

        # Set up signal handlers
        def signal_handler(signum, frame):
            nonlocal shutdown_requested
            shutdown_requested = True  # before the log line, which can fail (#117)
            log_in_signal_handler(logger, f"Received signal {signum}, shutting down...")

        signal.signal(signal.SIGTERM, signal_handler)
        signal.signal(signal.SIGINT, signal_handler)

        try:
            # Main daemon loop
            while not shutdown_requested:
                # Update daemon heartbeat in database
                self._update_heartbeat_db(backend)

                # --- Lease management (every iteration) ---
                # Renew leases we already hold
                if owned_queues:
                    backend.renew_queue_leases(sorted(owned_queues), daemon_id, lease_secs)

                # Try to claim any queues we don't yet own (previous holder may have died)
                unowned = set(queues) - owned_queues
                if unowned:
                    newly_claimed = set(
                        backend.claim_queue_leases(
                            sorted(unowned), daemon_id, self.node_id, os.getpid(), lease_secs
                        )
                    )
                    if newly_claimed:
                        owned_queues |= newly_claimed
                        logger.info(f"Acquired scheduler leases for: {sorted(newly_claimed)}")

                # Alarms of the native engine (#97). Before anything marks a gone worker dead:
                # afterwards a crash looks like a worker that has signed off.
                engine_watch.daemon_cycle(worker_pool)

                # Ask each live local worker to beat (SIGUSR1) and mark gone PIDs dead.
                # Workers write their own beats; a failure here means the database is out
                # of reach, and silence stops counting until it is back (clause DWR-4).
                # Old: "the daemon refreshes each worker's heartbeat as long as the worker
                # PID is alive" — that kept a hung worker looking alive forever (#48).
                try:
                    self._heartbeat_workers(backend, worker_pool)
                    if db_watched_since is None:
                        db_watched_since = datetime.now(timezone.utc)
                except Exception as e:
                    db_watched_since = None
                    logger.error(f"Worker heartbeat error: {e}", exc_info=True)
                worker_pool.watched_since = db_watched_since

                # --- Coordinator work — scoped to owned queues only ---
                # Run scheduler (create jobs from scheduled tasks)
                try:
                    jobs = scheduler.run_due_tasks(queue_names=owned_queues)
                    if jobs:
                        logger.info(f"Scheduler created {len(jobs)} jobs")
                except Exception as e:
                    logger.error(f"Scheduler error: {e}", exc_info=True)

                # Kill hung local workers (and their job children) before the zombie sweep
                # fails their jobs, so a retry never runs beside a still-running child (#48).
                # Old: ran after ensure_workers, at the end of the cycle.
                try:
                    irregularities = worker_pool.detect_and_fix_irregularities()
                    if any(irregularities.values()):
                        logger.warning(f"Detected and fixed irregularities: {irregularities}")
                except Exception as e:
                    logger.error(f"Irregularity detection error: {e}", exc_info=True)

                # Validate running jobs — fail any whose worker process is dead
                try:
                    self._fail_zombie_running_jobs(
                        backend, queue_names=owned_queues, watched_since=db_watched_since
                    )
                except Exception as e:
                    logger.error(f"Zombie job cleanup error: {e}", exc_info=True)

                # --- Worker pool — always uses full configured queues ---
                # Workers handle all of `queues`, not just owned_queues.
                # FOR UPDATE SKIP LOCKED handles concurrency at the DB level.
                try:
                    status = worker_pool.ensure_workers()
                    if status["spawned"] > 0:
                        logger.info(f"Spawned {status['spawned']} workers")
                    if status["cleaned_up"] > 0:
                        logger.info(f"Cleaned up {status['cleaned_up']} dead workers")
                except Exception as e:
                    logger.error(f"Worker pool error: {e}", exc_info=True)

                # Purge dead worker rows after grace period
                try:
                    self._purge_dead_workers(backend, max_age_seconds=dead_worker_purge_interval)
                except Exception as e:
                    logger.error(f"Dead worker purge error: {e}", exc_info=True)

                # Periodic auto-cleanup (every 6 hours)
                if auto_cleanup and _should_run_cleanup(last_cleanup_at, interval_hours=6):
                    try:
                        # from .cleanup import CleanupManager  # moved to top-level
                        CleanupManager().auto_cleanup()
                        last_cleanup_at = datetime.now(timezone.utc)
                        logger.info("Periodic auto-cleanup completed")
                    except Exception as e:
                        logger.error(f"Auto-cleanup error: {e}", exc_info=True)

                # Periodic partition maintenance (R3, R4, R8, R9)
                # ensure_future_partitions and reclaim_drained_partitions each acquire
                # pg_try_advisory_lock internally — if not acquired, they return 0 and
                # skip the tick silently (D9, R8).
                if partition_maintenance_enabled and _partition_maint_available and _should_run_partition_maintenance(
                    last_partition_maintenance_at, partition_maintenance_interval
                ):
                    # R9: measure wall-clock duration of the maintenance tick.
                    tick_start = time.monotonic()
                    try:
                        # WR-03: use raw_cursor() context manager when available so the
                        # pooled connection is released after the tick. The old code called
                        # backend.get_raw_cursor() and never closed the cursor OR the
                        # underlying connection, leaking a pool connection every maintenance
                        # cycle. Fall back to get_raw_cursor() only if the backend predates
                        # the context manager (e.g. Django backend).
                        # Old (leaked pool connection — no close anywhere):
                        # cur = backend.get_raw_cursor()
                        _raw_cursor_cm = getattr(backend, "raw_cursor", None)
                        if _raw_cursor_cm is not None:
                            _cursor_ctx = _raw_cursor_cm()
                        else:
                            _cursor_ctx = _nullable_cursor_cm(backend.get_raw_cursor())
                        with _cursor_ctx as cur:
                            # CR-01: guard against non-partitioned PG / SQLite — the cursor
                            # is None when _partitioned_pg() is False; passing None to the
                            # partitioning helpers raises AttributeError on cur.execute().
                            # Advance the timestamp so we don't busy-loop on every cycle.
                            if cur is None:
                                logger.debug(
                                    "Partition maintenance skipped: table is not partitioned "
                                    "(non-partitioned PG or SQLite)"
                                )
                                last_partition_maintenance_at = datetime.now(timezone.utc)
                            else:
                                # The live table, the job history and the attempt table are
                                # all time-partitioned (#140): keep and reclaim each of them.
                                made = history_core.ensure_partitions(
                                    cur, partition_interval_str, partition_premake, _partitioning
                                )
                                dropped = sum(
                                    history_core.reclaim_partitions(
                                        cur,
                                        partition_retention_str,
                                        partition_archive_hook,
                                        _partitioning,
                                    ).values()
                                )
                                default_count = _partitioning.check_default_partition(
                                    cur, partition_table
                                )
                                # R9 metric 1: partition_count — number of non-DEFAULT child partitions.
                                partitions = _partitioning._list_partitions(cur, partition_table)
                                partition_count = len([p for p in partitions if p[1] is not None])
                                # R9 metric 2: oldest_undrained_partition_age_days — age in days of the
                                # oldest non-DEFAULT partition whose upper_bound is in the past (past
                                # retention cutoff but not yet reclaimed). None if none exist.
                                now_utc = datetime.now(timezone.utc)
                                past_upper_bounds = [
                                    p[1] for p in partitions if p[1] is not None and p[1] < now_utc
                                ]
                                oldest_undrained_age_days: int | None = (
                                    max((now_utc - ub).days for ub in past_upper_bounds)
                                    if past_upper_bounds
                                    else None
                                )
                                # R9 metric 3: staging_depth — count of rows in sqlery_scheduled_job.
                                # Guard with ScheduledJob is not None for standalone-mode compatibility.
                                staging_depth: int | None = (
                                    ScheduledJob.objects.count() if ScheduledJob is not None else None
                                )
                                # R9 metric 4: maintenance_tick_duration_seconds.
                                tick_duration = time.monotonic() - tick_start

                                # Old (missing 4 metrics):
                                # if made > 0 or dropped > 0:
                                #     logger.info(
                                #         f"Partition maintenance: created={made}, dropped={dropped}, "
                                #         f"default_rows={default_count}"
                                #     )
                                logger.info(
                                    f"Partition maintenance: created={made}, dropped={dropped}, "
                                    f"partition_count={partition_count}, default_rows={default_count}, "
                                    f"oldest_undrained_days={oldest_undrained_age_days}, "
                                    f"staging_depth={staging_depth}, "
                                    f"tick_duration_s={tick_duration:.2f}"
                                )
                                if default_count > 0:
                                    logger.warning(
                                        f"DEFAULT partition holds {default_count} rows — "
                                        "manual re-insert or SQLERY_PARTITION_ARCHIVE_HOOK required"
                                    )
                                # Expose all 5 metrics for operator queries (R9 complete).
                                self._last_partition_stats = {
                                    "partition_count": partition_count,
                                    "default_rows": default_count,
                                    "oldest_undrained_age_days": oldest_undrained_age_days,
                                    "staging_depth": staging_depth,
                                    "last_tick_duration_s": tick_duration,
                                    "last_tick_at": datetime.now(timezone.utc).isoformat(),
                                }
                                last_partition_maintenance_at = datetime.now(timezone.utc)
                    except Exception as e:
                        logger.error(f"Partition maintenance error: {e}", exc_info=True)

                # Promotion tick (Phase 14): independent of partition maintenance so
                # staged jobs are promoted on SQLite and when PARTITION_MAINTENANCE_ENABLED=False.
                # Old: nested inside the partition maintenance block — never ran on SQLite or
                #      when PARTITION_MAINTENANCE_ENABLED=False; AttributeError was swallowed
                #      silently by the outer except clause.
                if _partition_maint_available:
                    try:
                        # WR-03: use raw_cursor() context manager so the pooled connection is
                        # released after the promotion tick. The old code called
                        # backend.get_raw_cursor() and never closed the cursor/connection,
                        # leaking a pool connection every cycle.
                        # Old: cur = backend.get_raw_cursor()  (never closed)
                        _raw_cursor_cm = getattr(backend, "raw_cursor", None)
                        if _raw_cursor_cm is not None:
                            _promo_ctx = _raw_cursor_cm()
                        else:
                            _promo_ctx = _nullable_cursor_cm(backend.get_raw_cursor())
                        with _promo_ctx as cur:
                            # CR-03/IN-01: cursor is None on non-partitioned PG/SQLite.
                            # The old AttributeError guard was masking a real bug: promotion
                            # never ran on non-partitioned PG. Explicit null check instead.
                            if cur is None:
                                pass  # Non-partitioned PG or SQLite — promotion not available this tick
                            else:
                                promoted = promote_due_scheduled_jobs(cur)
                                if promoted > 0:
                                    logger.info(
                                        f"Promotion tick: promoted {promoted} staged job(s)"
                                        f" to sqlery_queued_job"
                                    )
                    # Old: except AttributeError:
                    # Old:     # backend.get_raw_cursor() not yet wired — Phase 16 TODO.
                    # Old:     pass
                    except Exception as promo_exc:
                        logger.error(f"Promotion tick error: {promo_exc}", exc_info=True)

                # One-shot mode: exit after a single cycle (used by tests
                # and integration harnesses via `--once`).
                if once:
                    logger.info("Daemon one-shot cycle complete; exiting.")
                    shutdown_requested = True
                    break

                # Sleep until next cycle (with responsive shutdown checking)
                elapsed = 0
                while elapsed < check_interval and not shutdown_requested:
                    time.sleep(1)
                    elapsed += 1

        except KeyboardInterrupt:
            logger.info("Daemon interrupted by keyboard")
            shutdown_requested = True
        finally:
            # Cleanup
            logger.info("Daemon shutting down...")

            logger.info("Stopping all workers...")
            try:
                stopped = worker_pool.stop_all_workers()
                logger.info(f"Stopped {stopped} workers")
            except Exception as e:
                logger.error(f"Error stopping workers: {e}")
            try:
                worker_pool.close()  # the worker launcher (#163)
            except Exception as e:
                logger.error(f"Error stopping the worker launcher: {e}")

            # Release queue leases on clean shutdown
            try:
                backend.release_queue_leases(sorted(owned_queues), daemon_id)
            except Exception as e:
                logger.error(f"Error releasing queue leases: {e}")

            # Remove PID file
            self.remove_pid()

            # Remove file-based heartbeat (deprecated but cleanup anyway)
            try:
                self.heartbeat_file.unlink(missing_ok=True)
            except Exception:
                pass

            # # Old: release file lock
            # if hasattr(self, '_lock_file') and self._lock_file:
            #     try:
            #         fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            #         self._lock_file.close()
            #     except Exception:
            #         pass

            logger.info("Daemon stopped")

    # _execute_job_in_child removed — single-worker inline mode eliminated
    # in favor of always using WorkerPoolManager (even with max_workers=1).
    # Workers now run as independent subprocesses via worker_runner.

    @staticmethod
    def _fail_zombie_running_jobs(
        backend, queue_names=None, concurrent_workers=False, watched_since=None
    ):
        """Fail running jobs that are no longer being executed.

        Mode-agnostic: operates on ``RunningJobLiveness`` records supplied by
        the active backend, so the same decision logic runs in both Django and
        standalone modes. Checks every job in 'running' state for the given
        queues:

        1. worker_pid (read from the job's open execution attempt) is set but that PID
           doesn't exist → worker crashed
        2. No worker assigned at all → job was never properly claimed
        3. Assigned worker is marked dead → worker was killed/crashed
        4. Worker's current_job points elsewhere → worker moved on, job abandoned
        5. Worker heartbeat is stale → worker unresponsive (uses WORKER_ALIVE_TIMEOUT)

        Args:
            backend: Database backend instance
            queue_names: If provided, only check jobs in these queues.
                         None means check all queues.
            concurrent_workers: Set by async workers, which run many jobs at once, so a
                worker's single ``current_job`` says nothing about the others (check 4 is
                skipped), and a job without a worker is only a zombie once it has been
                running longer than ``WORKER_ALIVE_TIMEOUT`` (claim→register window).
            watched_since: When the calling daemon last regained the database; worker
                silence counts from then at the earliest (clause DWR-4).
        """
        # Old: five inline checks here; they are clauses ZS-1..ZS-5 in contract/zombie_sweep.py
        alive_timeout = get_config("WORKER_ALIVE_TIMEOUT", ALIVE_TIMEOUT_DEFAULT)
        current_node = get_node_id()
        now = datetime.now(timezone.utc)

        records = backend.get_running_jobs_for_liveness(queue_names)
        failed_count = 0

        for rec in records:
            pid_alive = DaemonManager._probe_pid(rec, current_node)
            reason = zombie_sweep.zombie_verdict(
                rec,
                now=now,
                alive_timeout=alive_timeout,
                pid_alive=pid_alive,
                concurrent_workers=concurrent_workers,
                watched_since=watched_since,
            )
            if reason:
                action = crash.crash_action(
                    rec, is_child_crash=False, abandoned_attempts=rec.abandoned_attempts
                )
                if action == "requeue" and hasattr(backend, "release_job"):
                    try:
                        released = backend.release_job(
                            rec.job_id, **attempt_kwargs(rec.attempt, backend.release_job)
                        )
                        if released is not False:
                            failed_count += 1
                            logger.info(
                                f"Requeued zombie running job #{rec.job_id} "
                                f"(crash {rec.abandoned_attempts + 1}): {reason}"
                            )
                    except Exception as e:
                        logger.error(f"Failed to requeue zombie job #{rec.job_id}: {e}")
                else:
                    # fail_zombie_job closes the open attempt as 'abandoned' in the same
                    # transaction as the failure, so a late completion from the dead worker's
                    # attempt is rejected (JobFencingError) and cannot clobber the recovery.
                    try:
                        fenced = attempt_kwargs(rec.attempt, backend.fail_zombie_job)
                        retry = action == "retry" and _takes_will_retry(backend.fail_zombie_job)
                        if retry:
                            fenced["will_retry"] = True
                        if backend.fail_zombie_job(rec.job_id, reason, **fenced):
                            failed_count += 1
                            if retry:  # RETRY_ON_CRASH (#98)
                                getattr(
                                    backend, "retry_crashed_job",
                                    lambda job_id: crash.create_retry(backend, job_id),
                                )(rec.job_id)
                            logger.info(f"Failed zombie running job #{rec.job_id}: {reason}")
                    except Exception as e:
                        logger.error(f"Failed to mark zombie job #{rec.job_id}: {e}")

        if failed_count > 0:
            logger.info(f"Cleaned up {failed_count} zombie running jobs")
        return failed_count

    @staticmethod
    def _probe_pid(rec, current_node) -> bool | None:
        """Edge: is the job's worker PID alive? None when it cannot be probed from here."""
        if not zombie_sweep.pid_probe_applies(rec.worker_pid, rec.worker_node_id, current_node):
            return None
        # Old: os.kill probe; PermissionError -> True, any other OSError -> False (now DWR-3)
        return liveness.pid_exists(rec.worker_pid)

    @staticmethod
    def _running_jobs_of_worker(worker_id) -> list:
        """The jobs a worker is running: queued rows whose open attempt names that worker.

        A claim writes nothing to the job row (#157), so the attempt, not ``QueuedJob.worker``,
        says who holds a job. Each job is shown running (in memory).
        """
        attempts = {
            a.job_id: a
            for a in JobAttempt.objects.filter(
                worker_id=worker_id, finished_at__isnull=True
            ).order_by("id")
        }
        return [
            attach_attempt(job.show_running(a), AttemptHandle(a.id, a.token, job.id))
            for job in QueuedJob.objects.running().filter(id__in=list(attempts))
            for a in (attempts[job.id],)
        ]

    def _fail_orphaned_jobs_for_worker(self, backend, inline_worker_id):
        """Fail running jobs assigned to our worker from a previous process life.

        When a container restarts and gets the same PID, the Worker row is
        reused via update_or_create. Any jobs left in 'running' state from
        the previous process are orphaned — they'll never complete.

        Args:
            backend: Database backend instance
            inline_worker_id: Worker ID string (e.g. "worker_host_9"), or None to skip
        """
        if not inline_worker_id:
            return

        try:
            # Resolve worker_id to a Worker model instance
            worker_row = backend._resolve_worker(inline_worker_id)
            if not worker_row:
                return

            # from ..django_sqlery.models import QueuedJob  # moved to top-level (try/except)
            orphaned = DaemonManager._running_jobs_of_worker(worker_row.id)
            count = 0
            for job in orphaned:
                # Old: job.mark_failed(...), whatever the crash policy said (#98)
                crash.recover_crashed(
                    backend, job,
                    error="Worker restarted — job orphaned from previous process",
                    reason="worker_restarted",
                )
                count += 1

            if count > 0:
                logger.info(
                    f"Startup: Failed {count} orphaned running jobs from previous worker life"
                )

        except Exception as e:
            logger.warning(f"Failed to clean orphaned jobs on startup: {e}")

    def _cleanup_stale_workers_all_nodes(self, backend):
        """Clean up stale workers from ALL nodes (not just current node).

        This is called once on daemon startup to handle cases where containers
        are restarted and get new hostnames, leaving old worker records orphaned.

        Workers are considered stale if:
        - Their heartbeat is older than WORKER_ALIVE_TIMEOUT
        - They're marked as idle/busy (not dead)

        Args:
            backend: Database backend instance
        """
        # from datetime import datetime, timedelta, timezone  # moved to top-level

        try:
            # Get all workers (not just from current node)
            # Use active_only=False to get workers with old heartbeats too
            workers = backend.get_worker_heartbeats(active_only=False)

            # Use configured alive timeout (default 30s)
            # from ..compat import get_config  # moved to top-level
            alive_timeout = get_config("WORKER_ALIVE_TIMEOUT", 30)
            now = datetime.now(timezone.utc)
            cleaned = 0

            for worker in workers:
                # Skip daemon processes (PID=0)
                if hasattr(worker, "pid") and worker.pid == 0:
                    continue
                elif isinstance(worker, dict) and worker.get("pid") == 0:
                    continue

                # Get last heartbeat
                if hasattr(worker, "last_heartbeat"):
                    last_heartbeat = worker.last_heartbeat
                    worker_id = str(worker.id)
                elif isinstance(worker, dict):
                    last_heartbeat = worker.get("last_heartbeat")
                    worker_id = str(worker.get("id"))
                else:
                    continue

                # Skip workers already marked dead
                worker_status = getattr(worker, "status", None) or (
                    worker.get("status") if isinstance(worker, dict) else None
                )
                if worker_status == "dead":
                    continue

                # Old: if last_heartbeat and last_heartbeat < threshold:  (clause DWR-1)
                worker_pid = worker.get("pid") if isinstance(worker, dict) else worker.pid
                if dead_worker_reaper.is_silent_past(
                    worker_status, worker_pid, last_heartbeat, now, alive_timeout
                ):
                    # Fail any running jobs assigned to this worker
                    try:
                        # from ..django_sqlery.models import QueuedJob  # moved to top-level (try/except)
                        orphaned_jobs = DaemonManager._running_jobs_of_worker(worker_id)
                        for job in orphaned_jobs:
                            # Old: job.mark_failed(...), whatever the crash policy said (#98)
                            done = crash.recover_crashed(
                                backend, job,
                                error="Worker died — no heartbeat",
                                reason="worker_dead",
                            )
                            logger.warning(
                                f"Orphaned job {job.id} from dead worker {worker_id}: {done}"
                            )
                    except Exception as e:
                        logger.error(f"Failed to clean orphaned jobs for worker {worker_id}: {e}")

                    # Mark worker as dead
                    backend.update_worker_heartbeat(
                        worker_id=worker_id, status="dead", current_job_id=None
                    )
                    cleaned += 1

            if cleaned > 0:
                logger.info(
                    f"Cleanup: Marked {cleaned} stale workers as dead (heartbeat > {alive_timeout}s old)"
                )

        except Exception as e:
            logger.warning(f"Failed to cleanup stale workers on startup: {e}")

    def _purge_dead_workers(self, backend, max_age_seconds=120):
        """Delete worker rows that have been dead for longer than max_age_seconds.

        Keeps dead workers visible in the dashboard for a grace period before removing them.

        Args:
            backend: Database backend instance
            max_age_seconds: How long to keep dead worker rows (default: 120s / 2 minutes)
        """
        # from datetime import datetime, timedelta, timezone  # moved to top-level

        try:
            workers = backend.get_worker_heartbeats(active_only=False)
            threshold = datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
            purged = 0

            for worker in workers:
                # Only purge workers already marked as dead
                status = getattr(worker, "status", None) or (
                    worker.get("status") if isinstance(worker, dict) else None
                )
                if status != "dead":
                    continue

                if hasattr(worker, "last_heartbeat"):
                    last_hb = worker.last_heartbeat
                elif isinstance(worker, dict):
                    last_hb = worker.get("last_heartbeat")
                else:
                    continue

                if last_hb and last_hb < threshold:
                    try:
                        # Old: worker.delete()  (standalone rows have no such method; the
                        # error was swallowed and the rows piled up, #85)
                        row_id = worker["id"] if isinstance(worker, dict) else worker.id
                        purged += backend.delete_worker_registration(str(row_id))
                    except Exception as e:
                        logger.warning(f"Could not purge a dead worker row: {e}")

            if purged > 0:
                logger.info(f"Purged {purged} dead worker rows (older than {max_age_seconds}s)")

        except Exception as e:
            logger.warning(f"Failed to purge dead workers: {e}")

    def _heartbeat_workers(self, backend, worker_pool):
        """Request heartbeats from live worker processes on this node.

        Sends SIGUSR1 to each worker — the worker's signal handler responds
        by writing its actual state (busy + current job, or idle) to the DB.
        This proves the Python interpreter is responsive and reports exactly
        what the worker is doing right now.

        If the PID is gone, marks the worker as dead immediately.
        """
        # The active rows, plus every worker this daemon's pool started: a worker silent past
        # WORKER_ALIVE_TIMEOUT (after a database outage, say) must still be asked to beat, or
        # an idle one never would (it beats on SIGUSR1) and the safety net would kill it (#48).
        # Rows of other silent workers are left alone: their PID may now be another process.
        # Old: get_worker_heartbeats(active_only=True) only.
        active = {
            str(w.get("id") if isinstance(w, dict) else getattr(w, "id", None))
            for w in backend.get_worker_heartbeats(active_only=True)
        }
        started = worker_pool.started_pids() if worker_pool is not None else set()
        workers = backend.get_worker_heartbeats(active_only=False)

        for worker in workers:
            # Extract node_id and pid
            if hasattr(worker, "node_id"):
                w_node = worker.node_id
                w_pid = worker.pid
                w_id = worker.id
                w_status = getattr(worker, "status", None)
            elif isinstance(worker, dict):
                w_node = worker.get("node_id")
                w_pid = worker.get("pid", 0)
                w_id = worker.get("id")
                w_status = worker.get("status")
            else:
                continue
            if str(w_id) not in active and w_pid not in started:
                continue

            # Only manage workers on this node (skip daemon rows and other nodes)
            # Old: if w_node != self.node_id or w_pid <= 0: — the daemon's own heartbeat row
            # ("daemon_<node>", its PID) matched, and SIGUSR1 killed the daemon (#163).
            if (
                w_node != self.node_id
                or w_pid <= 0
                or w_pid == os.getpid()
                or str(w_id).startswith("daemon_")
            ):
                continue

            if self.is_process_running(w_pid):
                # PID is alive — send SIGUSR1 so the worker can report its
                # own accurate state (status + current_job) to the DB.
                try:
                    os.kill(w_pid, signal.SIGUSR1)
                except OSError as e:
                    logger.warning(f"Failed to send SIGUSR1 to worker PID {w_pid}: {e}")
                # # Old: daemon wrote status and current_job_id, racing with
                # # worker's own SIGUSR1 handler and overwriting accurate state
                # # with stale data.
                # current_status = getattr(worker, 'status', None) or (worker.get('status') if isinstance(worker, dict) else None)
                # current_job_id = getattr(worker, 'current_job_id', None) or (worker.get('current_job_id') if isinstance(worker, dict) else None)
                # backend.update_worker_heartbeat(
                # #CLEANUP 2026-05-14: dead code below — Remove after 2027-05-14.
                #     worker_id=str(w_id),
                #     status=current_status or 'busy',
                #     current_job_id=current_job_id,
                # )
                # Old: backend.refresh_worker_heartbeat(w_id) — "keeps the worker alive even
                # if SIGUSR1 can't be delivered (e.g. blocked in C-level call)". It also kept
                # a hung or frozen worker alive forever: its beat was always seconds old, so
                # the safety net (DWR-2) and the zombie sweep (ZS-5) never fired (#48). The
                # worker beats on its own: on SIGUSR1 when idle, and every heartbeat
                # interval from the parent while a job child runs (clause WRK-2).
            elif w_status != "dead":
                # PID gone — mark dead and clear current_job
                backend.update_worker_heartbeat(
                    worker_id=str(w_id),
                    status="dead",
                    current_job_id=None,
                )
                logger.warning(f"Worker {w_id} (PID {w_pid}) is dead, marked accordingly")

    def _update_heartbeat_db(self, backend):
        """Update daemon heartbeat in database using Worker model.

        Replaces file-based heartbeat with database-backed approach.
        This allows monitoring daemon health across multiple nodes.

        Args:
            backend: Database backend instance
        """
        daemon_worker_id = f"daemon_{self.node_id}"

        try:
            backend.update_worker_heartbeat(
                worker_id=daemon_worker_id,
                status="idle",  # Daemon is always "idle" (workers do the work)
                current_job_id=None,
            )
        except Exception as e:
            logger.warning(f"Failed to update daemon heartbeat in database: {e}")

            # Fallback to file-based heartbeat if DB fails
            try:
                with open(self.heartbeat_file, "w") as f:
                    f.write(str(int(time.time())))
            except Exception as e2:
                logger.error(f"Failed to write file heartbeat: {e2}")

    @property
    def node_id(self) -> str:
        """Get node identifier for this daemon.

        Returns:
            NODE_ID if set, else the hostname, as in the worker rows
        """
        # Old: socket.gethostname()  (no worker row matched it with NODE_ID set, #85)
        return get_node_id()

    def stop(self, force: bool = False) -> bool:
        """Stop the daemon process.

        Args:
            force: If True, use SIGKILL instead of SIGTERM

        Returns:
            True if daemon was stopped, False if not running
        """
        pid = self.read_pid()

        if pid is None:
            logger.info("No PID file found - daemon not running")
            return False

        if not self.is_process_running(pid):
            logger.info(f"Daemon with PID {pid} not running (stale PID file)")
            self.cleanup_stale()
            return False

        try:
            sig = signal.SIGKILL if force else signal.SIGTERM
            os.kill(pid, sig)

            signal_name = "SIGKILL" if force else "SIGTERM"
            logger.info(f"Sent {signal_name} to daemon process {pid}")

            # Wait for process to exit (max 10 seconds)
            for _ in range(10):
                time.sleep(1)
                if not self.is_process_running(pid):
                    logger.info(f"Daemon process {pid} stopped")
                    self.cleanup_stale()
                    return True

            # If still running after SIGTERM, force kill
            if not force and self.is_process_running(pid):
                logger.warning(f"Daemon didn't stop gracefully, force killing...")
                return self.stop(force=True)

            return True

        except OSError as e:
            logger.error(f"Failed to stop daemon: {e}")
            return False

    def restart(self):
        """Restart the daemon process."""
        if self.is_running():
            logger.info("Stopping existing daemon...")
            self.stop()

            # Wait a moment for cleanup
            time.sleep(1)

        logger.info("Starting daemon...")
        self.start(detach=True)

    def cleanup_stale(self) -> bool:
        """Remove PID and heartbeat files if process is not running.

        Returns:
            True if cleaned up, False if daemon is still running
        """
        pid = self.read_pid()

        if pid is None:
            return True  # No PID file, nothing to clean

        if self.is_process_running(pid):
            return False  # Daemon still running, don't remove

        # Process not running, remove stale files
        try:
            self.pid_file.unlink(missing_ok=True)
            self.heartbeat_file.unlink(missing_ok=True)
            logger.info(f"Cleaned up stale PID file for process {pid}")
            return True
        except Exception as e:
            logger.error(f"Failed to cleanup stale files: {e}")
            return False
