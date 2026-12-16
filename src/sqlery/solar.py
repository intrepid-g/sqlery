"""Solar schedules (Celery's ``solar``): run at sunrise, sunset, solar noon, dawn, and dusk.

A solar schedule is stored in the normal ``cron_expression`` field, so it needs no schema
change and every scheduler, CLI and admin path that accepts a cron string accepts it:

    solar:<event> <latitude> <longitude> [<offset>]

    solar:sunrise 52.52 13.405                  # Berlin sunrise
    solar:sunset 40.7128 -74.0060 -15m          # 15 minutes before New York sunset
    solar:dawn_astronomical 51.5074 -0.1278     # London astronomical dawn
    solar:dusk_nautical 35.6762 139.6503 +30m   # 30 minutes after Tokyo nautical dusk
    solar:solar_noon 0 0 +1h

Supported events (matching Celery's ``celery.schedules.solar``):
- ``dawn_astronomical`` (sun 18 degrees below horizon, morning)
- ``dawn_nautical`` (sun 12 degrees below horizon, morning)
- ``dawn_civil`` / ``dawn`` (sun 6 degrees below horizon, morning)
- ``sunrise`` (sun 0.833 degrees below horizon, morning)
- ``solar_noon`` (sun at local meridian)
- ``sunset`` (sun 0.833 degrees below horizon, evening)
- ``dusk_civil`` / ``dusk`` (sun 6 degrees below horizon, evening)
- ``dusk_nautical`` (sun 12 degrees below horizon, evening)
- ``dusk_astronomical`` (sun 18 degrees below horizon, evening)

Latitude is positive north, longitude positive east. ``offset`` is ``[+-]N`` with an
optional unit ``s``/``m``/``h`` (default minutes).

Times are computed with the NOAA/Wikipedia sunrise equation in pure standard-library Python
(no hard dependency); accuracy is about a minute, which is ample for scheduling. Events are
rounded down to the minute, like cron. At latitudes/dates where the event does not occur
(polar day/night) the next day it does occur is used.

A Celery-compatible ``solar(event, lat, lon, offset_seconds=0)`` class is also provided,
supporting ``is_due(last_run_at)``, ``remaining_estimate(last_run_at)``, ``next_from(base)``,
and ``to_spec()``.
"""

from __future__ import annotations

import dataclasses
import datetime
import math
import re
from typing import NamedTuple

PREFIX = "solar:"

# Full Celery-compatible solar events + shorthand aliases (dawn/dusk -> civil twilight)
CELERY_SOLAR_EVENTS = (
    "dawn_astronomical",
    "dawn_nautical",
    "dawn_civil",
    "sunrise",
    "solar_noon",
    "sunset",
    "dusk_civil",
    "dusk_nautical",
    "dusk_astronomical",
)
EVENTS = CELERY_SOLAR_EVENTS + ("dawn", "dusk")

_EVENT_ALTITUDE_DEG: dict[str, float] = {
    "dawn_astronomical": -18.0,
    "dusk_astronomical": -18.0,
    "dawn_nautical": -12.0,
    "dusk_nautical": -12.0,
    "dawn_civil": -6.0,
    "dusk_civil": -6.0,
    "dawn": -6.0,
    "dusk": -6.0,
    "sunrise": -0.833,
    "sunset": -0.833,
}

_MORNING_EVENTS = frozenset({
    "dawn_astronomical",
    "dawn_nautical",
    "dawn_civil",
    "dawn",
    "sunrise",
})

_EVENT_LABELS: dict[str, str] = {
    "dawn_astronomical": "Astronomical dawn",
    "dawn_nautical": "Nautical dawn",
    "dawn_civil": "Civil dawn",
    "dawn": "Civil dawn",
    "sunrise": "Sunrise",
    "solar_noon": "Solar noon",
    "sunset": "Sunset",
    "dusk_civil": "Civil dusk",
    "dusk": "Civil dusk",
    "dusk_nautical": "Nautical dusk",
    "dusk_astronomical": "Astronomical dusk",
}

_HORIZON_DAYS = 400
_OFFSET_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)([smh]?)$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "": 60}
_J2000_DATE = datetime.date(2000, 1, 1)
_UTC = datetime.timezone.utc


class InvalidSolarSpec(ValueError):
    """The solar schedule string could not be parsed."""


class SchedState(NamedTuple):
    """Celery-compatible schedule state tuple ``(is_due, next_seconds)``."""

    is_due: bool
    next: float


