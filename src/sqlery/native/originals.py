"""Finds code and constants of sqlery that the project has replaced.

The native engine reproduces the modules in :data:`REPRODUCED` instead of calling them, so a
patched function in one of them would silently have no effect. :func:`replaced` compares what is
loaded now with what the modules define:

- functions and methods: their code must equal the code compiled from the module's own file;
- names a module imports: they must still be what the module they come from holds;
- constants, class attributes, argument defaults and decorators: ``originals.json`` has the ones
  the engine was built with. ``python -m sqlery.native.originals`` writes it again;
- functions of other packages that this code calls by name: they must belong to their package.

A replacement made after the check, or one inside a class of another package, is not seen.
"""

from __future__ import annotations

import dis
import functools
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import types
from datetime import timedelta
from pathlib import Path, PurePath
from typing import Any, Iterator

PACKAGE = str(Path(__file__).parents[1]) + os.sep
MANIFEST = Path(__file__).with_name("originals.json")

_SHARED = (
    "sqlery.compat",
    "sqlery.contract",
    "sqlery.contract.config",
    "sqlery.contract.database",
    "sqlery.contract.dead_worker_reaper",
    "sqlery.contract.lease_holder",
    "sqlery.contract.queue_lock",
    "sqlery.contract.retry_policy",
    "sqlery.contract.tag_limits",
    "sqlery.contract.worker",
    "sqlery.contract.zombie_sweep",
    "sqlery.core.attempts",
    "sqlery.core.claiming",
    "sqlery.core.cleanup",
    "sqlery.core.crash",
    "sqlery.core.daemon",
    "sqlery.core.db_resilience",
    "sqlery.core.fork_safety",
    "sqlery.core.history",
    "sqlery.core.liveness",
    "sqlery.core.maintenance",
    "sqlery.core.partitioning",
    "sqlery.core.pg_notify",
    "sqlery.core.pool",
    "sqlery.core.ready",
    "sqlery.core.registry",
    "sqlery.core.result",
    "sqlery.core.retry",
    "sqlery.core.rotation",
    "sqlery.core.scheduler",
    "sqlery.core.security",
    "sqlery.core.tag_limits",
    "sqlery.core.utils",
    "sqlery.core.worker",
    "sqlery.core.worker_pool",
    "sqlery.crontab",
    "sqlery.solar",
    "sqlery.sql",
    "sqlery.tables",
)
_DJANGO = (
    "sqlery.django_sqlery.backend",
    "sqlery.django_sqlery.cleanup",
    "sqlery.django_sqlery.config",
    "sqlery.django_sqlery.db_compat",
    "sqlery.django_sqlery.history",
    "sqlery.django_sqlery.lean",
    "sqlery.django_sqlery.models",
    "sqlery.django_sqlery.ready",
    "sqlery.django_sqlery.registries",
    "sqlery.django_sqlery.settings",
    "sqlery.django_sqlery.timezone",
    "sqlery.django_sqlery.utils",
)
_STANDALONE = (
    "sqlery.core.lean",
    "sqlery.core.models",
    "sqlery.core.ready_sql",
    "sqlery.core.sqltypes",
    "sqlery.fastapi_sqlery.attempt_sql",
    "sqlery.fastapi_sqlery.backend",
    "sqlery.fastapi_sqlery.config",
    "sqlery.fastapi_sqlery.database",
    "sqlery.fastapi_sqlery.history_sql",
)
#: Modules whose logic the native parent contains.
REPRODUCED = {"django": _SHARED + _DJANGO, "standalone": _SHARED + _STANDALONE}

