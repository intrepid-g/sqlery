"""Deliberately broken workers: today's worker with one behavior removed or changed.

``python -m parity_mutant <name>`` is a worker command like any candidate. The harness is only
worth something if every one of these fails (``python -m tests.engine_parity mutants``).
"""

import sys

MUTANTS = {}


def mutant(func):
    MUTANTS[func.__name__] = func
    return func


def _backend():
    from sqlery.compat import get_backend

    return type(get_backend())


def _wrap(owner, name, make):
    setattr(owner, name, make(getattr(owner, name)))


def _standalone_claims_by(order: str) -> None:
    """Another order in the claim's statement, which comes from the catalogue."""
    from sqlery.sql import catalogue

    usual = "sqlery_job_ready.priority DESC, sqlery_job_ready.created_at, sqlery_job_ready.job_id"
    texts = catalogue()["queries"]["ready.next"]["sql"]
    for target, text in texts.items():
        assert f"ORDER BY {usual} " in text, "the mutant no longer reaches the claim"
        texts[target] = text.replace(usual, order)
    real = _backend()._next_entry
    _backend()._next_entry = staticmethod(
        lambda session, queues, now, after, locked: real(session, queues, now, None, locked)
    )


@mutant
def ignores_queue_lock():
    """Runs allow_parallel=False jobs beside each other."""
    from sqlery.core import claiming
    from sqlery.core.worker import JobExecutor

    claiming.queue_locked = lambda *a, **k: False
    if hasattr(_backend(), "_queue_locked"):
        _backend()._queue_locked = staticmethod(lambda *a, **k: False)
    JobExecutor.can_execute_job = lambda self, job: True


@mutant
def leaves_attempt_open():
    """Completes the job without closing its attempt."""
    if _backend().__name__ == "DjangoBackend":
        from sqlery.django_sqlery.models import QueuedJob

        QueuedJob._close_attempt = lambda self, attempt, outcome: None
    else:
        from sqlalchemy import text

        from sqlery.fastapi_sqlery import history_sql

        _backend()._close_attempt = staticmethod(lambda *a, **k: None)
        # the move to history closes what is still open: a second net, removed as well
        history_sql.close_stragglers_stmt = lambda *a, **k: text("SELECT 1")


@mutant
def drops_retry():
    """Stores the failure as final instead of retrying."""
    from sqlery.core.worker import JobExecutor

    JobExecutor._should_retry = lambda self, job, exc=None: False


@mutant
def never_recovers_retries():
    """Does not look for retries lost in a crash."""
    from sqlery.core.worker import JobExecutor

    JobExecutor.recover_lost_retries = lambda self, *a, **k: 0


@mutant
def wrong_backoff():
    """Waits a constant second before every retry."""
    from sqlery.core import worker

    worker.compute_retry_delay = lambda *a, **k: 1.0


@mutant
def ignores_revoke():
    """Never looks at the revoke flag."""
    _backend().is_job_revoke_requested = lambda self, job_id: False


@mutant
def ignores_priority():
    """Claims by age only."""
    if _backend().__name__ == "DjangoBackend":

        def by_age(claimable):
            def get(self, *args, **kwargs):
                return sorted(claimable(self, *args, **kwargs), key=lambda j: j.created_at)

            return get

        _wrap(_backend(), "get_claimable_jobs", by_age)
    else:
        _standalone_claims_by("sqlery_job_ready.created_at")


@mutant
def claims_by_due_time():
    """Of the jobs that are due, claims by priority and then the one that was due first."""
    if _backend().__name__ == "DjangoBackend":

        def by_due_time(claimable):
            def get(self, *args, **kwargs):
                found = claimable(self, *args, **kwargs)
                return sorted(found, key=lambda j: (-j.priority, j.scheduled_at or j.created_at))

            return get

        _wrap(_backend(), "get_claimable_jobs", by_due_time)
    else:
        due = "coalesce(sqlery_job_ready.scheduled_at, sqlery_job_ready.created_at)"
        _standalone_claims_by(f"sqlery_job_ready.priority DESC, {due}")


