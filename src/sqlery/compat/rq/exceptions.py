"""RQ-compatible exception classes."""

from __future__ import annotations


class NoSuchJobError(Exception):
    """Drop-in for ``rq.exceptions.NoSuchJobError``."""


class DuplicateJobError(Exception):
    """Drop-in for ``rq.exceptions.DuplicateJobError``."""


class InvalidJobOperation(Exception):
    """Drop-in for ``rq.exceptions.InvalidJobOperation``."""


class InvalidJobDependency(Exception):
    """Drop-in for ``rq.exceptions.InvalidJobDependency``."""


class DeserializationError(Exception):
    """Drop-in for ``rq.exceptions.DeserializationError``."""


class DequeueTimeout(Exception):
    """Drop-in for ``rq.exceptions.DequeueTimeout``."""


class TimeoutFormatError(Exception):
    """Drop-in for ``rq.exceptions.TimeoutFormatError``."""


__all__ = [
    "NoSuchJobError",
    "DuplicateJobError",
    "InvalidJobOperation",
    "InvalidJobDependency",
    "DeserializationError",
    "DequeueTimeout",
    "TimeoutFormatError",
]
