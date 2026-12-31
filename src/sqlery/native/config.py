"""The ``config`` frame: every setting as today's reader gets it (PROTOCOL.md, section 6).

:func:`build` reads a project that is already set up and opens no database connection. It
raises :class:`Unsupported` for a value or an option the native engine cannot honor.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import os
import socket
import unicodedata
import zoneinfo
from pathlib import Path
from typing import Any, Callable

from ..compat import get_config, is_django_mode

ENGINES = {
    "django.db.backends.postgresql": "postgresql",
    "django.db.backends.sqlite3": "sqlite",
    "sqlery.django_sqlery.libsql_backend": "libsql",
}
#: Loggers of code that the native parent replaces.
PARENT_LOGGERS = (
    "sqlery",
    "sqlery.native",
    "sqlery.core.claiming",
    "sqlery.core.cleanup",
    "sqlery.core.daemon",
    "sqlery.core.db_resilience",
    "sqlery.core.fork_safety",
    "sqlery.core.history",
    "sqlery.core.liveness",
    "sqlery.core.maintenance",
    "sqlery.core.partitioning",
    "sqlery.core.pg_notify",
    "sqlery.core.pool",
    "sqlery.core.registry",
    "sqlery.core.rotation",
    "sqlery.core.scheduler",
    "sqlery.core.security",
    "sqlery.core.worker",
    "sqlery.core.worker_pool",
    "sqlery.django_sqlery.backend",
    "sqlery.django_sqlery.history",
    "sqlery.django_sqlery.models",
    "sqlery.django_sqlery.ready",
    "sqlery.django_sqlery.registries",
    "sqlery.fastapi_sqlery.backend",
    "sqlery.fastapi_sqlery.database",
)
_LEVEL_DISABLED = 1000


class Unsupported(Exception):
    """The project uses something only the Python worker does; the text says what."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _get_setting(name: str, default: Any) -> Any:
    if is_django_mode():
        from ..django_sqlery.settings import get_setting

        return get_setting(name, default)
    return get_config(name, default)


def _bad(name: str, value: Any, wanted: str) -> Unsupported:
    return Unsupported(f"setting {name} is {type(value).__name__} {value!r}, not {wanted}")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _number(name: str, default: float, get: Callable = get_config) -> float:
    """A number that today's reader uses as it is."""
    value = get(name, default)
    if not _is_number(value):
        raise _bad(name, value, "a number")
    return value


def _number_or_none(name: str, default: float | None, get: Callable = get_config):
    return None if get(name, default) is None else _number(name, default, get)


def _seconds(name: str, default: float, *, none_is_off: bool = False) -> float:
    """``float(get_config(..))``, and the default for what is not a number, None included.

    With ``none_is_off``, None and "" are 0.
    """
    value = get_config(name, default)
    try:
        number = float(value or 0) if none_is_off else float(value)
    except (TypeError, ValueError):
        number = float(default)
    if not math.isfinite(number):
        raise _bad(name, value, "a finite number")
    return number


def _text(name: str, default: str) -> str:
    value = get_config(name, default)
    if not isinstance(value, str):
        raise _bad(name, value, "a string")
    return value


