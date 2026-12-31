"""``Task``: Celery's task object on top of sqlery's jobs.

A task is stored in the job row by its dotted path, like any sqlery job. The executors see a
``bind=True`` task whose body is :meth:`Task._trace`, so Celery's behaviour (``self.request``,
``self.retry``, the ``on_*`` handlers, a custom ``__call__``) lives here and the workers need no
change.
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
import math
import random
import sys
import types
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, ClassVar

from sqlery.compat.noop import unsupported, warn_noop
from sqlery.core.checkpoint import _current_job, checkpoint
from sqlery.core.result import apply_async_job
from sqlery.core.retry import Retry as _CoreRetry
from sqlery.core.signals import task_retry as _core_task_retry

from . import states
from .exceptions import (
    ExceptionInfo,
    Ignore,
    MaxRetriesExceededError,
    NotRegistered,
    OperationalError,
    Reject,
    Retry,
)
from .utils import uuid

logger = logging.getLogger(__name__)

# What ``max_retries=None`` (retry for ever) is stored as: the largest PostgreSQL integer.
_FOREVER = 2**31 - 1

# Tasks by name, shared by all apps.
registry: dict[str, Task] = {}

# Running tasks of this context, innermost last: ((task, request), ...).
_running: ContextVar[tuple] = ContextVar("sqlery_celery_running", default=())
# (job id, args, kwargs) of the last job body started in this context, for the signals.
_last_call: ContextVar[tuple | None] = ContextVar("sqlery_celery_last_call", default=None)

# Options that sqlery has no counterpart for. The value says what to use instead.
_NO_BROKER = "sqlery has no broker: the database is the queue. Use queue= to choose a queue."
_JSON_ONLY = "Arguments and results are always stored as JSON."
NOOP_OPTIONS = {
    "exchange": _NO_BROKER,
    "exchange_type": _NO_BROKER,
    "routing_key": _NO_BROKER,
    "connection": _NO_BROKER,
    "producer": _NO_BROKER,
    "publisher": _NO_BROKER,
    "router": _NO_BROKER,
    "retry": "Enqueueing is one database write; sqlery retries it on a lost connection.",
    "retry_policy": "Enqueueing is one database write; sqlery retries it on a lost connection.",
    "delivery_mode": "Jobs are always stored in the database.",
    "mandatory": _NO_BROKER,
    "immediate": _NO_BROKER,
    "reply_to": "Results are stored in the job row; read them with AsyncResult.",
    "serializer": _JSON_ONLY,
    "compression": _JSON_ONLY,
    "headers": "Pass the value as a task argument.",
    "stamped_headers": "Pass the value as a task argument.",
    "shadow": "Jobs are shown under their task path.",
    "argsrepr": "Task arguments are shown as they are stored.",
    "kwargsrepr": "Task arguments are shown as they are stored.",
    "add_to_parent": "sqlery does not record which task started which.",
    "trail": "sqlery does not record which task started which.",
    "result_cls": "apply_async always returns sqlery's AsyncResult.",
    "ignore_result": "Results are always stored, and deleted by JOB_RETENTION.",
    "store_errors_even_if_ignored": "Errors are always stored.",
    "rate_limit": "Use tags with the TAG_RATE_LIMITS setting on a sqlery @job.",
    "send_events": "The dashboard reads the job rows; there are no events to turn on.",
    "acks_on_failure_or_timeout": "A job that fails or times out is always finished.",
    "resultrepr_maxsize": "Results are stored in full.",
    "throws": "Every failure is logged the same way.",
    "store_eager_result": "Eager results are not stored.",
    "request_stack": "Use self.request.",
}
# Options whose loss would lose or misdirect work.
UNSUPPORTED_OPTIONS = {
    "task_id": "The database chooses the id; keep the id of the result that apply_async returns.",
    "link_error": "Use on_failure on the task class, or the task_failure signal.",
    "pydantic": "Build the model inside the task from its plain arguments.",
    "group_id": "Use group().",
    "chord": "Use chord().",
    "chain": "Use chain().",
}
# Those of the above that Celery reads from the task: ``@task(ignore_result=True)``.
_TASK_ATTRIBUTES = (
    "acks_on_failure_or_timeout",
    "compression",
    "delivery_mode",
    "ignore_result",
    "immediate",
    "mandatory",
    "pydantic",
    "rate_limit",
    "request_stack",
    "resultrepr_maxsize",
    "send_events",
    "serializer",
    "store_eager_result",
    "store_errors_even_if_ignored",
    "throws",
    "trail",
)
_SILENT_VALUES = {
    "serializer": ("json",),
    "exchange_type": ("direct",),
    "send_events": (True,),
    "trail": (True,),
}
_ENQUEUE_OPTIONS = ("queue", "priority", "countdown", "eta", "expires", "time_limit")


def is_noop_value(name: str, value: Any) -> bool:
    """Whether setting the no-op option ``name`` to ``value`` asks for something."""
    empty = value is None or value is False or value == () or value == {}
    return not empty and value not in _SILENT_VALUES.get(name, ())


def check_options(options: dict, where: str) -> None:
    """Warn about, or refuse, the options sqlery does not have."""
    for name, value in options.items():
        if value is None or value is False:
            continue
        if name in UNSUPPORTED_OPTIONS:
            raise unsupported(f"{where} {name}=", UNSUPPORTED_OPTIONS[name])
        if name in NOOP_OPTIONS and is_noop_value(name, value):
            warn_noop(f"{where} {name}=", NOOP_OPTIONS[name])


# ---------------------------------------------------------------------------
# Lookup by name and by path
# ---------------------------------------------------------------------------


def path_of(task: Any) -> str:
    """The dotted path stored in the job row, for a task, a task name or a path."""
    if isinstance(task, str):
        task = registry.get(task, task)
    return task if isinstance(task, str) else getattr(task, "task_path", repr(task))


def task_at(path: str) -> Any:
    """The task stored under ``path``, or the path itself if it cannot be imported."""
    from sqlery.core.utils import import_task

    try:
        return import_task(path)
    except ImportError:
        return path


def split_args(args: Any, kwargs: dict | None) -> tuple[tuple, dict]:
    """Positional and keyword arguments of a job. Positional ones are stored as ``_args``."""
    kwargs = dict(kwargs or {})
    return (*args, *kwargs.pop("_args", ())), kwargs


def call_args(job: Any) -> tuple[tuple, dict]:
    """The arguments the job was called with."""
    last = _last_call.get()
    if last is not None and last[0] == job.id:
        return last[1], last[2]
    return split_args((), job.kwargs)


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------


class Context:
    """``self.request``: what is running. Outside a job, ``called_directly`` is true."""

    called_directly = True
    is_eager = False
    id = None
    task = None
    args: Any = None
    kwargs: Any = None
    retries = 0
    hostname = None
    delivery_info: Any = None
    # Celery's message metadata, which sqlery does not keep.
    root_id = parent_id = group = group_index = chord = chain = callbacks = errbacks = None
    correlation_id = reply_to = headers = eta = expires = timelimit = origin = shadow = None

    def __init__(self, job: Any = None, args: tuple = (), kwargs: dict | None = None):
        self._job = job
        self._entered = False
        if job is None:
            return
        import socket

        self.called_directly = False
        self.is_eager = getattr(job, "is_eager", False)
        self.args, self.kwargs = list(args), dict(kwargs or {})
        self.retries = getattr(job, "retry_count", 0) or 0
        self.hostname = socket.gethostname()
        self.id = self.correlation_id = self._first_attempt_id(job)
        path = getattr(job, "task_path", "")
        self.task = getattr(task_at(path), "name", path)
        queue = getattr(job, "queue_name", None)
        self.delivery_info = {
            "exchange": "",
            "routing_key": queue,
            "priority": getattr(job, "priority", None),
            "redelivered": False,
            "is_eager": self.is_eager,
        }

    @staticmethod
    def _first_attempt_id(job: Any) -> Any:
        """Id of the first attempt. A sqlery retry is a new job; Celery keeps one id, which is
        what ``apply_async`` returned."""
        job_id = job.id
        while getattr(job, "parent_job_id", None):
            from sqlery.compat import get_backend

            job_id = job.parent_job_id
            job = get_backend().get_job_by_id(job_id)
        return job_id

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def __repr__(self) -> str:
        return f"<Context: id={self.id!r} task={self.task!r} retries={self.retries}>"


class Proxy:
    """Stands for the object ``get()`` returns at the time of use (``current_task``)."""

    def __init__(self, get: Callable[[], Any], name: str):
        object.__setattr__(self, "_get", get)
        object.__setattr__(self, "_name", name)

    def _get_current_object(self) -> Any:
        return self._get()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._get(), name, value)

    def __bool__(self) -> bool:
        return self._get() is not None

    def __eq__(self, other: object) -> bool:
        return self._get() == (other._get() if isinstance(other, Proxy) else other)

    def __hash__(self) -> int:
        return hash(self._get())

    def __repr__(self) -> str:
        return repr(self._get())


def get_current_task() -> Task | None:
    """The task running in this context, or ``None``."""
    running = _running.get()
    return running[-1][0] if running else None


current_task = Proxy(get_current_task, "current_task")


# ---------------------------------------------------------------------------
# Task
# ---------------------------------------------------------------------------


class Task:
    """Drop-in for ``celery.Task``: base class of every task, also for ``base=``."""

    MaxRetriesExceededError = MaxRetriesExceededError
    OperationalError = OperationalError

    name: str | None = None
    typing: bool | None = None
    max_retries: int | None = 3
    default_retry_delay: float = 3 * 60
    queue: str | None = None
    expires: Any = None
    abstract = True

    # Read by sqlery's executors: the body is ``func(ctx, *args, **kwargs)``.
    bind = True
    task_path = ""

    _app: Any = None
    # Options that come from the app's configuration when the task does not set them.
    _FROM_CONFIG: ClassVar[dict[str, str]] = {
        "acks_late": "task_acks_late",
        "reject_on_worker_lost": "task_reject_on_worker_lost",
        "priority": "task_default_priority",
        "soft_time_limit": "task_soft_time_limit",
        "time_limit": "task_time_limit",
    }

    def __getattr__(self, name: str) -> Any:
        setting = Task._FROM_CONFIG.get(name)
        if setting is None:
            raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")
        return self.app.conf[setting]

    @property
    def app(self) -> Any:
        from ._app import get_current_app

        return self._app or get_current_app()

    @property
    def func(self) -> Callable:
        """The body, as sqlery's executors call it."""
        return self._trace

    @property
    def request(self) -> Context:
        for task, request in reversed(_running.get()):
            if task is self:
                return request
        return Context()

    @property
    def backend(self) -> Any:
        raise unsupported("Task.backend", "Use AsyncResult, or sqlery.compat.get_backend().")

    def _register(self, app: Any, path: str) -> Task:
        """Bind to ``app`` and make the task known by name; ``path`` is where workers import it."""
        declared: dict[str, Any] = {}
        for cls in reversed(type(self).__mro__):
            if cls not in Task.__mro__:
                declared.update(vars(cls))
        check_options({k: declared[k] for k in _TASK_ATTRIBUTES if k in declared}, "Task")
        self._app = app
        self.task_path = path
        self._autoretry_for = tuple(getattr(self, "autoretry_for", None) or ())
        # What sqlery's own policy may retry: only an explicit retry. Without this, sqlery
        # retries a job on any exception; Celery does not.
        self.autoretry_for = (_CoreRetry,)
        registry[self.name] = self
        return self

    # --- definition -------------------------------------------------------

    def run(self, *args: Any, **kwargs: Any) -> Any:
        """The body of the task."""
        raise NotImplementedError("Tasks must define the run method.")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Call the task in this process, now."""
        running = _running.get()
        if running and running[-1][0] is self and not running[-1][1]._entered:
            running[-1][1]._entered = True  # a custom __call__ of a running job called super()
            return self.run(*args, **kwargs)
        request = Context()
        request.args, request.kwargs = args, kwargs
        token = _running.set((*running, (self, request)))
        try:
            return self.run(*args, **kwargs)
        finally:
            _running.reset(token)

    # --- handlers, for subclasses ------------------------------------------

    def before_start(self, task_id: Any, args: Any, kwargs: Any) -> None:
        """Called before the task starts."""

    def on_success(self, retval: Any, task_id: Any, args: Any, kwargs: Any) -> None:
        """Called when the task succeeded."""

    def on_failure(self, exc: Any, task_id: Any, args: Any, kwargs: Any, einfo: Any) -> None:
        """Called when the task failed and is not retried."""

    def on_retry(self, exc: Any, task_id: Any, args: Any, kwargs: Any, einfo: Any) -> None:
        """Called when the task is to be retried."""

    def after_return(
        self, status: str, retval: Any, task_id: Any, args: Any, kwargs: Any, einfo: Any
    ) -> None:
        """Called after success or failure, not after a retry."""

    # --- execution ---------------------------------------------------------

    def _trace(self, ctx: Any, /, *args: Any, **kwargs: Any) -> Any:
        """Body of a job, called by sqlery's executors. ``ctx`` is their ``TaskContext``."""
        job = _current_job.get()
        args, kwargs = split_args(args, kwargs)
        _last_call.set((job.id, args, kwargs))
        try:
            return self._run(Context(job, args, kwargs), args, kwargs)
        except _CoreRetry:
            # self.retry() has checked max_retries. The job row may allow fewer retries than
            # that (retry(max_retries=...), or a job made by the scheduler, which has none), so
            # give this attempt the budget the executor is about to look for.
            retries = getattr(job, "retry_count", 0) or 0
            if (job.max_retries or 0) <= retries:
                job.max_retries = retries + 1
            raise

    def _run(self, request: Context, args: tuple, kwargs: dict) -> Any:
        """Run the task with ``request`` current, calling the handlers around it."""
        token = _running.set((*_running.get(), (self, request)))
        state, retval, einfo = states.SUCCESS, None, None
        try:
            self.before_start(request.id, args, kwargs)
            retval = self._call_with_autoretry(args, kwargs)
            self.on_success(retval, request.id, args, kwargs)
        except Reject as exc:
            state = states.REJECTED
            if exc.requeue and self.acks_late:  # without acks_late Celery does not requeue either
                raise Retry(message=f"Rejected: {exc.reason}", exc=exc, when=0) from exc
            raise
        except Ignore:
            state = states.IGNORED
            raise
        except _CoreRetry as exc:
            state = states.RETRY
            cause = getattr(exc, "exc", None)  # Celery passes the exception behind the retry
            self._handle(self.on_retry, cause, request.id, args, kwargs, ExceptionInfo(exc))
            raise
        except Exception as exc:
            state, retval, einfo = states.FAILURE, exc, ExceptionInfo(exc)
            self._handle(self.on_failure, exc, request.id, args, kwargs, einfo)
            raise
        finally:
            if state in states.READY_STATES:
                self._handle(self.after_return, state, retval, request.id, args, kwargs, einfo)
            _running.reset(token)
        return retval

    def _handle(self, handler: Callable, *args: Any) -> None:
        """Call an ``on_*`` handler; its own error must not replace the task's outcome."""
        try:
            handler(*args)
        except Exception:
            logger.exception(f"{self.name}: {handler.__name__} raised")

    def _call_with_autoretry(self, args: tuple, kwargs: dict) -> Any:
        body = self.run if type(self).__call__ is Task.__call__ else self
        if not self._autoretry_for:
            return body(*args, **kwargs)
        dont = tuple(getattr(self, "dont_autoretry_for", None) or ())
        try:
            return body(*args, **kwargs)
        except (Ignore, _CoreRetry, *dont):
            raise
        except self._autoretry_for as exc:
            options = dict(getattr(self, "retry_kwargs", None) or {})
            backoff = getattr(self, "retry_backoff", False)
            if backoff:
                delay = min(
                    int(getattr(self, "retry_backoff_max", 600)),
                    int(max(1.0, float(backoff))) * 2**self.request.retries,
                )
                if getattr(self, "retry_jitter", True):
                    delay = random.randrange(delay + 1)
                options["countdown"] = delay
            self.retry(exc=exc, **options)

    def retry(
        self,
        args: Any = None,
        kwargs: Any = None,
        exc: BaseException | None = None,
        throw: bool = True,
        eta: datetime | None = None,
        countdown: float | None = None,
        max_retries: int | None = None,
        **options: Any,
    ) -> Any:
        """Run the task again later. Never returns; use it as ``raise self.retry(...)``.

        With no retry left, raises ``exc``, or ``MaxRetriesExceededError`` without one.
        """
        request = self.request
        limit = self.max_retries if max_retries is None else max_retries
        if request.called_directly:
            raise exc or Retry("Task can be retried", None)
        if not throw:
            raise unsupported(
                "Task.retry(throw=False)", "A retry starts when Retry leaves the task."
            ) from exc
        if (args is not None and list(args) != list(request.args)) or (
            kwargs is not None and dict(kwargs) != dict(request.kwargs)
        ):
            raise unsupported(
                "Task.retry() with other arguments", "Call apply_async() with them and return."
            ) from exc
        for name, value in options.items():
            if name == "queue" and value == request.delivery_info["routing_key"]:
                continue
            if name in (*_ENQUEUE_OPTIONS, "soft_time_limit", "routing_key", "link"):
                raise unsupported(
                    f"Task.retry({name}=)", "A retry keeps the options of the first attempt."
                ) from exc
        check_options(options, "Task.retry")
        if limit is not None and request.retries + 1 > limit:
            if exc:
                raise exc
            raise self.MaxRetriesExceededError(
                f"Can't retry {self.name}[{request.id}] args:{request.args} "
                f"kwargs:{request.kwargs}",
                task_args=request.args,
                task_kwargs=request.kwargs,
            )
        if not eta and countdown is None:
            countdown = self.default_retry_delay
        raise Retry(exc=exc, when=eta or countdown, is_eager=request.is_eager)

    # --- calling -----------------------------------------------------------

    def delay(self, *args: Any, **kwargs: Any) -> Any:
        """``apply_async(args, kwargs)``."""
        return self.apply_async(args, kwargs)

    def apply_async(
        self,
        args: Any = None,
        kwargs: dict | None = None,
        task_id: str | None = None,
        producer: Any = None,
        link: Any = None,
        link_error: Any = None,
        shadow: str | None = None,
        **options: Any,
    ) -> Any:
        """Enqueue the task and return its ``AsyncResult``.

        Works: ``queue``, ``priority``, ``countdown``, ``eta``, ``expires``, ``time_limit``,
        ``link``. See docs/CELERY_PARITY.md for the rest.
        """
        args, kwargs = tuple(args or ()), dict(kwargs or {})
        if self._typed():
            self._signature().bind(*args, **kwargs)  # TypeError, as Celery's check
        options.update(task_id=task_id, producer=producer, link_error=link_error, shadow=shadow)
        if self.app.conf.task_always_eager:
            check_options(options, "apply_async")
            args, kwargs = json.loads(_dumps([args, kwargs]))
            return self.apply(args, kwargs, link=link)
        return enqueue(self, args, kwargs, {**options, "link": link})

    def _typed(self) -> bool:
        return self.app.strict_typing if self.typing is None else self.typing

    def _signature(self) -> inspect.Signature:
        return inspect.signature(self.run)

    def apply(
        self,
        args: Any = None,
        kwargs: dict | None = None,
        link: Any = None,
        link_error: Any = None,
        task_id: str | None = None,
        retries: int | None = None,
        throw: bool | None = None,
        **options: Any,
    ) -> Any:
        """Run the task here and now, with its retries, and return an ``EagerResult``."""
        from sqlery.core.execution import invoke_task

        from .canvas import maybe_list
        from .result import EagerResult

        args, kwargs = tuple(args or ()), dict(kwargs or {})
        throw = self.app.conf.task_eager_propagates if throw is None else throw
        job = types.SimpleNamespace(
            id=task_id or uuid(),
            task_path=self.task_path,
            kwargs=kwargs,
            meta=None,
            retry_count=retries or 0,
            max_retries=0,
            is_eager=True,
            queue_name=None,
        )

        def body(*a: Any, **k: Any) -> Any:  # no soft limit: Celery has none here either
            _last_call.set((job.id, a, k))
            return self._run(Context(job, a, k), a, k)

        state, traceback = states.SUCCESS, None
        while True:
            try:
                retval = invoke_task(body, job, args, kwargs)
            except _CoreRetry as exc:
                _core_task_retry.send(self.task_path, job=job, retry_job=None, exc=exc)
                job.retry_count += 1
                continue
            except (Ignore, Reject) as exc:
                retval = exc
                state = states.IGNORED if isinstance(exc, Ignore) else states.REJECTED
            except Exception as exc:
                if throw:
                    raise
                retval, state, traceback = exc, states.FAILURE, ExceptionInfo(exc).traceback
            break
        if state == states.SUCCESS:
            for callback in maybe_list(link):
                callback.apply((retval,))
        return EagerResult(job.id, retval, state, traceback=traceback, name=self.name)

    def delay_on_commit(self, *args: Any, **kwargs: Any) -> None:
        """Django: ``delay()`` when the current transaction commits."""
        self.apply_async_on_commit(args, kwargs)

    def apply_async_on_commit(self, *args: Any, **kwargs: Any) -> None:
        """Django: ``apply_async()`` when the current transaction commits."""
        from django.db import transaction

        transaction.on_commit(functools.partial(self.apply_async, *args, **kwargs))

    # --- signatures --------------------------------------------------------

    def signature(self, args: Any = None, *starargs: Any, **starkwargs: Any) -> Any:
        """A signature of this task: ``task.signature((2, 2), countdown=10)``."""
        from .canvas import Signature

        return Signature(self, args, *starargs, **starkwargs)

    subtask = signature

    def s(self, *args: Any, **kwargs: Any) -> Any:
        """``signature(args, kwargs)``."""
        return self.signature(args, kwargs)

    def si(self, *args: Any, **kwargs: Any) -> Any:
        """Immutable signature: takes no result from the task before it."""
        return self.signature(args, kwargs, immutable=True)

    def _batch(self, *args: Any, **kwargs: Any) -> Any:
        raise unsupported("Task.map/starmap/chunks", "Use group(task.s(x) for x in items).")

    map = starmap = chunks = _batch

    # --- inside a task -----------------------------------------------------

    def update_state(
        self, task_id: Any = None, state: str | None = None, meta: Any = None, **kwargs: Any
    ) -> None:
        """Publish progress: ``AsyncResult(id).state`` and ``.info`` show it while the task runs.

        Only for custom states of the running task; sqlery sets the built-in ones itself.
        """
        request = self.request
        if state in states.ALL_STATES - {states.STARTED} or state in ("IGNORED", "REJECTED"):
            raise unsupported(f"update_state(state={state!r})", "Return, or raise an exception.")
        if request.called_directly or (task_id is not None and str(task_id) != str(request.id)):
            raise unsupported("update_state() for another task", "Call it in the running task.")
        if not request.is_eager:
            job = _current_job.get()
            checkpoint({"celery_job": job.id, "state": state or states.STARTED, "meta": meta})

    def replace(self, sig: Any) -> Any:
        raise unsupported("Task.replace", "Put the tasks in a chain before you start them.")

    def add_to_chord(self, sig: Any, lazy: bool = False) -> Any:
        raise unsupported("Task.add_to_chord", "Create the whole chord before you start it.")

    def send_event(self, type_: str, retry: bool = True, **fields: Any) -> None:
        warn_noop("Task.send_event", "Use update_state(), or log the event.")

    def AsyncResult(self, task_id: Any, **kwargs: Any) -> Any:
        """The result of the call with this id."""
        from .result import AsyncResult

        return AsyncResult(task_id)

    def __repr__(self) -> str:
        return f"<@task: {self.name}>"


