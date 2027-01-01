"""A stand-in for the native parent: today's ``WorkerProcess`` speaking the engine protocol.

It claims, stores and supervises with the ordinary Python backend, but runs every job through
the Python host and its children, exactly as the native engine will. It exists to test the
host and as a reference for the order of things; see src/sqlery/native/PROTOCOL.md.

Not proven here: the parent's own database code, its event loop, and that a parent without the
project's modules can do its work (this one imports the project).
"""

from __future__ import annotations

import json
import logging
import os
import select
import signal
import socket
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


class HostDied(Exception):
    """The host closed its channel."""


class Host:
    """The parent's end of the host channel."""

    def __init__(self):
        """Take over the host that the launcher has forked from itself."""
        from sqlery.native import launch

        self.config: dict = {}
        self.exited: dict[int, int] = {}  # pid -> code
        self._answers: dict[int, dict] = {}
        self._next = 0
        fd, self.pid = map(int, os.environ.pop(launch.HOST_ENV).split(","))
        os.set_inheritable(fd, False)
        self._open(socket.socket(fileno=fd))

    def start(self) -> None:
        """Start a fresh host in the place of one that died; it imports the project again."""
        ours, theirs = socket.socketpair()
        fd = theirs.fileno()
        self.pid = subprocess.Popen(
            json.loads(os.environ["SQLERY_ENGINE_HOST_ARGV"]),
            env={**os.environ, "SQLERY_ENGINE_FDS": f"{fd},{fd}"},
            pass_fds=[fd],
        ).pid
        theirs.close()
        self._open(ours)

    def _open(self, ours: socket.socket) -> None:
        from sqlery.native import wire

        self.alive = True
        self._socket = ours
        self._encoder = wire.Encoder()
        self._decoder = wire.Decoder(wire.HOST_TO_PARENT)
        self._ready: list = []
        kind, hello = self._receive()
        assert kind == wire.HELLO and hello["protocol"][0] == wire.PROTOCOL[0]
        self.send(wire.WELCOME, {"protocol": list(wire.PROTOCOL), "pid": os.getpid()})
        kind, body = self._receive()
        if kind == wire.REFUSE:
            sys.exit(f"sqlery.native: {body['reason']}")
        assert kind == wire.CONFIG
        self.config = self.config or body

    def send(self, kind: int, body: dict, fds: list[int] | None = None) -> None:
        data = b"".join(self._encoder.encode(kind, body))
        try:
            if fds:
                sent = socket.send_fds(self._socket, [data], fds)
                data = data[sent:]
            self._socket.sendall(data)
        except OSError as e:
            self._died()
            raise HostDied from e

    def _died(self) -> None:
        self.alive = False

    def _receive(self, timeout: float | None = None):
        """The next frame; None after ``timeout`` seconds without one."""
        while not self._ready:
            readable, _, _ = select.select([self._socket], [], [], timeout)
            if not readable:
                return None
            try:
                data = self._socket.recv(65536)
            except OSError:
                data = b""
            if not data:
                self._died()
                raise HostDied
            self._ready += self._decoder.feed(data)
        return self._ready.pop(0)

    def poll(self, timeout: float = 0) -> None:
        """Take what has arrived."""
        from sqlery.native import wire

        while self.alive:
            try:
                frame = self._receive(timeout)
            except HostDied:
                return
            if frame is None:
                return
            kind, body = frame
            if kind == wire.EXITED:
                self.exited[body["pid"]] = body["code"]
            else:
                self._answers[body["id"]] = body
            timeout = 0

    def ask(self, kind: int, body: dict, fds: list[int] | None = None) -> dict:
        """Send a question and wait for its answer; asks a new host if this one dies."""
        while True:
            if not self.alive:
                self.start()
            self._next += 1
            number = self._next
            try:
                self.send(kind, {"id": number, **body}, fds)
            except HostDied:
                continue
            while self.alive and number not in self._answers:
                self.poll(0.5)
            if number in self._answers:
                return self._answers.pop(number)

    def exit_code(self, pid: int) -> int | None:
        """The code of a child that has ended, else None."""
        self.poll()
        if pid in self.exited:
            return self.exited[pid]
        if self.alive:
            return None
        try:  # no host to ask: the child belongs to init now
            with open(f"/proc/{pid}/stat") as f:
                state = f.read().rsplit(")", 1)[1].split()[0]
        except OSError:
            return 1
        return 1 if state in "ZX" else None

    def kill(self, pid: int, signum: int) -> None:
        from sqlery.native import wire

        try:
            if self.alive:
                self.send(wire.KILL, {"pid": pid, "signal": signum})
                return
        except HostDied:
            pass
        try:
            os.killpg(pid, signum)
        except OSError:
            pass

    def close(self) -> None:
        self._socket.close()
        deadline = time.monotonic() + 2
        try:
            while not os.waitpid(self.pid, os.WNOHANG)[0]:
                if time.monotonic() > deadline:
                    os.kill(self.pid, signal.SIGKILL)
                time.sleep(0.005)
        except ChildProcessError:  # Popen has reaped it
            pass