def is_solar(expression: str | None) -> bool:
    return bool(expression) and expression.strip().lower().startswith(PREFIX)


def _normalize_utc(dt: datetime.datetime) -> datetime.datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_UTC)
    return dt.astimezone(_UTC)


@dataclasses.dataclass(frozen=True)
class SolarSchedule:
    event: str
    latitude: float
    longitude: float
    offset_seconds: float = 0.0

    def __post_init__(self) -> None:
        ev = self.event.lower()
        if ev not in EVENTS:
            raise InvalidSolarSpec(
                f'unknown solar event "{self.event}" (use one of {", ".join(EVENTS)})'
            )
        if not -90 <= self.latitude <= 90 or not -180 <= self.longitude <= 180:
            raise InvalidSolarSpec(
                "latitude must be in [-90, 90] and longitude in [-180, 180]"
            )
        object.__setattr__(self, "event", ev)

    @property
    def lat(self) -> float:
        """Celery-compatible alias for ``latitude``."""
        return self.latitude

    @property
    def lon(self) -> float:
        """Celery-compatible alias for ``longitude``."""
        return self.longitude

    def event_on(self, day: datetime.date) -> datetime.datetime | None:
        """UTC time of the event for the solar day nearest ``day`` (no offset), or None."""
        return _solar_event(day, self.latitude, self.longitude, self.event)

    def next_from(self, base: datetime.datetime) -> datetime.datetime:
        """First occurrence (offset applied, minute resolution) at or after ``base`` (UTC)."""
        base = _normalize_utc(base)
        start = base.date() - datetime.timedelta(days=2)
        offset = datetime.timedelta(seconds=self.offset_seconds)
        # Consecutive days' events are ~24h apart, so the first one at/after ``base`` wins.
        for i in range(_HORIZON_DAYS + 3):
            ev = self.event_on(start + datetime.timedelta(days=i))
            if ev is None:
                continue
            ev = (ev + offset).replace(second=0, microsecond=0)
            if ev >= base:
                return ev
        raise InvalidSolarSpec(
            f"no {self.event} within {_HORIZON_DAYS} days at "
            f"lat={self.latitude} lon={self.longitude}"
        )

    def remaining_estimate(
        self,
        last_run_at: datetime.datetime,
        now: datetime.datetime | None = None,
    ) -> datetime.timedelta:
        """Celery-compatible estimate of time remaining until next due run."""
        now_utc = _normalize_utc(now or datetime.datetime.now(_UTC))
        last_utc = _normalize_utc(last_run_at)
        next_run = self.next_from(last_utc + datetime.timedelta(minutes=1))
        return next_run - now_utc

    def is_due(
        self,
        last_run_at: datetime.datetime,
        now: datetime.datetime | None = None,
    ) -> SchedState:
        """Celery-compatible ``is_due(last_run_at)`` -> ``SchedState(is_due, next_seconds)``."""
        now_utc = _normalize_utc(now or datetime.datetime.now(_UTC))
        rem = self.remaining_estimate(last_run_at, now=now_utc)
        rem_sec = rem.total_seconds()
        if rem_sec <= 0:
            next_after_now = self.next_from(now_utc + datetime.timedelta(minutes=1))
            return SchedState(is_due=True, next=max(0.0, (next_after_now - now_utc).total_seconds()))
        return SchedState(is_due=False, next=rem_sec)

    def to_spec(self) -> str:
        """Serialize to ``solar:<event> <lat> <lon>[ <offset>]`` for ``cron_expression``."""
        spec = f"{PREFIX}{self.event} {self.latitude:g} {self.longitude:g}"
        if self.offset_seconds:
            if self.offset_seconds % 3600 == 0:
                spec += f" {self.offset_seconds / 3600:+g}h"
            elif self.offset_seconds % 60 == 0:
                spec += f" {self.offset_seconds / 60:+g}m"
            else:
                spec += f" {self.offset_seconds:+g}s"
        return spec

    def describe(self) -> str:
        """Human-readable label for dashboards and logs."""
        label = _EVENT_LABELS.get(self.event, self.event)
        ns = "N" if self.latitude >= 0 else "S"
        ew = "E" if self.longitude >= 0 else "W"
        base = f"{label} at {abs(self.latitude):.2f}°{ns}, {abs(self.longitude):.2f}°{ew}"
        if self.offset_seconds:
            if self.offset_seconds % 3600 == 0:
                base += f" ({self.offset_seconds / 3600:+g}h)"
            elif self.offset_seconds % 60 == 0:
                base += f" ({self.offset_seconds / 60:+g}m)"
            else:
                base += f" ({self.offset_seconds:+g}s)"
        return base

    def __str__(self) -> str:
        return self.to_spec()


