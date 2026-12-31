"""What the child asks its own database connection before it reports an outcome."""

import signal
import socket

import django.db
import pytest
from django.db.utils import ConnectionHandler

from sqlery.native import child


def test_the_time_limit_strikes_while_the_child_connects(monkeypatch, django_db_blocker):
    """It fails the job, as when today's child connects to store the outcome."""

    def limit(signum, frame):
        raise TimeoutError("Job 1 exceeded timeout of 1 seconds")

    with socket.create_server(("127.0.0.1", 0)) as silent:  # accepts, and never says a word
        database = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": "none",
            "USER": "none",
            "HOST": "127.0.0.1",
            "PORT": silent.getsockname()[1],
        }
        monkeypatch.setattr(django.db, "connections", ConnectionHandler({"default": database}))
        monkeypatch.setattr(child, "is_django_mode", lambda: True)
        before = signal.signal(signal.SIGALRM, limit)
        signal.setitimer(signal.ITIMER_REAL, 0.5)
        try:
            with django_db_blocker.unblock(), pytest.raises(TimeoutError, match="exceeded timeout"):
                child.own_connection_loss()
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, before)
