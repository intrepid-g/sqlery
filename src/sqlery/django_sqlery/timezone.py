"""Time in Django mode: ``django.utils.timezone`` with aware datetimes whatever ``USE_TZ`` is.

With ``USE_TZ=False`` Django works with naive datetimes in ``TIME_ZONE``, while sqlery's core
compares and subtracts aware ones. The conversion happens here only (#88): :func:`now` is always
aware, and so is every datetime of sqlery's models (:class:`AwareDateTimeField`), read from the
database or set by the application. What the database stores does not change: PostgreSQL has the
instant, SQLite the local time as text.
"""

from __future__ import annotations

from datetime import UTC, datetime, timezone as fixed_offset

from django.conf import settings
from django.db import models
from django.db.models.query_utils import DeferredAttribute
from django.utils import timezone as django_timezone


def __getattr__(name):
    """Everything else is Django's: this module stands in for ``django.utils.timezone``."""
    return getattr(django_timezone, name)


def now() -> datetime:
    """The current time, aware also with ``USE_TZ=False``."""
    return django_timezone.now() if settings.USE_TZ else datetime.now(UTC)


def to_aware(value, exact: bool = False):
    """A naive datetime of a ``USE_TZ=False`` project (local time in ``TIME_ZONE``) as an aware
    one with the same wall clock; anything else as it is.

    The offset is fixed: Python ignores the offsets of two datetimes that share a time zone, so
    their difference across a clock change would be an hour off.

    When the clock is set back an hour of local times comes twice. With ``exact`` the value says
    which one it is (``fold``). Otherwise it is the second one unless that is still to come:
    a heartbeat just written must not look an hour old.
    """
    if settings.USE_TZ or not isinstance(value, datetime) or value.tzinfo is not None:
        return value
    zone = django_timezone.get_default_timezone()
    local = value.replace(tzinfo=zone)
    if not exact:
        second = value.replace(tzinfo=zone, fold=1)
        if local.astimezone(UTC) < second.astimezone(UTC) <= now():
            local = second
    return local.replace(tzinfo=fixed_offset(local.utcoffset()), fold=0)


def to_local(value):
    """The naive local time that a ``USE_TZ=False`` project has for an aware datetime."""
    if settings.USE_TZ or not isinstance(value, datetime) or value.tzinfo is None:
        return value
    return value.astimezone(django_timezone.get_default_timezone()).replace(tzinfo=None)


def aware_cursor(cursor):
    """``cursor`` (Django's, on PostgreSQL), returning aware datetimes for raw SQL too."""
    if not settings.USE_TZ:
        import psycopg

        oid = psycopg.adapters.types["timestamptz"].oid
        loader = psycopg.adapters.get_loader(oid, psycopg.pq.Format.TEXT)
        cursor.adapters.register_loader("timestamptz", loader)
    return cursor


class _AwareAttribute(DeferredAttribute):
    """Makes a naive datetime aware when it is set on a model object."""

    def __set__(self, instance, value):
        instance.__dict__[self.field.attname] = to_aware(value)


class AwareDateTimeField(models.DateTimeField):
    """A ``DateTimeField`` whose values are aware also with ``USE_TZ=False``.

    Migrations see a plain ``DateTimeField``.
    """

    descriptor_class = _AwareAttribute

    def deconstruct(self):
        name, _path, args, kwargs = super().deconstruct()
        return name, "django.db.models.DateTimeField", args, kwargs

    def pre_save(self, model_instance, add):
        if self.auto_now or (self.auto_now_add and add):
            setattr(model_instance, self.attname, now())  # Django's is naive
            return getattr(model_instance, self.attname)
        return super().pre_save(model_instance, add)

    def from_db_value(self, value, expression, connection):
        return to_aware(value, exact=connection.features.supports_timezones)

    def get_prep_value(self, value):
        return to_aware(super().get_prep_value(value))

    def get_db_prep_value(self, value, connection, prepared=False):
        if not prepared:
            value = self.get_prep_value(value)
        if not connection.features.supports_timezones:
            value = to_local(value)
        return super().get_db_prep_value(value, connection, prepared=True)

    def value_from_object(self, obj):
        """What a form shows and compares with the naive datetime that it parses."""
        return to_local(super().value_from_object(obj))
