"""RQ-compatible ``rq.timeouts``.

sqlery's hard job timeout raises the built-in ``TimeoutError`` inside the job, so RQ's
``JobTimeoutException`` *is* that class here: ``except JobTimeoutException:`` in a job catches the
timeout, as under RQ. It also catches any other ``TimeoutError`` (a socket's, for example).
"""

from __future__ import annotations

import signal
from typing import Any

from sqlery.compat.noop import unsupported

BaseTimeoutException = TimeoutError
JobTimeoutException = TimeoutError


class HorseMonitorTimeoutException(BaseTimeoutException):
    """Drop-in for ``rq.timeouts.HorseMonitorTimeoutException`` (never raised by sqlery)."""


class BaseDeathPenalty:
    """Drop-in for ``rq.timeouts.BaseDeathPenalty``: a context manager with a time limit."""

    def __init__(self, timeout: int, exception: type = BaseTimeoutException, **kwargs: Any):
        self._timeout = timeout
        self._exception = exception

    def __enter__(self) -> None:
        self.setup_death_penalty()

    def __exit__(self, type: Any, value: Any, traceback: Any) -> bool:
        self.cancel_death_penalty()
        return False

    def setup_death_penalty(self) -> None:
        raise NotImplementedError()

    def cancel_death_penalty(self) -> None:
        raise NotImplementedError()


class UnixSignalDeathPenalty(BaseDeathPenalty):
    """Raise ``exception`` in the block after ``timeout`` seconds, with ``SIGALRM``.

    Unlike RQ's, leaving the block gives the job's own timeout back its remaining time.
    """

    def handle_death_penalty(self, signum: int, frame: Any) -> None:
        raise self._exception(f"Task exceeded maximum timeout value ({self._timeout} seconds)")

    def setup_death_penalty(self) -> None:
        self._previous = signal.signal(signal.SIGALRM, self.handle_death_penalty)
        self._remaining = signal.setitimer(signal.ITIMER_REAL, self._timeout)[0]

    def cancel_death_penalty(self) -> None:
        left = signal.setitimer(signal.ITIMER_REAL, 0)[0]
        signal.signal(signal.SIGALRM, self._previous or signal.SIG_DFL)
        if self._remaining:
            used = self._timeout - left
            signal.setitimer(signal.ITIMER_REAL, max(self._remaining - used, 0.001))


class TimerDeathPenalty(BaseDeathPenalty):
    """Not supported: sqlery times jobs out with ``SIGALRM`` and by killing the job's process."""

    def __init__(self, timeout: int, exception: type = JobTimeoutException, **kwargs: Any):
        raise unsupported(
            "rq.timeouts.TimerDeathPenalty", "Use UnixSignalDeathPenalty, or the job's timeout."
        )


def get_default_death_penalty_class() -> type[BaseDeathPenalty]:
    """The death penalty class for this platform."""
    return UnixSignalDeathPenalty


__all__ = [
    "BaseDeathPenalty",
    "BaseTimeoutException",
    "HorseMonitorTimeoutException",
    "JobTimeoutException",
    "TimerDeathPenalty",
    "UnixSignalDeathPenalty",
    "get_default_death_penalty_class",
]
