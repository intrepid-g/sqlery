"""The SQL of the per-job hot paths, in one place.

``catalogue.json`` holds the text of every statement a worker runs per job and per idle cycle,
per target (``standalone`` / ``django`` x ``postgresql`` / ``sqlite``), under stable names with
named, typed parameters. This module only loads it and turns a query into driver SQL; it knows
nothing about Django or SQLAlchemy. Other engines read the same file. The format is described
in the file itself (``"format"``), and ``tests/test_sql_catalogue.py`` checks the text against
what the two ORMs render, so the file cannot drift from the models.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

CATALOGUE_PATH = Path(__file__).with_name("catalogue.json")

_TOKEN = re.compile(
    r"(?<!:):(?P<name>[a-z_][a-z0-9_]*)"  # :name
    r"(?P<list>\[\])?(?P<cast>::(?:TIMESTAMP WITH TIME ZONE|[A-Z]+))?"  # []  ::TYPE
    r"|\{(?P<columns>[a-z_]+)\.\*\}"  # {table.*}
    r"|\{(?P<repeat>[a-z_]+)\}"  # {rows}
)


@lru_cache(maxsize=1)
def catalogue() -> dict[str, Any]:
    """The parsed catalogue file."""
    return json.loads(CATALOGUE_PATH.read_text(encoding="utf-8"))


def _identity(value):
    return value


def _written(kind: str, value: Any) -> str:
    """A table name or string literal as SQL text: DDL takes no parameters."""
    quote = '"' if kind == "identifier" else "'"
    return quote + str(value).replace(quote, quote * 2) + quote


# Parameter types that become part of the text instead of a placeholder.
_WRITTEN = ("identifier", "literal")


class Statement:
    """One query of the catalogue, ready for one driver.

    Calling it with the parameters by name returns ``(sql, args)`` with positional
    placeholders. The text is fixed unless the query has a list parameter or a repeated group,
    whose text depends on the length only (cached per length).
    """

    def __init__(
        self,
        name: str,
        target: str,
        placeholder: str,
        columns: Mapping[str, str],
        encoders: Mapping[str, Callable[[Any], Any]],
    ):
        """Prepare ``name`` for ``target``.

        Args:
            name: Query name in the catalogue.
            target: ``"<mode>.<dialect>"``.
            placeholder: The driver's positional placeholder (``%s`` or ``?``).
            columns: SELECT list per table, for the ``{table.*}`` macros.
            encoders: Per parameter type, how a Python value is handed to the driver; a type
                without one is passed through.
        """
        spec = catalogue()["queries"][name]
        self.name = name
        self._placeholder = placeholder
        self._types = spec.get("params", {})
        self._fixed = {n: p["value"] for n, p in self._types.items() if "value" in p}
        self._encoders = encoders
        self._repeat = {
            group: (row["sql"][target], row["separator"])
            for group, row in spec.get("repeat", {}).items()
        }
        text = re.sub(
            r"\{([a-z_]+)\.\*\}", lambda m: columns[m.group(1)], spec["sql"][target]
        )
        if placeholder == "%s":
            text = text.replace("%", "%%")
        self._text = text
        self._varying = [
            m.group("name") or m.group("repeat")
            for m in _TOKEN.finditer(text)
            if m.group("list") or m.group("repeat")
        ]
        self._named = [n for n, p in self._types.items() if p["type"] in _WRITTEN]
        self._cache: dict[tuple, tuple[str, list]] = {}
        if not self._varying:
            self._sql, self._slots = self._render({})

    def _encoder(self, name: str) -> Callable[[Any], Any]:
        return self._encoders.get(self._types[name]["type"]) or _identity

    def _render(self, lengths: Mapping[str, int]) -> tuple[str, list]:
        """The driver text and, per placeholder, ``(name, index, field, encoder)``."""
        slots: list = []

        def expand(text: str, group: str | None = None, index: int | None = None) -> str:
            def one(match):
                if match.group("repeat"):
                    name = match.group("repeat")
                    row, separator = self._repeat[name]
                    return separator.join(
                        expand(row, name, i) for i in range(lengths[name])
                    )
                name = match.group("name")
                if name in self._named:
                    return match.group(0)
                mark = self._placeholder + (match.group("cast") or "")
                encode = self._encoder(name)
                if match.group("list"):
                    if not lengths[name]:
                        return "NULL"  # IN (NULL): matches nothing, like an empty list
                    slots.extend((name, i, None, encode) for i in range(lengths[name]))
                    return ", ".join([mark] * lengths[name])
                if group is not None:
                    slots.append((group, index, name, encode))
                else:
                    slots.append((name, None, None, encode))
                return mark

            return _TOKEN.sub(one, text)

        return expand(self._text), slots

    def __call__(self, params: Mapping[str, Any]) -> tuple[str, tuple]:
        """``(sql, args)`` for ``params``; a repeated group must not be empty."""
        if self._varying:
            for n in self._varying:
                if not isinstance(params[n], (list, tuple)):
                    params = {**params, n: list(params[n])}
            key = tuple(len(params[n]) for n in self._varying)
            cached = self._cache.get(key)
            if cached is None:
                cached = self._render(dict(zip(self._varying, key, strict=True)))
                if len(self._cache) < 256:
                    self._cache[key] = cached
            sql, slots = cached
        else:
            sql, slots = self._sql, self._slots
        for name in self._named:
            text = _written(self._types[name]["type"], params[name])
            sql = re.sub(rf"(?<!:):{name}\b", lambda _, text=text: text, sql)
        fixed = self._fixed
        args = []
        for name, index, field, encode in slots:
            value = fixed[name] if name in fixed else params[name]
            if index is not None:
                value = value[index]
                if field is not None:
                    value = value[field]
            args.append(encode(value))
        return sql, tuple(args)


def available(name: str, target: str) -> bool:
    """True if the catalogue has ``name`` for ``target``."""
    query = catalogue()["queries"].get(name)
    return query is not None and target in query["sql"]
