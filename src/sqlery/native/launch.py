"""Selects the worker engine: ``WORKER_ENGINE`` / ``SQLERY_WORKER_ENGINE``, default ``python``.

Every place that starts a worker process calls :func:`run_native_engine` just before it would
run the Python worker. With ``native`` the process forks: the fork, which has the project
imported already, becomes the engine's Python host, and the process itself is replaced by the
engine's binary and so keeps its PID. If the engine cannot run, the function logs why and
returns, and the Python worker runs as always.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

logger = logging.getLogger("sqlery.native")

ENGINE_PYTHON = "python"
ENGINE_NATIVE = "native"
ENGINE_ENV = "SQLERY_WORKER_ENGINE"
BINARY_ENV = "SQLERY_ENGINE_BINARY"
BOOTSTRAP_ENV = "SQLERY_WORKER_BOOTSTRAP"
HOST_ENV = "SQLERY_ENGINE_HOST"
HOST_ARGV_ENV = "SQLERY_ENGINE_HOST_ARGV"
SYS_PATH_ENV = "SQLERY_ENGINE_SYS_PATH"
LOGGING_ENV = "SQLERY_ENGINE_LOGGING"
HOST_STOP_SECONDS = 2.0
PACKAGED_BINARY = Path(__file__).parent / "bin" / "sqlery-engine"

#: Standalone keys that do not matter: passed on by the launcher, or read only by the daemon.
_SET_BY_START = frozenset(
    {
        "WORKER_QUEUES",
        "ENABLE_DAEMON",
        "DAEMON_CHECK_INTERVAL",
        "MAX_WORKERS_PER_NODE",
        "WORKER_ENGINE",
        "WORKER_START_METHOD",
        "WORKER_PRELOAD_MODULES",
        "NATIVE_ENGINE_CRASH_LIMIT",
        "NATIVE_ENGINE_CRASH_WINDOW_HOURS",
    }
)

#: What :func:`run_native_engine` returns in the host when the engine is done with it: the start
#: point returns too, and the process ends as the Python worker's does.
HOST_DONE = "the host has ended"

#: Signals whose handlers do not tell a project's code: the worker sets its own for the first
#: three, faulthandler (which only prints) uses the next, and glibc keeps the last two.
_HANDLED_ANYWAY = {signal.SIGINT, signal.SIGTERM, signal.SIGUSR1} | (
    {signal.SIGSEGV, signal.SIGFPE, signal.SIGABRT, signal.SIGBUS, signal.SIGILL} | {32, 33}
)

#: How long a start waits for the database, which has to know about it.
RECORD_SECONDS = 10.0

_decided = False  # whether this process has already said which engine it uses
_unrecorded: tuple | None = None  # a start in Python that the database does not know yet


def engine_name() -> str:
    """The configured engine; an unknown name gives ``python`` with a warning."""
    from ..compat import get_config

    raw = os.environ.get(ENGINE_ENV, "").strip() or get_config("WORKER_ENGINE", ENGINE_PYTHON)
    name = str(raw or ENGINE_PYTHON).strip().lower()
    if name not in (ENGINE_PYTHON, ENGINE_NATIVE):
        logger.warning(f"Unknown WORKER_ENGINE {raw!r}; using {ENGINE_PYTHON!r}")
        return ENGINE_PYTHON
    return name


def _binary() -> tuple[str | None, str | None]:
    """The binary's path, or why there is none."""
    given = os.environ.get(BINARY_ENV, "").strip()
    path = os.path.abspath(given) if given else str(PACKAGED_BINARY)
    if not os.path.isfile(path):
        return None, f"there is no engine binary at {path}"
    if not os.access(path, os.X_OK):
        return None, f"{path} is not executable"
    return path, None