@mutant
def runs_early():
    """Runs delayed jobs at once (clock an hour ahead in the claim)."""
    from datetime import datetime, timedelta, timezone

    if _backend().__name__ == "DjangoBackend":
        from sqlery.django_sqlery import backend

        class Clock:
            def __getattr__(self, name):
                from django.utils import timezone as real

                return getattr(real, name)

        ahead = Clock()
        ahead.now = lambda: datetime.now(timezone.utc) + timedelta(hours=1)

        def shifted(claimable):
            def get(self, *args, **kwargs):
                real, backend.timezone = backend.timezone, ahead
                try:
                    return claimable(self, *args, **kwargs)
                finally:
                    backend.timezone = real

            return get

        _wrap(_backend(), "get_claimable_jobs", shifted)
    else:
        real = _backend()._next_entry
        _backend()._next_entry = staticmethod(
            lambda session, queues, now, *rest: real(
                session, queues, now + timedelta(hours=1), *rest
            )
        )


@mutant
def ignores_ttl():
    """Runs jobs whose ttl has passed."""
    from sqlery.core import claiming

    claiming.expire_ttl_jobs = lambda backend: 0
    if hasattr(_backend(), "_claim_decision"):

        def without_ttl(decide):
            def decision(self, session, job, now):
                return decide(self, session, job, job.created_at)

            return decision

        _wrap(_backend(), "_claim_decision", without_ttl)


@mutant
def ignores_tag_limits():
    """Claims whatever the tag limits say."""
    from sqlery.core import claiming

    claiming.check_tag_concurrency_limits = lambda *a, **k: True
    claiming.check_tag_rate_limits = lambda *a, **k: True
    if hasattr(_backend(), "_tag_limited"):
        _backend()._tag_limited = lambda *a, **k: False


@mutant
def forgets_dependents():
    """Does not release the jobs that wait for a finished one (until the sweep)."""
    _backend().release_dependents = lambda self, *a, **k: 0
    _backend()._release_dependents_quietly = lambda self, *a, **k: None
    if _backend().__name__ == "DjangoBackend":
        from sqlery.django_sqlery import ready

        ready.release_dependents = lambda *a, **k: 0
        ready.release_dependents_quietly = lambda *a, **k: None


@mutant
def skips_callbacks():
    """Never calls on_success / on_failure."""
    from sqlery.core import worker

    worker.run_success_callback = lambda *a, **k: None
    worker.run_failure_callback = lambda *a, **k: None


@mutant
def no_child_pid():
    """Does not record the child's process id on the attempt."""
    _backend().update_job_child_pid = lambda self, *a, **k: None


@mutant
def silent_while_busy():
    """Sends no heartbeat while a child runs."""
    from sqlery.core.worker import WorkerProcess

    _wrap(
        WorkerProcess,
        "_heartbeat",
        lambda beat: lambda self, status, job_id=None: (
            None if status == "busy" else beat(self, status, job_id)
        ),
    )


@mutant
def leaves_worker_alive():
    """Stops without marking itself dead."""
    _wrap(
        _backend(),
        "update_worker_heartbeat",
        lambda beat: lambda self, worker_id, status, *a, **k: (
            None if status == "dead" else beat(self, worker_id, status, *a, **k)
        ),
    )


@mutant
def keeps_lease():
    """Stops without releasing its scheduler lease."""
    _backend().release_queue_leases = lambda self, *a, **k: None


@mutant
def never_takes_over_lease():
    """Claims leases only at start-up."""
    calls = []

    def once(claim):
        def leases(self, *args, **kwargs):
            calls.append(1)
            return claim(self, *args, **kwargs) if len(calls) == 1 else []

        return leases

    _wrap(_backend(), "claim_queue_leases", once)


@mutant
def no_zombie_sweep():
    """Leaves the jobs of dead workers running."""
    from sqlery.core.daemon import DaemonManager

    DaemonManager._fail_zombie_running_jobs = staticmethod(lambda *a, **k: 0)


@mutant
def fails_jobs_just_claimed():
    """Its sweep goes by the job the worker's row names, however old the row is (before #102)."""
    from sqlery.contract import zombie_sweep
    from sqlery.core.daemon import DaemonManager

    zombie_sweep.beat_after_claim = lambda rec: True
    real = DaemonManager._fail_zombie_running_jobs
    DaemonManager._fail_zombie_running_jobs = staticmethod(
        lambda backend, queue_names=None, **k: real(backend, queue_names=queue_names)
    )


@mutant
def fails_zombies_always():
    """Fails the job of a dead worker although it is acks_late."""
    from sqlery.contract import zombie_sweep

    zombie_sweep.crash_recovery_action = lambda **k: "fail"


