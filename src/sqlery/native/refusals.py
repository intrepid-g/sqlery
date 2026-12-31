"""What makes a project keep the Python worker: hooks into code the native engine replaces.

Options of the database and values of settings are checked while the ``config`` frame is
built (``config.Unsupported``); this is the rest.
"""

from __future__ import annotations

import inspect
import os
import sys
from typing import Any, Iterator

from ..compat import get_backend, is_django_mode
from . import config, originals
from .config import Unsupported

#: Modules whose receivers of Django's ``connection_created`` do not change what sqlery stores.
_HARMLESS = ("django.", "sqlery.")


def _module(function: Any) -> str:
    function = inspect.unwrap(getattr(function, "__func__", function))
    return f"{getattr(function, '__module__', None) or type(function).__module__}."


def _code() -> Iterator[str]:
    from .. import compat
    from ..core import daemon, worker  # noqa: F401  (loaded, so that they are checked)
    from ..core.fork_safety import KEEP_PG_CONNECTION_SETTING
    from ..core.liveness import resolve_crash_policy

    backend = type(get_backend())
    if is_django_mode():
        from ..django_sqlery.backend import DjangoBackend as own
    else:
        from ..fastapi_sqlery.backend import SQLAlchemyBackend as own
    if backend is not own:
        yield f"a custom backend, {backend.__module__}.{backend.__qualname__}"
    for name, value in vars(get_backend()).items():
        if callable(value) and hasattr(own, name):
            yield f"the project replaces {own.__qualname__}.{name} on the backend object"
    found = list(originals.replaced("django" if is_django_mode() else "standalone"))
    if found:
        more = f" and {len(found) - 5} more" if len(found) > 5 else ""
        yield f"the project replaces {', '.join(found[:5])}{more}"
    if is_django_mode():
        from ..django_sqlery.config import DjangoConfig

        compat.get_config("WORKER_QUEUES", None)  # creates the instance
        if type(compat._config) is not DjangoConfig:
            yield f"a custom configuration class, {type(compat._config).__qualname__}"
    resolve_crash_policy()  # raises for a setting that is not a number
    if (alias := _kept_connection()) is not None:
        yield (
            f"{KEEP_PG_CONNECTION_SETTING} is on and the project has opened the connection "
            f"{alias!r}, whose session the Python worker would keep"
        )


def _kept_connection() -> str | None:
    """A PostgreSQL connection opened by the project that today's worker keeps across forks.

    Its session (temporary tables, ``SET``, advisory locks) lives as long as the worker then. The
    native engine closes it. Without the setting the first fork closes it today as well.
    """
    from ..compat import get_config, is_django_mode
    from ..core.fork_safety import KEEP_PG_CONNECTION_SETTING, ForkSafeExecutor

    if not is_django_mode() or not get_config(KEEP_PG_CONNECTION_SETTING, False):
        return None
    from django.db import connections

    for connection in connections.all(initialized_only=True):
        if ForkSafeExecutor._django_conn_keepable(connection):
            return connection.alias
    return None


def _receivers(signal, sender) -> list:
    live = signal._live_receivers(sender)
    return [r for group in live for r in group] if isinstance(live, tuple) else list(live)


def _django() -> Iterator[str]:
    from django.apps import apps
    from django.db import DEFAULT_DB_ALIAS, connections, router
    from django.db.backends.signals import connection_created
    from django.db.models import signals

    from ..django_sqlery import lean
    from ..django_sqlery.db_compat import is_using_rds_data_api

    if not os.environ.get("DJANGO_SETTINGS_MODULE"):
        yield "Django is configured in code, without DJANGO_SETTINGS_MODULE"
    if is_using_rds_data_api():
        yield "USE_RDS_DATA_API"
    connection = connections[DEFAULT_DB_ALIAS]
    if connection.execute_wrappers:
        yield "a wrapper around database queries (execute_wrapper)"
    for receiver in _receivers(connection_created, type(connection)):
        if not _module(receiver).startswith(_HARMLESS):
            yield f"a connection_created receiver, {_module(receiver)}{_name(receiver)}"
    for model in apps.get_app_config("sqlery").get_models():
        for route in (router.db_for_read, router.db_for_write):
            if route(model) != DEFAULT_DB_ALIAS:
                yield f"a database router sends {model.__name__} to {route(model)!r}"
                break
        for name in ("pre_init", "post_init", "pre_save", "post_save", "pre_delete", "post_delete"):
            for receiver in _receivers(getattr(signals, name), model):
                if not _module(receiver).startswith("sqlery."):
                    yield f"a {name} receiver of {model.__name__}, " + (
                        f"{_module(receiver)}{_name(receiver)}"
                    )
    if not lean._standard_columns():
        yield "columns added to QueuedJob"


def _name(function: Any) -> str:
    return getattr(function, "__qualname__", type(function).__qualname__)


def _standalone() -> Iterator[str]:
    from sqlalchemy import inspect as sa_inspect

    from ..core import models
    from ..fastapi_sqlery.database import get_engine
    from ..sql import catalogue

    for name in ("QueuedJob", "ScheduledJob", "ScheduledTask", "Worker", "JobAttempt"):
        dispatch = sa_inspect(getattr(models, name)).dispatch
        for event in ("insert", "update", "delete"):
            for when in ("before", "after"):
                if list(getattr(dispatch, f"{when}_{event}")):
                    yield f"a {when}_{event} listener of {name}"
    columns = [c.name for c in models.QueuedJob.__table__.columns]
    if sorted(columns) != sorted(catalogue()["columns"]["standalone"]["queued_job"]):
        yield "columns added to QueuedJob"
    engine = get_engine()
    # SQLAlchemy wraps listeners of queries in functions of its own; on the pool it has real ones.
    for target, events in (
        (engine.dispatch, ("before_cursor_execute", "after_cursor_execute", "before_execute")),
        (engine.pool.dispatch, ("connect", "checkout")),
        (engine.dialect.dispatch, ("do_connect", "do_execute")),
    ):
        for event in events:
            for listener in list(getattr(target, event, ())):
                own = ("sqlery.", "sqlalchemy.") if target is engine.pool.dispatch else "sqlery."
                if not _module(listener).startswith(own):
                    yield f"a {event} listener of the engine, {_module(listener)}{_name(listener)}"


def first(queues: list[str]) -> str | None:
    """Why this project, already set up, cannot run on the native engine; None if it can."""
    if not sys.platform.startswith("linux") or not hasattr(os, "fork"):
        return f"the platform is {sys.platform}, not Linux"
    for source in (_code, _django if is_django_mode() else _standalone):
        for reason in source():
            return reason
    try:
        config.build(queues)
    except Unsupported as e:
        return str(e)
    return None
