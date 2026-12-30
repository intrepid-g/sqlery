"""#68: the sync worker LISTENs with a SQLAlchemy URL, and never logs the password."""

import logging
import os
from unittest.mock import patch

import pytest

from sqlery.core.pg_notify import describe_connect_error, libpq_url
from sqlery.core.worker import WorkerProcess
from tests.pg_url import sqlalchemy_pg_url

PG_URL = os.environ.get("SQLERY_TEST_PG_URL")


def _open_listener(url):
    worker = WorkerProcess(queues=["default"], backend=object())
    values = {"SQLERY_PG_NOTIFY": True, "DATABASE_URL": url}
    with patch("sqlery.core.worker.get_config", side_effect=lambda k, d=None: values.get(k, d)):
        worker._open_listen_conn()
    return worker


@pytest.mark.parametrize(
    "url, expected",
    [
        ("postgresql+psycopg://u:p@h/db", "postgresql://u:p@h/db"),
        ("postgres+asyncpg://u:p@h/db", "postgres://u:p@h/db"),
        ("postgresql://u:p+x://y@h/db", "postgresql://u:p+x://y@h/db"),
    ],
)
def test_the_driver_suffix_is_removed(url, expected):
    assert libpq_url(url) == expected


def test_the_worker_connects_with_a_libpq_url():
    with patch("sqlery.core.worker._psycopg.connect") as connect:
        _open_listener("postgresql+psycopg://u:p@h/db")
    assert connect.call_args.args == ("postgresql://u:p@h/db",)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg+bad://u:s3cret@h/db",  # libpq quotes the whole URL back
        "postgresql://u:s3cret/more@h/db",  # an unescaped slash: libpq quotes a fragment
    ],
)
def test_a_bad_url_does_not_log_the_password(url, caplog):
    with caplog.at_level(logging.DEBUG):
        worker = _open_listener(url)
    assert worker._listen_conn is None
    assert "failed to open LISTEN connection" in caplog.text
    assert "s3cret" not in caplog.text


def test_credentials_are_removed_from_other_errors():
    text = describe_connect_error(OSError("a postgresql://u:s3@cret@h/db b password='s3 cret' c"))
    assert "cret" not in text and "s3" not in text
    assert text.startswith("OSError: a ") and text.endswith(" c")


@pytest.mark.postgres
@pytest.mark.skipif(not PG_URL, reason="SQLERY_TEST_PG_URL not set")
def test_a_sqlalchemy_url_receives_notifications():
    import psycopg

    worker = _open_listener(sqlalchemy_pg_url(PG_URL))
    try:
        assert worker._listen_conn is not None
        with psycopg.connect(PG_URL, autocommit=True) as conn:
            conn.execute("NOTIFY sqlery_job_default")
        assert list(worker._listen_conn.notifies(timeout=5, stop_after=1))
    finally:
        worker._close_listen_conn()
