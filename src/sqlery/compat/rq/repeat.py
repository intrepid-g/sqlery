"""RQ-compatible Repeat descriptor."""

from __future__ import annotations

from typing import Any


class Repeat:
    """Drop-in for ``rq.Repeat`` / ``rq.repeat.Repeat``.

    Note: sqlery does not have native RQ-style post-completion repeat scheduling.
    As an approximation, extra runs are enqueued eagerly at enqueue time spaced
    by ``interval``.
    """

    def __init__(self, times: int, interval: int | list[int] = 0):
        if times < 1:
            raise ValueError("Repeat `times` must be >= 1")
        self.times = int(times)
        if isinstance(interval, (int, float)):
            if interval < 0:
                raise ValueError("Repeat `interval` must be >= 0")
            self.intervals: list[int] = [int(interval)]
        else:
            intervals = [int(i) for i in interval]
            if any(i < 0 for i in intervals):
                raise ValueError("Repeat `interval` values must be >= 0")
            self.intervals = intervals or [0]

    @property
    def interval(self) -> list[int]:
        return self.intervals

    def get_interval(self, run_index: int) -> int:
        """Return interval (in seconds) for the given 0-based repeat run."""
        if run_index < len(self.intervals):
            return self.intervals[run_index]
        return self.intervals[-1]

    def __repr__(self) -> str:
        return f"Repeat(times={self.times!r}, interval={self.intervals!r})"

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Repeat):
            return NotImplemented
        return self.times == other.times and self.intervals == other.intervals


__all__ = ["Repeat"]
