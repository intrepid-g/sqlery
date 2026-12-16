"""RQ-compatible RateLimit descriptor."""

from __future__ import annotations

from typing import Any


class RateLimit:
    """Drop-in for ``rq.RateLimit`` / ``rq.rate_limit.RateLimit`` (added in RQ 3.0).

    Note: sqlery enforces rate/concurrency limits via ``TAG_CONCURRENCY_LIMITS`` /
    ``TAG_RATE_LIMITS``. Passing ``rate_limit=RateLimit(...)`` maps to a job tag
    (``rate_limit:<name>`` or ``rate_limit:<max_executions>/<interval>``) so the
    limit can be configured in sqlery's tag settings without leaking into task kwargs.
    """

    def __init__(
        self,
        max_executions: int | None = None,
        interval: int | None = None,
        *,
        limit: int | None = None,
        name: str | None = None,
        **_ignored: Any,
    ):
        if max_executions is None and limit is not None:
            max_executions = limit
        self.max_executions = max_executions
        self.interval = interval
        self.name = name

    @property
    def tag(self) -> str:
        if self.name:
            return f"rate_limit:{self.name}"
        return f"rate_limit:{self.max_executions}/{self.interval}"

    def __repr__(self) -> str:
        return (
            f"RateLimit(max_executions={self.max_executions!r}, "
            f"interval={self.interval!r}, name={self.name!r})"
        )

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, RateLimit):
            return NotImplemented
        return (
            self.max_executions == other.max_executions
            and self.interval == other.interval
            and self.name == other.name
        )


__all__ = ["RateLimit"]
