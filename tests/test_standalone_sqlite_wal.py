"""Standalone mode on a SQLite file: a reader does not wait for a writer (as in Django mode)."""

import os
import sqlite3
import subprocess
import sys

import pytest

START = """
import sys
from sqlery.compat import initialize, set_config
set_config("SQLITE_WAL_MODE", sys.argv[2] == "on")
initialize(database_url="sqlite:///" + sys.argv[1], enable_daemon=False)
"""


def start(path, wal="on"):
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    return subprocess.run(
        [sys.executable, "-c", START, str(path), wal],
        env=env, capture_output=True, text=True, timeout=120,
    )  # fmt: skip


@pytest.mark.parametrize("wal, mode", [("on", "wal"), ("off", "delete")])
def test_the_setting_decides_the_journal_mode(tmp_path, wal, mode):
    done = start(tmp_path / "jobs.db", wal)
    assert done.returncode == 0, done.stderr
    with sqlite3.connect(tmp_path / "jobs.db") as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == (mode,)


def test_a_process_starts_while_another_one_writes(tmp_path):
    path = tmp_path / "jobs.db"
    assert start(path).returncode == 0
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("BEGIN EXCLUSIVE")
    try:
        done = start(path)
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert done.returncode == 0, done.stderr
