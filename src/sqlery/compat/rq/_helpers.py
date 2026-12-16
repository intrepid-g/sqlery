"""Internal helpers shared across sqlery.compat.rq submodules."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from .exceptions import TimeoutFormatError

_TIMEOUT_RE = re.compile(r"^\s*(\d+)\s*([smhd]?)\s*$", re.IGNORECASE)
_UNIT_MULT = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def _is_django_mode() -> bool:
    """Delegate through sqlery.compat.rq so monkeypatching works consistently."""
    import sqlery.compat.rq as _rq

    return _rq.is_django_mode()


def _get_backend():
    """Delegate through sqlery.compat.rq so monkeypatching works consistently."""
    import sqlery.compat.rq as _rq

    return _rq.get_backend()


def _parse_timeout(value: int | float | str | None) -> int | None:
    """Parse RQ-style timeout values (int, float, or '30s'/'10m'/'1h'/'1d') to seconds."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise TimeoutFormatError(f"Invalid timeout: {value!r}")
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        m = _TIMEOUT_RE.match(value)
        if not m:
            raise TimeoutFormatError(f"Invalid timeout format: {value!r}")
        amount, unit = int(m.group(1)), m.group(2).lower()
        return amount * _UNIT_MULT[unit]
    raise TimeoutFormatError(f"Invalid timeout type: {type(value).__name__}")


def _resolve_task_path(func: Any) -> str:
    """Return dotted import path for a callable, Callback, or string."""
    from .callbacks import Callback

    if isinstance(func, Callback):
        return func.name
    if isinstance(func, str):
        return func
    return f"{func.__module__}.{func.__qualname__}"


def _normalize_when_local_to_utc(when: datetime) -> datetime:
    """Convert a naive datetime from local time to UTC (matching RQ's enqueue_at)."""
    if when.tzinfo is None:
        return when.astimezone(UTC)
    return when.astimezone(UTC)
