"""#84: in Django mode LISTEN connects with the parameters of the ORM connection.

``OPTIONS`` (sslmode, sslrootcert, service, ...) used to be left out. The tests with a server
run against ``SQLERY_TEST_PG_URL``. ``SQLERY_TEST_PG_TLS_URL`` may name one more server that
accepts only TLS connections with a client certificate (``sslmode=verify-full``,
``sslrootcert``, ``sslcert`` and ``sslkey`` in the URL).
"""

from __future__ import annotations

import logging
import os
from unittest.mock import patch

import pytest
from django.db import connection

from sqlery.core import worker as worker_mod
from sqlery.core.pg_notify import resolve_pg_dsn
from sqlery.core.worker import WorkerProcess

psycopg = pytest.importorskip("psycopg")
from django.db.backends.postgresql.base import DatabaseWrapper  # noqa: E402

PG_URL = os.environ.get("SQLERY_TEST_PG_URL")
TLS_URL = os.environ.get("SQLERY_TEST_PG_TLS_URL")
needs_tls = pytest.mark.skipif(not TLS_URL, reason="SQLERY_TEST_PG_TLS_URL not set")
needs_pg = pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set")


def _orm(name="", options=None, **settings):
    """A Django connection (not opened) with these DATABASES settings."""
    full = {**connection.settings_dict, "ENGINE": "django.db.backends.postgresql", "NAME": name,
            "USER": "", "PASSWORD": "", "HOST": "", "PORT": "", "OPTIONS": options or {}}
    full.update(settings)
    return DatabaseWrapper(full, "default")


def _orm_from_url(url, **other_options):
    """The settings for ``url``, with its ssl parameters in OPTIONS."""
    params = psycopg.conninfo.conninfo_to_dict(url)
    options = {k: v for k, v in params.items() if k.startswith("ssl")} | other_options
    return _orm(params["dbname"], options, USER=params["user"], PASSWORD=params["password"],
                HOST=params["host"], PORT=str(params["port"]))


@pytest.fixture
def listen(monkeypatch):
    """Open the LISTEN connection of a sync worker whose Django has this connection."""
    monkeypatch.setattr(worker_mod.logger, "disabled", False)  # alembic's logging setup does
    opened = []

    def open_with(orm):
        worker = WorkerProcess(queues=["default"], backend=object())
        settings = {"SQLERY_PG_NOTIFY": True}
        with (
            patch("sqlery.core.worker.connections", {"default": orm}),
            patch("sqlery.core.worker.get_config", side_effect=settings.get),
        ):
            worker._open_listen_conn()
        opened.append(worker)
        return worker._listen_conn

    yield open_with
    for worker in opened:
        worker._close_listen_conn()


def _async_dsn(orm):
    """What the listener of AsyncWorker connects with."""
    with (
        patch("django.db.connections", {"default": orm}),
        patch("sqlery.compat.get_config", side_effect=lambda k, d=None: d),
    ):
        return resolve_pg_dsn()


def _sync_dsn(orm, listen):
    with patch("sqlery.core.worker._psycopg.connect") as connect:
        listen(orm)
    return connect.call_args.args[0]


@pytest.fixture(params=["sync worker", "async worker"])
def dsn_of(request, listen):
    if request.param == "sync worker":
        return lambda orm: _sync_dsn(orm, listen)
    return _async_dsn


def test_the_options_are_passed_on(dsn_of):
    options = {"sslmode": "verify-full", "sslrootcert": "/etc/my ca.pem", "connect_timeout": 7,
               "options": "-c search_path=jobs"}
    dsn = dsn_of(_orm("jobs", options, USER="u", PASSWORD="p'w d", HOST="h", PORT="6432"))
    got = psycopg.conninfo.conninfo_to_dict(dsn)
    assert got.pop("client_encoding") == "UTF8"  # as the ORM asks for
    assert {k: str(v) for k, v in got.items()} == {
        "dbname": "jobs", "user": "u", "password": "p'w d", "host": "h", "port": "6432",
        "sslmode": "verify-full", "sslrootcert": "/etc/my ca.pem", "connect_timeout": "7",
        "options": "-c search_path=jobs",
    }


def test_options_that_are_not_for_libpq_are_left_out(dsn_of):
    options = {"pool": True, "isolation_level": 2, "server_side_binding": True,
               "assume_role": "r", "prepare_threshold": 3, "sslmode": "require"}
    got = psycopg.conninfo.conninfo_to_dict(dsn_of(_orm("jobs", options)))
    assert got == {"dbname": "jobs", "client_encoding": "UTF8", "sslmode": "require"}


def test_a_failed_connection_does_not_log_the_password(listen, caplog):
    orm = _orm("db", {"connect_timeout": 2}, USER="u", PASSWORD="s3cret", HOST="127.0.0.1",
               PORT="1")
    with caplog.at_level(logging.DEBUG):
        assert listen(orm) is None
    assert "failed to open LISTEN connection" in caplog.text
    assert "s3cret" not in caplog.text


def _receives(conn, sender_dsn):
    with psycopg.connect(sender_dsn, autocommit=True) as sender:
        sender.execute("NOTIFY sqlery_job_default")
    return len(list(conn.notifies(timeout=30, stop_after=1))) == 1


@pytest.mark.postgres
@needs_pg
def test_a_service_file_is_used(listen, tmp_path, monkeypatch):
    params = psycopg.conninfo.conninfo_to_dict(PG_URL)
    service = tmp_path / "pg_service.conf"
    service.write_text("[jobs]\n" + "".join(f"{k}={v}\n" for k, v in params.items()))
    monkeypatch.setenv("PGSERVICEFILE", str(service))
    orm = _orm("", {"service": "jobs"})

    assert _receives(listen(orm), PG_URL)
    with psycopg.connect(_async_dsn(orm)) as conn:
        assert conn.info.dbname == params["dbname"]


@pytest.mark.postgres
@needs_tls
def test_a_server_that_requires_tls(listen):
    orm = _orm_from_url(TLS_URL)

    conn = listen(orm)
    assert conn is not None and conn.pgconn.ssl_in_use
    assert _receives(conn, TLS_URL)
    with psycopg.connect(_async_dsn(orm)) as conn:
        assert conn.pgconn.ssl_in_use


@pytest.mark.postgres
@needs_tls
def test_a_server_that_fails_verification_is_refused(listen, caplog):
    """The client certificate is no authority for the server's: verify-full must not connect."""
    params = psycopg.conninfo.conninfo_to_dict(TLS_URL)
    orm = _orm_from_url(TLS_URL, sslrootcert=params["sslcert"])

    assert listen(orm) is None
    assert "certificate verify failed" in caplog.text
    with pytest.raises(psycopg.OperationalError, match="certificate verify failed"):
        psycopg.connect(_async_dsn(orm))