def _not_reproducible(environment: dict[str, str]) -> str | None:
    """Standalone: configuration made in code, which a fresh host process would not have."""
    from .. import compat
    from ..fastapi_sqlery.config import StandaloneConfig

    url = environment.get("SQLERY_DATABASE_URL")
    if not url:
        return "the database URL is not given by SQLERY_DATABASE_URL"
    compat.get_config("DATABASE_URL")  # creates the instance
    active = compat._config
    if type(active) is not StandaloneConfig:
        return f"a custom configuration class, {type(active).__qualname__}"
    if os.environ.get(BOOTSTRAP_ENV):
        return None  # the host runs the same function
    # What initialize(url, enable_daemon=False) leaves behind in the host.
    # Old: and the defaults of initialize() for the pool options, which it set itself before #85.
    expected = StandaloneConfig()._config | {"DATABASE_URL": url}
    for key, value in active._config.items():
        if key not in _SET_BY_START and (key not in expected or expected[key] != value):
            return (
                f"{key} is set in code; run the worker as python -m sqlery.native --bootstrap "
                f"package.module:function so that the engine's processes can set it too"
            )
    return None


def _why_python(queues: list[str], max_jobs: int, given: dict[str, str]) -> str | None:
    """The first reason to keep the Python worker."""
    if max_jobs:
        return "max_jobs"
    from ..compat import is_django_mode
    from . import refusals

    try:
        for reason in _process():
            return reason
        if not is_django_mode() and (reason := _not_reproducible({**os.environ, **given})):
            return reason
        with given_variables(given):
            return refusals.first(queues)
    except Exception as e:  # whatever a reader stumbles over, the Python worker judges it
        return f"checking the project failed ({type(e).__name__}: {e})"


def _process() -> Iterator[str]:
    """What the project's import left in this process that does not survive the split."""
    threads = [t.name for t in threading.enumerate() if t is not threading.current_thread()]
    if threads or threading.current_thread() is not threading.main_thread():
        yield f"a thread is running ({', '.join(threads) or 'not the main one'})"
    multiprocessing = sys.modules.get("multiprocessing")
    if multiprocessing is not None and (started := multiprocessing.active_children()):
        yield f"the project has started a process ({started[0].name})"
    with open("/proc/self/status") as f:
        caught = int(next(line for line in f if line.startswith("SigCgt:")).split()[1], 16)
    for number in range(1, 65):
        if caught >> (number - 1) & 1 and number not in _HANDLED_ANYWAY:
            yield f"the project handles the signal {_signal_name(number)}"
    if any(signal.getitimer(t)[0] for t in (signal.ITIMER_REAL, signal.ITIMER_VIRTUAL)):
        yield "a timer is running (alarm or setitimer)"


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return str(number)


def _engine_environment(
    environment: dict[str, str], queues: list[str], configured_logging: bool
) -> dict[str, str]:
    from ..core.worker_pool import WORKER_QUEUES_ENV

    flags = subprocess._args_from_interpreter_flags()
    return {
        **environment,
        WORKER_QUEUES_ENV: json.dumps(list(queues)),
        HOST_ARGV_ENV: json.dumps([sys.executable, *flags, "-m", "sqlery.native.host"]),
        SYS_PATH_ENV: json.dumps([p for p in sys.path if isinstance(p, str)]),
        LOGGING_ENV: "1" if configured_logging else "0",
    }


