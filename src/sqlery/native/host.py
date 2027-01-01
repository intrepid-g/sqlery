"""The Python host of the native engine.

The first one is a fork of the launcher, which has the project imported (:func:`run_forked`).
When a host dies, the native parent starts a fresh one, ``python -m sqlery.native.host``, which
sets the project up again. Either tells the parent its configuration, then forks and reaps job
children, answers questions about tasks and passes the parent's log records to Python logging.
It holds no database connection and claims nothing.
"""

from __future__ import annotations

import fcntl
import gc
import importlib
import json
import logging
import os
import platform
import select
import signal
import struct
import sys
from typing import TYPE_CHECKING, Callable

from . import launch, wire

if TYPE_CHECKING:
    from ..core.pool import PoolSettings

logger = logging.getLogger("sqlery.native")

FDS_ENV = "SQLERY_ENGINE_FDS"
EXIT_REFUSED = 3
_ERROR_BYTES = 60_000  # fits a pipe, so a helper never waits for the host to read


def run_bootstrap() -> None:
    """Call the project's ``SQLERY_WORKER_BOOTSTRAP`` function, if there is one."""
    target = os.environ.get(launch.BOOTSTRAP_ENV)
    if target:
        if os.getcwd() not in sys.path:
            sys.path.insert(0, os.getcwd())
        module, _, function = target.partition(":")
        getattr(importlib.import_module(module), function)()


def _version() -> str:
    from .. import __version__

    return __version__


