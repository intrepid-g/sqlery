"""Runs the catalogue's SQL (``sqlery.sql``) on Django connections without the ORM.

Statements go through ``connection.cursor()`` of the database the router gives for the model,
so routing, execute wrappers, query logging, custom ``ENGINE``s and the caller's transaction
work as for any query. Values are converted by the model's own fields and rows become objects
through ``Model.from_db``. Writes that signal listeners must see go through the ORM: ask
:func:`observed` first.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from django.apps import apps
from django.db import connections, router, transaction
from django.db.models import signals

from ..sql import Statement, available, catalogue

#: Macro name in the catalogue -> model.
_MODELS = {
    "queued_job": "QueuedJob",
    "job_history": "JobHistory",
    "job_all": "JobAll",
    "job_ready": "JobReady",
    "job_attempt": "JobAttempt",
    "worker": "Worker",
    "tag_lock": "TagLock",
}
_BIGGEST = 2**63 - 1

#: Which columns a terminal transition sets -> its query in the catalogue.
_RAN = {"finished_at", "duration_seconds", "runs"}
_FROM_ATTEMPT = {"started_at", "worker_id", "worker_pid", "child_pid"}
_OUTCOMES = {
    frozenset(_RAN | {"output"}): "success",
    frozenset(_RAN | {"error", "traceback", "termination_reason"}): "failed",
}

_statements: dict[tuple, Statement] = {}
_converters: dict[tuple, list] = {}


def _text(value):
    return value if value is None or isinstance(value, str) else str(value)


def _encoders(alias: str) -> dict:
    """How a value of each parameter type is handed to the driver of database ``alias``."""
    job = apps.get_model("sqlery", "QueuedJob")._meta

    def by_field(name):
        prepare = job.get_field(name).get_db_prep_save
        return lambda value: prepare(value, connections[alias])

    to_id = job.get_field("id").get_prep_value

    def bigint(value):
        value = to_id(value)
        # No row has such an id: the ORM returns nothing, a driver would raise.
        return value if value is None or -_BIGGEST <= value <= _BIGGEST else None

    return {
        "text": _text,
        "bigint": bigint,
        "integer": job.get_field("priority").get_prep_value,
        "timestamptz": by_field("scheduled_at"),
        "json": by_field("runs"),
        "uuid": by_field("worker"),
    }


def _statement(name: str, connection) -> Statement:
    key = (name, connection.alias, type(connection))
    found = _statements.get(key)
    if found is None:
        columns = {}
        for macro, model_name in _MODELS.items():
            meta = apps.get_model("sqlery", model_name)._meta
            # The model's own columns: one the application added is read like any other.
            columns[macro] = ", ".join(
                f'"{meta.db_table}"."{f.column}"' for f in meta.concrete_fields
            )
        found = _statements[key] = Statement(
            name, f"django.{connection.vendor}", "%s", columns, _encoders(connection.alias)
        )
    return found


def _connection(model, write: bool):
    return connections[router.db_for_write(model) if write else router.db_for_read(model)]


def observed(model, *names: str) -> bool:
    """True if any of the signals ``names`` (``"post_save"`` ...) has a listener for ``model``."""
    return any(getattr(signals, name).has_listeners(model) for name in names)


def _run(connection, name: str, params: dict) -> list:
    sql, args = _statement(name, connection)(params)
    with connection.cursor() as cursor:
        cursor.execute(sql, args)
        return cursor.fetchall()


def _read(name: str, model, locked: bool, params: dict) -> tuple[Any, list]:
    connection = _connection(model, locked)
    if locked and connection.features.has_select_for_update and connection.get_autocommit():
        raise transaction.TransactionManagementError(
            "select_for_update cannot be used outside of a transaction."
        )
    return connection, _run(connection, name, params)


def _field_converters(connection, model, fields) -> list:
    """``(position, column expression, converters)`` for the ``fields`` that need any."""
    key = (model, fields, connection.alias, type(connection))
    found = _converters.get(key)
    if found is None:
        found = []
        names = fields or [f.attname for f in model._meta.concrete_fields]
        for i, field_name in enumerate(names):
            if field_name is None:
                continue
            field = model._meta.get_field(field_name)
            # As a queryset selects it: a foreign key is converted by the field it points to.
            column = field.get_col(model._meta.db_table)
            converters = [
                *connection.ops.get_db_converters(column),
                *column.get_db_converters(connection),
            ]
            if converters:
                found.append((i, column, converters))
        _converters[key] = found
    return found


def _convert(connection, model, fields, raw: list) -> list:
    converters = _field_converters(connection, model, fields) if raw else None
    if not converters:
        return raw
    out = []
    for row in raw:
        row = list(row)
        for i, column, functions in converters:
            value = row[i]
            for convert in functions:
                value = convert(value, column, connection)
            row[i] = value
        out.append(tuple(row))
    return out


def rows(name: str, model, *fields: str | None, locked: bool = False, **params) -> list[tuple]:
    """The rows of query ``name``. ``fields`` names the field of ``model`` behind each result
    column (None: take the driver's value); ``locked`` marks a ``SELECT .. FOR UPDATE``."""
    connection, raw = _read(name, model, locked, params)
    return _convert(connection, model, fields, raw) if fields else raw


def objects(name: str, model, *, locked: bool = False, **params) -> list:
    """The rows of query ``name``, whose select list is ``{table.*}``, as ``model`` objects."""
    connection, raw = _read(name, model, locked, params)
    names = [f.attname for f in model._meta.concrete_fields]
    return [
        model.from_db(connection.alias, names, row)
        for row in _convert(connection, model, (), raw)
    ]


def first(name: str, model, **params):
    """The first row of query ``name`` as a ``model`` object, or None."""
    found = objects(name, model, **params)
    return found[0] if found else None


def execute(name: str, model, **params) -> int:
    """Run the write ``name``; returns how many rows it changed."""
    connection = _connection(model, True)
    sql, args = _statement(name, connection)(params)
    with transaction.mark_for_rollback_on_error(using=connection.alias):
        with connection.cursor() as cursor:
            cursor.execute(sql, args)
            return cursor.rowcount


def insert(name: str, model, **params):
    """Run the insert ``name``; returns the id of the new row."""
    connection = _connection(model, True)
    with transaction.mark_for_rollback_on_error(using=connection.alias):
        return _run(connection, name, params)[0][0]


def finish_queries(values: dict, expected_version, require_status, require_idle: bool):
    """The catalogue's ``(lock, insert, delete)`` names for a terminal transition that sets the
    columns ``values`` under these fences (see ``history.move``), or None if it has none."""
    if not _standard_columns():
        return None
    columns = frozenset(values)
    if expected_version is None:
        if columns == {"termination_reason"} and isinstance(require_status, str):
            if not require_idle:
                return "finish.lock.settle", "finish.insert.settle", "finish.delete.settle"
        return None
    outcome = _OUTCOMES.get(columns - _FROM_ATTEMPT)
    if outcome is None or require_status is not None:
        return None
    ran = columns & _FROM_ATTEMPT
    if require_idle:
        if outcome == "failed" and not ran:
            return "finish.lock.waiting", "finish.insert.waiting", "finish.delete.waiting"
        return None
    if not ran:
        outcome += ".no_attempt"
    elif ran != _FROM_ATTEMPT:
        return None
    return "finish.lock.versioned", f"finish.insert.{outcome}.versioned", "finish.delete.versioned"


@lru_cache(maxsize=1)
def _standard_columns() -> bool:
    """False if the application added columns to the job table: the catalogue's ``INSERT ..
    SELECT`` would not copy them, so the statement is composed from the model instead."""
    meta = apps.get_model("sqlery", "QueuedJob")._meta
    return [f.column for f in meta.concrete_fields] == catalogue()["columns"]["django"]["queued_job"]


def finish_statements(connection, names, params: dict) -> list[tuple[str, tuple]]:
    """``(sql, args)`` of the queries ``names`` on ``connection``; None for one that the
    database does not use (the row lock on SQLite)."""
    return [
        _statement(name, connection)(params)
        if available(name, f"django.{connection.vendor}")
        else None
        for name in names
    ]