class Forward(logging.Handler):
    """Sends this process's log records to the host."""

    def __init__(self, host: Host):
        super().__init__()
        self._host = host

    def emit(self, record: logging.LogRecord) -> None:
        from sqlery.native import wire

        exc = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else None
        body = {
            "logger": record.name,
            "level": record.levelno,
            "message": record.getMessage(),
            "time": record.created,
            "exc": exc.rstrip("\n") if exc else None,
        }
        try:
            if self._host.alive:
                self._host.send(wire.LOG, body)
                return
        except HostDied:
            pass
        if record.levelno >= logging.WARNING:
            sys.stderr.write(f"{record.name}: {body['message']}\n")


class Child:
    """A job child as the parent sees it."""

    def __init__(self, host: Host, kind: str):
        from sqlery.native import wire

        child_read, self._write = os.pipe()
        self.read_fd, child_write = os.pipe()
        os.set_blocking(self.read_fd, False)
        reply = host.ask(wire.SPAWN, {"kind": kind}, [child_read, child_write])
        os.close(child_read)
        os.close(child_write)
        if "pid" not in reply:
            raise OSError(reply["error"])
        self.pid = reply["pid"]
        self._host = host
        self._encoder = wire.Encoder()
        self._decoder = wire.Decoder(wire.CHILD_TO_PARENT)
        self.recycling = False
        self.open = True

    def send(self, kind: int, body: dict) -> None:
        data = memoryview(b"".join(self._encoder.encode(kind, body)))
        while data:
            data = data[os.write(self._write, data) :]

    def frames(self) -> list:
        """What the child has sent by now. Ends it if it breaks the protocol."""
        from sqlery.native import wire

        out: list = []
        while self.open:
            try:
                data = os.read(self.read_fd, 65536)
            except BlockingIOError:
                break
            if not data:
                break
            try:
                out += self._decoder.feed(data)
            except wire.ProtocolError as e:
                logging.getLogger("sqlery.native").error(f"Child PID {self.pid}: {e}")
                self.close()
                self._host.kill(self.pid, signal.SIGKILL)
        return out

    def close(self) -> None:
        if self.open:
            self.open = False
            os.close(self._write)
            os.close(self.read_fd)


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

_JSON = ("kwargs", "meta", "tags", "dependencies", "runs", "retry_intervals", "webhook_events")
_TIMES = ("created_at", "scheduled_at", "started_at", "finished_at")
_WEBHOOK = ("webhook_url", "webhook_events", "webhook_status", "webhook_retries") + (
    "webhook_max_retries",
)


def _query(sql: str, job_id: int) -> tuple | None:
    from sqlery.compat import is_django_mode

    if is_django_mode():
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(sql.replace("?", "%s"), [job_id])
            return cursor.fetchone()
    from sqlery.fastapi_sqlery.database import get_engine

    with get_engine().connect() as connection:
        mark = "%s" if connection.dialect.name == "postgresql" else "?"
        row = connection.exec_driver_sql(sql.replace("?", mark), (job_id,)).fetchone()
        return tuple(row) if row is not None else None


