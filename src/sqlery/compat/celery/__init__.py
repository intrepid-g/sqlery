"""Celery's import paths on top of sqlery: change ``from celery`` to
``from sqlery.compat.celery``.

    from sqlery.compat.celery import Celery, shared_task, chain, group, chord
    from sqlery.compat.celery.result import AsyncResult
    from sqlery.compat.celery.schedules import crontab
    from sqlery.compat.celery.utils.log import get_task_logger

What sqlery has works. What it does not have (brokers, exchanges, prefetch, ...) can be imported,
set and called, does nothing, and gives a ``CompatWarning``; where doing nothing would lose work or
return a false answer, ``CompatNotSupportedError`` is raised. docs/CELERY_PARITY.md lists both.

Celery itself is neither imported nor needed.
"""

from __future__ import annotations

from sqlery.compat.noop import CompatNotSupportedError, CompatWarning

from . import exceptions, result, schedules, signals, states
from ._app import Celery, current_app, shared_task
from ._task import Task, current_task
from .canvas import (
    Signature,
    chain,
    chord,
    chunks,
    group,
    maybe_signature,
    signature,
    subtask,
    xmap,
    xstarmap,
)
from .utils import uuid

__all__ = [
    "Celery",
    "CompatNotSupportedError",
    "CompatWarning",
    "Signature",
    "Task",
    "chain",
    "chord",
    "chunks",
    "current_app",
    "current_task",
    "exceptions",
    "group",
    "maybe_signature",
    "result",
    "schedules",
    "shared_task",
    "signals",
    "signature",
    "states",
    "subtask",
    "uuid",
    "xmap",
    "xstarmap",
]
