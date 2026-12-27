"""Party: Dashboard.

It presents the full job lifecycle, classifies system health and stuck work,
bounds explorer pages, and serves cached snapshots without hammering the database.
"""

from __future__ import annotations

from datetime import UTC, datetime

DEFAULT_SNAPSHOT_CACHE_TTL_SECONDS = 0.75
DEFAULT_STUCK_THRESHOLD_SECONDS = 300
DEFAULT_STALE_WORKER_SECONDS = 120
DEFAULT_PAGE_LIMIT = 50
MIN_PAGE_LIMIT = 1
MAX_PAGE_LIMIT = 200
ERROR_PREVIEW_CHARS = 300

HEALTH_HEALTHY = "healthy"
HEALTH_DEGRADED = "degraded"
HEALTH_CLOGGED = "clogged"

LIFECYCLE_STATUSES = (
    "all",
    "queued",
    "scheduled",
    "running",
    "success",
    "failed",
    "archived",
    "stuck",
)


def _to_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _round_non_negative(seconds: float) -> float:
    return round(max(0.0, float(seconds)), 3)


def snapshot_cache_is_fresh(
    cached_at: float,
    cached_threshold: int,
    requested_threshold: int,
    ttl_seconds: float,
    now_monotonic: float,
) -> bool:
    """Clause DSH-1 (decision): a cached snapshot is reusable only within TTL for the same stuck threshold."""
    if ttl_seconds <= 0:
        return False
    if cached_threshold != requested_threshold:
        return False
    return (now_monotonic - cached_at) < ttl_seconds


def clamp_page_window(limit: int, offset: int) -> tuple[int, int]:
    """Clause DSH-2 (obligation): explorer pages stay within [MIN_PAGE_LIMIT, MAX_PAGE_LIMIT] and offset >= 0."""
    clamped_limit = max(MIN_PAGE_LIMIT, min(int(limit), MAX_PAGE_LIMIT))
    clamped_offset = max(0, int(offset))
    return clamped_limit, clamped_offset


def normalize_lifecycle_status(status: str | None) -> str:
    """Clause DSH-3 (decision): unknown or blank status filters fall back to 'all'."""
    norm = (status or "all").strip().lower()
    return norm if norm in LIFECYCLE_STATUSES else "all"


def is_scheduled_for_future(
    status: str,
    scheduled_at: datetime | None,
    now: datetime,
) -> bool:
    """Clause DSH-4 (decision): a queued job with a future scheduled_at is deferred, not immediately claimable."""
    if status != "queued" or scheduled_at is None:
        return False
    return _to_utc(scheduled_at) > _to_utc(now)


def queue_wait_seconds(
    status: str,
    created_at: datetime | None,
    scheduled_at: datetime | None,
    started_at: datetime | None,
    now: datetime,
) -> float | None:
    """Clause DSH-5 (decision): wait time runs from ready time to start (or to now while ready and queued)."""
    if created_at is None and scheduled_at is None:
        return None
    created_u = _to_utc(created_at) if created_at is not None else None
    scheduled_u = _to_utc(scheduled_at) if scheduled_at is not None else None
    now_u = _to_utc(now)

    wait_base = (
        scheduled_u
        if (scheduled_u is not None and created_u is not None and scheduled_u > created_u)
        else (created_u or scheduled_u)
    )
    if wait_base is None:
        return None

    if started_at is not None:
        return _round_non_negative((_to_utc(started_at) - wait_base).total_seconds())
    if status == "queued" and not is_scheduled_for_future(status, scheduled_at, now_u):
        return _round_non_negative((now_u - wait_base).total_seconds())
    return None


def execution_duration_seconds(
    started_at: datetime | None,
    finished_at: datetime | None,
    recorded_duration: float | None,
) -> float | None:
    """Clause DSH-6 (decision): execution duration prefers the recorded figure, else finished_at - started_at."""
    if recorded_duration is not None:
        return _round_non_negative(recorded_duration)
    if started_at is not None and finished_at is not None:
        return _round_non_negative((_to_utc(finished_at) - _to_utc(started_at)).total_seconds())
    return None


def running_elapsed_seconds(
    status: str,
    started_at: datetime | None,
    now: datetime,
) -> int | None:
    """Clause DSH-7 (decision): whole elapsed seconds for an actively running job, None otherwise."""
    if status != "running" or started_at is None:
        return None
    return max(0, int((_to_utc(now) - _to_utc(started_at)).total_seconds()))


def stuck_reason(
    started_at: datetime | None,
    worker_id: str | None,
    dead_worker_ids: set[str],
    threshold_seconds: int,
    now: datetime,
) -> str | None:
    """Clause DSH-8 (decision): a running job is stuck if its worker died or it exceeded the age threshold."""
    if worker_id and worker_id in dead_worker_ids:
        return "dead_worker"
    if started_at is not None:
        elapsed = (_to_utc(now) - _to_utc(started_at)).total_seconds()
        if elapsed >= threshold_seconds:
            return f"running_over_{threshold_seconds}s"
    return None


def system_health_status(
    stuck_count: int,
    queued_count: int,
    failed_count: int,
    worker_count: int,
    dead_worker_count: int,
) -> str:
    """Clause DSH-9 (decision): overall system health is clogged, degraded, or healthy."""
    if stuck_count > 0 or (queued_count > 0 and worker_count > 0 and dead_worker_count == worker_count):
        return HEALTH_CLOGGED
    if failed_count > 0 or dead_worker_count > 0:
        return HEALTH_DEGRADED
    return HEALTH_HEALTHY


def error_preview(error: str | None, include_detail: bool) -> str:
    """Clause DSH-10 (obligation): inspector views receive the full error; list views cap it at ERROR_PREVIEW_CHARS."""
    text = error or ""
    return text if include_detail else text[:ERROR_PREVIEW_CHARS]


def matches_job_search(
    query: str | None,
    job_id: str,
    task_path: str,
    job_name: str | None,
    queue_name: str,
    error: str,
    tags: list[str],
) -> bool:
    """Clause DSH-11 (decision): case-insensitive substring match across a job's identifying fields."""
    needle = (query or "").strip().lower()
    if not needle:
        return True
    return (
        needle in str(job_id).lower()
        or needle in (task_path or "").lower()
        or needle in (job_name or "").lower()
        or needle in (queue_name or "").lower()
        or needle in (error or "").lower()
        or any(needle in str(t).lower() for t in (tags or []))
    )
