"""Pluggable dashboard package for sqlery (native Sqlery + drop-in Celery)."""

from __future__ import annotations

import os
from typing import Any

from .backend import DashboardBackend, SqleryDashboardBackend
from .celery_backend import CeleryDashboardBackend
from .throughput import ThroughputSample, ThroughputTracker

_active_backend: DashboardBackend | None = None


def set_dashboard_backend(backend: DashboardBackend | None) -> None:
    """Set the active dashboard backend (e.g. ``CeleryDashboardBackend(celery_app)``)."""
    global _active_backend
    _active_backend = backend


def get_dashboard_backend() -> DashboardBackend:
    """Return the active dashboard backend, auto-configuring from env if unset.

    Environment variables for zero-code Celery-only dashboard mode:
    - ``SQLERY_CELERY_APP=myproject.celery:app``
    - ``SQLERY_CELERY_BROKER_URL=redis://localhost:6379/0``
    """
    global _active_backend
    if _active_backend is not None:
        return _active_backend

    celery_app_path = os.environ.get("SQLERY_CELERY_APP")
    if celery_app_path:
        _active_backend = CeleryDashboardBackend(celery_app_path)
        return _active_backend

    broker_url = os.environ.get("SQLERY_CELERY_BROKER_URL")
    if broker_url:
        result_backend = os.environ.get("SQLERY_CELERY_RESULT_BACKEND")
        _active_backend = CeleryDashboardBackend.from_broker_url(
            broker_url, result_backend=result_backend
        )
        return _active_backend

    _active_backend = SqleryDashboardBackend()
    return _active_backend


def create_dashboard_app(backend: DashboardBackend | None = None) -> Any:
    """Create/configure the FastAPI dashboard app with the given backend."""
    if backend is not None:
        set_dashboard_backend(backend)
    from ..fastapi_sqlery.app import app

    return app


__all__ = [
    "DashboardBackend",
    "SqleryDashboardBackend",
    "CeleryDashboardBackend",
    "ThroughputSample",
    "ThroughputTracker",
    "get_dashboard_backend",
    "set_dashboard_backend",
    "create_dashboard_app",
]