def _become_engine(
    path: str, queues: list[str], configured_logging: bool, given: dict[str, str]
) -> str:
    """Fork the host and replace this process by the engine.

    Returns:
        :data:`HOST_DONE` in the host, later; otherwise why the engine did not start, with the
        host gone and this process as it was.
    """
    _discard_connections()
    for handler in (*logging.getLogger().handlers, sys.stdout, sys.stderr):
        if handler is not None:
            handler.flush()
    environment = _engine_environment({**os.environ, **given}, queues, configured_logging)
    ours, theirs = socket.socketpair()  # both close on exec
    worker = os.getpid()
    # A signal for the worker's process group must not end the host before it ignores signals.
    before = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
    try:
        pid = os.fork()
    except OSError as e:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)
        ours.close()
        theirs.close()
        return f"the host cannot be started: {e}"
    if pid == 0:
        from . import host

        host.ignore_signals()
        signal.pthread_sigmask(signal.SIG_SETMASK, before)
        ours.close()
        host.run_forked(theirs.detach(), queues, worker, given)
        return HOST_DONE
    theirs.close()
    try:
        if len(os.listdir("/proc/self/task")) > 1:
            # A library that is ready for forks (OpenBLAS) has stopped its threads by now.
            return "a thread that Python does not know is running"
        os.set_inheritable(ours.fileno(), True)
        environment[HOST_ENV] = f"{ours.fileno()},{pid}"
        signal.pthread_sigmask(signal.SIG_SETMASK, before)
        os.execve(path, [path], environment)
    except OSError as e:
        return f"{path} cannot be started: {e}"
    finally:  # only without the engine
        signal.pthread_sigmask(signal.SIG_SETMASK, before)
        ours.close()
        _wait_for_host(pid)


def _discard_connections() -> None:
    """Close every connection, idle or not: neither process may inherit a session.

    ``discard_connections`` and ``ForkSafeExecutor`` import the standalone mode (FastAPI,
    SQLAlchemy) to look for its engine. In a Django project the host
    does that before it sends ``config``, while the engine starts.
    """
    if "sqlery.fastapi_sqlery.database" in sys.modules:
        from ..core.db_resilience import discard_connections

        discard_connections()
        return
    from django.db import connections

    for connection in connections.all(initialized_only=True):
        try:
            connection.close()
        except Exception:
            connection.connection = None


def _wait_for_host(pid: int) -> None:
    """The host ends when its channel does; a stuck one is killed."""
    deadline = time.monotonic() + HOST_STOP_SECONDS
    while time.monotonic() < deadline:
        if os.waitpid(pid, os.WNOHANG)[0]:
            return
        time.sleep(0.005)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)


def run_native_engine(
    queues: list[str],
    *,
    configured_logging: bool,
    max_jobs: int = 0,
    environment: dict[str, str] | None = None,
) -> str | None:
    """Become the native engine if it is configured and can run this project.

    Args:
        queues: The queues to serve.
        configured_logging: Whether this start point set up sqlery's own log file, which a
            host that is started afresh must then do as well.
        max_jobs: The Python worker's ``max_jobs``; the native engine has none.
        environment: Variables that say what the start point was told by its arguments.

    Returns:
        None when the native engine was not asked for, :data:`HOST_DONE` when this process has
        served as the engine's host and must now end, or why the Python worker must run.
    """
    global _decided
    _decided = True
    if engine_name() != ENGINE_NATIVE:
        return None
    given = environment or {}
    path, reason = _binary()
    reason = reason or _why_python(queues, max_jobs, given)
    reason, run_id = _record_start(path, queues, reason)
    if reason is None:
        logger.info(f"Worker engine: native, {path}")
        reason = _become_engine(path, queues, configured_logging, given)
        if reason is HOST_DONE:
            return reason
        _record_failed_start(run_id, reason)
    logger.warning(f"Worker engine: python, because the native engine cannot run here: {reason}")
    return reason


