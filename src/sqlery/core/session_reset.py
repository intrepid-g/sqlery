"""Leave nothing of a job behind on the PostgreSQL connections the next job will use (#67).

A prefork child keeps its connections from job to job. A failed statement, an open transaction
or a dead connection never reaches the next job (rollback, health checks), but session state
would: settings (``SET search_path``), role, temporary tables, advisory locks. After each job
that state is cleared and what is normally set when connecting is set again. A connection that
cannot be cleaned, or whose job failed, is closed instead.

Only connections sqlery knows are covered: Django's, and the standalone engine's. SQLite is left
alone (it has no such session, apart from PRAGMAs).
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: ``DISCARD ALL`` without what the driver manages itself (prepared statements) or what is only
#: a cache (plans), so that it can run as one round trip.
RESET_SESSION_SQL = (
    "CLOSE ALL; SET SESSION AUTHORIZATION DEFAULT; RESET ALL; UNLISTEN *; "
    "SELECT pg_advisory_unlock_all(); DISCARD TEMP; DISCARD SEQUENCES"
)


def finish_job_sessions(discard: bool) -> None:
    """Clean this process's PostgreSQL sessions after a job; close them all if ``discard``.

    Never raises: a session that cannot be cleaned is closed.
    """
    for conn in _django_postgres_connections():
        try:
            if discard or conn.in_atomic_block or not conn.get_autocommit():
                _drop_django(conn)
            else:
                _clean_django(conn)
        except Exception as e:
            logger.warning(f"Could not clean a DB session after a job; closing it: {e}")
            _drop_django(conn)
    engine = _standalone_postgres_engine()
    if engine is not None:
        try:
            # A connection the job still holds cannot be cleaned: start a new pool.
            if discard or engine.pool.checkedout() > 0:
                engine.dispose()
            else:
                _clean_engine(engine)
        except Exception as e:
            logger.warning(f"Could not clean the DB pool after a job; replacing it: {e}")
            engine.dispose()


def _django_postgres_connections() -> list:
    try:
        from django.conf import settings
        from django.db import connections

        if not settings.configured:
            return []
        return [
            conn
            for conn in connections.all(initialized_only=True)
            if conn.vendor == "postgresql" and conn.connection is not None
        ]
    except Exception:  # Django missing, or configured without a database
        return []


def _clean_django(conn) -> None:
    from django.db.backends.signals import connection_created

    from .db_resilience import job_session_settings_sql

    # One transaction, so one commit per job. The driver's cursor: not a query of the project.
    with conn.connection.cursor() as cursor:
        cursor.execute("BEGIN; " + RESET_SESSION_SQL)
    # What Django and the project do on connect: time zone, role, connection_created handlers.
    if getattr(conn, "pool", None):
        conn._configure_connection(conn.connection)  # Django leaves this to its pool
    conn.init_connection_state()
    connection_created.send(sender=conn.__class__, connection=conn)
    own_settings = job_session_settings_sql(conn)  # last, as when a job child first connects
    with conn.connection.cursor() as cursor:
        cursor.execute("; ".join([*own_settings, "COMMIT"]))


def _drop_django(conn) -> None:
    """Close the session itself: ``close()`` alone would return it to Django's pool, if any."""
    try:
        conn.connection.close()
    except Exception:
        logger.debug("Closing a DB session failed", exc_info=True)
    try:
        conn.close()  # inside an atomic block Django defers this; the session is gone anyway
    except Exception:
        conn.connection = None


def _standalone_postgres_engine():
    try:
        from sqlery.fastapi_sqlery import database
    except ImportError:
        return None
    engine = database._engine
    return engine if engine is not None and engine.dialect.name == "postgresql" else None


def _clean_engine(engine) -> None:
    from .db_resilience import standalone_session_settings_sql

    sql = "; ".join([RESET_SESSION_SQL, *standalone_session_settings_sql()])
    held = []
    try:
        for _ in range(engine.pool.checkedin()):
            held.append(engine.raw_connection())
        for conn in held:
            if conn.driver_connection.autocommit:  # the job changed it: not the pool's default
                conn.invalidate()
                continue
            with conn.cursor() as cursor:
                cursor.execute(sql)
            conn.commit()
    finally:
        for conn in held:
            conn.close()
