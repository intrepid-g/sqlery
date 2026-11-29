"""Task result caching (Prefect-inspired).

Jobs configured with ``cache_key`` (or ``cache_ttl`` for automatic key
generation from ``task_path`` + ``kwargs``) check ``sqlery_result_cache``
before executing. On a non-expired cache hit, execution is skipped and the
cached value is returned immediately.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from ..contract.result_cache import (
    cache_entry_is_fresh,
    cache_ttl_is_valid,
    uses_auto_cache_key,
)

CACHE_KEY_META = "_cache_key"
CACHE_TTL_META = "_cache_ttl"


def compute_cache_key(task_path: str, kwargs: dict[str, Any] | None = None) -> str:
    """Compute a deterministic SHA-256 cache key for ``(task_path, kwargs)``."""
    payload = json.dumps(
        {"task_path": task_path, "kwargs": kwargs or {}},
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_ttl(ttl: int | float | timedelta | None) -> float | None:
    """Normalize a TTL value into positive seconds, or ``None`` for no expiry."""
    if ttl is None:
        return None
    seconds = ttl.total_seconds() if isinstance(ttl, timedelta) else float(ttl)
    if not cache_ttl_is_valid(seconds):
        raise ValueError("cache_ttl must be positive")
    return seconds


def resolve_job_cache_spec(
    job: Any, kwargs: dict[str, Any] | None = None
) -> tuple[str | None, float | None]:
    """Extract ``(cache_key, cache_ttl_seconds)`` from ``job.meta``.

    Returns ``(None, None)`` when caching is not enabled on the job.
    """
    meta = getattr(job, "meta", None)
    if not isinstance(meta, dict):
        return None, None

    raw_key = meta.get(CACHE_KEY_META)
    raw_ttl = meta.get(CACHE_TTL_META)
    if raw_key is None and raw_ttl is None:
        return None, None

    ttl_seconds = normalize_ttl(raw_ttl) if raw_ttl is not None else None
    if uses_auto_cache_key(raw_key, ttl_seconds):
        task_path = getattr(job, "task_path", "") or ""
        effective_kwargs = kwargs if kwargs is not None else (getattr(job, "kwargs", None) or {})
        key = compute_cache_key(task_path, effective_kwargs)
    else:
        key = str(raw_key)
    return key, ttl_seconds


def get_cached_result(cache_key: str, backend: Any = None) -> tuple[bool, Any]:
    """Look up a non-expired cached result.

    Returns ``(True, deserialized_value)`` on hit, or ``(False, None)`` on miss.
    """
    if backend is None:
        from ..compat import get_backend

        backend = get_backend()

    getter = getattr(backend, "get_result_cache", None)
    if getter is None:
        return False, None

    entry = getter(cache_key)
    if entry is None:
        return False, None

    expires_at = getattr(entry, "expires_at", None)
    if not cache_entry_is_fresh(expires_at, datetime.now(UTC)):
        return False, None

    raw_output = getattr(entry, "output", "")
    try:
        return True, json.loads(raw_output)
    except (TypeError, ValueError):
        return True, raw_output


def set_cached_result(
    cache_key: str,
    value: Any,
    ttl: int | float | timedelta | None = None,
    task_path: str = "",
    backend: Any = None,
) -> None:
    """Store a result in the cache with an optional TTL."""
    if backend is None:
        from ..compat import get_backend

        backend = get_backend()

    setter = getattr(backend, "set_result_cache", None)
    if setter is None:
        return

    ttl_seconds = normalize_ttl(ttl)
    expires_at = (
        datetime.now(UTC) + timedelta(seconds=ttl_seconds)
        if ttl_seconds is not None
        else None
    )
    try:
        serialized = json.dumps(value, default=str)
    except (TypeError, ValueError):
        serialized = json.dumps(str(value))

    setter(cache_key, serialized, expires_at=expires_at, task_path=task_path)


def invalidate_cache(cache_key: str, backend: Any = None) -> bool:
    """Delete a cached result by key. Returns True if an entry was removed."""
    if backend is None:
        from ..compat import get_backend

        backend = get_backend()

    deleter = getattr(backend, "delete_result_cache", None)
    if deleter is None:
        return False
    return bool(deleter(cache_key))
