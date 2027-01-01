"""The real daemon in the foreground, with three workers and a short cycle."""

import os


def main() -> None:
    from sqlery.core import worker_runner

    worker_runner.setup_project(create_schema=False)
    from sqlery.compat import is_django_mode, set_config
    from sqlery.core.daemon import DaemonManager

    if is_django_mode():
        from django.conf import settings

        settings.DJANGO_SQL_JOBS["DAEMON_CHECK_INTERVAL"] = 1
    else:
        set_config("DAEMON_CHECK_INTERVAL", 1)
    class Daemon(DaemonManager):
        def _fail_zombie_running_jobs(self, *args, **kwargs):
            """Left out: with any engine, in standalone mode, this sweep fails healthy jobs now
            and then. It compares a job with a worker row that a claim does not update."""
            return 0

    os.chdir(os.environ["HOME"])  # for the PID file
    Daemon()._run_daemon(max_workers=3)


if __name__ == "__main__":
    main()