def engine_version(path: str) -> str:
    """Names the binary: a fixed engine has another name, so the switch lets it start (#97)."""
    from .. import __version__

    with open(path, "rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()[:12]
    return f"{__version__ if path == str(PACKAGED_BINARY) else 'custom'} ({digest})"


def _record_start(
    path: str | None, queues: list[str], reason: str | None
) -> tuple[str | None, int | None]:
    """Write the start down for the alarms, and ask whether the engine is switched off here.

    Returns:
        Why the Python worker must run, or None, and the id of the record. Without an answer
        of the database it is the Python worker, which is known to work: the native engine never
        runs without its crashes being counted.
    """
    global _unrecorded
    end = time.monotonic() + (RECORD_SECONDS if reason is None else 0)
    while True:
        try:
            version = engine_version(path) if path else ""
            # Old: may_start() and add_start() here, which left libSQL's threads in this process.
            ask = functools.partial(_ask, queues, version, reason, os.getpid())
            answer, run_id, error = _apart(ask) if _threads_stay() else ask()
        except Exception as e:
            error = type(e).__name__
        if not error:
            reason = answer
            break
        if time.monotonic() >= end:
            reason = reason or f"the database did not say whether the engine may run ({error})"
            _unrecorded = (queues, reason)
            return reason, None
        time.sleep(0.5)
    if reason is not None:
        _raise_alarm()
    return reason, run_id


def _ask(
    queues: list[str], version: str, reason: str | None, pid: int
) -> tuple[str | None, int | None, str]:
    """The reason, the id of the record, and the name of the error if the database gave none."""
    from ..core import engine_watch

    try:
        with engine_watch.time_limit(5.0):
            if reason is None and not engine_watch.may_start(version, pid):
                reason = engine_watch.SWITCH_REASON
            return reason, engine_watch.add_start(queues, version, reason, pid), ""
    except Exception as e:
        return reason, None, type(e).__name__


def _threads_stay() -> bool:
    """libSQL's driver starts threads with its first connection and never ends them, and a
    process with such threads cannot become the engine. If there are some already, it cannot
    anyway."""
    from ..compat import is_django_mode
    from .driver_errors import LIBSQL

    if not is_django_mode() or len(os.listdir("/proc/self/task")) > 1:
        return False
    from django.db import connections

    return any(s.get("ENGINE") == LIBSQL for s in connections.settings.values())


def _apart(ask: Callable[[], tuple]) -> tuple:
    """``ask()`` in a process of its own, which ends with its answer."""
    answer, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.write(write_end, json.dumps(ask()).encode())
        finally:
            os._exit(0)
    os.close(write_end)
    with open(answer, "rb") as f:
        text = f.read()
    os.waitpid(pid, 0)
    return tuple(json.loads(text)) if text else (None, None, "the process that asked it ended")


def _raise_alarm() -> None:
    """Open the alarm of a start in Python now: there may be no daemon to do it."""
    from ..core import engine_watch

    try:
        with engine_watch.time_limit(5.0):
            engine_watch.Watch().look(only_events=True)
    except Exception as e:
        logger.warning(f"Could not raise the alarm of this start: {type(e).__name__}")


def _record_failed_start(run_id: int | None, reason: str) -> None:
    from ..core import engine_watch

    if run_id is None:
        return
    try:
        engine_watch.stay_in_python(run_id, reason)
    except Exception as e:
        logger.warning(f"Could not record why the engine did not start: {type(e).__name__}")
        return
    _raise_alarm()


@contextmanager
def given_variables(given: dict[str, str]) -> Iterator[None]:
    """The start point's arguments as variables, for sqlery's readers and not for user code."""
    before = {name: os.environ.get(name) for name in given}
    os.environ.update(given)
    try:
        yield
    finally:
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def note_direct_start(queues: list[str] | None = None) -> None:
    """``WorkerProcess.run`` called by the user's own code: say that this stays in Python."""
    global _decided, _unrecorded
    if _decided:
        if _unrecorded is not None:
            (queues, reason), _unrecorded = _unrecorded, None
            _record_start(None, queues, reason)
            _unrecorded = None  # one more try, not one per run
        return
    _decided = True
    try:
        native = engine_name() == ENGINE_NATIVE
    except Exception:
        return
    if native:
        reason = "this worker is started from code in a process that has other work"
        logger.warning(
            f"Worker engine: python, because the native engine cannot run here: {reason}; "
            f"use a worker command"
        )
        _record_start(None, queues or [], reason)
        _unrecorded = None
