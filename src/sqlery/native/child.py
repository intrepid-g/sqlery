"""The job child of the native engine: today's :class:`JobExecutor`, with the parent storing.

The executor records an outcome through a backend. Here that backend is :class:`ParentBackend`:
it sends the outcome to the native parent and waits for ``stored``. When the parent is gone the
same calls go to the ordinary backend, so the child finishes its job alone (CRASH-5).
"""

from __future__ import annotations

import logging
import os
import select
import signal
import sys
import time
from datetime import datetime, timezone

from ..compat import JobFencingError, get_backend, is_django_mode
from ..core.attempts import AttemptHandle
from ..core.db_resilience import discard_connections, is_connection_lost
from ..core.pool import PoolSettings, ping_db_connections
from ..core.retry import is_retry_pending, retry_countdown
from ..core.utils import reject_unawaited_coroutine, storable_text
from ..core.worker import JobExecutor, WorkerProcess, finish_pool_job
from . import rows, wire
from .driver_errors import raise_as_today

logger = logging.getLogger(__name__)


def expect(channel: wire.Channel, kind: int) -> dict:
    """The body of the next frame, which must be of this kind."""
    got, body = channel.receive()
    if got != kind:
        raise wire.ProtocolError(f"{wire.name_of(got)} where {wire.name_of(kind)} was due")
    return body


def own_connection_loss() -> Exception | None:
    """What today's child would meet storing something now, if its own connection is gone.

    Django keeps one connection for the whole job. After a failure the executor has closed it, so
    there a new one is opened, which today's child needs too. A connection that is open costs no
    round trip: an idle one has nothing to read unless the server ended it.
    Standalone, the pool replaces a dead connection by itself (``pool_pre_ping``): only a database
    that cannot be reached loses the outcome, and the parent finds that out.
    """
    if not is_django_mode():
        return None
    from django.db import connections, router

    from ..django_sqlery.models import QueuedJob

    connection = connections[router.db_for_write(QueuedJob)]
    if connection.vendor != "postgresql":
        return None
    try:
        raw = connection.connection
        if raw is None:
            connection.ensure_connection()
        elif raw.closed or _readable(raw.fileno()):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
    except Exception as e:
        if not is_connection_lost(e):
            raise  # the job's time limit, say: it fails the job, as during today's store
        return e
    return None


def _readable(fd: int) -> bool:
    poller = select.poll()  # select() takes no descriptor above 1023
    poller.register(fd, select.POLLIN)
    return bool(poller.poll(0))


class RetryExists(Exception):
    """The retry had been created before; carries it."""

    def __init__(self, job):
        super().__init__(getattr(job, "id", None))
        self.job = job


def _bind_as_libsql(text: str) -> None:
    """A text with a lone surrogate: psycopg and sqlite3 raise the same ``UnicodeEncodeError`` as
    the encoder, but libSQL's driver an error of its own. Let it say so."""
    if is_django_mode():
        from django.db import connection

        if connection.settings_dict["ENGINE"] == "sqlery.django_sqlery.libsql_backend":
            with connection.cursor() as cursor:
                cursor.execute("SELECT %s", [text])


def refused(name: str, text: str) -> Exception:
    """An exception that prints as the database driver's: ``psycopg.DataError: ...``.

    It is a subclass of the class of that name if this process has it, so ``autoretry_for``
    and ``except`` clauses still match.
    """
    module, _, qualname = name.rpartition(".")
    real = getattr(sys.modules.get(module), qualname, None)
    body = {
        "__module__": module or "builtins",
        "__init__": lambda self, message: Exception.__init__(self, message),
        "__str__": Exception.__str__,
    }
    bases = (Exception,)
    if isinstance(real, type) and issubclass(real, Exception):
        bases = (real,)
    return type(qualname, bases, body)(text)


