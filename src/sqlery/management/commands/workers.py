"""``workers`` for a project that lists a bare ``sqlery`` in ``INSTALLED_APPS``.

The command lives in ``sqlery.django_sqlery``; the copy that was here could not be imported (#100).
"""

from sqlery.django_sqlery.management.commands.workers import Command

__all__ = ["Command"]
