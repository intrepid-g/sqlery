"""#85: the daemon deletes the rows of workers that died a while ago, in both modes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlery.core.daemon import DaemonManager
from tests.test_attempt_fencing_138 import DjangoMode, mode  # noqa: F401


def _row(mode, pid):  # noqa: F811
    if isinstance(mode, DjangoMode):
        return mode.backend._resolve_worker(f"worker_node_{pid}")
    from sqlery.core.models import Worker

    with mode.backend._get_session() as session:
        return session.get(Worker, mode.backend._worker_pk(f"worker_node_{pid}"))


def _worker(mode, pid, status, silent_for):  # noqa: F811
    mode.backend.update_worker_heartbeat(f"worker_node_{pid}", status=status)
    beat = datetime.now(timezone.utc) - timedelta(seconds=silent_for)
    row = _row(mode, pid)
    if isinstance(mode, DjangoMode):
        type(row).objects.filter(pk=row.pk).update(last_heartbeat=beat)
    else:
        with mode.backend._get_session() as session:
            row = session.get(type(row), row.id)
            row.last_heartbeat = beat
            session.add(row)
            session.commit()


def test_only_old_dead_rows_are_deleted(mode):  # noqa: F811
    _worker(mode, 1, "dead", silent_for=3600)
    _worker(mode, 2, "dead", silent_for=0)
    _worker(mode, 3, "idle", silent_for=3600)

    DaemonManager._purge_dead_workers(None, mode.backend, max_age_seconds=1800)

    left = [_row(mode, pid) is not None for pid in (1, 2, 3)]
    assert left == [False, True, True]