class ParentBackend:
    """What :class:`JobExecutor` records an outcome with, answered by the native parent."""

    def __init__(self, channel: wire.Channel):
        self._channel = channel
        self.alone = False  # the parent is gone: everything goes to the ordinary backend
        self.executor: ChildExecutor | None = None
        self.started = 0.0

    def __getattr__(self, name):
        return getattr(get_backend(), name)

    # --- talking to the parent ---

    def _ask(self, kind: int, body: dict) -> dict | None:
        """Send ``body`` and return the answer; None when the parent is gone.

        The job's alarm does not run meanwhile: the parent may have committed already, and an
        outcome cannot be taken back. The rest of it is armed again for the callbacks.
        """
        left = signal.setitimer(signal.ITIMER_REAL, 0)[0]
        try:
            self._channel.send(kind, body)
            return expect(self._channel, wire.STORED)
        except (wire.ChannelClosed, wire.ProtocolError) as e:
            self.leave(e)
            return None
        finally:
            if left:
                signal.setitimer(signal.ITIMER_REAL, left)

    def leave(self, reason: Exception) -> None:
        """Go on without the parent."""
        logger.warning(f"Worker parent is gone ({reason}); this child finishes its job alone")
        self.alone = True
        self._channel.close()

    @staticmethod
    def _raise_if_refused(reply: dict) -> None:
        result = reply["result"]
        if result == "fenced":
            raise JobFencingError(reply.get("error") or "")
        if result != "stored":
            raise_as_today(reply)
            error = refused(reply.get("error_type") or "Exception", reply.get("error") or "")
            cause = reply.get("cause")
            if cause is None:
                raise error
            try:
                raise refused(cause["type"], cause["text"])
            except Exception as driver_error:  # raised, so that it prints with a traceback too
                raise error from driver_error

    # --- outcomes ---

    def mark_job_success(self, job_id, output="", expected_version=None, attempt=None, job=None):
        reject_unawaited_coroutine(output)
        body = {"ok": True, "output": str(output)}
        return self._record(
            job_id, body, job, attempt, expected_version=expected_version, output=output
        )

    def mark_job_failed(
        self,
        job_id,
        error,
        traceback="",
        expected_version=None,
        termination_reason="",
        attempt=None,
    ):
        will_retry = is_retry_pending(termination_reason)
        # As mark_failed does before it stores them (#83); a frame takes no lone surrogate.
        error, traceback = storable_text(str(error)), storable_text(traceback)
        body = {
            "ok": False,
            "error": error,
            "traceback": traceback,
            "will_retry": will_retry,
            "delay": self.executor.planned_delay() if will_retry else None,
        }
        return self._record(
            job_id,
            body,
            None,
            attempt,
            expected_version=expected_version,
            error=error,
            traceback=traceback,
            termination_reason=termination_reason,
        )

    def _record(self, job_id, body: dict, job, attempt, **call):
        ok = body["ok"]
        if not self.alone:
            body["seconds"] = time.monotonic() - self.started
            body["connection_lost"] = self._connection_lost(job_id, ok)
            unsendable = None
            try:
                reply = self._ask(wire.OUTCOME, body)
            except UnicodeEncodeError as e:
                unsendable = e
            if unsendable is not None:  # outside the except block: no "During handling of ..."
                _bind_as_libsql(unsendable.object)
                raise unsendable
            if reply is not None:
                self._raise_if_refused(reply)
                if not reply.get("callbacks", True):
                    discard_connections()  # as JobExecutor._hand_over does
                    raise StoredWithoutCallbacks(0 if ok else 1)
                job = rows.finished_job(reply.get("row"), job if ok else None)
                self._send_webhook(job, "success" if ok else "failure")
                return job
        backend = get_backend()
        store = backend.mark_job_success if ok else backend.mark_job_failed
        try:
            return store(job_id, attempt=attempt, **call)  # sends the webhook itself
        except JobFencingError:
            # The parent may have committed this very outcome before it ended.
            job = self._stored_by_parent(job_id, attempt, None if ok else str(call["error"]))
            if job is None:
                raise
            self._send_webhook(job, "success" if ok else "failure")
            return job

    @staticmethod
    def _connection_lost(job_id, ok: bool) -> bool:
        """Whether today's child could not have stored this outcome itself (DONE-8).

        It tries a success once more on a new connection (``JobExecutor._mark_success``, #107);
        before a failure the executor has opened a new one already.
        """
        lost = own_connection_loss()
        if lost is None or not ok:
            return lost is not None
        logger.warning(
            f"Job {job_id}: DB connection lost while recording its success ({lost}); "
            f"trying once more on a new connection"
        )
        discard_connections()
        return own_connection_loss() is not None

    @staticmethod
    def _stored_by_parent(job_id, attempt: AttemptHandle | None, error: str | None):
        """The job, if ``attempt`` was closed by the outcome this child sent; else None."""
        if attempt is None:
            return None
        outcome = "success" if error is None else "failed"
        if is_django_mode():
            from ..django_sqlery.models import JobAttempt

            closed = JobAttempt.objects.filter(id=attempt.id, token=attempt.token)
            found = closed.values_list("outcome", flat=True).first()
        else:
            from sqlmodel import Session, select

            from ..core.models import JobAttempt
            from ..fastapi_sqlery.database import get_engine

            query = select(JobAttempt.outcome).where(
                JobAttempt.id == attempt.id, JobAttempt.token == attempt.token
            )
            with Session(get_engine()) as session:
                found = session.exec(query).first()
        if found != outcome:
            return None
        job = get_backend().get_job_by_id(job_id)
        return job if job is not None and (error is None or job.error == error) else None

    @staticmethod
    def _send_webhook(job, event: str) -> None:
        if not getattr(job, "webhook_url", None) or getattr(job, "_in_history", False):
            return
        if type(job).__name__ == "JobHistory":  # delivered and settled already
            return
        from ..django_sqlery.webhooks import send_webhook_with_retry

        send_webhook_with_retry(job, event=event)

    def cascade_ancestor_status(self, job_id, status):
        if self.alone:  # the parent does this before it answers
            get_backend().cascade_ancestor_status(job_id, status)

    # --- retries: the parent creates the retry and archives the original in one step ---

    def get_latest_retry(self, job_id):
        if self.alone:
            return get_backend().get_latest_retry(job_id)
        # Lost since the failure was stored: today's child fails here, and the sweep makes the retry.
        lost = own_connection_loss()
        if lost is not None:
            raise lost
        return None

    def mark_job_archived(self, job_id):
        if self.alone:
            get_backend().mark_job_archived(job_id)

    def settle_retry_pending(self, job_id):
        if self.alone:
            get_backend().settle_retry_pending(job_id)

    def create_job(self, *args, **fields):
        failed_id = fields.get("parent_job_id")
        if self.alone or args or failed_id is None:
            return get_backend().create_job(*args, **fields)
        delay = (fields["scheduled_at"] - datetime.now(timezone.utc)).total_seconds()
        reply = self._ask(wire.RETRY, {"delay": max(delay, 0.0)})
        if reply is None:
            existing = get_backend().get_latest_retry(failed_id)
            if existing is not None:
                raise RetryExists(existing)
            return get_backend().create_job(**fields)
        self._raise_if_refused(reply)
        created_at = rows.time_value(reply["created_at"])
        job = rows.created_job(fields, reply["retry_id"], created_at, reply.get("staged", False))
        if reply.get("existed"):
            raise RetryExists(job)
        return job


