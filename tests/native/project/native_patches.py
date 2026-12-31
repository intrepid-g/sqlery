"""Replaces everything the reproduced modules define, one thing at a time.

What there is to replace is read from the source text, not from ``originals``. Prints, as JSON,
how many replacements there were and the ones that were not noticed.
"""

import ast
import functools
import inspect
import json
import sys

from sqlery.core import worker_runner

worker_runner.setup_project(create_schema=False)

from sqlery.compat import is_django_mode  # noqa: E402
from sqlery.native import originals  # noqa: E402

MODE = "django" if is_django_mode() else "standalone"
KNOWN = {  # not looked at as such: columns are compared through the table, imports for typing
    "django.db.models.query_utils",
    "django.db.models.fields.related_descriptors",
    "django.db.models.fields.composite",
    "django.db.models.manager",
    "sqlalchemy.orm.attributes",
}


def statements(body):
    """Statements at this level, also those behind ``if``, ``try``, ``with`` and ``for``."""
    for node in body:
        yield node
        for part in ("body", "orelse", "finalbody", "handlers"):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                yield from statements(getattr(node, part, []))


def names(target):
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for item in target.elts:
            yield from names(item)


def defined(body, prefix=""):
    for node in statements(body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield prefix + node.name, "function"
        elif isinstance(node, ast.ClassDef):
            if node.name != "Meta":
                yield prefix + node.name, "class"
                yield from defined(node.body, f"{prefix}{node.name}.")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                for name in names(target):
                    yield prefix + name, "value"
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and not prefix:
            for alias in node.names:
                yield alias.asname or alias.name.partition(".")[0], "import"


def owner_of(module, path):
    owner = module
    *parts, name = path.split(".")
    for part in parts:
        owner = vars(owner)[part]
    return owner, name


def wrapped(value):
    function = getattr(value, "__func__", None) or getattr(value, "fget", None) or value

    @functools.wraps(function)
    def patch(*args, **kwargs):
        return function(*args, **kwargs)

    return patch


def replacements(kind, value):
    if kind == "function":
        return [lambda *a, **k: None, wrapped(value)]
    if kind == "class":
        return [type(value)(value.__name__, (value,), {}) if type(value) is type else object]
    return [("something else",)]


def noticed(module, path):
    base = path.rpartition(".")[0]
    seen = [name.split(" (")[0] for name in originals.of_module(module.__name__)]
    return path in seen or f"{base}.{path.rpartition('.')[2]}" in seen


def main():
    tried, missed, unclassified = 0, [], []
    for name in originals.REPRODUCED[MODE]:
        __import__(name)
    assert not list(originals.replaced(MODE)), list(originals.replaced(MODE))
    for module_name in originals.REPRODUCED[MODE]:
        module = sys.modules[module_name]
        own = originals.definition(module_name)
        tree = ast.parse(inspect.getsource(module))
        for path, kind in sorted(set(defined(tree.body))):
            if f"{module_name}:{path}" in originals.STATE:
                continue
            if kind == "value" and path.rpartition(".")[2].startswith("__"):
                continue  # __tablename__ and the like: read once, when the class is made
            owner, last = owner_of(module, path)
            if last not in vars(owner):  # imported for typing, deleted, or a pydantic field
                if kind == "function":
                    missed.append(f"{module_name}.{path}: not there")
                continue
            value = vars(owner)[last]
            if kind == "value" and type(value).__module__ in KNOWN:
                continue
            for new in replacements(kind, value):
                (
                    type.__setattr__(owner, last, new)
                    if isinstance(owner, type)
                    else setattr(owner, last, new)
                )
                tried += 1
                if not noticed(module, path):
                    missed.append(f"{module_name}.{path} ({kind})")
                (
                    type.__setattr__(owner, last, value)
                    if isinstance(owner, type)
                    else setattr(owner, last, value)
                )
        known = {*own.functions, *own.classes, *own.data, *own.imports}
        for name in vars(module):
            if not name.startswith("__") and name not in known:
                child = sys.modules.get(f"{module_name}.{name}")
                if child is None or child is not vars(module)[name]:
                    unclassified.append(f"{module_name}.{name}")
    for module_name, used in originals.other_packages(MODE).items():
        module = sys.modules[module_name]
        for name in used:
            value = getattr(module, name)
            setattr(module, name, lambda *a, **k: value)
            tried += 1
            try:
                seen = originals._outside(module, name)
            except Exception:  # it uses the function itself: the launcher refuses then too
                seen = "failed"
            setattr(module, name, value)
            if not seen:
                missed.append(f"{module_name}.{name}")
    left = list(originals.replaced(MODE))
    print("=>" + json.dumps([tried, missed, unclassified, left]))


main()