@mutant
def retries_crashes_forever():
    """Requeues every crashed job, without a limit."""
    from sqlery.contract import zombie_sweep

    zombie_sweep.crash_recovery_action = lambda **k: "requeue"


@mutant
def never_retries_crashes():
    """Fails a crashed job although RETRY_ON_CRASH is on."""
    from sqlery.core import crash

    crash.retry_on_crash = lambda: False


@mutant
def accepts_stale_result():
    """Stores the result of an attempt that was taken away (neither fence)."""
    from sqlery.core import attempts

    def no_fence(rowcount, handle):
        return None

    attempts.decide_close = no_fence
    if _backend().__name__ == "DjangoBackend":
        from sqlery.django_sqlery import models

        models.decide_close = no_fence
    else:
        from sqlery.fastapi_sqlery import backend

        backend.decide_close = no_fence


@mutant
def no_alarm():
    """Never arms the job's time limit in the child."""
    import signal

    signal.alarm = lambda seconds: 0


@mutant
def truncates_output():
    """Stores only the first megabyte of a result."""
    _wrap(
        _backend(),
        "mark_job_success",
        lambda mark: lambda self, job_id, output="", *a, **k: mark(
            self, job_id, output[:1_000_000], *a, **k
        ),
    )


@mutant
def exits_with_error():
    """Ends with status 1 after a clean stop."""
    from sqlery.core.worker import WorkerProcess

    def failing(run):
        def wrapped(self, *args, **kwargs):
            run(self, *args, **kwargs)
            sys.exit(1)

        return wrapped

    _wrap(WorkerProcess, "run", failing)


@mutant
def orphans_child():
    """Leaves a running child behind when it is told to stop."""
    from sqlery.core.worker import WorkerProcess

    WorkerProcess._kill_child = lambda self, pid: None
    import os

    os.killpg = lambda *a: None


@mutant
def forks_per_job():
    """Uses a new process for every job whatever the pool setting says."""
    import os

    os.environ["SQLERY_WORKER_POOL"] = "fork"


@mutant
def never_recycles():
    """Ignores the limits of a pool child."""
    from sqlery.core import pool, worker

    pool.should_recycle = lambda *a, **k: False
    if hasattr(worker, "should_recycle"):
        worker.should_recycle = lambda *a, **k: False


@mutant
def runs_job_twice():
    """Runs every body twice and stores the second result."""
    from sqlery.core import worker

    _wrap(
        worker,
        "invoke_task",
        lambda invoke: lambda *a, **k: (invoke(*a, **k), invoke(*a, **k))[1],
    )


@mutant
def deaf_to_notify():
    """Ignores SQLERY_PG_NOTIFY and only polls."""
    from sqlery.core.worker import WorkerProcess

    WorkerProcess._open_listen_conn = lambda self: None
    WorkerProcess._lazy_open_listen_conn = lambda self: False


@mutant
def polls_slowly():
    """Sleeps four times the poll interval when idle and after every job."""
    from sqlery.core.worker import WorkerProcess

    WorkerProcess._idle_timeout = lambda self: self.poll_interval * 4
    WorkerProcess._idle_tick = lambda self, *a, **k: None


@mutant
def dies_without_database():
    """Ends when a connection is lost instead of waiting for the database."""
    from sqlery.core.worker import WorkerProcess

    def give_up(self, *args, **kwargs):
        import os

        os._exit(4)

    WorkerProcess._wait_for_database = give_up
    WorkerProcess._with_reconnect = lambda self, fn, what: fn()


@mutant
def slow_after_restart():
    """Waits three seconds more before it stores the outcome of the job the restart hit."""
    import functools
    import time

    def late(real):
        @functools.wraps(real)
        def mark(self, job_id, *args, **kwargs):
            if self.get_job_by_id(job_id).task_path == "parity_tasks.gated":
                time.sleep(3)
            return real(self, job_id, *args, **kwargs)

        return mark

    _wrap(_backend(), "mark_job_success", late)


@mutant
def ignores_pause():
    """Claims while paused."""
    from sqlery.core.worker import WorkerProcess

    WorkerProcess._may_claim = lambda self: True


