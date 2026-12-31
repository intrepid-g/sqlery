"""Projects the native engine refuses. ``NATIVE_REFUSE`` names the function that makes one.

Standalone: called as SQLERY_WORKER_BOOTSTRAP. Django: the app ``ready()`` hook calls it.
"""

import os


def _noop(*args, **kwargs):
    """A hook of the project."""


def apply():
    globals()[os.environ["NATIVE_REFUSE"]]()


# --- both modes ---


def patch():
    from sqlery.core.worker import WorkerProcess

    def _heartbeat(self, status, job_id=None):
        """The project's own."""

    WorkerProcess._heartbeat = _heartbeat


def subclass():
    from sqlery.core import worker

    class Mine(worker.WorkerProcess):
        """A worker of the project's own."""

    worker.WorkerProcess = Mine


def backend():
    from sqlery import compat
    from sqlery.compat import get_backend

    class Mine(type(get_backend())):
        """A backend of the project's own."""

    compat._backend = Mine()


def bad_setting():
    _set("WORKER_POLL_INTERVAL", "often")


def bad_limits():
    _set("TAG_CONCURRENCY_LIMITS", {"a": "many"})


def bad_crash_cap():
    _set("MAX_CRASH_REQUEUES", "x")


def _set(name, value):
    from sqlery.compat import is_django_mode, set_config

    if is_django_mode():
        from django.conf import settings

        settings.DJANGO_SQL_JOBS[name] = value
    else:
        set_config(name, value)


# --- Django ---


def model_receiver():
    from django.db.models.signals import post_save

    from sqlery.django_sqlery.models import QueuedJob

    post_save.connect(_noop, sender=QueuedJob)


def any_model_receiver():
    from django.db.models.signals import pre_delete

    pre_delete.connect(_noop)


def connection_receiver():
    from django.db.backends.signals import connection_created

    connection_created.connect(_noop)


def wrapper():
    from django.db import connection

    connection.execute_wrappers.append(_noop)


def column():
    from django.db import models

    from sqlery.django_sqlery.models import QueuedJob

    QueuedJob.add_to_class("tenant", models.TextField(null=True))


# --- standalone ---


def model_listener():
    from sqlalchemy import event

    from sqlery.core.models import QueuedJob

    event.listen(QueuedJob, "after_update", _noop)


def engine_listener():
    """The engine exists only after the bootstrap function: listen to the class."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    event.listen(Engine, "before_cursor_execute", _noop)
