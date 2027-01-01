"""The exceptions today's child would have got for an outcome that the database refuses.

The parent talked to the database. Its answer has the driver's text, the SQLSTATE and, standalone,
the catalogue query with its values: enough to raise the driver's own exception and have Django or
SQLAlchemy wrap it, so that the text a user finds in the job's error is theirs and not a copy.
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime

from ..compat import is_django_mode

LIBSQL = "sqlery.django_sqlery.libsql_backend"


def raise_as_today(reply: dict) -> None:
    """Raise the exception for a ``rejected`` answer; return if it is not one of the driver that
    this project's database uses: Django and SQLAlchemy wrap only that driver's as today."""
    cause = reply.get("cause") or {}
    if is_django_mode():
        from django.db import connection

        if connection.settings_dict["ENGINE"] == LIBSQL:
            from ..django_sqlery.libsql_backend.base import translate

            # its driver raises nothing but ValueError; the backend finds the class by the text
            with connection.wrap_database_errors:
                try:
                    raise ValueError(cause.get("text") or "")
                except ValueError as error:
                    raise translate(error) from error
        driver = connection.Database
    else:
        from ..fastapi_sqlery.database import get_engine

        engine = get_engine()
        driver = engine.dialect.loaded_dbapi
    original = _driver_error(cause.get("type") or "", cause.get("text") or "", reply.get("code"))
    # sqlery imports psycopg wherever it is installed, so its classes exist for SQLite too
    if not isinstance(original, driver.Error):
        return
    if is_django_mode():
        with connection.wrap_database_errors:
            raise original
    from sqlalchemy.exc import DBAPIError

    sql, args = _statement(engine.dialect, reply.get("statement"))
    try:
        raise original
    except Exception:
        raise DBAPIError.instance(
            sql, args, original, driver.Error,
            hide_parameters=engine.hide_parameters, dialect=engine.dialect, ismulti=False,
        ) from original  # fmt: skip


def _driver_error(name: str, text: str, code: str | None) -> Exception | None:
    module, _, qualname = name.rpartition(".")
    if module == "psycopg" and code:
        from psycopg import errors

        try:
            return errors.lookup(code)(text)
        except KeyError:
            pass
    found = getattr(sys.modules.get(module), qualname, None)
    return found(text) if isinstance(found, type) and issubclass(found, Exception) else None


_DECODERS = {"timestamptz": datetime.fromisoformat, "json": json.loads, "uuid": uuid.UUID}


def _statement(dialect, sent: dict | None) -> tuple[str | None, tuple | None]:
    """The driver's text and arguments of a catalogue query; None for a COMMIT, as SQLAlchemy."""
    if not sent:
        return None, None
    from ..core.lean import _of
    from ..sql import catalogue

    spec = catalogue()["queries"][sent["query"]]
    statement = _of(dialect).statement(sent["query"])

    def values(pairs, types) -> dict:
        out: dict = {}
        for name, value in pairs:
            decode = _DECODERS.get(types[name]["type"])
            value = decode(value) if decode and value is not None else value
            if name in statement._varying:
                out.setdefault(name, []).append(value)
            else:
                out[name] = value
        return out

    params = {name: [] for name in statement._varying}
    params |= values(sent["params"], spec.get("params", {}))
    for group in spec.get("repeat", {}):
        params[group] = [values(row, spec["params"]) for row in sent["rows"]]
    return statement(params)
