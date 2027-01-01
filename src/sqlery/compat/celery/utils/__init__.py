"""Celery-compatible ``celery.utils``."""

from __future__ import annotations

import uuid as _uuid


def uuid() -> str:
    """A random UUID string. sqlery's own task ids are integers, chosen by the database."""
    return str(_uuid.uuid4())


gen_unique_id = uuid

__all__ = ["gen_unique_id", "uuid"]
