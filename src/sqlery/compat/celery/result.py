"""Celery-compatible ``celery.result``: ``AsyncResult``, ``GroupResult``, ``EagerResult``.

Built on :class:`sqlery.core.result.AsyncResult`, with Celery's argument order.
"""

from __future__ import annotations

import builtins
import contextlib
import time
from contextvars import ContextVar
from typing import Any, Callable, Iterator

from sqlery.compat.noop import unsupported, warn_noop
from sqlery.core.canvas import GroupResult as _CoreGroupResult
from sqlery.core.checkpoint import CHECKPOINT_META_KEY
from sqlery.core.result import AsyncResult as _CoreResult, TaskFailedError, deserialize_result
from sqlery.core.result import TaskRevokedError as _CoreRevoked
from sqlery.core.retry import is_retry_pending

from . import states
from .exceptions import TaskRevokedError, TimeoutError

_join_allowed: ContextVar[bool] = ContextVar("sqlery_celery_join_allowed", default=False)


@contextlib.contextmanager
def allow_join_result() -> Iterator[None]:
    """Allow ``result.get()`` inside a task. It can deadlock when every worker is waiting."""
    token = _join_allowed.set(True)
    try:
        yield
    finally:
        _join_allowed.reset(token)


def _check_not_in_task(disable_sync_subtasks: bool) -> None:
    from ._task import get_current_task

    task = get_current_task()
    if (
        disable_sync_subtasks and task is not None and not _join_allowed.get()
        and not task.request.called_directly
    ):
        raise RuntimeError("Never call result.get() within a task!")


def job_id(value: Any) -> int:
    """A sqlery job id from what the caller has: an int, or its text (from a URL, say)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"{value!r} is not a sqlery task id. sqlery's ids are integers: keep the id of the "
            "result that apply_async returns. Tasks started by Celery itself are not known here."
        ) from None


class AsyncResult(_CoreResult):
    """Handle on a task by its id (an integer, or its text)."""

    def __init__(
        self, id: Any, backend: Any = None, task_name: str | None = None, app: Any = None,
        parent: Any = None,
    ):
        super().__init__(job_id(id), backend=backend)
        self.parent = parent

    @property
    def task_id(self) -> int:
        return self.id

    def _progress(self, job: Any) -> dict | None:
        """What ``update_state`` published in the attempt now running."""
        meta = getattr(job, "meta", None)
        saved = meta.get(CHECKPOINT_META_KEY) if isinstance(meta, dict) else None
        if isinstance(saved, dict) and saved.get("celery_job") == job.id:
            return saved
        return None

    @property
    def state(self) -> str:
        """Celery's state name, or the custom one a running task set."""
        state, job = super().state, self._job()
        if state == states.STARTED:
            return (self._progress(job) or {}).get("state", state)
        if state == states.PENDING and getattr(job, "retry_count", 0):
            return states.RETRY
        # The worker marks an attempt failed just before it creates the retry. The marker on the
        # row tells that from a final failure; job recovery removes it if the worker died.
        if state == states.FAILURE and (
            getattr(job, "status", None) != "failed"
            or is_retry_pending(getattr(job, "termination_reason", None))
        ):
            return states.RETRY
        return state

    status = state

    @property
    def result(self) -> Any:
        """Return value; the exception if the task failed; what ``update_state`` published."""
        state = self.state
        if state == states.SUCCESS:
            return deserialize_result(self.output)
        if state == states.FAILURE:
            return TaskFailedError(self.error or "task failed", self.traceback or "")
        if state == states.REVOKED:
            return TaskRevokedError(f"Job {self.id} was revoked")
        return (self._progress(self._job()) or {}).get("meta")

    info = result

    @property
    def date_done(self) -> Any:
        return getattr(self._job(), "finished_at", None)

    @property
    def retries(self) -> int:
        return getattr(self._job(), "retry_count", 0) or 0

    def get(
        self,
        timeout: float | None = None,
        propagate: bool = True,
        interval: float = 0.5,
        no_ack: bool = True,
        follow_parents: bool = True,
        callback: Callable | None = None,
        on_message: Any = None,
        on_interval: Any = None,
        disable_sync_subtasks: bool = True,
        **_states: Any,
    ) -> Any:
        """Wait for the task and return its value.

        A failed task raises ``TaskFailedError`` with the original message and ``.traceback``:
        sqlery stores the error as text, so the original class is not known here.
        """
        _check_not_in_task(disable_sync_subtasks)
        for name, value in (("on_message", on_message), ("on_interval", on_interval)):
            if value is not None:
                raise unsupported(f"AsyncResult.get({name}=)", "Poll .state yourself.")
        try:
            value = super().get(timeout=timeout, interval=interval, propagate=propagate)
        except _CoreRevoked as exc:
            if propagate:
                raise TaskRevokedError(str(exc)) from exc
            value = self.result
        except builtins.TimeoutError as exc:
            raise TimeoutError(str(exc)) from exc
        if not propagate and self.failed():
            value = self.result
        if callback is not None:
            callback(self.id, value)
        return value

    wait = get

    def maybe_throw(self, propagate: bool = True, callback: Callable | None = None) -> Any:
        """The value if the task succeeded, its exception raised if it failed, else ``None``."""
        return self.get(propagate=propagate, callback=callback) if self.ready() else None

    maybe_reraise = maybe_throw

    def revoke(
        self,
        connection: Any = None,
        terminate: bool = False,
        signal: str | None = None,
        wait: bool = False,
        timeout: float | None = None,
    ) -> bool:
        """Revoke this task; a running one only with ``terminate=True``."""
        return super().revoke(terminate=terminate)

    def forget(self) -> None:
        warn_noop("AsyncResult.forget", "Finished jobs are deleted by JOB_RETENTION.")

    def then(self, *args: Any, **kwargs: Any) -> Any:
        raise unsupported("AsyncResult.then", "Use link= or chain().")


