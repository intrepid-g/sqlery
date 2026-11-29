from __future__ import annotations

RETRY_PENDING_PREFIX = "retry_pending"
RETRY_PENDING_SEP = ":"
ZERO_RETRIES = 0
BACKOFF_BASE = 2


def has_retry_budget(retry_count: int, max_retries: int) -> bool:
    return max_retries > ZERO_RETRIES and retry_count < max_retries


def retry_is_pending(termination_reason: str | None) -> bool:
    if not termination_reason:
        return False
    return termination_reason == RETRY_PENDING_PREFIX or termination_reason.startswith(
        RETRY_PENDING_PREFIX + RETRY_PENDING_SEP
    )


def retry_delay_seconds(
    retry_count: int,
    retry_backoff: float,
    retry_backoff_max: float | None = None,
) -> float:
    delay = float(retry_backoff) * (BACKOFF_BASE**retry_count)
    if retry_backoff_max is not None and delay > retry_backoff_max:
        return float(retry_backoff_max)
    return delay
