from __future__ import annotations

MIN_CONCURRENCY_LIMIT = 1


def tag_limit_is_valid(limit: int) -> bool:
    return isinstance(limit, int) and not isinstance(limit, bool) and limit >= MIN_CONCURRENCY_LIMIT


def tag_at_concurrency_capacity(running_count: int, limit: int | None) -> bool:
    if limit is None:
        return False
    return running_count >= limit


def effective_tag_limits(
    static_limits: dict[str, int],
    dynamic_limits: dict[str, int],
) -> dict[str, int]:
    merged = dict(static_limits)
    merged.update(dynamic_limits)
    return merged
