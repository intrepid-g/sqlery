"""Background daemon worker for continuous job processing.

This daemon runs continuously in the background, checking for and processing
jobs at regular intervals without requiring HTTP requests.
"""

from sqlery.core.pool import worker_concurrency
import os
import sys
import time
import signal
import logging
from pathlib import Path

# Ensure correct import path - avoid shadowing django package with local django/ directory
# When this script is run directly, __file__ is /src/sqlery/daemon_worker.py
# We need to ensure that /src/sqlery is NOT in sys.path[0] to avoid import conflicts
script_dir = str(Path(__file__).parent.resolve())
if sys.path and sys.path[0] == script_dir:
    # Remove script directory from sys.path to avoid local 'django' directory shadowing real django
    sys.path.pop(0)

# Add current working directory to sys.path so Django project can be imported
# This allows importing mysite (or any Django project) from the daemon
cwd = os.getcwd()
if cwd not in sys.path:
    sys.path.insert(0, cwd)

# Setup Django before importing models
# Get settings module from environment (set by parent process)
# If not set, this will fail with a clear error message
if 'DJANGO_SETTINGS_MODULE' not in os.environ:
    raise RuntimeError(
        "DJANGO_SETTINGS_MODULE not set. The daemon worker must be spawned "
        "from a Django process that has DJANGO_SETTINGS_MODULE configured."
    )

import django
django.setup()

from django.conf import settings as django_settings
# Old: from django.utils import timezone  (naive with USE_TZ=False, #88)
from sqlery.django_sqlery import timezone

from sqlery.core.log_config import configure_logging, log_in_signal_handler
from sqlery.django_sqlery.deadlines import enforce_deadlines, rebuild_deadlines
from sqlery.core.worker import TaskExecutor
from sqlery.django_sqlery.intervention import do_manual_intervention
from sqlery.django_sqlery.models import DaemonCommand
from sqlery.django_sqlery.settings import get_setting
from sqlery.django_sqlery.worker_registry import cleanup_dead_workers
from sqlery.worker_pool import ensure_worker_pool, stop_all_workers, get_worker_pool_status

logger = logging.getLogger(__name__)

# Global flag for graceful shutdown
shutdown_requested = False


def signal_handler(signum, frame):
    """Handle shutdown signals gracefully."""
    global shutdown_requested
    shutdown_requested = True  # before the log line, which can fail (#117)
    signal_name = signal.Signals(signum).name
    log_in_signal_handler(logger, f"Received {signal_name} signal, initiating graceful shutdown...")


def get_pid_file_path() -> Path:
    """Get path to PID file."""
    pid_dir = Path(django_settings.BASE_DIR) / 'tmp'
    pid_dir.mkdir(exist_ok=True)
    return pid_dir / 'sqlery_daemon.pid'


def write_pid_file():
    """Write current process PID to file."""
    pid_file = get_pid_file_path()
    with open(pid_file, 'w') as f:
        f.write(str(os.getpid()))
    logger.info(f"Daemon started with PID {os.getpid()}")


def remove_pid_file():
    """Remove PID file on shutdown."""
    pid_file = get_pid_file_path()
    try:
        pid_file.unlink(missing_ok=True)
        logger.info("PID file removed")
    except Exception as e:
        logger.error(f"Failed to remove PID file: {e}")


def write_heartbeat():
    """Write heartbeat timestamp for monitoring."""
    heartbeat_file = Path(django_settings.BASE_DIR) / 'tmp' / 'sqlery_daemon.heartbeat'
    try:
        with open(heartbeat_file, 'w') as f:
            f.write(str(int(time.time())))
    except Exception as e:
        logger.error(f"Failed to write heartbeat: {e}")