# ---------------------------------------------------------------------------
# Enqueueing
# ---------------------------------------------------------------------------


def _dumps(value: Any) -> str:
    try:
        return json.dumps(value)
    except TypeError as exc:
        raise TypeError(
            f"{exc}. sqlery stores task arguments as plain JSON; pass a string (str(id), "
            "value.isoformat()) and convert it in the task."
        ) from exc


def _aware(value: Any, zone: Any) -> Any:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=zone)
    return value


def enqueue(
    task: Any,
    args: tuple,
    kwargs: dict,
    options: dict,
    depends_on: list[int] | None = None,
    pass_result: str | None = None,
) -> Any:
    """Create the job for ``task`` (a :class:`Task`, or the dotted path of one that is not
    importable here) and return its ``AsyncResult``.

    ``depends_on`` and ``pass_result`` are those of ``sqlery.core.canvas``.
    """
    from ._app import get_current_app
    from .canvas import maybe_list
    from .result import AsyncResult

    known = isinstance(task, Task)
    app = task.app if known else get_current_app()
    name, path = (task.name, task.task_path) if known else (task, task)
    if "<locals>" in path:
        raise NotRegistered(f"{path} (a worker cannot import a task defined in a function)")

    if known:
        own = {key: getattr(task, key, None) for key in (*_ENQUEUE_OPTIONS[:2], "expires")}
        own["routing_key"], own["exchange"] = (
            getattr(task, "routing_key", None),
            getattr(task, "exchange", None),
        )
        own["time_limit"] = task.time_limit
        options = {
            **{k: v for k, v in own.items() if v is not None},
            **{k: v for k, v in options.items() if v is not None},
        }
    options = app._route(name, args, kwargs, options, task if known else None)
    links = maybe_list(options.pop("link", None))
    soft = options.pop("soft_time_limit", None)
    if soft is not None and soft != getattr(task, "soft_time_limit", None):
        warn_noop("apply_async soft_time_limit=", "Set soft_time_limit on the task.")
    spec = {key: options.pop(key, None) for key in _ENQUEUE_OPTIONS}
    check_options(options, "apply_async")

    payload = dict(kwargs)
    if args:
        payload["_args"] = list(args)
    _dumps(payload)
    app._check_beat_on_enqueue()
    if spec["countdown"]:
        spec["eta"] = None  # Celery: the countdown wins
    max_retries = task.max_retries if known else Task.max_retries
    result = apply_async_job(
        path,
        payload,
        queue=str(getattr(spec["queue"], "name", spec["queue"])) if spec["queue"] else None,
        priority=spec["priority"],
        max_retries=_FOREVER if max_retries is None else max_retries,
        allow_parallel=True,  # Celery's workers run any two tasks at the same time
        timeout_seconds=math.ceil(spec["time_limit"]) if spec["time_limit"] else None,
        countdown=spec["countdown"] or None,
        eta=_aware(spec["eta"], app.timezone),
        expires=_aware(spec["expires"], UTC),
        dependencies=depends_on,
        meta={"canvas": {"pass_result": pass_result}} if pass_result else None,
    )
    for callback in links:
        callback._enqueue([result.id], "single")
    return AsyncResult(result.id)


