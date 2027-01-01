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


def backend_object():
    from sqlery.compat import get_backend

    get_backend().claim_job = _noop


def bad_setting():
    _set("WORKER_POLL_INTERVAL", "often")


def bad_limits():
    _set("TAG_CONCURRENCY_LIMITS", {"a": "many"})


def bad_crash_cap():
    _set("MAX_CRASH_REQUEUES", "x")


def function():
    from sqlery.core import liveness

    liveness.pid_exists = lambda pid: True


def wrapped_function():
    import functools

    from sqlery.core import claiming

    original = claiming.expire_ttl_jobs

    @functools.wraps(original)
    def counted(backend):
        return original(backend)

    claiming.expire_ttl_jobs = counted


def constant():
    from sqlery.core.worker import WorkerProcess

    WorkerProcess.WAIT_TICK_MAX = 0.1


def default_argument():
    from sqlery.core.db_resilience import reconnect_delay

    reconnect_delay.__defaults__ = (0.1, 1.0, None)


def standard_library():
    import time

    time.sleep = _noop


def many():
    from sqlery.core import retry

    for name in ("retry_countdown", "pending_reason", "is_retry_pending", "retry_budget_left"):
        setattr(retry, name, _noop)


def thread():
    import threading

    threading.Thread(target=threading.Event().wait, name="metrics", daemon=True).start()


def foreign_thread():
    """A thread started by C code, which Python does not list."""
    import ctypes

    libc = ctypes.CDLL(None)
    handle = ctypes.c_ulong()
    start = ctypes.cast(libc.pause, ctypes.c_void_p)
    assert libc.pthread_create(ctypes.byref(handle), None, start, None) == 0


def process():
    import multiprocessing
    import time

    context = multiprocessing.get_context("fork")
    context.Process(target=time.sleep, args=(5,), name="helper", daemon=True).start()


def signal_handler():
    import signal

    signal.signal(signal.SIGHUP, _noop)


def timer():
    import signal

    signal.alarm(50)


# --- hooks that the native engine honors ---


def harmless():
    """Leaves a trace of every import and every clean end, and a handler for crashes."""
    import atexit
    import faulthandler
    import signal

    from native_tasks import event

    faulthandler.enable()
    signal.signal(signal.SIGTERM, _noop)  # the worker sets its own over it
    event(f"imported {os.getpid()}")
    atexit.register(lambda: event("exit handler"))


def stuck_host():
    """The host forked by the launcher never returns from a hook of the project."""
    import time

    harmless()
    first = [True]
    os.register_at_fork(
        after_in_child=lambda: first and time.sleep(60), after_in_parent=first.clear
    )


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


def session():
    """A session set up for good, as a lock that only one worker may hold."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")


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


def local_webhooks():
    """Lets webhooks reach a server on this machine. The host and its children run this module's
    code, so the patch counts there."""
    import functools

    from sqlery.security import ssrf

    ssrf.resolve_webhook_url = functools.partial(ssrf.resolve_webhook_url, allow_loopback=True)