class EagerResult:
    """Result of ``Task.apply()``: the task has already run."""

    def __init__(
        self, id: Any, ret_value: Any, state: str, traceback: str | None = None,
        name: str | None = None,
    ):
        self.id = self.task_id = id
        self.result = self.info = ret_value
        self.state = self.status = state
        self.traceback = traceback
        self.name = name
        self.parent: Any = None

    def get(self, timeout: Any = None, propagate: bool = True, *_: Any, **__: Any) -> Any:
        """The value, or the task's own exception."""
        if self.state in states.PROPAGATE_STATES and propagate:
            raise self.result
        return self.result

    wait = get

    def ready(self) -> bool:
        return True

    def successful(self) -> bool:
        return self.state == states.SUCCESS

    def failed(self) -> bool:
        return self.state == states.FAILURE

    def forget(self) -> None:
        """Nothing was stored."""

    def revoke(self, *args: Any, **kwargs: Any) -> None:
        self.state = self.status = states.REVOKED

    def __repr__(self) -> str:
        return f"<EagerResult: {self.id}>"


class ResultSet(_CoreGroupResult):
    """Several results, waited for together."""

    def __init__(self, results: list, app: Any = None, **kwargs: Any):
        super().__init__(list(results))

    def add(self, result: Any) -> None:
        if result not in self.results:
            self.results.append(result)

    def completed_count(self) -> int:
        return sum(r.successful() for r in self.results)

    def waiting(self) -> bool:
        return any(not r.ready() for r in self.results)

    def get(
        self,
        timeout: float | None = None,
        propagate: bool = True,
        interval: float = 0.5,
        callback: Callable | None = None,
        no_ack: bool = True,
        on_message: Any = None,
        disable_sync_subtasks: bool = True,
        on_interval: Any = None,
    ) -> list:
        """The values in order. ``timeout`` is for the whole set."""
        deadline = None if timeout is None else time.monotonic() + timeout
        values = []
        for result in self.results:
            left = None if deadline is None else max(deadline - time.monotonic(), 0)
            values.append(
                result.get(
                    timeout=left, propagate=propagate, interval=interval, callback=callback,
                    on_message=on_message, on_interval=on_interval,
                    disable_sync_subtasks=disable_sync_subtasks,
                )
            )
        return values

    join = join_native = get

    def revoke(self, connection: Any = None, terminate: bool = False, **kwargs: Any) -> None:
        for result in self.results:
            result.revoke(terminate=terminate)

    def forget(self) -> None:
        for result in self.results:
            result.forget()

    def __getitem__(self, index: int) -> Any:
        return self.results[index]


class GroupResult(ResultSet):
    """Result of a ``group``. It has no id of its own: keep the ids of its members."""

    def __init__(self, id: Any = None, results: list | None = None, parent: Any = None, **_: Any):
        super().__init__(list(results or []))
        self.parent = parent

    @property
    def children(self) -> list:
        return self.results

    def _no_id(self, *args: Any, **kwargs: Any) -> Any:
        raise unsupported("The id, save() and restore() of a GroupResult",
                          "Keep [r.id for r in result] and build GroupResult(results=[...]).")

    id = property(_no_id)
    save = delete = _no_id

    @classmethod
    def restore(cls, *args: Any, **kwargs: Any) -> Any:
        cls._no_id(None)


__all__ = ["AsyncResult", "EagerResult", "GroupResult", "ResultSet", "allow_join_result"]