def solar(
    event: str,
    lat: float,
    lon: float,
    offset_seconds: float = 0.0,
) -> SolarSchedule:
    """Celery-compatible constructor: ``solar('sunset', -37.81753, 144.96715)``."""
    return SolarSchedule(
        event=event,
        latitude=float(lat),
        longitude=float(lon),
        offset_seconds=float(offset_seconds),
    )


def parse_solar(expression: str) -> SolarSchedule:
    """Parse ``solar:<event> <lat> <lon> [<offset>]``."""
    if not is_solar(expression):
        raise InvalidSolarSpec(f'"{expression}" is not a solar schedule')
    parts = expression.strip()[len(PREFIX):].split()
    if len(parts) not in (3, 4):
        raise InvalidSolarSpec(
            f'"{expression}": expected "solar:<event> <latitude> <longitude> [<offset>]"'
        )
    event = parts[0].lower()
    if event not in EVENTS:
        raise InvalidSolarSpec(f'unknown solar event "{parts[0]}" (use one of {", ".join(EVENTS)})')
    try:
        lat, lon = float(parts[1]), float(parts[2])
    except ValueError:
        raise InvalidSolarSpec(f'"{expression}": latitude/longitude must be numbers') from None
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise InvalidSolarSpec("latitude must be in [-90, 90] and longitude in [-180, 180]")
    offset = 0.0
    if len(parts) == 4:
        m = _OFFSET_RE.match(parts[3].lower())
        if not m:
            raise InvalidSolarSpec(f'bad offset "{parts[3]}" (examples: -15m, +1h, 90)')
        offset = float(m.group(1)) * _UNIT_SECONDS[m.group(2)]
    return SolarSchedule(event, lat, lon, offset)


def solar_spec(event: str, latitude: float, longitude: float, offset_minutes: float = 0) -> str:
    """Build a validated spec string for ``cron_expression``."""
    spec = f"{PREFIX}{event} {latitude} {longitude}"
    if offset_minutes:
        spec += f" {offset_minutes:+g}m"
    parse_solar(spec)
    return spec


def describe_solar(expression: str) -> str | None:
    """Return a human-readable description if ``expression`` is a valid solar spec, else None."""
    if not is_solar(expression):
        return None
    try:
        return parse_solar(expression).describe()
    except InvalidSolarSpec:
        return None


def _jd_to_datetime(jd: float) -> datetime.datetime:
    return datetime.datetime(1970, 1, 1, tzinfo=_UTC) + datetime.timedelta(days=jd - 2440587.5)


def _solar_event(day: datetime.date, lat: float, lon: float, event: str) -> datetime.datetime | None:
    """Sunrise equation; ``lon`` is degrees east (west negative)."""
    n = (day - _J2000_DATE).days
    j_star = n - lon / 360.0
    m = math.radians((357.5291 + 0.98560028 * j_star) % 360)
    c = 1.9148 * math.sin(m) + 0.02 * math.sin(2 * m) + 0.0003 * math.sin(3 * m)
    lam = math.radians((math.degrees(m) + c + 180 + 102.9372) % 360)
    j_transit = 2451545.0 + j_star + 0.0053 * math.sin(m) - 0.0069 * math.sin(2 * lam)
    if event == "solar_noon":
        return _jd_to_datetime(j_transit)
    sin_dec = math.sin(lam) * math.sin(math.radians(23.4397))
    dec = math.asin(sin_dec)
    altitude = math.radians(_EVENT_ALTITUDE_DEG[event])
    phi = math.radians(lat)
    denom = math.cos(phi) * math.cos(dec)
    if abs(denom) < 1e-12:
        return None
    cos_h = (math.sin(altitude) - math.sin(phi) * sin_dec) / denom
    if cos_h < -1.0 or cos_h > 1.0:
        return None  # sun never crosses that altitude today (polar day/night)
    h = math.degrees(math.acos(cos_h))
    if event in _MORNING_EVENTS:
        return _jd_to_datetime(j_transit - h / 360.0)
    return _jd_to_datetime(j_transit + h / 360.0)
