"""Selects the worker engine: ``WORKER_ENGINE`` / ``SQLERY_WORKER_ENGINE``, default ``python``.

Every place that starts a worker process calls :func:`run_native_engine` just before it would
run the Python worker. With ``native`` it replaces the process by the engine's binary, or logs
why it cannot and returns, and the Python worker runs as always.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger("sqlery.native")

ENGINE_PYTHON = "python"
ENGINE_NATIVE = "native"
ENGINE_ENV = "SQLERY_WORKER_ENGINE"
BINARY_ENV = "SQLERY_ENGINE_BINARY"
BOOTSTRAP_ENV = "SQLERY_WORKER_BOOTSTRAP"
HOST_ARGV_ENV = "SQLERY_ENGINE_HOST_ARGV"
SYS_PATH_ENV = "SQLERY_ENGINE_SYS_PATH"
LOGGING_ENV = "SQLERY_ENGINE_LOGGING"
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
    }
)

_decided = False  # whether this process has already said which engine it uses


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
    expected = StandaloneConfig()._config | {"DATABASE_URL": url}
    defaults = inspect.signature(compat.initialize).parameters
    for name in ("pool_size", "max_overflow", "pool_timeout", "pool_recycle"):
        expected[name.upper()] = defaults[name].default
    for key, value in active._config.items():
        if key not in _SET_BY_START and (key not in expected or expected[key] != value):
            return (
                f"{key} is set in code; run the worker as python -m sqlery.native --bootstrap "
                f"package.module:function so that the engine's processes can set it too"
            )
    return None


def _why_python(queues: list[str], max_jobs: int, environment: dict[str, str]) -> str | None:
    """The first reason to keep the Python worker."""
    if max_jobs:
        return "max_jobs"
    from ..compat import is_django_mode
    from . import refusals

    try:
        if not is_django_mode() and (reason := _not_reproducible(environment)):
            return reason
        return refusals.first(queues)
    except Exception as e:  # whatever a reader stumbles over, the Python worker judges it
        return f"checking the project failed ({type(e).__name__}: {e})"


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
        configured_logging: Whether this start point set up sqlery's own log file, which the
            host must then do as well.
        max_jobs: The Python worker's ``max_jobs``; the native engine has none.
        environment: Variables that say what the start point was told by its arguments.

    Returns:
        Why the Python worker must run, or None when it was not asked for anything else. Does
        not return when the native engine starts.
    """
    global _decided
    _decided = True
    if engine_name() != ENGINE_NATIVE:
        return None
    path, reason = _binary()
    env = {**os.environ, **(environment or {})}
    reason = reason or _why_python(queues, max_jobs, env)
    if reason is None:
        from ..core.db_resilience import discard_connections

        discard_connections()
        logger.info(f"Worker engine: native, {path}")
        for handler in (*logging.getLogger().handlers, sys.stdout, sys.stderr):
            handler.flush()
        try:
            os.execve(path, [path], _engine_environment(env, queues, configured_logging))
        except OSError as e:
            reason = f"{path} cannot be started: {e}"
    logger.warning(f"Worker engine: python, because the native engine cannot run here: {reason}")
    return reason


def note_direct_start() -> None:
    """``WorkerProcess.run`` called by the user's own code: say that this stays in Python."""
    global _decided
    if _decided:
        return
    _decided = True
    try:
        native = engine_name() == ENGINE_NATIVE
    except Exception:
        return
    if native:
        logger.warning(
            "Worker engine: python, because the native engine cannot run here: this worker is "
            "started from code in a process that has other work; use a worker command"
        )
