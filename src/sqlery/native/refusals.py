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
from . import config
from .config import Unsupported

#: Modules whose receivers of Django's ``connection_created`` do not change what sqlery stores.
_HARMLESS = ("django.", "sqlery.")


def _module(function: Any) -> str:
    function = inspect.unwrap(getattr(function, "__func__", function))
    return f"{getattr(function, '__module__', None) or type(function).__module__}."


def _patched(cls: type) -> str | None:
    """The first method of a sqlery class that code outside sqlery put there."""
    for name, value in vars(cls).items():
        if isinstance(value, property):
            value = value.fget
        if callable(value) or isinstance(value, (staticmethod, classmethod)):
            if not name.startswith("__") and not _module(value).startswith("sqlery."):
                if inspect.isfunction(inspect.unwrap(getattr(value, "__func__", value))):
                    return name
    return None


def _code() -> Iterator[str]:
    from ..core import worker
    from ..core.liveness import resolve_crash_policy
    from ..core.scheduler import Scheduler

    resolve_crash_policy()  # raises for a setting that is not a number

    backend = type(get_backend())
    if is_django_mode():
        from ..django_sqlery.backend import DjangoBackend as own
    else:
        from ..fastapi_sqlery.backend import SQLAlchemyBackend as own
    if backend is not own:
        yield f"a custom backend, {backend.__module__}.{backend.__qualname__}"
    for cls in (worker.WorkerProcess, worker.JobExecutor, Scheduler, own):
        if not cls.__module__.startswith("sqlery."):
            yield f"{cls.__module__}.{cls.__qualname__} replaces a class of sqlery"
        elif (name := _patched(cls)) is not None:
            yield f"{cls.__qualname__}.{name} is patched"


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
