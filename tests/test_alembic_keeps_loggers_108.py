"""#108: migrations that run inside a process leave its loggers on."""

import logging
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_loggers_work_after_a_migration_in_the_same_process(tmp_path, monkeypatch):
    pytest.importorskip("alembic.config")
    from alembic.config import Config

    from alembic import command

    logger = logging.getLogger("sqlery.core.worker")
    monkeypatch.setenv("SQLERY_DATABASE_URL", f"sqlite:///{tmp_path / 'q.db'}")
    monkeypatch.setenv("SQLERY_FORCE_STANDALONE", "1")
    config = Config(str(REPO / "alembic.ini"))
    config.set_main_option("script_location", str(REPO / "alembic"))

    # A handler of its own: the configuration replaces the root handler, caplog's too.
    heard = []
    handler = logging.Handler()
    handler.emit = lambda record: heard.append(record.getMessage())
    logger.addHandler(handler)
    try:
        command.current(config)
        logger.warning("still heard")
    finally:
        logger.removeHandler(handler)
    assert heard == ["still heard"]
