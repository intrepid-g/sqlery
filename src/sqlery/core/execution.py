"""Single call site that actually runs a task body for both executors.

Adds, around the user's function: ``bind=True`` context injection, the soft time limit, and
the ``task_prerun`` / ``task_success`` / ``task_failure`` / ``task_postrun`` signals.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import signal
import traceback as tb
from typing import Any

from .cache import get_cached_result, resolve_job_cache_spec, set_cached_result
from .checkpoint import reset_current_job, set_current_job
from .retry import TaskContext
from .signals import task_failure, task_postrun, task_prerun, task_success

logger = logging.getLogger(__name__)

__all__ = [
    "SoftTimeLimitExceeded",
    "ainvoke_task",
    "invoke_task",
    "RQCompatJob",
    "run_success_callback",
    "run_failure_callback",
]


class RQCompatJob:
    """Makes a job look like an RQ ``Job`` for ``on_success`` / ``on_failure`` callbacks.

    RQ callbacks see ``job.id`` as the string id given at enqueue time. In sqlery that string
    is ``job.job_name``; ``job.id`` is the integer primary key. This wrapper proxies every
    attribute to the real job but returns ``job_name`` (falling back to ``str(pk)``) for ``.id``.
    """

    def __init__(self, job):
        object.__setattr__(self, "_job", job)

    @property
    def id(self):
        job = object.__getattribute__(self, "_job")
        name = getattr(job, "job_name", None)
        if name:
            return name
        pk = getattr(job, "pk", None)  # Django models; SQLModel rows only have ``id``
        return str(pk if pk is not None else job.id)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_job"), name)

    def __setattr__(self, name, value):
        setattr(object.__getattribute__(self, "_job"), name, value)


def _run_callback(path: str, job: Any, result: Any, kind: str) -> None:
    from .utils import import_task

    try:
        cb = import_task(path)
        cb(RQCompatJob(job), None, result)
    except Exception:
        # A broken callback must never change the job's outcome.
        logger.exception(f"{kind} callback failed for job {getattr(job, 'id', '?')}")


def run_success_callback(job: Any, result: Any) -> None:
    """Invoke the job's ``on_success_path`` callback as ``cb(job, None, result)``, if set."""
    path = getattr(job, "on_success_path", "") or ""
    if path:
        _run_callback(path, job, result, "on_success")


def run_failure_callback(job: Any, exc: BaseException | None = None) -> None:
    """Invoke the job's ``on_failure_path`` callback, if set.

    Supports both RQ's 5-argument form ``cb(job, connection, exc_type, exc_value, tb)``
    and sqlery's legacy 3-argument form ``cb(job, connection, None)``.

    Runs on every failed attempt (before the retry decision), as the Django executor always has.
    """
    path = getattr(job, "on_failure_path", "") or ""
    if not path:
        return
    from .utils import import_task

    try:
        cb = import_task(path)
        sig = inspect.signature(cb)
        pos_params = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if len(pos_params) >= 5:
            exc_type = type(exc) if exc is not None else None
            exc_tb = exc.__traceback__ if exc is not None else None
            cb(RQCompatJob(job), None, exc_type, exc, exc_tb)
        else:
            cb(RQCompatJob(job), None, None)
    except Exception:
        # A broken callback must never change the job's outcome.
        logger.exception(f"on_failure callback failed for job {getattr(job, 'id', '?')}")


class SoftTimeLimitExceeded(Exception):
    """Raised inside a task when its ``soft_time_limit`` elapses.

    Catch it to clean up; the hard limit (the job's ``timeout_seconds``) still fires
    afterwards if the task keeps running.
    """


def _arm_soft_limit(task_func: Any, job: Any) -> bool:
    """Two-phase SIGALRM: soft limit raises SoftTimeLimitExceeded, then the remainder of
    the hard limit raises TimeoutError (same error the executors already produce).

    Returns True when the job has no hard limit at all: then no executor disarms the alarm
    after the task, and the caller has to.
    """
    soft = getattr(task_func, "soft_time_limit", None)
    if not soft or not hasattr(signal, "setitimer"):
        return False
    hard = getattr(job, "timeout_seconds", None)
    # Without a timeout of its own the job still has the default one: the executor armed it
    # just before, and its handler raises the right error (#85).
    default_handler = signal.getsignal(signal.SIGALRM)
    default_left = 0.0 if hard else signal.getitimer(signal.ITIMER_REAL)[0]
    # Old: if hard and soft >= hard  (the default limit was replaced and never came back)
    if (hard or default_left) and soft >= (hard or default_left):
        return False  # the hard limit fires first anyway

    state = {"soft_fired": False}

    def handler(signum, frame):
        if not state["soft_fired"]:
            state["soft_fired"] = True
            if hard:
                signal.setitimer(signal.ITIMER_REAL, max(hard - soft, 0.001))
            elif default_left:
                signal.signal(signal.SIGALRM, default_handler)
                signal.setitimer(signal.ITIMER_REAL, max(default_left - soft, 0.001))
            raise SoftTimeLimitExceeded(f"Job {job.id} exceeded soft time limit of {soft} seconds")
        raise TimeoutError(f"Job {job.id} exceeded timeout of {hard} seconds")

    try:
        signal.signal(signal.SIGALRM, handler)
        signal.setitimer(signal.ITIMER_REAL, float(soft))
    except ValueError:
        # Not the main thread: signals unavailable, same limitation as the hard timeout.
        logger.warning(f"Job {job.id}: soft_time_limit ignored (not in main thread)")
        return False
    return not (hard or default_left)


