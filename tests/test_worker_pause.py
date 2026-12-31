"""A paused Django worker claims no new job until ``paused_until`` passes (clause WRK-6).

End to end: a real worker subprocess over a real SQLite database. The pause is written the way
the dashboard API writes it (``Worker.paused_until``); the worker notices within one heartbeat
interval (1 s here), leaves the queued job alone, and takes it once the pause has run out.

The pause is long and then cut short, so how long this test's own steps take does not matter
(#76: starting the enqueuing process alone could outlast a pause of a few seconds).
"""

import sqlite3
import time
from datetime import UTC, datetime, timedelta

from tests.test_hot_path_statements_172 import _ENQUEUE, _Db, _wait_finished, _Worker

PAUSE_SECONDS = 600
NOTICE_SECONDS = 2.5  # heartbeat interval 1 s, plus the poll interval and slack


def _wait_for_worker_row(db, timeout=30):
    deadline = time.monotonic() + timeout
    while not db.query("SELECT 1 FROM sqlery_worker"):
        assert time.monotonic() < deadline, "the worker never registered"
        time.sleep(0.05)


def _pause(db, seconds):
    """Pause the worker for ``seconds`` from now; returns until when, as stored."""
    until = (datetime.now(UTC) + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S.%f")
    c = sqlite3.connect(db.env["H172_SQLITE"], timeout=30)
    c.execute("UPDATE sqlery_worker SET paused_until = ?", (until,))
    c.commit()
    c.close()
    return until


def test_a_paused_worker_claims_nothing_until_the_pause_passes(tmp_path):
    db = _Db("sqlite", tmp_path)
    with _Worker(db.env):
        _wait_for_worker_row(db)
        _pause(db, PAUSE_SECONDS)
        time.sleep(NOTICE_SECONDS)
        db.run(_ENQUEUE, H172_JOBS="1", H172_TASK="tests.test_hot_path_statements_172.noop")
        time.sleep(2)  # ten polls
        assert db.finished() == 0
        assert db.query("SELECT count(*) FROM sqlery_job_ready")[0][0] == 1
        until = _pause(db, 5)
        _wait_finished(db, 1, timeout=60)  # resumes after paused_until, no operator action
    started = db.query("SELECT started_at FROM sqlery_job_history")[0][0]
    assert started >= until, "claimed before the pause had passed"
