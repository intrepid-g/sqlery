"""Runs the catalogue's SQL (``sqlery.sql``) on a SQLAlchemy session without the ORM.

The session still owns the connection, the transaction and its events; statements go through
``Connection.exec_driver_sql``, so engine events, echo, ``sqlalchemy.exc`` errors and
disconnect handling are those of any other statement. Values are converted by the same column
types the ORM uses. Rows become model objects in the state the ORM leaves them in once their
session is closed: persistent, fully loaded and detached.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import CursorResult
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import make_transient_to_detached

from .models import (
    JobAll,
    JobAttempt,
    JobHistory,
    JobReady,
    QueuedJob,
    Worker,
)
from ..sql import Statement

_MODELS = {
    "queued_job": QueuedJob,
    "job_history": JobHistory,
    "job_all": JobAll,
    "job_ready": JobReady,
    "job_attempt": JobAttempt,
    "worker": Worker,
}
#: The column type that converts each parameter type of the catalogue; the drivers take the
#: others as they are.
_TYPES = {
    "timestamptz": QueuedJob.__table__.c.created_at.type,
    "json": QueuedJob.__table__.c.runs.type,
    "uuid": QueuedJob.__table__.c.worker_id.type,
}


class _Dialect:
    """The prepared statements and row converters of one SQLAlchemy dialect."""

    def __init__(self, dialect):
        self._dialect = dialect
        self._target = f"standalone.{dialect.name}"
        self._placeholder = "?" if dialect.paramstyle == "qmark" else "%s"
        self._encoders = {
            kind: type_.dialect_impl(dialect).bind_processor(dialect)
            for kind, type_ in _TYPES.items()
        }
        self._columns = {
            name: ", ".join(f"{model.__table__.name}.{c.name}" for c in _columns(model))
            for name, model in _MODELS.items()
        }
        self._statements: dict[str, Statement] = {}
        self._decoders: dict[tuple, list] = {}

    def statement(self, name: str) -> Statement:
        """The prepared query ``name``."""
        found = self._statements.get(name)
        if found is None:
            found = self._statements[name] = Statement(
                name, self._target, self._placeholder, self._columns, self._encoders
            )
        return found

    def decoders(self, key, types, description) -> list[Callable | None]:
        """One result converter (or None) per column; ``key`` identifies the select list."""
        found = self._decoders.get(key)
        if found is None:
            found = self._decoders[key] = [
                type_ and type_.dialect_impl(self._dialect).result_processor(self._dialect, d[1])
                for type_, d in zip(types, description, strict=True)
            ]
        return found


_dialects: WeakKeyDictionary[Any, _Dialect] = WeakKeyDictionary()


def _of(dialect) -> _Dialect:
    found = _dialects.get(dialect)
    if found is None:
        found = _dialects[dialect] = _Dialect(dialect)
    return found


def _columns(model) -> list:
    """The table columns of ``model`` in the order the ORM selects them."""
    return [attr.columns[0] for attr in sa_inspect(model).column_attrs]


def observed(model) -> bool:
    """True if the application listens to ORM writes of ``model`` (``before_insert`` ...): such a
    row is then written through the ORM, which is what calls the listeners."""
    dispatch = sa_inspect(model).dispatch
    return any(
        getattr(dispatch, f"{when}_{what}")
        for when in ("before", "after")
        for what in ("insert", "update")
    )


def execute(target, name: str, **params) -> CursorResult:
    """Run query ``name`` on a Session or Connection; the raw driver result."""
    connection = target.connection() if hasattr(target, "get_bind") else target
    sql, args = _of(connection.dialect).statement(name)(params)
    return connection.exec_driver_sql(sql, args)


def _fetch(target, name: str, params: dict) -> tuple[_Dialect, Any, list]:
    """The dialect, the driver's column description and all rows of query ``name``."""
    result = execute(target, name, **params)
    description = result.cursor.description  # gone once the rows are fetched
    return _of(result.connection.dialect), description, result.fetchall()


def rows(target, name: str, *types, **params) -> list:
    """The rows of query ``name``; ``types`` are the catalogue types of its columns, None for
    a value the driver already returns as it should be."""
    dialect, description, raw = _fetch(target, name, params)
    if not raw or not any(types):
        return raw
    decoders = dialect.decoders(name, [_TYPES.get(t) for t in types], description)
    return [
        tuple(v if d is None else d(v) for d, v in zip(decoders, row, strict=True)) for row in raw
    ]


def objects(target, name: str, model, **params) -> list:
    """The rows of query ``name``, whose select list is ``{table.*}``, as ``model`` objects."""
    dialect, description, raw = _fetch(target, name, params)
    if not raw:
        return []
    mapper = sa_inspect(model)
    attrs = [(attr.key, attr.columns[0].type) for attr in mapper.column_attrs]
    decoders = dialect.decoders(model, [t for _, t in attrs], description)
    manager = mapper.class_manager
    out = []
    for row in raw:
        obj = manager.new_instance()
        obj.__dict__.update(
            (key, value if decode is None else decode(value))
            for (key, _), decode, value in zip(attrs, decoders, row, strict=True)
        )
        make_transient_to_detached(obj)
        out.append(obj)
    if manager.dispatch.load:
        for obj in out:
            manager.dispatch.load(sa_inspect(obj), None)
    return out


def first(target, name: str, model, **params):
    """The first row of query ``name`` as a ``model`` object, or None."""
    found = objects(target, name, model, **params)
    return found[0] if found else None


def scalar(target, name: str, kind: str | None = None, **params):
    """The first column of the first row of query ``name``, or None."""
    found = rows(target, name, kind, **params)
    return found[0][0] if found else None