def _time(value, times: dict) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        zone = ZoneInfo(times["zone"]) if times["kind"] == "naive" else timezone.utc
        value = value.replace(tzinfo=zone)
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def read_row(job_id: int, config: dict) -> dict | None:
    """The job's row, from the live table or else from history, in the protocol's types."""
    from sqlery.sql import catalogue

    columns = list(catalogue()["columns"]["standalone"]["queued_job"])
    if config["mode"] == "django":
        columns += _WEBHOOK
    pg = config["database"]["engine"] == "postgresql"
    selected = ", ".join(f"{c}::text" if pg and c in _JSON else c for c in columns)
    for table in ("sqlery_queued_job", "sqlery_job_history"):
        values = _query(f"SELECT {selected} FROM {table} WHERE id = ?", job_id)
        if values is not None:
            row = dict(zip(columns, values))
            for column in _TIMES:
                row[column] = _time(row[column], config["times"])
            if row["worker_id"] is not None:
                row["worker_id"] = str(uuid.UUID(str(row["worker_id"])))
            row["allow_parallel"] = bool(row["allow_parallel"])
            return row
    return None


def _type_name(error: BaseException) -> str:
    kind = type(error)
    module = "" if kind.__module__ == "builtins" else f"{kind.__module__}."
    return module + kind.__qualname__


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------


