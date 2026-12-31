"""#85: LISTEN is used with every engine that is PostgreSQL, whatever its name."""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg")

from tests.test_listen_connection_params_84 import _orm, dsn_of, listen  # noqa: E402, F401


@pytest.mark.parametrize(
    "engine",
    [
        "django.contrib.gis.db.backends.postgis",
        "django.db.backends.postgresql",
        "my_project.db",
    ],
)
def test_the_name_of_the_engine_does_not_matter(dsn_of, engine):  # noqa: F811
    assert "dbname=jobs" in dsn_of(_orm("jobs", ENGINE=engine))


def test_another_database_is_left_alone(listen):  # noqa: F811
    from django.db.backends.sqlite3.base import DatabaseWrapper

    settings = _orm(":memory:", ENGINE="my_postgresql_tools.sqlite").settings_dict
    assert listen(DatabaseWrapper(settings, "default")) is None