def _integer(name: str, default: int) -> int:
    value = get_config(name, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise _bad(name, value, "an integer")
    return value


def _names(name: str) -> list[str] | None:
    value = get_config(name, None)
    if not value:
        return None
    if not isinstance(value, (list, tuple, set, frozenset)) or not all(
        isinstance(item, str) for item in value
    ):
        raise _bad(name, value, "a list of strings")
    return list(value)


def _limits(name: str, kind: type) -> list[list]:
    value = get_config(name, {})
    if not isinstance(value, dict):  # as claiming._config_limits
        return []
    for tag, limit in value.items():
        if not isinstance(tag, str) or not isinstance(limit, kind) or isinstance(limit, bool):
            raise _bad(name, value, f"a dict of str to {kind.__name__}")
    return [[tag, limit] for tag, limit in value.items()]


def _jitter() -> float:
    key = "SCHEDULER_JITTER_SECONDS" if is_django_mode() else "scheduler_jitter_seconds"
    return _seconds(key, 0, none_is_off=True)


def settings(queues: list[str]) -> dict[str, Any]:
    """The ``settings`` object. The table in PROTOCOL.md has exactly these keys."""
    from ..core.db_resilience import reconnect_backoff_settings
    from ..core.pool import load_pool_settings
    from ..core.rotation import config_from_getter

    pool = load_pool_settings()
    rotation = config_from_getter(get_config)
    backoff_base, backoff_max = reconnect_backoff_settings()
    hook = get_config("SQLERY_PARTITION_ARCHIVE_HOOK", None)
    return {
        "QUEUES": queues,
        "WORKER_POLL_INTERVAL": _number("WORKER_POLL_INTERVAL", 5),
        "WORKER_HEARTBEAT_INTERVAL": _number("WORKER_HEARTBEAT_INTERVAL", 5),
        "WORKER_ALIVE_TIMEOUT": _number("WORKER_ALIVE_TIMEOUT", 30),
        "WORKER_ALIVE_TIMEOUT_SWEEP": _number("WORKER_ALIVE_TIMEOUT", 30, _get_setting),
        "WORKER_POOL": pool.pool,
        "WORKER_MAX_TASKS_PER_CHILD": pool.max_tasks_per_child,
        "WORKER_MAX_MEMORY_PER_CHILD": pool.max_memory_per_child,
        "WORKER_DB_REUSE_MAX": pool.db_reuse_max,
        "DEFAULT_TIMEOUT_SECONDS": _number_or_none("DEFAULT_TIMEOUT_SECONDS", 600),
        "DEFAULT_TIMEOUT_SECONDS_LOCK": _number_or_none(
            "DEFAULT_TIMEOUT_SECONDS", 600, _get_setting
        ),
        "REVOKE_POLL_INTERVAL": _seconds("REVOKE_POLL_INTERVAL", 2.0, none_is_off=True),
        "RETRY_BACKOFF_MAX": _number_or_none("RETRY_BACKOFF_MAX", None),
        "RETRY_JITTER": bool(get_config("RETRY_JITTER", False)),
        "RETRY_RECOVERY_INTERVAL": _seconds("RETRY_RECOVERY_INTERVAL", 30, none_is_off=True),
        "ALLOWED_TASK_MODULES": _names("ALLOWED_TASK_MODULES"),
        "TAG_CONCURRENCY_LIMITS": _limits("TAG_CONCURRENCY_LIMITS", int),
        "TAG_RATE_LIMITS": _limits("TAG_RATE_LIMITS", str),
        "ENABLE_REGISTRIES": is_django_mode() and bool(_get_setting("ENABLE_REGISTRIES", True)),
        "SQLERY_PG_NOTIFY": bool(get_config("SQLERY_PG_NOTIFY", False)),
        "SQLERY_PG_NOTIFY_ENQUEUE": bool(_get_setting("SQLERY_PG_NOTIFY", False)),
        "SCHEDULER_RECHECK_INTERVAL": max(_seconds("SCHEDULER_RECHECK_INTERVAL", 10), 0.0),
        "SCHEDULER_JITTER_SECONDS": _jitter(),
        "READY_QUEUE_SWEEP_INTERVAL": _seconds("READY_QUEUE_SWEEP_INTERVAL", 60),
        "READY_QUEUE_SWEEP_TIMEOUT": _seconds("READY_QUEUE_SWEEP_TIMEOUT", 10),
        "READY_ROTATION_ENABLED": bool(rotation.enabled),
        "READY_ROTATION_INTERVAL": rotation.interval,
        "READY_ROTATION_DRAIN_BATCH": rotation.drain_batch,
        "HISTORY_SETTLE_GRACE_SECONDS": max(_seconds("HISTORY_SETTLE_GRACE_SECONDS", 60), 0.0),
        "PARTITION_MAINTENANCE_ENABLED": bool(get_config("PARTITION_MAINTENANCE_ENABLED", True)),
        "PARTITION_MAINTENANCE_INTERVAL_MINUTES": _number(
            "PARTITION_MAINTENANCE_INTERVAL_MINUTES", 5
        ),
        "SQLERY_PARTITION_INTERVAL": _text("SQLERY_PARTITION_INTERVAL", "1 day"),
        "SQLERY_PARTITION_PREMAKE": _integer("SQLERY_PARTITION_PREMAKE", 7),
        "SQLERY_PARTITION_RETENTION": _text("SQLERY_PARTITION_RETENTION", "30 days"),
        "SQLERY_LIVE_PARTITION_INTERVAL": _text("SQLERY_LIVE_PARTITION_INTERVAL", "1 hour"),
        "SQLERY_LIVE_PARTITION_GRACE": _text("SQLERY_LIVE_PARTITION_GRACE", "1 hour"),
        "SQLERY_PARTITION_ARCHIVE_HOOK": None if hook is None else {"$python": True},
        "SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS": _number(
            "SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS", 1, _get_setting
        ),
        "DB_RECONNECT_BACKOFF_BASE": backoff_base,
        "DB_RECONNECT_BACKOFF_MAX": backoff_max,
        "UNICODE": int(unicodedata.unidata_version.split(".")[0]),
    }


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


def _conninfo(params: dict[str, Any]) -> str:
    try:
        from psycopg import ProgrammingError
        from psycopg.conninfo import make_conninfo
    except ImportError:
        raise Unsupported("psycopg 3 is not installed") from None
    for key, value in params.items():
        if value is not None and not isinstance(value, (str, int)):
            raise Unsupported(f"connection option {key} is a {type(value).__name__}")
    try:
        return make_conninfo(**params)
    except ProgrammingError:  # its text may quote the password
        raise Unsupported("libpq does not accept the connection options") from None


def _pg_setup() -> list[str]:
    from ..core.db_resilience import _pg_session_settings

    guards = _pg_session_settings(get_config, for_job_child=False)
    return [f"SET {guc} = '{ms}'" for guc, ms in guards.items()]


def _database(engine: str, **fields: Any) -> dict[str, Any]:
    empty = {
        "conninfo": None,
        "listen_conninfo": None,
        "path": None,
        "uri": False,
        "busy_ms": 5000,
        "setup": [],
        "transaction_mode": None,
        "session_zone": None,
    }
    return {"engine": engine, **empty, **fields}


def _file(name: Any) -> dict[str, Any]:
    path = os.fspath(name)
    if not isinstance(path, str):
        raise Unsupported("the database path is not text")
    uri = path.startswith("file:")
    if ":memory:" in path or "mode=memory" in path or not path:
        raise Unsupported("the database is in memory, so it exists in one process only")
    return {"path": path if uri else os.path.abspath(path), "uri": uri}


def _milliseconds(timeout: Any) -> int:
    if not _is_number(timeout):
        raise Unsupported(f"connection option timeout is {timeout!r}")
    return int(timeout * 1000)


def _django_database() -> dict[str, Any]:
    from django.db import DEFAULT_DB_ALIAS, connections

    connection = connections[DEFAULT_DB_ALIAS]
    options = connection.settings_dict.get("OPTIONS") or {}
    engine = ENGINES.get(connection.settings_dict["ENGINE"])
    if engine is None:
        raise Unsupported(f"database engine {connection.settings_dict['ENGINE']}")
    if engine == "postgresql":
        for option in ("pool", "assume_role", "isolation_level", "server_side_binding"):
            if options.get(option):
                raise Unsupported(f"database option {option}")
        params = connection.get_connection_params()
        for python_only in ("cursor_factory", "context", "prepare_threshold"):
            params.pop(python_only, None)
        return _database(
            engine,
            conninfo=_conninfo(params),
            listen_conninfo=_django_listen_conninfo(connection.settings_dict),
            setup=_pg_setup(),
            session_zone=connection.timezone_name,
        )
    known = {"timeout", "init_command", "transaction_mode", "uri", "check_same_thread"}
    unknown = sorted(set(options) - known)
    if unknown:
        raise Unsupported(f"database option {unknown[0]}")
    params = connection.get_connection_params()
    setup = ["PRAGMA foreign_keys = ON"]
    if engine == "sqlite":
        setup.append("PRAGMA legacy_alter_table = OFF")
    setup += [part.strip() for part in getattr(connection, "init_commands", ()) if part.strip()]
    if _get_setting("SQLITE_WAL_MODE", True):
        setup.append("PRAGMA journal_mode=WAL")
    busy_ms = _get_setting("SQLITE_BUSY_TIMEOUT_MS", 5000)
    if busy_ms:
        setup.append(f"PRAGMA busy_timeout={int(busy_ms)}")
    return _database(
        engine,
        **_file(params["database"]),
        busy_ms=_milliseconds(params.get("timeout", 5.0)),
        setup=setup,
        transaction_mode=getattr(connection, "transaction_mode", None),
    )


def _django_listen_conninfo(settings_dict: dict) -> str | None:
    if not get_config("SQLERY_PG_NOTIFY", False):
        return None
    # B11: without OPTIONS, as WorkerProcess._open_listen_conn.
    return _conninfo(
        {
            "dbname": settings_dict.get("NAME", ""),
            "host": settings_dict.get("HOST", "") or None,
            "port": settings_dict.get("PORT", "") or None,
            "user": settings_dict.get("USER", "") or None,
            "password": settings_dict.get("PASSWORD", "") or None,
        }
    )


def _standalone_database() -> dict[str, Any]:
    from ..core.pg_notify import libpq_url
    from ..fastapi_sqlery.database import get_engine

    engine = get_engine()
    dialect, driver = engine.dialect.name, engine.dialect.driver
    args, params = engine.dialect.create_connect_args(engine.url)
    if (dialect, driver) == ("postgresql", "psycopg") and not args:
        params.pop("context", None)  # Python adapters
        listen = None
        if get_config("SQLERY_PG_NOTIFY", False):
            listen = libpq_url(get_config("DATABASE_URL", None))
        return _database(
            "postgresql", conninfo=_conninfo(params), listen_conninfo=listen, setup=_pg_setup()
        )
    if (dialect, driver) == ("sqlite", "pysqlite"):
        unknown = sorted(set(params) - {"timeout", "uri", "check_same_thread"})
        if unknown:
            raise Unsupported(f"database URL option {unknown[0]}")
        busy_ms = _milliseconds(params.get("timeout", 5.0))
        return _database("sqlite", **_file(args[0]), busy_ms=busy_ms)
    raise Unsupported(f"SQLAlchemy driver {dialect}+{driver}")


# ---------------------------------------------------------------------------
# The rest of the frame
# ---------------------------------------------------------------------------


def _times() -> dict[str, Any]:
    package = importlib.util.find_spec("tzdata")
    where = list(package.submodule_search_locations or ()) if package else []
    kind, zone = "utc", "UTC"
    if is_django_mode():
        from django.conf import settings as django_settings
        from django.db import connection

        if django_settings.USE_TZ:
            kind, zone = "aware", connection.settings_dict.get("TIME_ZONE") or "UTC"
        else:
            kind, zone = "naive", django_settings.TIME_ZONE
    return {
        "kind": kind,
        "zone": zone,
        "tzpath": list(zoneinfo.TZPATH),
        "tzdata": str(Path(where[0]) / "zoneinfo") if where else None,
        "tz": os.environ.get("TZ"),
    }


def _log_levels() -> dict[str, int]:
    levels = {}
    for name in PARENT_LOGGERS:
        logger = logging.getLogger(name)
        level = max(logger.getEffectiveLevel(), logger.manager.disable + 1)
        levels[name] = _LEVEL_DISABLED if logger.disabled else level
    return levels


def build(queues: list[str]) -> dict[str, Any]:
    """The body of the ``config`` frame for this project.

    Raises:
        Unsupported: the native engine cannot honor a value.
    """
    django = is_django_mode()
    body = {
        "mode": "django" if django else "standalone",
        "node_id": os.environ.get("NODE_ID", socket.gethostname()),
        "hostname": socket.gethostname(),
        "database": _django_database() if django else _standalone_database(),
        "times": _times(),
        "log_levels": _log_levels(),
        "settings": settings(queues),
    }
    json.dumps(body, allow_nan=False)  # what cannot be sent fails here, in the launcher too
    return body
