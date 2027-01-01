"""``app.control``: remote control, for the parts sqlery can answer or do.

Tuning commands do nothing, with a warning. A command whose caller would otherwise believe
something false (a purge that did not happen, an empty list of waiting tasks) raises.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlery.compat.noop import unsupported, warn_noop

_NOOP = {
    "autoscale": "Set MAX_WORKERS_PER_NODE and restart the workers.",
    "disable_events": "The dashboard reads the job rows; there are no events.",
    "enable_events": "The dashboard reads the job rows; there are no events.",
    "heartbeat": "Workers write their heartbeat to the database by themselves.",
    "pool_grow": "Set MAX_WORKERS_PER_NODE and restart the workers.",
    "pool_shrink": "Set MAX_WORKERS_PER_NODE and restart the workers.",
    "rate_limit": "Use sqlery's TAG_RATE_LIMITS setting.",
    "time_limit": "Set time_limit on the task.",
}
_NO_REMOTE = "Stop or restart the workers with the service manager that runs them."
_UNSUPPORTED = {
    "add_consumer": "Start a worker for the queue: sqlery-worker --queues ...",
    "broadcast": "sqlery's workers take no commands.",
    "cancel_consumer": "Start the workers without that queue.",
    "discard_all": "Cancel the queued jobs: sqlery.cancel_job(id).",
    "election": "sqlery's workers take no commands.",
    "pool_restart": _NO_REMOTE,
    "purge": "Cancel the queued jobs: sqlery.cancel_job(id).",
    "revoke_by_stamped_headers": "Revoke by id.",
    "shutdown": _NO_REMOTE,
}
_NO_ANSWER = {
    "active_queues": "Read the queues in sqlery's dashboard.",
    "clock": "sqlery's workers have no logical clock.",
    "conf": "Read app.conf.",
    "hello": "sqlery's workers do not talk to each other.",
    "memdump": "Use a profiler.",
    "memsample": "Use a profiler.",
    "objgraph": "Use a profiler.",
    "query_task": "Use AsyncResult(id).state.",
    "registered": "Read app.tasks.",
    "registered_tasks": "Read app.tasks.",
    "report": "Use sqlery's dashboard.",
    "reserved": "A sqlery worker reserves nothing. Waiting jobs: sqlery.get_queue_stats().",
    "revoked": "Use AsyncResult(id).state == 'REVOKED'.",
    "scheduled": "Delayed jobs wait in the database: see the dashboard.",
    "stats": "Use sqlery.get_queue_stats().",
}


def _workers() -> dict[str, str]:
    """Id of each live worker, and its name, ``sqlery@<node>:<pid>``."""
    from sqlery.compat import get_backend

    return {
        str(worker.id): f"sqlery@{worker.node_id}:{worker.pid}"
        for worker in get_backend().get_worker_heartbeats(active_only=True)
    }


class Inspect:
    """``app.control.inspect()``: ``ping`` and ``active`` work, the rest raises."""

    def __init__(
        self,
        destination: Any = None,
        timeout: float = 1.0,
        callback: Any = None,
        connection: Any = None,
        app: Any = None,
        limit: int | None = None,
        **kwargs: Any,
    ):
        if callback is not None:
            raise unsupported("inspect(callback=)", "Use the return value.")
        self.destination = [destination] if isinstance(destination, str) else destination

    def _names(self) -> dict[str, str]:
        return {
            key: name
            for key, name in _workers().items()
            if not self.destination or name in self.destination
        }

    def ping(self, destination: Any = None) -> dict | None:
        """Workers with a recent heartbeat, or ``None`` if there is none."""
        if destination is not None:
            return Inspect(destination).ping()
        return {name: {"ok": "pong"} for name in self._names().values()} or None

    def active(self, safe: Any = None) -> dict[str, list[dict]] | None:
        """The running tasks of each worker, or ``None`` without workers."""
        from sqlery.compat import get_backend

        from ._task import Context, call_args

        names = self._names()
        found: dict[str, list[dict]] = {name: [] for name in names.values()}
        for job in get_backend().get_running_jobs():
            worker = names.get(str(getattr(job, "worker_id", None)))
            if worker is None:
                continue
            args, kwargs = call_args(job)
            context = Context(job, args, kwargs)
            started = getattr(job, "started_at", None)
            found[worker].append(
                {
                    "id": context.id,
                    "name": context.task,
                    "type": context.task,
                    "args": context.args,
                    "kwargs": context.kwargs,
                    "hostname": worker,
                    "time_start": started.timestamp() if started else None,
                    "acknowledged": True,
                    "delivery_info": context.delivery_info,
                    "worker_pid": getattr(job, "child_pid", None),
                }
            )
        return found or None

    def __getattr__(self, name: str) -> Any:
        if name in _NO_ANSWER:
            raise unsupported(f"inspect().{name}()", _NO_ANSWER[name])
        raise AttributeError(f"'Inspect' object has no attribute {name!r}")


class Control:
    """``app.control``."""

    def __init__(self, app: Any = None):
        self.app = app

    def inspect(self, *args: Any, **kwargs: Any) -> Inspect:
        return Inspect(*args, **kwargs)

    def ping(self, destination: Any = None, timeout: float = 1.0, **kwargs: Any) -> list[dict]:
        """One ``{worker: {"ok": "pong"}}`` per worker with a recent heartbeat."""
        return [{name: answer} for name, answer in (Inspect(destination).ping() or {}).items()]

    def revoke(
        self,
        task_id: Any,
        destination: Any = None,
        terminate: bool = False,
        signal: str = "SIGTERM",
        **kwargs: Any,
    ) -> None:
        """Revoke one task or a list of them; running ones only with ``terminate=True``."""
        from .result import AsyncResult

        if str(signal).removeprefix("SIG") not in ("TERM", "KILL"):
            warn_noop("revoke(signal=)", "sqlery stops the job with SIGTERM, then SIGKILL.")
        ids = task_id if isinstance(task_id, (list, tuple, set)) else [task_id]
        for result in [AsyncResult(each) for each in ids]:
            result.revoke(terminate=terminate)

    def terminate(self, task_id: Any, destination: Any = None, signal: str = "SIGTERM", **_: Any):
        """``revoke(task_id, terminate=True)``."""
        self.revoke(task_id, terminate=True, signal=signal)

    def __getattr__(self, name: str) -> Callable:
        if name in _NOOP:

            def command(*args: Any, **kwargs: Any) -> None:
                if kwargs.get("reply"):
                    raise unsupported(f"control.{name}(reply=True)", _NOOP[name])
                warn_noop(f"control.{name}", _NOOP[name])

            return command
        if name in _UNSUPPORTED:
            raise unsupported(f"control.{name}()", _UNSUPPORTED[name])
        raise AttributeError(f"'Control' object has no attribute {name!r}")


__all__ = ["Control", "Inspect"]