class Host:
    """The host's loop: one channel, its children and its helpers."""

    def __init__(self, channel: wire.HostChannel):
        self._channel = channel
        self._children: set[int] = set()
        self._helpers: dict[int, tuple[int, int]] = {}  # pid -> (call id, read end)
        self._parent_pid = 0
        self._pool_settings: PoolSettings | None = None
        self._wakeup_read, self._wakeup_write = -1, -1

    # --- start ---

    def open(self) -> bool:
        """Exchange versions; False if the parent speaks another protocol."""
        hello = {
            "protocol": list(wire.PROTOCOL),
            "sqlery": _version(),
            "python": platform.python_version(),
            "pid": os.getpid(),
        }
        self._channel.send(wire.HELLO, hello)
        kind, welcome = self._channel.receive()
        if kind != wire.WELCOME:
            raise wire.ProtocolError(f"{wire.name_of(kind)} before welcome")
        self._parent_pid = welcome["pid"]
        return welcome["protocol"][:1] == [wire.PROTOCOL[0]]

    def prepare(self, configure_logging: bool) -> bool:
        """Set the project up and send ``config``, or ``refuse`` and return False."""
        from ..core import worker_runner

        run_bootstrap()
        worker_runner.setup_project(create_schema=False)
        if configure_logging:
            from ..core.log_config import configure_logging as configure

            configure(f"sqlery_worker_{self._parent_pid}.log")
        from . import refusals

        queues = worker_runner.resolve_queues()
        reason = refusals.first(queues)
        if reason is not None:
            self._channel.send(wire.REFUSE, {"reason": reason})
            return False
        self.configure(queues)
        return True

    def configure(self, queues: list[str]) -> None:
        """Send ``config`` for the project that is set up, and get ready to fork."""
        from ..core.db_resilience import discard_connections
        from ..core.fork_safety import ForkSafeExecutor
        from ..core.pool import load_pool_settings
        from . import child  # noqa: F401  (imported once, before the forks)
        from .config import build

        self._pool_settings = load_pool_settings()
        config = build(queues)
        # Both import the standalone mode, also in a Django project, as the Python worker does at
        # its start. Before ``config``: after it the parent claims, and the first job would wait.
        discard_connections()  # a module may have queried at import: share no connection
        ForkSafeExecutor.auto_configure()
        self._channel.send(wire.CONFIG, config)
        gc.freeze()  # keep the collector from writing to (and unsharing) preloaded objects

    # --- loop ---

    def serve(self) -> None:
        """Answer the parent until it closes the channel."""
        self._wakeup_read, self._wakeup_write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        signal.set_wakeup_fd(self._wakeup_write, warn_on_full_buffer=False)
        signal.signal(signal.SIGCHLD, lambda signum, frame: None)
        poll = select.poll()
        poll.register(self._channel.fileno(), select.POLLIN)
        poll.register(self._wakeup_read, select.POLLIN)
        try:
            while True:
                while self._channel.pending():
                    self._handle(*self._channel.receive())
                ready = {fd for fd, _ in poll.poll()}
                if self._wakeup_read in ready:
                    self._drain_wakeups()
                self._reap()
                if self._channel.fileno() in ready:
                    self._channel.fill()
        except wire.ChannelClosed:
            return

    def _drain_wakeups(self) -> None:
        try:
            while os.read(self._wakeup_read, 512):
                pass
        except BlockingIOError:
            pass

    def _handle(self, kind: int, body: dict) -> None:
        if kind == wire.SPAWN:
            self._spawn(body["id"], body["kind"])
        elif kind == wire.KILL:
            if body["pid"] in self._children:  # not reaped, so the PID is still the child's
                try:
                    os.killpg(body["pid"], body["signal"])
                except (OSError, ValueError, OverflowError):
                    pass
        elif kind == wire.POLICY:
            self._channel.send(wire.POLICY_IS, {"id": body["id"], **policy(body["task_path"])})
        elif kind == wire.CALL:
            self._call(body)
        elif kind == wire.LOG:
            self._log(body)

    def _reap(self) -> None:
        for pid in [*self._children, *self._helpers]:
            try:
                reaped, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:  # somebody else in this process waited for it
                reaped, status = pid, 0
            if not reaped:
                continue
            code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1
            if pid in self._children:
                self._children.discard(pid)
                self._channel.send(wire.EXITED, {"pid": pid, "status": status, "code": code})
            else:
                self._finish_call(*self._helpers.pop(pid), code)

    # --- processes ---

    def _fork(self, run: Callable[[], int]) -> int:
        """Fork a process that runs ``run`` and exits with what it returns."""
        from ..core.fork_safety import ForkSafeExecutor

        pid = ForkSafeExecutor.auto_configure().fork()
        if pid:
            return pid
        # === CHILD ===
        code = 1
        try:
            signal.set_wakeup_fd(-1)
            for signum in (signal.SIGCHLD, signal.SIGTERM, signal.SIGINT, signal.SIGUSR1):
                signal.signal(signum, signal.SIG_DFL)
            os.close(self._wakeup_read)
            os.close(self._wakeup_write)
            self._channel.close()
            for _, read_end in self._helpers.values():
                os.close(read_end)
            code = run()
        except BaseException as e:  # a task's SystemExit too: leave, the parent sees a crash
            logger.debug(f"Process of the worker engine ends: {e!r}", exc_info=True)
        finally:
            os._exit(code)

    def _spawn(self, number: int, kind: str) -> None:
        read_end, write_end = self._channel.take_descriptors()

        def run() -> int:
            from .child import run_child

            channel = wire.Channel(read_end, write_end, wire.PARENT_TO_CHILD)
            return run_child(channel, kind, self._pool_settings)

        reply: dict = {"id": number}
        try:
            reply["pid"] = self._fork(run)
        except OSError as e:
            reply["error"] = str(e)
        finally:
            os.close(read_end)
            os.close(write_end)
        if "pid" in reply:
            self._children.add(reply["pid"])
            try:
                os.setpgid(reply["pid"], reply["pid"])
            except OSError:  # it has done so itself, or is gone
                pass
        self._channel.send(wire.SPAWNED, reply)

    def _call(self, body: dict) -> None:
        run = {"webhook": _send_webhook, "archive": _archive}.get(body["name"])
        if run is None:
            error = f"unknown call {body['name']!r}"
            self._channel.send(wire.RETURNED, {"id": body["id"], "error": error})
            return
        read_end, write_end = os.pipe()

        def helper() -> int:
            os.close(read_end)
            try:
                run(body)
            except Exception as e:
                text = str(e).encode("utf-8", "backslashreplace")[:_ERROR_BYTES]
                os.write(write_end, b"!" + text)
            return 0

        try:
            pid = self._fork(helper)
        except OSError as e:
            os.close(read_end)
            self._channel.send(wire.RETURNED, {"id": body["id"], "error": str(e)})
            return
        finally:
            os.close(write_end)
        self._helpers[pid] = (body["id"], read_end)

    def _finish_call(self, number: int, read_end: int, code: int) -> None:
        os.set_blocking(read_end, False)  # a process the call left behind may hold the other end
        try:
            data = os.read(read_end, _ERROR_BYTES + 1)
        except BlockingIOError:
            data = b""
        os.close(read_end)
        error = data[1:].decode("utf-8", "replace") if data else None
        if error is None and code:
            error = f"helper process exited with status {code}"
        self._channel.send(wire.RETURNED, {"id": number, "error": error})

    # --- logs ---

    def _log(self, body: dict) -> None:
        target = logging.getLogger(body["logger"])
        if not target.isEnabledFor(body["level"]):
            return
        record = target.makeRecord(
            target.name, body["level"], "(sqlery engine)", 0, body["message"], (), None
        )
        record.created = body["time"]
        record.msecs = int((body["time"] - int(body["time"])) * 1000) + 0.0
        record.process = self._parent_pid
        record.exc_text = body.get("exc")
        try:
            target.handle(record)
        except Exception:  # a filter or a handler of the project
            logging.lastResort.handle(record)


