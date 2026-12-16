"""RQ-compatible Callback descriptor."""

from __future__ import annotations

from typing import Any, Callable


class Callback:
    """Drop-in for ``rq.Callback`` / ``rq.callbacks.Callback``.

    Wraps a callback callable (or dotted import path) and optional timeout.
    """

    def __init__(self, func: Callable | str, timeout: int | str | None = None):
        if not (callable(func) or isinstance(func, str)):
            raise ValueError("Callback `func` must be a callable or import path string")
        self.func = func
        self.timeout = timeout

    @property
    def name(self) -> str:
        if isinstance(self.func, str):
            return self.func
        return f"{self.func.__module__}.{self.func.__qualname__}"

    def __repr__(self) -> str:
        return f"Callback(func={self.func!r}, timeout={self.timeout!r})"

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Callback):
            return NotImplemented
        return self.func == other.func and self.timeout == other.timeout


__all__ = ["Callback"]
