"""Every module of the package must import (#99): a dead one, like the old ``sqlery/api.py``,
is noticed here instead of staying in the package for years.

Each mode runs in its own interpreter, since the mode is fixed by the first import.
"""

import json
import os
import subprocess
import sys

import pytest

# Modules that cannot be imported today, found when this test was written. They are listed, not
# hidden: the test also fails when one of them starts to import (or is deleted), so that the list
# only ever shrinks. Do not add to it; fix or delete the module instead.
KNOWN_DEAD = {
    "sqlery.django_sqlery.management.commands.cleanup_jobs",
    "sqlery.management.commands.cleanup_jobs",
    "sqlery.management.commands.daemon",
    "sqlery.management.commands.workers",
}

# Scripts, and a module behind an optional dependency.
NOT_IMPORTABLE_BY_DESIGN = {
    "sqlery.django_sqlery.libsql_backend.base",  # needs the ``libsql`` extra
}

# Django-only modules outside ``sqlery.django_sqlery`` (they re-export from it or use the ORM).
DJANGO_ONLY = {
    "sqlery.admin",
    "sqlery.compat.scheduler",
    "sqlery.executor",
    "sqlery.lambda_handler",
    "sqlery.middleware",
    "sqlery.models",
    "sqlery.triggers",
    "sqlery.webhooks",
    "sqlery.worker_pool",
}
DJANGO_ONLY_PACKAGES = ("sqlery.django_sqlery.", "sqlery.management.")

_WALK = """
import importlib, json, pkgutil, sys
{setup}
import sqlery
failed, names = {{}}, []
skip = tuple(json.loads(sys.argv[1]))
for info in pkgutil.walk_packages(sqlery.__path__, "sqlery.", onerror=lambda name: None):
    name = info.name
    if name.endswith("__main__") or (skip and name.startswith(skip)):
        continue
    names.append(name)
    try:
        importlib.import_module(name)
    except BaseException as exc:
        failed[name] = f"{{type(exc).__name__}}: {{exc}}"
print("RESULT" + json.dumps([names, failed]))
"""


def _walk(setup, env, skip, cwd):
    out = subprocess.run(
        [sys.executable, "-c", _WALK.format(setup=setup), json.dumps(skip)],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,  # importing the dashboard writes its key under the working directory
        env={**os.environ, "SQLERY_DASHBOARD_API_KEY": "k", **env},
    )
    lines = [line for line in out.stdout.splitlines() if line.startswith("RESULT")]
    assert lines, out.stderr[-2000:]
    return json.loads(lines[-1][len("RESULT"):])


def test_every_module_imports_in_django_mode(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    names, failed = _walk(
        "import django; django.setup()",
        {"DJANGO_SETTINGS_MODULE": "tests.settings", "PYTHONPATH": root},
        [],
        tmp_path,
    )
    assert "sqlery.core.worker" in names  # the walk really went through the package
    for name in NOT_IMPORTABLE_BY_DESIGN:
        failed.pop(name, None)
    dead = {name: failed.pop(name) for name in KNOWN_DEAD if name in failed}
    assert failed == {}
    assert set(dead) == KNOWN_DEAD, "fixed or deleted: take it off KNOWN_DEAD"


def test_every_standalone_module_imports_without_django_settings(tmp_path):
    pytest.importorskip("sqlmodel")
    env = {"SQLERY_FORCE_STANDALONE": "1", "DJANGO_SETTINGS_MODULE": ""}
    names, failed = _walk("", env, list(DJANGO_ONLY_PACKAGES), tmp_path)
    assert "sqlery.fastapi_sqlery.app" in names
    assert {n: e for n, e in failed.items() if n not in DJANGO_ONLY} == {}