def policy(task_path: str) -> dict:
    """What the parent must know about a task that it cannot import itself."""
    from ..core.liveness import resolve_crash_policy
    from ..core.retry import _global_jitter, get_retry_policy
    from ..core.utils import import_task

    try:
        acks_late, reject, cap = resolve_crash_policy(task_path)
    except Exception:  # the task's own declaration is unusable
        acks_late, reject, cap = resolve_crash_policy()
    try:
        declared = get_retry_policy(import_task(task_path))
    except Exception:
        declared = get_retry_policy(None)
    return {
        "acks_late": acks_late,
        "reject_on_worker_lost": reject,
        "max_crash_requeues": cap,
        "may_retry": declared.autoretry_for is None,
        "backoff_max": declared.backoff_max or None,
        "jitter": bool(declared.jitter) and not _global_jitter(),
    }


def _send_webhook(body: dict) -> None:
    from ..core.db_resilience import configure_connection_resilience
    from ..django_sqlery.models import QueuedJob
    from ..django_sqlery.webhooks import send_webhook_with_retry

    configure_connection_resilience()
    job = QueuedJob.objects.filter(id=body["job_id"]).first()
    if job is not None:
        send_webhook_with_retry(job, event=body["event"])


def _archive(body: dict) -> None:
    from ..compat import get_backend, get_config
    from ..core.maintenance import _raw_cursor

    hook = get_config("SQLERY_PARTITION_ARCHIVE_HOOK", None)
    with _raw_cursor(get_backend()) as cursor:
        hook(cursor, body["partition"])


def ignore_signals() -> None:
    """Only the parent decides what the worker's signals mean."""
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1):
        signal.signal(signum, signal.SIG_IGN)


