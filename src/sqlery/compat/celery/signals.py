"""Celery-compatible ``celery.signals``, on top of :mod:`sqlery.core.signals`.

``task_prerun``, ``task_postrun``, ``task_success``, ``task_failure`` and ``task_retry`` work, with
Celery's arguments and with the task object as ``sender``. The other signals can be imported and
connected to but are never sent, which gives a :class:`~sqlery.compat.noop.CompatWarning`.

Receivers run in the process that runs the job, so connect them in a module the worker imports.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sqlery.compat.noop import warn_noop
from sqlery.core import signals as core
from sqlery.core.retry import Retry as _CoreRetry

from . import states
from ._task import Context, call_args, path_of, split_args, task_at
from .exceptions import ExceptionInfo, Ignore, Reject

logger = logging.getLogger(__name__)


class Signal:
    """A Celery signal: ``connect`` (also as a decorator), ``disconnect``, ``send``."""

    def __init__(self, name: str, instead: str | None = None):
        self.name = name
        self.receivers: list[tuple[Callable, Any, Any]] = []
        self._instead = instead  # set: sqlery never sends this signal

    def connect(
        self,
        receiver: Callable | None = None,
        sender: Any = None,
        weak: bool | None = None,
        dispatch_uid: Any = None,
        retry: bool = False,
    ) -> Callable:
        """Register ``receiver``, for one ``sender`` (a task or its name) or for all.

        ``weak`` is ignored: receivers are always kept.
        """
        if self._instead is not None:
            warn_noop(f"celery.signals.{self.name}", self._instead)

        def register(fn: Callable) -> Callable:
            key = dispatch_uid if dispatch_uid is not None else fn
            for known, wanted, uid in self.receivers:
                if (uid if uid is not None else known) == key and wanted == sender:
                    return fn
            self.receivers.append((fn, sender, dispatch_uid))
            return fn

        return register(receiver) if receiver is not None else register

    def disconnect(
        self,
        receiver: Callable | None = None,
        sender: Any = None,
        weak: bool | None = None,
        dispatch_uid: Any = None,
    ) -> bool:
        """Remove a receiver; returns whether one was removed."""
        before = len(self.receivers)
        self.receivers = [
            (fn, wanted, uid)
            for fn, wanted, uid in self.receivers
            if not (
                wanted == sender
                and (uid == dispatch_uid if dispatch_uid is not None else fn == receiver)
            )
        ]
        return len(self.receivers) != before

    def has_listeners(self, sender: Any = None) -> bool:
        return any(wanted is None or wanted == sender for _, wanted, _ in self.receivers)

    def send(self, sender: Any, **named: Any) -> list[tuple[Callable, Any]]:
        """Call the matching receivers; one that raises is logged and does not stop the rest."""
        responses = []
        for fn, wanted, _ in list(self.receivers):
            if wanted is not None and wanted != sender and path_of(wanted) != path_of(sender):
                continue
            try:
                response = fn(signal=self, sender=sender, **named)
            except Exception as exc:
                logger.exception(f"Signal handler {fn!r} raised")
                response = exc
            responses.append((fn, response))
        return responses

    def __repr__(self) -> str:
        return f"<Signal: {self.name}>"


task_prerun = Signal("task_prerun")
task_postrun = Signal("task_postrun")
task_success = Signal("task_success")
task_failure = Signal("task_failure")
task_retry = Signal("task_retry")


def _on_prerun(sender, job, args, kwargs, **_):
    if task_prerun.receivers:
        task, (args, kwargs) = task_at(sender), split_args(args, kwargs)
        task_prerun.send(task, task_id=Context(job).id, task=task, args=args, kwargs=kwargs)


def _on_postrun(sender, job, args, kwargs, state, retval, **_):
    if not task_postrun.receivers:
        return
    for kind, name in (
        (_CoreRetry, states.RETRY),
        (Reject, states.REJECTED),
        (Ignore, states.IGNORED),
    ):
        if isinstance(retval, kind):
            state = name
    task, (args, kwargs) = task_at(sender), split_args(args, kwargs)
    task_postrun.send(
        task,
        task_id=Context(job).id,
        task=task,
        args=args,
        kwargs=kwargs,
        retval=retval,
        state=state,
    )


def _on_success(sender, job, result, **_):
    if task_success.receivers:
        task_success.send(task_at(sender), result=result)


def _on_failure(sender, job, exc, **_):
    # sqlery reports every exception here; Celery does not count these three as failures.
    if task_failure.receivers and not isinstance(exc, (_CoreRetry, Ignore, Reject)):
        args, kwargs = call_args(job)
        task_failure.send(
            task_at(sender),
            task_id=Context(job).id,
            exception=exc,
            args=args,
            kwargs=kwargs,
            traceback=exc.__traceback__,
            einfo=ExceptionInfo(exc),
        )


def _on_retry(sender, job, exc, **_):
    if task_retry.receivers and exc is not None:
        args, kwargs = call_args(job)
        task_retry.send(
            task_at(sender),
            request=Context(job, args, kwargs),
            reason=exc,
            einfo=ExceptionInfo(exc),
        )


core.task_prerun.connect(_on_prerun)
core.task_postrun.connect(_on_postrun)
core.task_success.connect(_on_success)
core.task_failure.connect(_on_failure)
core.task_retry.connect(_on_retry)

_PUBLISH = "Do the work where you call the task, or in task_prerun."
_WORKER = "Do the work when the task module is imported (see WORKER_PRELOAD_MODULES)."
_STOP = "Use atexit, or the service manager that runs the worker."
_LOGGING = "Configure logging in Django's LOGGING, or when the task module is imported."
_FAILED = "Look at failed jobs in the dashboard, or use task_failure."
_BEAT = "The scheduler runs inside sqlery's worker or daemon."
_EVENTLET = "sqlery has no eventlet pool; use sqlery's AsyncWorker for async jobs."

# Signals that sqlery never sends, with what to use instead.
NEVER_SENT = {
    "before_task_publish": _PUBLISH,
    "after_task_publish": _PUBLISH,
    "task_sent": _PUBLISH,
    "task_received": "Use task_prerun.",
    "task_revoked": "Check AsyncResult(id).state == 'REVOKED'.",
    "task_rejected": _FAILED,
    "task_unknown": _FAILED,
    "task_internal_error": _FAILED,
    "celeryd_init": _WORKER,
    "celeryd_after_setup": _WORKER,
    "import_modules": _WORKER,
    "worker_init": _WORKER,
    "worker_before_create_process": _WORKER,
    "worker_process_init": _WORKER,
    "worker_ready": _WORKER,
    "worker_process_shutdown": _STOP,
    "worker_shutdown": _STOP,
    "worker_shutting_down": _STOP,
    "heartbeat_sent": "Read the worker heartbeats: app.control.inspect().ping().",
    "setup_logging": _LOGGING,
    "after_setup_logger": _LOGGING,
    "after_setup_task_logger": _LOGGING,
    "beat_init": _BEAT,
    "beat_embedded_init": _BEAT,
    "eventlet_pool_started": _EVENTLET,
    "eventlet_pool_preshutdown": _EVENTLET,
    "eventlet_pool_postshutdown": _EVENTLET,
    "eventlet_pool_apply": _EVENTLET,
    "user_preload_options": "sqlery's commands have fixed options.",
}
globals().update({name: Signal(name, instead) for name, instead in NEVER_SENT.items()})

__all__ = [  # noqa: PLE0604 - NEVER_SENT holds strings
    "NEVER_SENT",
    "Signal",
    "task_failure",
    "task_postrun",
    "task_prerun",
    "task_retry",
    "task_success",
    *NEVER_SENT,
]