#: Loaded beside a worker, but either the host and its children run them, patches included, or
#: no worker process does. A module in neither list fails a test.
CALLED = {
    "sqlery": "names of the public API",
    "sqlery.async_queue": "enqueues from the project's code",
    "sqlery.contract.dashboard": "dashboard",
    "sqlery.contract.result_cache": "the child",
    "sqlery.core": "empty",
    "sqlery.core.cache": "the child",
    "sqlery.core.canvas": "the project's code",
    "sqlery.core.checkpoint": "the child",
    "sqlery.core.cli": "commands",
    "sqlery.core.engine_watch": "launcher, host, daemon and dashboard; the engine has no part in it",
    "sqlery.core.execution": "the child",
    "sqlery.core.job_queue": "enqueues from the project's code",
    "sqlery.core.launcher": "the daemon",
    "sqlery.core.log_config": "the launcher calls it",
    "sqlery.core.session_reset": "the child",
    "sqlery.core.signals": "the child",
    "sqlery.core.signature": "the project's code",
    "sqlery.core.triggers": "enqueues from the project's code",
    "sqlery.core.worker_runner": "the launcher calls it",
    "sqlery.dashboard": "dashboard",
    "sqlery.dashboard.backend": "dashboard",
    "sqlery.dashboard.celery_backend": "dashboard",
    "sqlery.dashboard.router": "dashboard",
    "sqlery.dashboard.throughput": "dashboard",
    "sqlery.django_sqlery": "names of the public API",
    "sqlery.django_sqlery._executor_impl": "nobody but old imports",
    "sqlery.django_sqlery.apps": "django.setup() has run it",
    "sqlery.django_sqlery.decorators": "the project's code",
    "sqlery.django_sqlery.engine_store": "as sqlery.core.engine_watch",
    "sqlery.django_sqlery.friendly_name": "admin",
    "sqlery.django_sqlery.webhooks": "the child, or the host for the parent",
    "sqlery.fastapi_sqlery": "names of the public API",
    "sqlery.fastapi_sqlery.app": "dashboard",
    "sqlery.fastapi_sqlery.async_backend": "the project's code",
    "sqlery.fastapi_sqlery.auth": "dashboard",
    "sqlery.fastapi_sqlery.cli": "commands",
    "sqlery.fastapi_sqlery.engine_store": "as sqlery.core.engine_watch",
    "sqlery.fastapi_sqlery.triggers": "enqueues from the project's code",
}

#: Module variables that change while sqlery runs, or that follow from the installation.
STATE = frozenset(
    {
        "sqlery.compat:_backend",  # refusals.py checks its class
        "sqlery.compat:_config",  # likewise
        "sqlery.core.daemon:JobAttempt",  # None if the daemon was imported before the models,
        "sqlery.core.daemon:QueuedJob",  # and only the daemon process uses them
        "sqlery.core.daemon:ScheduledJob",
        "sqlery.core.db_resilience:_job_child_configured",
        "sqlery.core.db_resilience:_standalone_session_settings",
        "sqlery.core.fork_safety:_DISOWNED_PG_CONNECTIONS",
        "sqlery.core.worker:_ORPHANED_LISTEN_CONNS",
        "sqlery.django_sqlery.lean:_converters",
        "sqlery.django_sqlery.lean:_statements",
        "sqlery.fastapi_sqlery.database:_async_engine",
        "sqlery.fastapi_sqlery.database:_async_session_factory",
        "sqlery.fastapi_sqlery.database:_engine",
    }
)

_PLAIN = (type(None), bool, int, float, str, bytes, timedelta)
_FUNCTIONS = (types.FunctionType, functools._lru_cache_wrapper)
#: Instructions that load a constant; an import's level and names are the last two before it.
#: Python 3.14 added the second, and 3.15 loads None with the third.
LOADS = ("LOAD_CONST", "LOAD_SMALL_INT", "LOAD_COMMON_CONSTANT")
_ANALYSIS = "=analysis"  # the manifest's key for it; no path has a "="
_SKIPPED = ("__annotations__", "__conditional_annotations__", "__classdictcell__", "__all__")


# ---------------------------------------------------------------------------
# What a module defines
# ---------------------------------------------------------------------------


