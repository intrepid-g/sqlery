"""#85: ``initialize()`` leaves an option alone that its caller does not name (standalone)."""

from __future__ import annotations

import pytest

from sqlery import compat
from sqlery.fastapi_sqlery import database
from sqlery.fastapi_sqlery.config import StandaloneConfig

OPTIONS = {  # argument -> (config key, another value, default)
    "worker_queues": ("WORKER_QUEUES", ["mail"], ["default"]),
    "enable_daemon": ("ENABLE_DAEMON", False, True),
    "daemon_check_interval": ("DAEMON_CHECK_INTERVAL", 3, 10),
    "pool_size": ("POOL_SIZE", 2, 5),
    "max_overflow": ("MAX_OVERFLOW", 1, 10),
    "pool_timeout": ("POOL_TIMEOUT", 7, 30),
    "pool_recycle": ("POOL_RECYCLE", 60, 1800),
}
POOL = ("pool_size", "max_overflow", "pool_timeout", "pool_recycle")


@pytest.fixture
def pool_args(monkeypatch):
    """Standalone mode with a fresh config; returns what the engine was asked to use."""
    monkeypatch.setenv("SQLERY_FORCE_STANDALONE", "1")
    monkeypatch.setattr(compat, "_config", None)
    seen = {}
    monkeypatch.setattr(
        database, "init_database", lambda url, **kw: seen.update({name: kw[name] for name in POOL})
    )
    return seen


def _config():
    return {name: compat.get_config(key) for name, (key, _v, _d) in OPTIONS.items()}


def test_without_any_value_the_defaults_apply(pool_args):
    compat.initialize(database_url="sqlite://")
    assert _config() == {name: default for name, (_k, _v, default) in OPTIONS.items()}
    assert pool_args == {name: OPTIONS[name][2] for name in POOL}


def test_a_value_set_earlier_is_kept(pool_args):
    for key, value, _default in OPTIONS.values():
        compat.set_config(key, value)
    compat.initialize(database_url="sqlite://")
    assert _config() == {name: value for name, (_k, value, _d) in OPTIONS.items()}
    assert pool_args == {name: OPTIONS[name][1] for name in POOL}


def test_an_environment_variable_is_kept(pool_args, monkeypatch):
    monkeypatch.setenv("SQLERY_POOL_SIZE", "2")
    monkeypatch.setenv("DJANGO_SQL_JOBS_CHECK_INTERVAL", "3")
    monkeypatch.setattr(compat, "_config", StandaloneConfig())
    compat.initialize(database_url="sqlite://")
    assert (pool_args["pool_size"], compat.get_config("DAEMON_CHECK_INTERVAL")) == (2, 3)


def test_an_argument_wins(pool_args):
    for key, _value, default in OPTIONS.values():
        compat.set_config(key, default)
    compat.initialize(database_url="sqlite://", **{n: v for n, (_k, v, _d) in OPTIONS.items()})
    assert _config() == {name: value for name, (_k, value, _d) in OPTIONS.items()}
    compat.initialize(database_url="sqlite://", worker_queues=[])
    assert compat.get_config("WORKER_QUEUES") == ["default"]
