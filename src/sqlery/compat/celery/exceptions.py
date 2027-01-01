"""Celery-compatible ``celery.exceptions``.

``Retry``, ``SoftTimeLimitExceeded``, ``TaskRevokedError`` and ``TimeoutError`` are, or derive
from, the exceptions sqlery itself raises and handles. ``ExceptionInfo`` stands in for billiard's.
"""

from __future__ import annotations

import builtins
import traceback as tb_mod
from datetime import UTC, datetime
from typing import Any

from sqlery.compat.noop import CompatNotSupportedError, CompatWarning
from sqlery.core.execution import SoftTimeLimitExceeded
from sqlery.core.result import TaskFailedError
from sqlery.core.result import TaskRevokedError as _CoreRevoked
from sqlery.core.retry import Retry as _CoreRetry


class CeleryWarning(UserWarning):
    """Base class for Celery's warnings."""


class AlwaysEagerIgnored(CeleryWarning):
    """``send_task`` ignores ``task_always_eager``."""


class NotConfigured(CeleryWarning):
    """Never given by sqlery."""


class SecurityWarning(CeleryWarning):
    """Never given by sqlery."""


class CeleryError(Exception):
    """Base class for Celery's errors."""


class ImproperlyConfigured(CeleryError):
    """The app is configured wrongly."""


class SecurityError(CeleryError):
    """Never raised by sqlery."""


class OperationalError(Exception):
    """Broker connection error in Celery. sqlery raises the database driver's error instead."""


class TaskPredicate(CeleryError):
    """Base class of the exceptions a task raises to steer its own outcome."""


class Retry(TaskPredicate, _CoreRetry):
    """Run the task again later. Raised by ``self.retry()``."""

    def __init__(
        self,
        message: str | None = None,
        exc: BaseException | None = None,
        when: float | datetime | None = None,
        is_eager: bool = False,
        sig: Any = None,
        **kwargs: Any,
    ):
        self.message = message
        self.exc = exc
        self.when = when
        self.is_eager = is_eager
        self.sig = sig
        Exception.__init__(self, message, exc, when)

    @property
    def countdown(self) -> float | None:
        """Delay in seconds, as sqlery's executors read it."""
        if isinstance(self.when, datetime):
            when = self.when if self.when.tzinfo else self.when.replace(tzinfo=UTC)
            return max((when - datetime.now(UTC)).total_seconds(), 0)
        return None if self.when is None else max(float(self.when), 0)

    def humanize(self) -> str:
        return f"at {self.when}" if isinstance(self.when, datetime) else f"in {self.when}s"

    def __str__(self) -> str:
        if self.message:
            return self.message
        return f"Retry {self.humanize()}" + (f": {self.exc!r}" if self.exc else "")


class Ignore(TaskPredicate):
    """In sqlery the job ends as failed (see docs/CELERY_PARITY.md)."""


class Reject(TaskPredicate):
    """``requeue=True`` on an ``acks_late`` task runs it again; else the job ends as failed."""

    def __init__(self, reason: Any = None, requeue: bool = False):
        self.reason = reason
        self.requeue = requeue
        super().__init__(reason, requeue)

    def __repr__(self) -> str:
        return f"reject requeue={self.requeue}: {self.reason}"


class TaskError(CeleryError):
    """Base class of task errors."""


class QueueNotFound(KeyError, TaskError):
    """No queue has the given routing key."""


class NotRegistered(KeyError, TaskError):
    """No task has the given name."""

    def __str__(self) -> str:
        return f"Task of kind {self.args[0]!r} never registered, please make sure it's imported."


class AlreadyRegistered(TaskError):
    """Never raised by sqlery."""


class IncompleteStream(TaskError):
    """Never raised by sqlery."""


class TimeoutError(TaskError, builtins.TimeoutError):
    """``result.get(timeout=...)`` gave up. Also the built-in ``TimeoutError``."""


class MaxRetriesExceededError(TaskError):
    """``self.retry()`` with no retry left and no ``exc``."""

    def __init__(self, *args: Any, **kwargs: Any):
        self.task_args = kwargs.pop("task_args", [])
        self.task_kwargs = kwargs.pop("task_kwargs", {})
        super().__init__(*args, **kwargs)


class TaskRevokedError(TaskError, _CoreRevoked):
    """The task was revoked, so it has no result."""


class InvalidTaskError(TaskError):
    """Never raised by sqlery."""


class ChordError(TaskError):
    """Never raised by sqlery: a failed chord raises ``TaskFailedError``."""


class BackendError(Exception):
    """Never raised by sqlery."""


class TimeLimitExceeded(Exception):
    """Never raised by sqlery: the hard limit raises the built-in ``TimeoutError`` in the job."""


class WorkerLostError(Exception):
    """Never raised by sqlery."""


class Terminated(Exception):
    """Never raised by sqlery."""


class ExceptionInfo:
    """The ``einfo`` that handlers and signals receive: ``exception``, ``type``, ``traceback``."""

    def __init__(self, exc: BaseException):
        self.exception = exc
        self.type = type(exc)
        self.tb = exc.__traceback__
        self.traceback = "".join(tb_mod.format_exception(exc))

    def __str__(self) -> str:
        return self.traceback


__all__ = [
    "AlreadyRegistered",
    "AlwaysEagerIgnored",
    "BackendError",
    "CeleryError",
    "CeleryWarning",
    "ChordError",
    "CompatNotSupportedError",
    "CompatWarning",
    "ExceptionInfo",
    "Ignore",
    "ImproperlyConfigured",
    "IncompleteStream",
    "InvalidTaskError",
    "MaxRetriesExceededError",
    "NotConfigured",
    "NotRegistered",
    "OperationalError",
    "QueueNotFound",
    "Reject",
    "Retry",
    "SecurityError",
    "SecurityWarning",
    "SoftTimeLimitExceeded",
    "TaskError",
    "TaskFailedError",
    "TaskPredicate",
    "TaskRevokedError",
    "Terminated",
    "TimeLimitExceeded",
    "TimeoutError",
    "WorkerLostError",
]