class StoredWithoutCallbacks(BaseException):
    """The outcome is stored, and today's worker runs nothing after such a store (DONE-8).

    A ``BaseException`` so that it leaves the executor instead of turning into a failure. Its
    argument is the child's exit code.
    """


class ChildExecutor(JobExecutor):
    """Runs jobs as today; remembers what the parent needs to know about a coming retry."""

    def __init__(self, backend: ParentBackend):
        super().__init__(backend)
        backend.executor = self
        self._job = None
        self._countdown: float | None = None

    def run_job_in_child(self, job) -> int:
        self._job, self._countdown = job, None
        self.backend.started = time.monotonic()
        try:
            return super().run_job_in_child(job)
        except StoredWithoutCallbacks as stored:
            return stored.args[0]

    def _should_retry(self, job, exc=None) -> bool:
        self._countdown = retry_countdown(exc)
        return super()._should_retry(job, exc)

    def planned_delay(self) -> float:
        return self._retry_delay(self._job, self._countdown)

    def _retry_job(self, failed_job, exc=None, countdown=None):
        try:
            return super()._retry_job(failed_job, exc=exc, countdown=countdown)
        except RetryExists as found:
            self._finish_retry_bookkeeping(failed_job)
            return found.job


def run_child(channel: wire.Channel, kind: str, settings: PoolSettings) -> int:
    """Serve the parent until told to stop (prefork), or for one job (fork); the exit code."""
    try:
        os.setpgrp()  # timeout and revoke kill this group: the child and the job's subprocesses
    except OSError:
        pass
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1):
        signal.signal(signum, signal.SIG_DFL)
    backend = ParentBackend(channel)
    executor = ChildExecutor(backend)
    jobs_done = 0
    cleaned_at = float("-inf")
    while True:
        try:
            body = expect(channel, wire.JOB)
        except (wire.ChannelClosed, wire.ProtocolError):
            return 0  # the parent closed the pipe: shutdown
        job = rows.claimed_job(body)
        if kind == "prefork":
            waited = time.monotonic() - cleaned_at
            # After a short wait only if the server has sent something: it may have ended the
            # session since (#104).
            ping_db_connections(only_signalled=waited < WorkerProcess.FRESH_CONN_WAIT_SECONDS)
        exit_code = executor.run_job_in_child(job)
        jobs_done += 1
        if backend.alone:
            return exit_code
        recycle, peak_kib = True, None
        if kind == "prefork":
            recycle, peak_kib = finish_pool_job(settings, jobs_done, failed=exit_code != 0)
            cleaned_at = time.monotonic()
        try:
            channel.send(wire.DONE, {"exit": exit_code, "recycle": recycle, "peak_kib": peak_kib})
        except wire.ChannelClosed:
            return exit_code
        if recycle:
            return exit_code if kind == "fork" else 0