class Definition:
    """What a module's compiled file says it defines, without running it."""

    def __init__(self, name: str, fresh: bool = False):
        spec = importlib.util.find_spec(name)
        #: What :meth:`_stores` found, by class; read from the manifest if the source is the same
        self.stores: dict[str, list[str]] = {}
        self.source = hashlib.sha256(Path(spec.origin).read_bytes()).hexdigest()
        known = {} if fresh else _manifest().get(name, {}).get(_ANALYSIS, {})
        self._known = known if known.get("source") == self.source else None
        self.code = code = spec.loader.get_code(name)
        self.functions: dict[str, set[types.CodeType]] = {}  # qualified name -> its bodies
        self.classes: set[str] = set()
        self.data: set[str] = set()  # NAME or Class.NAME that a plain assignment binds
        self.imports: dict[str, tuple[str, str | None]] = {}  # name -> (module, attribute)
        self.names: set[str] = set()  # every global or attribute the code mentions
        if self._known:
            self.imports = {k: (m, a) for k, (m, a) in self._known["imports"].items()}
        package = name if spec.submodule_search_locations else name.rpartition(".")[0]
        self._scan(code, "", package)

    def _scan(self, code: types.CodeType, prefix: str, package: str) -> None:
        nested = {c.co_name: c for c in code.co_consts if isinstance(c, types.CodeType)}
        for body in _codes(code):
            self.names.update(body.co_names)
        if self._known:
            stored = set(self._known["stores"].get(prefix, ()))
        else:
            stored = self._stores(code, prefix, package)
            # dunders differ by Python version, and none counts below
            self.stores[prefix] = sorted(n for n in stored if not n.startswith("__"))
        for body in (c for c in code.co_consts if isinstance(c, types.CodeType)):
            if body.co_name.startswith("<") or body.co_name == "__annotate__":
                continue
            path = prefix + body.co_name
            if body.co_flags & 0x02:  # CO_NEWLOCALS: a function; a class body has none
                self.functions.setdefault(path, set()).add(body)
            else:
                self.classes.add(path)
                self._scan(body, path + ".", package)
        self.data |= {
            prefix + name
            for name in stored
            if name not in nested and name not in _SKIPPED and not name.startswith("__")
        }

    def _stores(self, code: types.CodeType, prefix: str, package: str) -> set[str]:
        """Names the body binds; records its imports on the way."""
        stored, consts, module, attribute, whole = set(), [], None, None, False
        for op in dis.get_instructions(code):
            if op.opname in LOADS:
                consts.append(op.argval)
            elif op.opname == "IMPORT_NAME":
                level, wanted = consts[-2:]
                module, attribute = _absolute(op.argval, level, package), None
                whole = not wanted  # "import a.b" or "import a.b as c", not "from a import b"
            elif op.opname == "IMPORT_FROM":
                attribute = op.argval
            elif op.opname in ("STORE_NAME", "STORE_GLOBAL"):
                if module is None:
                    stored.add(op.argval)
                elif not prefix:
                    self.imports[op.argval] = (module, None if whole else attribute)
                if whole:
                    module = None
                attribute = None
            elif op.opname == "POP_TOP" and not whole:
                module = None
        return stored - set(self.imports)


def analysis(name: str) -> dict[str, Any]:
    """What reading a module's bytecode finds, for the manifest: it is slow, and every worker
    that starts would do it."""
    own = Definition(name, fresh=True)
    imports = {k: list(v) for k, v in sorted(own.imports.items())}
    return {"source": own.source, "stores": own.stores, "imports": imports}


def _codes(code: types.CodeType) -> Iterator[types.CodeType]:
    yield code
    for constant in code.co_consts:
        if isinstance(constant, types.CodeType):
            yield from _codes(constant)


def _absolute(name: str, level: int, package: str) -> str:
    if not level:
        return name
    base = package.rsplit(".", level - 1)[0] if level > 1 else package
    return f"{base}.{name}" if name else base


# ---------------------------------------------------------------------------
# Values as text
# ---------------------------------------------------------------------------


def _named(value: Any) -> str:
    return f"{value.__module__}.{value.__qualname__}"