def make_task(app: Any, fun: Callable, base: type, name: str, options: dict) -> Task:
    """The task object for a decorated function, built like Celery: a subclass of ``base``."""
    bound = options.pop("bind", False)
    cls = type(
        fun.__name__,
        (base,),
        {
            "name": name,
            "run": fun if bound else staticmethod(fun),
            "__doc__": fun.__doc__,
            "__module__": fun.__module__,
            "__wrapped__": staticmethod(fun),
            "abstract": False,
            **options,
        },
    )
    task = cls()
    task.__name__, task.__qualname__ = fun.__name__, fun.__qualname__
    module = fun.__module__
    if module == "__main__" and app is not None and app.main:
        module = app.main  # as Celery: `python tasks.py` with Celery("tasks")
    return task._register(app, f"{module}.{fun.__qualname__}")


def register_instance(app: Any, task: Any, name: str | None = None) -> Task:
    """Register a class-based task (``app.register_task(MyTask())``).

    The worker imports a task as an attribute of a module, so the instance is stored next to its
    class, as ``_<Class>_task``.
    """
    task = task() if isinstance(task, type) else task
    cls = type(task)
    task.name = name or task.name or f"{cls.__module__}.{cls.__name__}"
    attribute = f"_{cls.__name__}_task"
    if cls.__module__ in sys.modules:
        setattr(sys.modules[cls.__module__], attribute, task)
    return task._register(app, f"{cls.__module__}.{attribute}")


__all__ = ["Context", "Task", "current_task", "registry"]
