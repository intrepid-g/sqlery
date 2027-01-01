"""Celery-compatible ``celery.utils.log``: plain ``logging`` loggers.

sqlery's workers configure logging (``sqlery.core.log_config``); there is no separate task log
format, so ``%(task_id)s`` and ``%(task_name)s`` are not available.
"""

from __future__ import annotations

import logging

task_logger = logging.getLogger("celery.task")


def get_logger(name: str) -> logging.Logger:
    """The logger called ``name``."""
    return logging.getLogger(name)


def get_task_logger(name: str) -> logging.Logger:
    """The logger called ``name``, for use in tasks."""
    if name in ("celery", "celery.task"):
        raise RuntimeError(f"Logger name {name!r} is reserved!")
    return logging.getLogger(name)


__all__ = ["get_logger", "get_task_logger", "task_logger"]