def make_worker(host: Host):
    """The worker process, with jobs running in the host's children."""
    from sqlery.compat import JobFencingError
    from sqlery.core.attempts import attempt_of
    from sqlery.core.db_resilience import discard_connections, is_connection_lost
    from sqlery.core.retry import is_retry_pending  # noqa: F401
    from sqlery.core.worker import WorkerProcess
    from sqlery.native import wire

    logger = logging.getLogger("sqlery.core.worker")

    class StandInWorker(WorkerProcess):
        storing_for_child: int | None = None  # the child sends this job's webhook
        _child: Child | None = None

        # --- children ---

        def _execute_claimed(self, job) -> dict:
            kind = self.pool_settings.pool
            for last_try in (False, True):
                child = self._idle_child(kind)
                self._record_child_pid(job, child.pid)  # before the child gets the job
                try:
                    child.send(wire.JOB, self._job_body(job, child.pid))
                    break
                except BrokenPipeError:
                    self._stop_pool_child()
                    if last_try:
                        raise
            if kind == "prefork":
                logger.info(f"Sent job {job.id} to prefork child PID {child.pid}")
            else:
                logger.info(f"Forked child PID {child.pid} for job {job.id}")
            state: dict = {}
            try:
                return self._await_child(
                    job, child.pid, lambda: self._serve(child, kind, job, state), child.read_fd
                )
            finally:
                if child.recycling or not child.open or host.exit_code(child.pid) is not None:
                    self._stop_pool_child()

        def _idle_child(self, kind: str) -> Child:
            if self._child is not None and host.exit_code(self._child.pid) is None:
                return self._child
            self._stop_pool_child()
            self._child = Child(host, kind)
            if kind == "prefork":
                logger.info(f"Worker {self.worker_id}: started prefork child PID {self._child.pid}")
            return self._child

        def _stop_pool_child(self) -> None:
            child, self._child = self._child, None
            if child is None:
                return
            child.close()
            if self._gone(child.pid, self.POOL_CHILD_STOP_SECONDS):
                return
            logger.warning(f"Prefork child PID {child.pid} did not exit; killing it")
            self._kill_child(child.pid)

        @staticmethod
        def _gone(pid: int, seconds: float) -> bool:
            deadline = time.monotonic() + seconds
            while host.exit_code(pid) is None:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)
            return True

        def _kill_child(self, pid: int) -> None:
            host.kill(pid, signal.SIGTERM)
            if not self._gone(pid, 5):
                host.kill(pid, signal.SIGKILL)
                self._gone(pid, 5)

        # --- one job ---

        def _job_body(self, job, child_pid: int) -> dict:
            row = read_row(job.id, host.config)
            attempt = attempt_of(job)
            claimed_at = _time(attempt.claimed_at, host.config["times"])
            worker_id = str(attempt.worker_id) if attempt.worker_id else None
            shown = {
                "status": "running",
                "started_at": claimed_at,
                "worker_id": worker_id,
                "worker_pid": attempt.worker_pid,
                "child_pid": child_pid,
            }
            stored = {column: row[column] for column in shown}
            usual = {**dict.fromkeys(shown), "status": "queued"}
            return {
                "row": {**row, **shown},
                "attempt": {
                    "id": attempt.id,
                    "token": str(attempt.token),
                    "claimed_at": claimed_at,
                    "worker_id": worker_id,
                    "worker_pid": attempt.worker_pid,
                },
                "stored_row": None if stored == usual else stored,
            }

        def _serve(self, child: Child, kind: str, job, state: dict) -> tuple[bool, int | None]:
            """Answer the child; ``(whether the job is over, exit code)``."""
            code = host.exit_code(child.pid)  # first: after it, the pipe holds all there is
            for frame, body in child.frames():
                if frame == wire.OUTCOME:
                    reply = self._store(job, body, state)
                elif frame == wire.RETRY:
                    reply = self._create_retry(body, state)
                else:
                    child.recycling = body["recycle"]
                    self._reported = True  # an exit with 0 is no crash now (#78)
                    if kind == "prefork":
                        return True, body["exit"]
                    continue
                try:
                    child.send(wire.STORED, reply)
                except OSError:
                    pass  # it died meanwhile: its exit is seen next
            return code is not None, code

        def _store(self, job, body: dict, state: dict) -> dict:
            lost = body.get("connection_lost", False)
            renewed = False

            def store():
                nonlocal lost, renewed
                try:
                    return self._store_once(job, body)
                except Exception as e:
                    if not is_connection_lost(e):
                        raise
                    if not renewed:  # this process' own connection: one new one is no loss
                        renewed = True
                        discard_connections()
                        return store()
                    lost = True
                    raise

            self.storing_for_child = job.id
            try:
                stored = self._with_reconnect(store, f"storing job {job.id}")
                if body["ok"] and getattr(stored, "parent_job_id", None):
                    try:
                        self.backend.cascade_ancestor_status(job.id, "success")
                    except Exception as e:
                        logger.warning(f"Failed to cascade success for job {job.id}: {e}")
                state["failed"] = stored
                if lost and body.get("will_retry"):
                    self.executor._retry_job(stored, countdown=body["delay"])
            except JobFencingError as e:
                return {"result": "fenced", "error": str(e)}
            except Exception as e:
                cause = e.__cause__
                return {
                    "result": "rejected",
                    "error_type": _type_name(e),
                    "error": str(e),
                    "cause": cause and {"type": _type_name(cause), "text": str(cause)},
                }
            finally:
                self.storing_for_child = None
            row = read_row(job.id, host.config)
            return {"result": "stored", "row": row, "callbacks": not lost}

        def _store_once(self, job, body: dict):
            fence = {"expected_version": job.version, "attempt": attempt_of(job)}
            if body["ok"]:
                return self.backend.mark_job_success(job.id, output=body["output"], **fence)
            reason = "retry_pending" if body["will_retry"] else ""
            return self.backend.mark_job_failed(
                job.id,
                error=body["error"],
                traceback=body["traceback"],
                termination_reason=reason,
                **fence,
            )

        def _create_retry(self, body: dict, state: dict) -> dict:
            failed = state["failed"]
            try:
                existed = self.backend.get_latest_retry(failed.id) is not None
                retry = self.executor._retry_job(failed, countdown=body["delay"])
            except Exception as e:
                return {"result": "rejected", "error_type": _type_name(e), "error": str(e)}
            return {
                "result": "stored",
                "retry_id": retry.id,
                "created_at": _time(retry.created_at, host.config["times"]),
                "existed": existed,
                "staged": not hasattr(retry, "status"),
            }

    settings = host.config["settings"]
    worker = StandInWorker(queues=settings["QUEUES"])
    worker.poll_interval = settings["WORKER_POLL_INTERVAL"]
    worker.heartbeat_interval = settings["WORKER_HEARTBEAT_INTERVAL"]
    return worker


