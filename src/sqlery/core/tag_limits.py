"""Dynamic DB-backed tag concurrency limits (Prefect-inspired).

Complements static ``TAG_CONCURRENCY_LIMITS`` settings by allowing concurrency
limits to be created, updated, or removed at runtime in ``sqlery_tag_lock``
without restarting workers. DB limits override static config for the same tag.
"""

from __future__ import annotations

from typing import Any

from ..contract.tag_limits import effective_tag_limits, tag_limit_is_valid


def set_tag_concurrency_limit(tag: str, limit: int, backend: Any = None) -> None:
    """Set or update the runtime concurrency limit for ``tag`` in the database.

    Args:
        tag: Tag name (non-empty string).
        limit: Maximum number of concurrent running jobs with this tag (>= 1).
        backend: Optional backend instance; defaults to ``get_backend()``.
    """
    if not tag or not isinstance(tag, str):
        raise ValueError("tag must be a non-empty string")
    if not tag_limit_is_valid(limit):
        raise ValueError("limit must be a positive integer")

    if backend is None:
        from ..compat import get_backend

        backend = get_backend()

    backend.set_tag_concurrency_limit(tag, limit)


def delete_tag_concurrency_limit(tag: str, backend: Any = None) -> bool:
    """Remove the runtime concurrency limit override for ``tag`` from the database."""
    if backend is None:
        from ..compat import get_backend

        backend = get_backend()

    return bool(backend.delete_tag_concurrency_limit(tag))


def get_tag_concurrency_limits(backend: Any = None) -> dict[str, int]:
    """Return effective tag concurrency limits (static config merged with DB overrides)."""
    from .claiming import _config_limits

    static_limits: dict[str, int] = dict(_config_limits("TAG_CONCURRENCY_LIMITS"))
    dynamic_limits: dict[str, int] = {}

    if backend is None:
        from ..compat import get_backend

        backend = get_backend()

    getter = getattr(backend, "get_tag_concurrency_limits", None)
    if getter is not None:
        try:
            db_limits = getter()
            if isinstance(db_limits, dict):
                dynamic_limits = db_limits
        except Exception:
            # Tolerate missing table/column before migrations have run.
            pass

    return effective_tag_limits(static_limits, dynamic_limits)
