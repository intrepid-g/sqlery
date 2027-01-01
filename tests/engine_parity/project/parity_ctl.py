"""Control process: runs sqlery's real public/backend API for the harness.

Reads one JSON request per line on stdin and answers one JSON line on fd 3 (so that nothing a
library prints can corrupt the answers). Producers, revokes and pauses therefore go through the
same Python code a user's web process runs, whichever engine is under test.
"""

import json
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone


def _setup() -> str:
    if "DJANGO_SETTINGS_MODULE" in os.environ:
        import django

        django.setup()
        return "django"
    import parity_standalone

    parity_standalone.configure()
    from sqlery.compat import initialize

    initialize(database_url=os.environ["SQLERY_DATABASE_URL"], enable_daemon=False)
    return "standalone"


def create_job(delay=None, **fields):
    from sqlery.compat import get_backend

    defaults = {
        "kwargs": {},
        "queue_name": "default",
        "priority": 0,
        "scheduled_at": None,
        "max_retries": 0,
        "retry_backoff": 1.0,
        "allow_parallel": True,
        "timeout_seconds": None,
    }
    if delay is not None:
        fields["scheduled_at"] = datetime.now(timezone.utc) + timedelta(seconds=delay)
    return get_backend().create_job(**{**defaults, **fields}).id


def create_scheduled_task(next_run_in=0, **fields):
    from sqlery.compat import get_backend

    defaults = {"queue_name": "default", "priority": 0, "cron_expression": "* * * * *"}
    extra = {k: fields.pop(k) for k in list(fields) if k.startswith("django_")}
    task = get_backend().create_scheduled_task(
        next_run_at=datetime.now(timezone.utc) + timedelta(seconds=next_run_in),
        **{**defaults, **fields},
    )
    if extra:
        # schedule types other than cron exist in the Django schema only
        type(task).objects.filter(id=task.id).update(
            next_run_at=task.next_run_at, **{k[len("django_") :]: v for k, v in extra.items()}
        )
    return task.id


def revoke(job_id, terminate=False):
    from sqlery.core.result import revoke as _revoke

    return _revoke(job_id, terminate=terminate)


def release_job(job_id):
    from sqlery.compat import get_backend

    return get_backend().release_job(job_id)


def claim_as(worker, queue, current_job_id):
    """A worker that names ``current_job_id`` in its row claims the next job of ``queue``."""
    from sqlery.compat import get_backend

    get_backend().update_worker_heartbeat(worker, "busy", current_job_id=current_job_id)
    return get_backend().claim_job([queue], worker).id


def daemon_sweep(queue):
    """The daemon's look for abandoned jobs, once; how many it failed."""
    from sqlery.compat import get_backend
    from sqlery.core.daemon import DaemonManager

    return DaemonManager._fail_zombie_running_jobs(get_backend(), queue_names=[queue])


def set_tag_limit(tag, limit):
    from sqlery.core.tag_limits import set_tag_concurrency_limit

    set_tag_concurrency_limit(tag, limit)


def chain(paths):
    """A canvas chain whose steps receive the previous result."""
    from sqlery.compat import get_backend

    ids, previous = [], None
    for path, kwargs in paths:
        ids.append(
            create_job(
                task_path=path,
                kwargs=kwargs,
                dependencies=[previous] if previous else [],
                meta={"canvas": {"pass_result": "single"}} if previous else None,
            )
        )
        previous = ids[-1]
    assert get_backend() is not None
    return ids


COMMANDS = {
    f.__name__: f
    for f in (create_job, create_scheduled_task, revoke, release_job, claim_as, daemon_sweep,
              set_tag_limit, chain)  # fmt: skip
}


def _disconnect(mode: str) -> None:
    """Hold no connection between commands: scenarios cut connections and restart the server."""
    if mode == "django":
        from django.db import connections

        connections.close_all()
    else:
        from sqlery.fastapi_sqlery.database import get_engine

        if get_engine().dialect.name == "postgresql":
            get_engine().dispose()


def main() -> None:
    reply = os.fdopen(int(os.environ["PARITY_CTL_FD"]), "w", buffering=1)
    mode = _setup()
    _disconnect(mode)
    reply.write(json.dumps({"ready": mode}) + "\n")
    for line in sys.stdin:
        request = json.loads(line)
        try:
            answer = {"ok": COMMANDS[request["cmd"]](**request["args"])}
        except Exception as e:
            answer = {"error": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()}
        _disconnect(mode)
        reply.write(json.dumps(answer) + "\n")


if __name__ == "__main__":
    main()
