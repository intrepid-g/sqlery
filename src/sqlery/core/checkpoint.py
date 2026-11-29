"""Heartbeat checkpoints for resumable jobs (Temporal-inspired).

A running job can persist progress checkpoints via :func:`checkpoint` and read
the last saved checkpoint via :func:`get_checkpoint`. When a worker crashes or
a job is retried, the next attempt inherits the checkpoint from ``job.meta``
and can resume from where the previous attempt left off.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any

CHECKPOINT_META_KEY = "_checkpoint"

_current_job: ContextVar[Any] = ContextVar("sqlery_current_job", default=None)
_current_backend: ContextVar[Any] = ContextVar("sqlery_current_backend", default=None)


def set_current_job(job: Any, backend: Any = None) -> tuple[Token, Token]:
    """Bind the currently executing job (and optional backend) to this context."""
    return _current_job.set(job), _current_backend.set(backend)


def reset_current_job(tokens: tuple[Token, Token]) -> None:
    """Restore the previous job context."""
    job_token, backend_token = tokens
    _current_job.reset(job_token)
    _current_backend.reset(backend_token)


def get_checkpoint(default: Any = None) -> Any:
    """Return the last saved checkpoint for the currently running job.

    Returns ``default`` if called outside a job or if no checkpoint has been
    saved yet.
    """
    job = _current_job.get()
    if job is None:
        return default
    meta = getattr(job, "meta", None)
    if not isinstance(meta, dict):
        return default
    return meta.get(CHECKPOINT_META_KEY, default)


def checkpoint(data: Any) -> Any:
    """Persist a JSON-serializable progress checkpoint for the current job.

    Updates ``job.meta["_checkpoint"]`` both in memory and in the database so
    that if the worker dies or the job retries, the next attempt can resume
    from ``get_checkpoint()``.

    Raises:
        RuntimeError: If called outside of a running sqlery job.
    """
    job = _current_job.get()
    if job is None:
        raise RuntimeError("checkpoint() must be called inside a running sqlery job")

    meta = getattr(job, "meta", None)
    new_meta = dict(meta) if isinstance(meta, dict) else {}
    new_meta[CHECKPOINT_META_KEY] = data
    job.meta = new_meta

    backend = _current_backend.get()
    if backend is None:
        from ..compat import get_backend

        backend = get_backend()

    save_fn = getattr(backend, "save_job_checkpoint", None)
    if save_fn is not None and getattr(job, "id", None) is not None:
        save_fn(job.id, data)

    return data