def _with_upstream_results(job: Any, args: tuple | list) -> tuple:
    """Prepend upstream results for canvas steps (chain/chord body).

    ``meta["canvas"]["pass_result"]`` is ``"single"`` (previous result as first argument) or
    ``"list"`` (list of all dependency results, in dependency order, as first argument).
    """
    meta = getattr(job, "meta", None)
    mode = (meta.get("canvas") or {}).get("pass_result") if isinstance(meta, dict) else None
    if not mode:
        return tuple(args)
    from .result import AsyncResult

    results = [AsyncResult(dep).result for dep in (getattr(job, "dependencies", None) or [])]
    lead = results[0] if mode == "single" and results else results
    return (lead, *args)


def invoke_task(task_func: Any, job: Any, args: tuple | list, kwargs: dict) -> Any:
    """Run the task and emit lifecycle signals. Re-raises task exceptions unchanged.

    A coroutine that the task returns is run to completion here, so the signals and the result
    cache see what its body did.
    """
    args = _with_upstream_results(job, args)
    sender = getattr(job, "task_path", "") or ""
    task_prerun.send(sender, job=job, args=tuple(args), kwargs=dict(kwargs))

    cache_key, cache_ttl = resolve_job_cache_spec(job, kwargs)
    if cache_key is not None:
        hit, cached_val = get_cached_result(cache_key)
        if hit:
            task_success.send(sender, job=job, result=cached_val)
            task_postrun.send(
                sender,
                job=job,
                args=tuple(args),
                kwargs=dict(kwargs),
                state="SUCCESS",
                retval=cached_val,
            )
            return cached_val

    ctx_tokens = set_current_job(job)
    disarm = False
    try:
        disarm = _arm_soft_limit(task_func, job)
        if getattr(task_func, "bind", False):
            inner = getattr(task_func, "func", task_func)
            result = inner(TaskContext.from_job(job), *args, **kwargs)
        else:
            result = task_func(*args, **kwargs)
        # REGRESSION 2026-05-25: @async_job silently "succeeded" without running
        # Root cause: coroutine returned by async task was never awaited
        # Old: the callers ran it, after the success signals and the cache write below (#80)
        if inspect.iscoroutine(result):
            result = asyncio.run(result)
    except BaseException as exc:
        task_failure.send(sender, job=job, exc=exc, traceback=tb.format_exc())
        task_postrun.send(
            sender, job=job, args=tuple(args), kwargs=dict(kwargs), state="FAILURE", retval=exc
        )
        raise
    finally:
        if disarm:  # else a soft limit that was not reached fires in the executor's own code
            signal.setitimer(signal.ITIMER_REAL, 0)
        reset_current_job(ctx_tokens)

    if cache_key is not None:
        set_cached_result(cache_key, result, ttl=cache_ttl, task_path=sender)

    task_success.send(sender, job=job, result=result)
    task_postrun.send(
        sender, job=job, args=tuple(args), kwargs=dict(kwargs), state="SUCCESS", retval=result
    )
    return result


async def ainvoke_task(task_func: Any, job: Any, args: tuple | list, kwargs: dict) -> Any:
    """Async counterpart of :func:`invoke_task` for the AsyncWorker.

    Same upstream-result injection, ``bind=True`` context and lifecycle signals, but the task
    body is awaited (coroutine functions) or off-loaded to a thread (sync functions), and
    blocking DB lookups never run on the event loop. The soft time limit is not armed: it relies
    on SIGALRM, which would interrupt every other in-flight job on the loop.

    Note:
        ``task_prerun`` / ``task_postrun`` / ``task_success`` / ``task_failure`` receivers and
        the start of a ``bind=True`` context (``TaskContext.from_job``) run on the event loop.
        A receiver that does Django ORM work must use async-safe APIs (``a``-prefixed queryset
        methods, or ``sync_to_async``), since sync ORM calls raise ``SynchronousOnlyOperation``
        inside a running loop and a blocking receiver stalls every in-flight job.
    """
    meta = getattr(job, "meta", None)
    if isinstance(meta, dict) and (meta.get("canvas") or {}).get("pass_result"):
        args = await asyncio.to_thread(_with_upstream_results, job, args)
    else:
        args = tuple(args)
    sender = getattr(job, "task_path", "") or ""
    task_prerun.send(sender, job=job, args=args, kwargs=dict(kwargs))

    cache_key, cache_ttl = resolve_job_cache_spec(job, kwargs)
    if cache_key is not None:
        hit, cached_val = await asyncio.to_thread(get_cached_result, cache_key)
        if hit:
            task_success.send(sender, job=job, result=cached_val)
            task_postrun.send(
                sender,
                job=job,
                args=args,
                kwargs=dict(kwargs),
                state="SUCCESS",
                retval=cached_val,
            )
            return cached_val

    ctx_tokens = set_current_job(job)
    try:
        inner = getattr(task_func, "func", task_func)
        call_args = (
            (TaskContext.from_job(job), *args) if getattr(task_func, "bind", False) else args
        )
        if inspect.iscoroutinefunction(inner):
            result = await inner(*call_args, **kwargs)
        else:
            result = await asyncio.to_thread(inner, *call_args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
    except BaseException as exc:
        task_failure.send(sender, job=job, exc=exc, traceback=tb.format_exc())
        task_postrun.send(
            sender, job=job, args=args, kwargs=dict(kwargs), state="FAILURE", retval=exc
        )
        raise
    finally:
        reset_current_job(ctx_tokens)

    if cache_key is not None:
        await asyncio.to_thread(set_cached_result, cache_key, result, cache_ttl, sender)

    task_success.send(sender, job=job, result=result)
    task_postrun.send(
        sender, job=job, args=args, kwargs=dict(kwargs), state="SUCCESS", retval=result
    )
    return result