def encode(value: Any) -> str:
    """A value as comparable text; only the type's name for what has no such text."""
    if isinstance(value, _PLAIN) and type(value) in _PLAIN:
        return repr(value)
    if isinstance(value, (tuple, list)):
        return f"{type(value).__name__}({', '.join(encode(item) for item in value)})"
    if isinstance(value, (set, frozenset)):
        return f"{type(value).__name__}({', '.join(sorted(encode(item) for item in value))})"
    if isinstance(value, dict):
        pairs = ", ".join(f"{encode(key)}: {encode(item)}" for key, item in value.items())
        return f"{type(value).__name__}({pairs})"
    if isinstance(value, re.Pattern):
        return f"re({value.pattern!r}, {value.flags})"
    if isinstance(value, type) or isinstance(value, _FUNCTIONS):
        return _named(value)
    if functions := _unbound(value):
        return f"{type(value).__name__}({', '.join(_named(f) for f in functions)})"
    if isinstance(value, PurePath):  # Python 3.13 defines it in pathlib._local, 3.14 in pathlib
        return f"<pathlib.{type(value).__name__}>"
    return f"<{type(value).__module__}.{type(value).__qualname__}>"


def _unbound(value: Any) -> list:
    """The functions inside a class attribute or a module variable; [] if it is none."""
    if isinstance(value, (staticmethod, classmethod)):
        return [value.__func__]
    if isinstance(value, property):
        return [f for f in (value.fget, value.fset, value.fdel) if f is not None]
    if isinstance(value, functools.cached_property):
        return [value.func]
    return [value] if isinstance(value, _FUNCTIONS) else []


def _layers(function: Any) -> list:
    """A function and what its decorators wrap, outermost first."""
    layers = [function]
    while (inner := getattr(layers[-1], "__wrapped__", None)) is not None and len(layers) < 20:
        layers.append(inner)
    return layers


def _layer(function: Any, innermost: bool) -> list:
    if not isinstance(function, types.FunctionType):
        return [encode(function) if isinstance(function, type) else f"<{type(function).__name__}>"]
    code = function.__code__
    cells = {
        name: encode(cell.cell_contents)
        for name, cell in zip(code.co_freevars, function.__closure__ or ())
        if not isinstance(cell.cell_contents, _FUNCTIONS)
    }
    where = "" if innermost else f"{Path(code.co_filename).name}:{code.co_qualname}"
    defaults = [encode(value) for value in function.__defaults__ or ()]
    keywords = {name: encode(value) for name, value in (function.__kwdefaults__ or {}).items()}
    return [where, defaults, keywords, cells]


def describe(function: Any) -> list | None:
    """Decorators with their arguments, and argument defaults; None when there are none."""
    layers = _layers(function)
    found = [_layer(layer, layer is layers[-1]) for layer in layers]
    return None if found == [["", [], {}, {}]] else found


# ---------------------------------------------------------------------------
# The comparison
# ---------------------------------------------------------------------------


@functools.cache
def _manifest() -> dict[str, dict[str, Any]]:
    return json.loads(MANIFEST.read_text())


@functools.cache
def definition(name: str) -> Definition:
    return Definition(name)


_MISSING = object()


def _resolve(module: Any, path: str) -> Any:
    """What ``path`` holds now, as stored: descriptors are not called."""
    owner, _, name = path.rpartition(".")
    if owner:
        for part in owner.split("."):
            module = vars(module).get(part, _MISSING)
            if not isinstance(module, type):
                return _MISSING
    return vars(module).get(name, _MISSING)


def _functions(module: Any, own: Definition, known: dict) -> Iterator[str]:
    for path, bodies in own.functions.items():
        found = _unbound(_resolve(module, path))
        codes = [getattr(_layers(function)[-1], "__code__", None) for function in found]
        if not found or any(code not in bodies for code in codes):
            yield path
        elif known.get(path) != _describe_all(found):
            yield f"{path} (its defaults or decorators)"


def _describe_all(functions: list) -> list | None:
    found = [describe(function) for function in functions]
    return found if any(found) else None


def _classes(module: Any, own: Definition) -> Iterator[str]:
    for path in own.classes:
        cls = _resolve(module, path)
        if not isinstance(cls, type) or (cls.__module__, cls.__qualname__) != (
            module.__name__,
            path,
        ):
            if not path.endswith(".Meta"):  # Django keeps it as _meta
                yield path
            continue
        for name, value in vars(cls).items():
            if f"{path}.{name}" in own.functions:
                continue
            for function in _unbound(value):
                code = getattr(_layers(function)[-1], "__code__", None)
                if code is not None and _foreign_file(code.co_filename):
                    yield f"{path}.{name}"


