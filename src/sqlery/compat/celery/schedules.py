"""Celery-compatible ``celery.schedules``: ``crontab``, ``schedule``, ``solar``.

Used in ``beat_schedule`` they become sqlery ``ScheduledTask`` rows (``app.sync_beat_schedule()``).
sqlery's scheduler works in UTC.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlery.compat.noop import unsupported, warn_noop
from sqlery.crontab import InvalidExpression, _expression_to_list, next_cron_occurrence
from sqlery.solar import SchedState as schedstate
from sqlery.solar import SolarSchedule

_DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_MONTHS = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
_CRON_COLUMN = 100  # ScheduledTask.cron_expression


class ParseException(Exception):
    """A crontab field that cannot be parsed."""


class crontab_parser:
    """Expand one crontab field, ``crontab_parser(60).parse("*/15")``, to a set of numbers."""

    ParseException = ParseException

    def __init__(self, max_: int = 60, min_: int = 0):
        self.max_ = max_
        self.min_ = min_

    def parse(self, spec: str) -> set[int]:
        values: set[int] = set()
        for part in spec.split(","):
            if not part:
                raise ParseException("empty part")
            base, slash, step = part.partition("/")
            if slash and not step.isdigit():
                raise ParseException("empty filter")
            values.update(self._expand(base)[:: int(step or 1)])
        return values

    def _expand(self, part: str) -> list[int]:
        top = self.min_ + self.max_
        if part == "*":
            return list(range(self.min_, top))
        first, dash, last = part.partition("-")
        start = self._number(first)
        if not dash:
            return [start]
        end = self._number(last)
        if end < start:  # wraps around, as in "fri-mon"
            return [*range(start, top), *range(self.min_, end + 1)]
        return list(range(start, end + 1))

    def _number(self, text: str) -> int:
        if text.isdigit():
            number = int(text)
        else:
            name = text[:3].lower()
            if name in _DAYS and self.max_ == 7:
                number = _DAYS.index(name)
            elif name in _MONTHS and self.max_ == 12:
                number = _MONTHS.index(name) + 1
            else:
                raise ValueError(f"Invalid weekday literal {text!r}.")
        if not self.min_ <= number < self.min_ + self.max_:
            raise ValueError(f"Invalid crontab value: {number}")
        return number


class _Schedule:
    """``is_due``, on top of ``remaining_estimate``, with an injectable clock."""

    nowfun: Callable[[], datetime] | None = None
    app: Any = None

    def now(self) -> datetime:
        return (self.nowfun or (lambda: datetime.now(UTC)))()

    def is_due(self, last_run_at: datetime) -> schedstate:
        """``(is_due, seconds until the next check)``."""
        left = self.remaining_estimate(last_run_at).total_seconds()
        if left > 0:
            return schedstate(False, left)
        return schedstate(True, max(self.remaining_estimate(self.now()).total_seconds(), 0))


class schedule(_Schedule):
    """Run every ``run_every`` (seconds or a ``timedelta``)."""

    def __init__(
        self,
        run_every: float | timedelta | None = None,
        relative: bool = False,
        nowfun: Callable | None = None,
        app: Any = None,
    ):
        if isinstance(run_every, (int, float)):
            run_every = timedelta(seconds=run_every)
        if relative:
            warn_noop("schedule(relative=True)", "Use crontab() to run at fixed clock times.")
        self.run_every = run_every
        self.relative = relative
        self.nowfun = nowfun
        self.app = app

    @property
    def seconds(self) -> float:
        return max(self.run_every.total_seconds(), 0)

    def remaining_estimate(self, last_run_at: datetime) -> timedelta:
        """Time left until the next run."""
        return last_run_at + self.run_every - self.now()

    def __eq__(self, other: object) -> bool:
        return isinstance(other, schedule) and self.run_every == other.run_every

    __hash__ = object.__hash__

    def __repr__(self) -> str:
        return f"<freq: {self.seconds:.2f} seconds>"


class crontab(_Schedule):
    """Celery's ``crontab``. Mind the argument order: day of *week* comes before day of month."""

    def __init__(
        self,
        minute: Any = "*",
        hour: Any = "*",
        day_of_week: Any = "*",
        day_of_month: Any = "*",
        month_of_year: Any = "*",
        nowfun: Callable | None = None,
        app: Any = None,
    ):
        self._orig = (minute, hour, day_of_month, month_of_year, day_of_week)  # cron's order
        self.minute = self._expand(minute, 60)
        self.hour = self._expand(hour, 24)
        self.day_of_week = self._expand(day_of_week, 7)
        self.day_of_month = self._expand(day_of_month, 31, 1)
        self.month_of_year = self._expand(month_of_year, 12, 1)
        self.nowfun = nowfun
        self.app = app

    @classmethod
    def from_string(cls, crontab: str) -> crontab:
        """From a cron line, ``"0 5 * * 1"``."""
        fields = crontab.split()
        if len(fields) != 5:
            raise ValueError(f"Expected 5 fields, got {len(fields)}: {crontab!r}")
        minute, hour, day_of_month, month_of_year, day_of_week = fields
        return cls(minute, hour, day_of_week, day_of_month, month_of_year)

    @staticmethod
    def _expand(spec: Any, max_: int, min_: int = 0) -> set[int]:
        if isinstance(spec, int):
            values = {spec}
        elif isinstance(spec, str):
            values = crontab_parser(max_, min_).parse(spec)
        elif isinstance(spec, Iterable):
            values = set(spec)
        else:
            raise TypeError(
                "Argument cronspec needs to be of any of the following types: "
                f"int, str, or an iterable type. {type(spec)!r} was given."
            )
        for value in values:
            if not min_ <= value < min_ + max_:
                raise ValueError(f"Invalid crontab pattern: {value} is out of range")
        return values

    def _every_day(self) -> bool:
        return (len(self.day_of_week), len(self.day_of_month), len(self.month_of_year)) == (
            7,
            31,
            12,
        )

    def _check_zone(self) -> None:
        """sqlery's scheduler works in UTC. In another time zone only a schedule that is the same
        in every zone may pass: each hour of each day, with a whole-hour UTC offset."""
        from ._app import get_current_app

        zone = (self.app or get_current_app()).timezone
        winter, summer = (datetime(2025, month, 1, tzinfo=zone).utcoffset() for month in (1, 7))
        if not winter and not summer:
            return
        whole_hours = not (winter % timedelta(hours=1) or summer % timedelta(hours=1))
        if not (whole_hours and len(self.hour) == 24 and self._every_day()):
            raise unsupported(
                f"{self!r} in time zone {zone}",
                "sqlery's scheduler works in UTC: write the hours in UTC and set timezone = 'UTC'.",
            )

    def to_cron(self) -> str:
        """The same schedule as a sqlery cron expression (UTC).

        Raises ``CompatNotSupportedError`` if sqlery would run it at other times.
        """
        self._check_zone()
        if len(self.day_of_month) < 31 and len(self.day_of_week) < 7:
            raise unsupported(
                "crontab() with both day_of_month and day_of_week",
                "Celery runs when both match, cron when either does: check one in the task.",
            )
        expanded = (
            self.minute,
            self.hour,
            self.day_of_month,
            self.month_of_year,
            self.day_of_week,
        )
        ranges = ((59, 0), (23, 0), (31, 1), (12, 1), (6, 0))
        fields = [
            self._field(orig, values, top, low)
            for orig, values, (top, low) in zip(self._orig, expanded, ranges, strict=True)
        ]
        expression = " ".join(fields)
        if len(expression) > _CRON_COLUMN:
            raise unsupported(f"{self!r}", "Split it: the cron expression is too long to store.")
        return expression

    @staticmethod
    def _field(orig: Any, values: set[int], top: int, low: int) -> str:
        if len(values) == top - low + 1:
            return "*"
        if isinstance(orig, str):  # as written, if sqlery reads it the same way
            try:
                if set(_expression_to_list(orig, top, min_value=low)) == values:
                    return orig
            except InvalidExpression:
                pass
        return ",".join(str(value) for value in sorted(values))

    def remaining_estimate(self, last_run_at: datetime) -> timedelta:
        """Time left until the next run after ``last_run_at``."""
        return next_cron_occurrence(self.to_cron(), last_run_at.astimezone(UTC)) - self.now()

    def __eq__(self, other: object) -> bool:
        return isinstance(other, crontab) and all(
            getattr(self, name) == getattr(other, name)
            for name in ("minute", "hour", "day_of_week", "day_of_month", "month_of_year")
        )

    __hash__ = object.__hash__

    def __repr__(self) -> str:
        fields = [
            spec if isinstance(spec, (str, int)) else ",".join(map(str, sorted(spec)))
            for spec in self._orig
        ]
        return f"<crontab: {' '.join(map(str, fields))} (m/h/dM/MY/d)>"


def solar(event: str, lat: float, lon: float, nowfun: Any = None, app: Any = None) -> SolarSchedule:
    """Celery's ``solar``, as sqlery's own solar schedule."""
    return SolarSchedule(event, lat, lon)


def maybe_schedule(s: Any, relative: bool = False, app: Any = None) -> Any:
    """A number or ``timedelta`` as a :class:`schedule`; a schedule as it is."""
    if isinstance(s, (int, float, timedelta)):
        return schedule(s, relative, app=app)
    if isinstance(s, _Schedule):
        s.app = app
    return s


__all__ = [
    "ParseException",
    "crontab",
    "crontab_parser",
    "maybe_schedule",
    "schedstate",
    "schedule",
    "solar",
]