def ask_the_host(host: Host, worker) -> None:
    """Replace the parent's uses of project code by questions to the host."""
    from sqlery.core import liveness
    from sqlery.core import worker as worker_module
    from sqlery.native import wire

    def resolve_crash_policy(task_path=None):
        answer = host.ask(wire.POLICY, {"task_path": task_path or ""})
        names = ("acks_late", "reject_on_worker_lost", "max_crash_requeues")
        return tuple(answer[name] for name in names)

    liveness.resolve_crash_policy = resolve_crash_policy

    class Silent:
        def send(self, *args, **kwargs):
            """The child sends ``task_retry``."""

    worker_module.task_retry = Silent()

    if host.config["mode"] == "django":
        from django.conf import settings

        from sqlery.django_sqlery import webhooks

        def send_webhook_with_retry(job, event="success"):
            if job.id != worker.storing_for_child:
                host.ask(wire.CALL, {"name": "webhook", "job_id": job.id, "event": event})

        webhooks.send_webhook_with_retry = send_webhook_with_retry

    if host.config["settings"]["SQLERY_PARTITION_ARCHIVE_HOOK"]:

        def archive(cursor, partition):
            answer = host.ask(wire.CALL, {"name": "archive", "partition": partition})
            if answer["error"] is not None:
                raise Exception(answer["error"])

        if host.config["mode"] == "django":
            settings.DJANGO_SQL_JOBS["SQLERY_PARTITION_ARCHIVE_HOOK"] = archive
        else:
            from sqlery.compat import set_config

            set_config("SQLERY_PARTITION_ARCHIVE_HOOK", archive)


def check_database(database: dict) -> None:
    """Connect as the native parent would, with nothing but the ``config`` frame."""
    if database["engine"] == "postgresql":
        import psycopg

        with psycopg.connect(database["conninfo"], autocommit=True) as connection:
            for statement in database["setup"]:
                connection.execute(statement)
            connection.execute("SELECT count(*) FROM sqlery_queued_job")
    elif database["engine"] == "sqlite":
        import sqlite3

        connection = sqlite3.connect(
            database["path"], uri=database["uri"], timeout=database["busy_ms"] / 1000
        )
        for statement in database["setup"]:
            connection.execute(statement)
        connection.execute("SELECT count(*) FROM sqlery_queued_job")
        connection.close()


def set_up_project() -> None:
    """The ordinary Python backend needs the project too. The native parent does not.

    So its start-up is shorter by this import. Leave out what Django mode has no use for, to come
    closer: the scenarios measure the time from the start of the process to the first claim.
    """
    if "DJANGO_SETTINGS_MODULE" in os.environ:
        for package in ("sqlalchemy", "sqlmodel", "fastapi", "boto3"):
            sys.modules[package] = None  # as if it were not installed
    from sqlery.core import worker_runner
    from sqlery.native.host import run_bootstrap

    run_bootstrap()
    worker_runner.setup_project(create_schema=False)


def main() -> None:
    sys.path[:] = json.loads(os.environ["SQLERY_ENGINE_SYS_PATH"])
    set_up_project()  # beside the host, which prepares at the same time
    host = Host()
    check_database(host.config["database"])

    from sqlery.native import launch

    root = logging.getLogger()
    root.handlers[:] = [Forward(host)]
    root.setLevel(min(logging.INFO, host.config["log_levels"]["sqlery"]))
    for name, level in host.config["log_levels"].items():
        logging.getLogger(name).setLevel(level)
        logging.getLogger(name).propagate = True
    launch._decided = True

    worker = make_worker(host)
    ask_the_host(host, worker)
    try:
        worker.run()
    finally:
        host.close()


if __name__ == "__main__":
    main()