def _data(module: Any, own: Definition, known: dict) -> Iterator[str]:
    now = _values(module, own)
    for path in sorted({*now, *(path for path in known if isinstance(known[path], str))}):
        if now.get(path) != known.get(path):
            yield path


def _values(module: Any, own: Definition) -> dict[str, str]:
    """Constants, class attributes and tables of a module, as text."""
    out = {}
    for path in own.data:
        value = _resolve(module, path)
        if value is _MISSING or f"{module.__name__}:{path}" in STATE:
            continue
        text = encode(value)
        if "." not in path or not text.startswith(("<django.", "<sqlalchemy.orm.")):
            out[path] = text  # a column of a model is in its table, below
    for path in own.classes:
        cls = _resolve(module, path)
        if (table := _table(cls)) is not None:
            out[f"{path} (its table)"] = table
    for name, expected in _FOLLOWS.get(module.__name__, {}).items():
        if name in out and getattr(module, name) == expected(module):
            del out[name]
    return out


def _table(cls: Any) -> str | None:
    """Table, columns and order of a model class; None for another class."""
    if (options := getattr(cls, "_meta", None)) is not None and hasattr(options, "db_table"):
        columns = [field.column for field in options.local_concrete_fields]
        managers = [_named(type(manager)) for manager in options.managers]
        return encode((options.db_table, columns, list(options.ordering), managers))
    table = getattr(cls, "__table__", None)
    return (
        None if table is None else encode((table.name, [column.name for column in table.columns]))
    )


def _retryable(module: Any) -> tuple:
    names = ("_django_OperationalError", "_django_DatabaseError")
    names += ("_sa_OperationalError", "_sa_DBAPIError")
    installed = tuple(getattr(module, name) for name in names)
    return tuple(error for error in installed if error is not None) or (Exception,)


def _imports(module: Any, own: Definition) -> Iterator[str]:
    for name, (origin, attribute) in own.imports.items():
        value = vars(module).get(name, _MISSING)
        if f"{module.__name__}:{name}" in STATE:
            continue
        source = sys.modules.get(origin)
        if attribute is None:
            top = sys.modules.get(origin.partition(".")[0])
            if value is source or value is top:
                continue
        elif source is not None:
            wanted = getattr(source, attribute, _MISSING)
            if wanted is value or (
                wanted is _MISSING and value is sys.modules.get(f"{origin}.{attribute}")
            ):
                continue
        if source is None and (value is None or value is _MISSING):
            continue  # an optional package that is not installed
        yield name


_KNOWN = ("django", "sqlalchemy", "sqlmodel", "pydantic", "pydantic_core", "psycopg", "psycopg_c")
_STDLIB = os.path.dirname(os.__file__) + os.sep


@functools.cache
def _libraries() -> tuple[str, ...]:
    """Folders of sqlery and of the packages that build its classes."""
    files = [getattr(sys.modules.get(name), "__file__", None) for name in _KNOWN]
    return (PACKAGE, *(os.path.dirname(file) + os.sep for file in files if file))


def _foreign_file(filename: str) -> bool:
    if filename.startswith(("<", *_libraries())):
        return False
    inside = filename.removeprefix(_STDLIB)
    return inside == filename or inside.startswith(("site-packages", "dist-packages"))


def _outside(module: Any, name: str) -> str | None:
    """Who replaced ``module.name``, a function or class of another package; None if nobody."""
    value = getattr(module, name, None)
    if isinstance(value, types.FunctionType):
        foreign = _foreign_file(value.__code__.co_filename)
        root = os.path.dirname(getattr(module, "__file__", None) or _STDLIB)
        if foreign and not value.__code__.co_filename.startswith(root):
            return _named(value)
        return None
    if isinstance(value, types.MethodType):
        value = type(value.__self__)
    if not callable(value):
        return None
    origin = (getattr(value, "__module__", None) or "builtins").partition(".")[0]
    own = module.__name__.partition(".")[0]
    if origin in (own, *_KNOWN) or origin.lstrip("_") == own or origin in sys.stdlib_module_names:
        return None
    return f"{origin}.{getattr(value, '__qualname__', name)}"


