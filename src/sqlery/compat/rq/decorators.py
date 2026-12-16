"""RQ-compatible ``@job`` decorator (``from rq.decorators import job``)."""

from __future__ import annotations

from typing import Any, Callable

from .callbacks import Callback
from .job import Retry
from .queue import Queue
from .rate_limit import RateLimit
from .repeat import Repeat


def job(
    queue: Queue | str = "default",
    connection: Any = None,
    timeout: int | str | None = None,
    result_ttl: int | None = None,
    ttl: int | None = None,
    failure_ttl: int | None = None,
    description: str | None = None,
    depends_on: Any = None,
    at_front: bool = False,
    meta: dict[str, Any] | None = None,
    retry: Retry | None = None,
    on_success: Callback | Callable | None = None,
    on_failure: Callback | Callable | None = None,
    on_stopped: Callback | Callable | None = None,
    repeat: Repeat | None = None,
    rate_limit: RateLimit | None = None,
    webhooks: Any = None,
    **extra: Any,
):
    """Drop-in for ``rq.decorators.job(queue, connection=None, ...)``.

    Attaches ``.delay(*args, **kwargs)`` and ``.enqueue(*args, **kwargs)`` to
    the decorated function.
    """
    default_opts: dict[str, Any] = {
        "timeout": timeout,
        "result_ttl": result_ttl,
        "ttl": ttl,
        "failure_ttl": failure_ttl,
        "description": description,
        "depends_on": depends_on,
        "at_front": at_front,
        "meta": meta,
        "retry": retry,
        "on_success": on_success,
        "on_failure": on_failure,
        "on_stopped": on_stopped,
        "repeat": repeat,
        "rate_limit": rate_limit,
        "webhooks": webhooks,
    }
    default_opts.update(extra)

    def _decorator(func: Callable) -> Callable:
        def _resolve_queue() -> Queue:
            if isinstance(queue, Queue):
                return queue
            return Queue(str(queue), connection=connection)

        def delay(*args: Any, **kwargs: Any):
            q = _resolve_queue()
            opts = {k: v for k, v in default_opts.items() if v is not None}
            opts.update(kwargs)
            return q.enqueue(func, *args, **opts)

        func.delay = delay  # type: ignore[attr-defined]
        func.enqueue = delay  # type: ignore[attr-defined]
        return func

    return _decorator


__all__ = ["job"]
