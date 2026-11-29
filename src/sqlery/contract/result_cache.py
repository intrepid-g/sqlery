from __future__ import annotations

from datetime import UTC, datetime

AUTO_CACHE_KEY = "auto"
MIN_TTL_EXCLUSIVE = 0.0


def _to_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def cache_entry_is_fresh(expires_at: datetime | None, now: datetime) -> bool:
    if expires_at is None:
        return True
    return _to_utc(expires_at) > _to_utc(now)


def cache_ttl_is_valid(ttl_seconds: float | None) -> bool:
    if ttl_seconds is None:
        return True
    return ttl_seconds > MIN_TTL_EXCLUSIVE


def uses_auto_cache_key(raw_key: str | None, raw_ttl: float | None) -> bool:
    if raw_key == AUTO_CACHE_KEY:
        return True
    return raw_key is None and raw_ttl is not None