def run_forked(fd: int, queues: list[str], worker: int, given: dict[str, str]) -> None:
    """Be the host in a fork of the launcher. Returns when the worker has stopped cleanly.

    Args:
        fd: This end of the channel.
        queues: The queues to serve.
        worker: The launcher's PID, which the engine takes over.
        given: What the start point was told by its arguments, as variables.
    """
    code = 1
    witness = Witness(worker)
    try:
        host = Host(wire.HostChannel(fd))
        if not host.open():
            code = EXIT_REFUSED
        else:
            with launch.given_variables(given):
                host.configure(queues)
            host.serve()
            if not witness.report():
                return  # to the start point: exit handlers of the project run as today
            code = 0
    except wire.ChannelClosed:  # before the engine started: the launcher goes on in Python
        witness.report(was_started=False)  # or the engine has died at once
        code = 0
    except wire.ProtocolError as e:
        logger.error(f"The worker engine broke the protocol: {e}")
    except BaseException:
        logger.exception("The Python host of the worker engine failed")
    os._exit(code)  # the worker did not stop by itself, so nothing of the project's runs


def _is_ending(worker: int) -> bool:
    """Whether the worker's end closed the channel, and not a clean stop that waits for us.

    A process that ends closes its files before its children get another parent, so ``getppid``
    alone would be a race; the kernel marks it first (``PF_EXITING``).
    """
    if os.getppid() != worker:
        return True
    try:
        with open(f"/proc/{worker}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
    except OSError:
        return True
    return fields[0] in "ZX" or bool(int(fields[6]) & 0x4)


class Witness:
    """Sees how the engine's process ends (#97): its host is the only one that is always there."""

    GET_INFO = 0xC040FF0B  # PIDFD_GET_INFO with the first, 64 bytes long, struct pidfd_info
    INFO_EXIT = 1 << 3

    def __init__(self, worker: int):
        self._worker = worker
        try:
            self._pidfd = os.pidfd_open(worker)
        except OSError:
            self._pidfd = -1

    def _status(self) -> int | None:
        """The exit status, negative for a signal; None when not seen.

        The kernel sets it before the process closes its files, so whoever sees a channel close
        can read it in /proc until the process is reaped, and from Linux 6.15 on through the
        pidfd afterwards. 0 is what a field that may not be read shows as well.
        """
        status = 0
        try:
            with open(f"/proc/{self._worker}/stat") as f:
                status = int(f.read().rsplit(")", 1)[1].split()[49])
        except (OSError, IndexError):
            try:
                info = fcntl.ioctl(self._pidfd, self.GET_INFO, struct.pack("Q56x", self.INFO_EXIT))
                if struct.unpack_from("Q", info)[0] & self.INFO_EXIT:
                    status = struct.unpack_from("i", info, 60)[0]
            except (OSError, ValueError):
                pass
        if not status:
            return None
        return -(status & 0x7F) if status & 0x7F else status >> 8

    def report(self, was_started: bool = True) -> bool:
        """Tell the alarms, if the engine has ended.

        Args:
            was_started: The engine has spoken. Before that it has no signal handlers, so when
                the status is not seen, the end may as well have been a stop.

        Returns:
            Whether it died, and did not stop cleanly.
        """
        status = self._status()  # first: its parent may reap it any moment
        ending = _is_ending(self._worker)
        if ending or was_started:
            from ..core.engine_watch import note_end_from_host

            note_end_from_host(self._worker, ending, status, was_started)
            launch._discard_connections()
        return ending


def main() -> int:
    """Run a fresh host; the exit code."""
    ignore_signals()
    fd = int(os.environ.pop(FDS_ENV).split(",")[0])
    path = os.environ.pop(launch.SYS_PATH_ENV, None)
    os.environ.pop(launch.HOST_ENV, None)
    configure_logging = os.environ.pop(launch.LOGGING_ENV, "0") == "1"
    os.environ.pop(launch.HOST_ARGV_ENV, None)
    if path:
        sys.path[:] = json.loads(path)
    host = Host(wire.HostChannel(fd))
    try:
        if not host.open() or not host.prepare(configure_logging):
            return EXIT_REFUSED
        witness = Witness(host._parent_pid)
        host.serve()
        witness.report()
    except wire.ChannelClosed:
        pass
    except wire.ProtocolError as e:
        logger.error(f"The worker engine broke the protocol: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