def _process_pending_commands():
    """Read and execute pending daemon commands from DB.

    Commands are written by the API (e.g., manual intervention button)
    and picked up here each daemon cycle.
    """
    # from django.utils import timezone as tz  # moved to top-level

    # try:
    #     from .models import DaemonCommand  # moved to top-level
    # except Exception:
    #     return  # Model not yet migrated

    pending = DaemonCommand.objects.filter(status='pending').order_by('created_at')

    for cmd in pending:
        cmd.status = 'processing'
        cmd.save(update_fields=['status'])

        try:
            if cmd.command == 'manual_intervention':
                # from .intervention import do_manual_intervention  # moved to top-level
                result = do_manual_intervention(cmd.payload)
            elif cmd.command == 'restart_workers':
                stopped = stop_all_workers()
                pool_status = ensure_worker_pool()
                result = {'stopped': stopped, 'spawned': pool_status.get('spawned', 0)}
            elif cmd.command == 'cleanup_now':
                dead_count = cleanup_dead_workers()
                result = {'dead_workers_cleaned': dead_count}
            elif cmd.command == 'enforce_deadlines':
                enforced = enforce_deadlines()
                result = {'enforced': enforced}
            else:
                result = {'error': f'Unknown command: {cmd.command}'}

            cmd.status = 'completed'
            cmd.result = result
        except Exception as e:
            logger.error(f"Command {cmd.command} failed: {e}", exc_info=True)
            cmd.status = 'failed'
            cmd.result = {'error': str(e)}

        cmd.processed_at = timezone.now()
        cmd.save(update_fields=['status', 'result', 'processed_at'])


def run_daemon():
    """Main daemon loop - manages worker pool and runs scheduler.

    Always uses worker pool (even with max_workers=1). Workers run as
    independent subprocesses, keeping the daemon loop free for scheduling,
    cleanup, and health monitoring.
    """
    # Register signal handlers
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Write PID file
    write_pid_file()

    # Get configuration
    check_interval = get_setting('DAEMON_CHECK_INTERVAL', 10)
    max_workers = worker_concurrency()

    logger.info(f"Daemon started (workers: {max_workers}, interval: {check_interval}s)")

    executor = TaskExecutor()

    try:
        # Rebuild deadline files from DB (in case /tmp was cleared)
        rebuilt = rebuild_deadlines()
        if rebuilt:
            logger.info(f"Rebuilt {rebuilt} deadline file(s) from DB on startup")

        # Initial worker pool setup
        pool_status = ensure_worker_pool()
        logger.info(f"Worker pool initialized: {pool_status['spawned']} workers spawned")

        while not shutdown_requested:
            try:
                # Run scheduler (create jobs from scheduled tasks)
                jobs_created = executor.run_due_tasks()
                if jobs_created:
                    logger.info(f"Scheduler created {len(jobs_created)} jobs")

                # Clean up dead workers (stale heartbeats from previous runs)
                dead_count = cleanup_dead_workers()
                if dead_count > 0:
                    logger.info(f"Cleaned up {dead_count} dead workers")

                # Enforce job deadlines (non-blocking two-phase kill)
                enforced = enforce_deadlines()
                if enforced > 0:
                    logger.info(f"Enforced {enforced} overdue deadline(s)")

                # Process daemon commands from DB (manual intervention, etc.)
                _process_pending_commands()

                # Ensure worker pool is healthy
                pool_status = ensure_worker_pool()
                if pool_status['spawned'] > 0:
                    logger.info(f"Spawned {pool_status['spawned']} replacement workers")

                # Write heartbeat
                write_heartbeat()

                # Sleep until next check
                # Use short sleep intervals to allow responsive shutdown
                elapsed = 0
                while elapsed < check_interval and not shutdown_requested:
                    time.sleep(1)
                    elapsed += 1

            except KeyboardInterrupt:
                logger.info("Received keyboard interrupt")
                break
            except Exception as e:
                logger.error(f"Error in daemon loop: {e}", exc_info=True)
                time.sleep(5)  # Brief pause before retrying

    finally:
        # Cleanup
        logger.info("Daemon shutting down...")

        logger.info("Stopping all workers...")
        stopped = stop_all_workers()
        logger.info(f"Stopped {stopped} workers")

        remove_pid_file()
        logger.info("Daemon stopped")


if __name__ == '__main__':
    # # Old: always log to stdout (captured by parent's raw file → grows forever)
    # logging.basicConfig(
    #     level=logging.INFO,
    #     format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    #     handlers=[
    #         logging.StreamHandler(sys.stdout)
    #     ]
    # )

    configure_logging('sqlery_daemon.log', debug_stream=sys.stdout)
    run_daemon()