def other_packages(mode: str) -> dict[str, set[str]]:
    """Functions and classes outside sqlery that the reproduced code may call, by module."""
    modules: set[str] = set()
    names: set[str] = set()
    for name in REPRODUCED[mode]:
        if name in sys.modules:
            own = definition(name)
            names |= own.names
            for origin, attribute in own.imports.values():
                modules |= {origin, f"{origin}.{attribute}"}
    out = {}
    for name in modules:
        module = sys.modules.get(name)
        if module is not None and name.partition(".")[0] not in ("sqlery", "__future__", "typing"):
            here = vars(module)
            # asking a module for every name is slow; one with __getattr__ may have more than it shows
            asked = names if "__getattr__" in here else names & here.keys()
            used = {n for n in asked if callable(getattr(module, n, None))}
            if used:
                out[name] = used
    return out


def of_module(name: str) -> Iterator[str]:
    """Everything that is no longer as the module ``name`` defines it."""
    module, own = sys.modules[name], definition(name)
    known = _manifest().get(name, {})
    yield from _functions(module, own, known)
    yield from _classes(module, own)
    yield from _data(module, own, known)
    yield from _imports(module, own)


def replaced(mode: str) -> Iterator[str]:
    """The names of what the project has replaced, for ``django`` or ``standalone``."""
    for name in REPRODUCED[mode]:
        if name in sys.modules:
            for path in of_module(name):
                yield f"{name}.{path}"
    for name, used in other_packages(mode).items():
        for attribute in sorted(used):
            if (by := _outside(sys.modules[name], attribute)) is not None:
                yield f"{name}.{attribute} (by {by})"


#: Values that follow from the packages that are installed: how to compute them. Not in the
#: manifest, so another value is a replaced one.
_FOLLOWS = {
    "sqlery.core.db_resilience": {"_RETRYABLE_EXC": _retryable},
    "sqlery.core.scheduler": {
        "_PSYCOPG_AVAILABLE": lambda module: bool(sys.modules.get("psycopg"))
    },
    "sqlery.core.worker": {"_psycopg_available": lambda module: module._psycopg is not None},
}


# ---------------------------------------------------------------------------
# The manifest
# ---------------------------------------------------------------------------


def manifest_of(name: str) -> dict[str, Any]:
    """The manifest's entry for a module, from the module as it is loaded now."""
    module, own = sys.modules[name], definition(name)
    out: dict[str, Any] = {}
    for path in own.functions:
        if (found := _describe_all(_unbound(_resolve(module, path)))) is not None:
            out[path] = found
    out.update(_values(module, own))
    out[_ANALYSIS] = analysis(name)
    return dict(sorted(out.items()))


def load(mode: str) -> dict[str, dict]:
    """Import every reproduced module of a mode; their entries."""
    for name in REPRODUCED[mode]:
        importlib.import_module(name)
    return {name: manifest_of(name) for name in REPRODUCED[mode]}


def write() -> None:
    """Write ``originals.json`` from two fresh interpreters, one per mode."""
    code = (
        "import json, sys\n"
        "if sys.argv[1] == 'django':\n"
        "    import django\n"
        "    from django.conf import settings\n"
        "    settings.configure(INSTALLED_APPS=['django.contrib.contenttypes',"
        " 'django.contrib.auth', 'sqlery.django_sqlery'],"
        " DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': 'none.db'}})\n"
        "    django.setup()\n"
        "from sqlery.native import originals\n"
        "print('=>' + json.dumps(originals.load(sys.argv[1])))"
    )
    merged: dict[str, dict] = {}
    for mode in REPRODUCED:
        done = subprocess.run(
            [sys.executable, "-c", code, mode], check=True, capture_output=True, text=True
        )
        for name, entry in json.loads(done.stdout.rsplit("=>", 1)[1]).items():
            if merged.setdefault(name, entry) != entry:
                old = merged[name]
                wrong = [k for k in {*old, *entry} if old.get(k) != entry.get(k)]
                raise SystemExit(f"{name} differs by mode, name it in STATE: {wrong}")
    MANIFEST.write_text(json.dumps(dict(sorted(merged.items())), indent=1) + "\n")


if __name__ == "__main__":
    logging.disable()
    write()