@mutant
def version_off_by_one():
    """Adds two to the job's version when it succeeds."""
    backend = _backend()

    def bump(mark):
        def wrapped(self, job_id, *args, **kwargs):
            result = mark(self, job_id, *args, **kwargs)
            sql = "UPDATE sqlery_job_history SET version = version + 1 WHERE id = "
            if backend.__name__ == "DjangoBackend":
                from django.db import connection

                with connection.cursor() as cur:
                    cur.execute(sql + str(int(job_id)))
            else:
                from sqlalchemy import text

                from sqlery.fastapi_sqlery.database import get_engine

                with get_engine().begin() as conn:
                    conn.execute(text(sql + str(int(job_id))))
            return result

        return wrapped

    _wrap(backend, "mark_job_success", bump)


@mutant
def makes_no_partitions():
    """Never creates partitions ahead."""
    from sqlery.core import maintenance

    maintenance.partition_tick = lambda backend: None


@mutant
def never_repairs_ready_queue():
    """Skips the sweep that restores lost ready entries and settles stranded jobs."""
    from sqlery.core.scheduler import Scheduler

    Scheduler.maintain_ready_queue = lambda self, queue_names=None: {}


@mutant
def fires_cron_twice():
    """Enqueues a due task twice."""
    from sqlery.core.scheduler import Scheduler

    def twice(enqueue):
        def wrapped(self, task):
            job = enqueue(self, task)
            if job:
                self.backend.create_job(
                    task_path=job.task_path, kwargs=job.kwargs, queue_name=job.queue_name,
                    priority=job.priority, scheduled_at=None, max_retries=0, retry_backoff=1.0,
                    allow_parallel=True, timeout_seconds=None,
                )  # fmt: skip
            return job

        return wrapped

    _wrap(Scheduler, "_enqueue_for_scheduled_task", twice)


@mutant
def reads_policy_in_helper():
    """After a crash, imports the task in a process that only does that."""
    import json
    import os

    from sqlery.core import crash

    def elsewhere(resolve):
        def policy(task_path=None):
            read_end, write_end = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.write(write_end, json.dumps(resolve(task_path)).encode())
                os._exit(0)
            os.close(write_end)
            with os.fdopen(read_end) as answer:
                result = tuple(json.load(answer))
            os.waitpid(pid, 0)
            return result

        return policy

    _wrap(crash, "resolve_crash_policy", elsewhere)


@mutant
def imports_before_fork():
    """Imports the task in the worker process before it starts the child."""
    from sqlery.core.utils import import_task
    from sqlery.core.worker import WorkerProcess

    def early(execute):
        def wrapped(self, job):
            import_task(job.task_path)
            return execute(self, job)

        return wrapped

    _wrap(WorkerProcess, "_execute_claimed", early)


@mutant
def exit_zero_is_success():
    """Takes a child that ends with status 0 for one that reported its job (before #78)."""
    from sqlery.core.worker import WorkerProcess

    WorkerProcess._reported = property(lambda self: True, lambda self, value: None)


@mutant
def counts_tags_once():
    """Does not count a tag's jobs again under SQLite's write lock (before #90)."""

    def make(real):
        def once(self, session, job, now, limits):
            seen = self.__dict__.setdefault("_parity_counted", [None])
            if seen[0] == job.id:
                seen[0] = None
                return False
            limited = real(self, session, job, now, limits)
            seen[0] = None if limited else job.id
            return limited

        return once

    _wrap(_backend(), "_tag_limited", make)


@mutant
def shortens_database_errors():
    """Stores a refusal by the database without SQLAlchemy's statement and values."""
    from sqlalchemy.exc import StatementError

    StatementError._sql_message = lambda self: self._message()


@mutant
def keeps_failed_claim():
    """Commits what a claim did before it failed."""
    import contextlib

    from django.db import transaction

    from sqlery.django_sqlery import backend

    real = backend.DjangoBackend.idle_transaction

    @contextlib.contextmanager
    def idle_transaction(self):
        if not getattr(self._idle, "depth", 0):
            with real(self):
                yield
        else:
            self._idle.depth += 1
            try:
                yield
            except Exception:
                transaction.set_rollback(False)  # the claim asked for it
                raise
            finally:
                self._idle.depth -= 1

    backend.DjangoBackend.idle_transaction = idle_transaction


def main() -> None:
    name = sys.argv[1]
    from sqlery.core import worker_runner

    run_worker = worker_runner.run_worker

    def broken():
        MUTANTS[name]()
        run_worker()

    worker_runner.run_worker = broken
    import parity_worker

    parity_worker.main()


if __name__ == "__main__":
    main()
