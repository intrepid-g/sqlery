"""Comprehensive tests for Celery-compatible solar schedules in sqlery."""

from __future__ import annotations

import datetime
import pytest

from sqlery import SolarSchedule, solar_spec
from sqlery.crontab import next_cron_occurrence
from sqlery.solar import (
    CELERY_SOLAR_EVENTS,
    InvalidSolarSpec,
    describe_solar,
    is_solar,
    parse_solar,
    solar,
)

UTC = datetime.timezone.utc


def test_all_celery_solar_events_chronological_order():
    """On a normal mid-latitude equinox day, all 9 Celery solar events occur in strict order."""
    day = datetime.date(2026, 3, 21)
    # London (51.5074 N, -0.1278 E)
    times = []
    for ev in CELERY_SOLAR_EVENTS:
        sched = solar(ev, 51.5074, -0.1278)
        t = sched.event_on(day)
        assert t is not None, f"Expected {ev} to occur on {day} in London"
        times.append((ev, t))

    for i in range(len(times) - 1):
        ev_a, t_a = times[i]
        ev_b, t_b = times[i + 1]
        assert t_a < t_b, f"Expected {ev_a} ({t_a}) < {ev_b} ({t_b})"


def test_celery_solar_constructor_and_methods():
    s = solar("sunset", 40.7128, -74.0060, offset_seconds=-900)
    assert isinstance(s, SolarSchedule)
    assert s.lat == pytest.approx(40.7128)
    assert s.lon == pytest.approx(-74.0060)
    assert s.to_spec() == "solar:sunset 40.7128 -74.006 -15m"
    assert "Sunset" in s.describe()
    assert "-15m" in s.describe()

    # Round-trip parse
    parsed = parse_solar(s.to_spec())
    assert parsed == s
    assert is_solar(s.to_spec())
    assert describe_solar(s.to_spec()) == s.describe()


def test_is_due_and_remaining_estimate():
    s = solar("solar_noon", 0.0, 0.0)
    base = datetime.datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    next_run = s.next_from(base)
    assert next_run.hour == 12  # ~12:00 UTC at lon=0

    # Before next_run -> not due
    state_before = s.is_due(last_run_at=base, now=base)
    assert state_before.is_due is False
    assert state_before.next > 0

    # After next_run -> due
    after = next_run + datetime.timedelta(minutes=5)
    state_after = s.is_due(last_run_at=base, now=after)
    assert state_after.is_due is True
    assert state_after.next > 0


def test_crontab_integration_with_solar():
    spec = solar_spec("dawn_nautical", 52.52, 13.405, offset_minutes=10)
    assert spec == "solar:dawn_nautical 52.52 13.405 +10m"
    base = datetime.datetime(2026, 4, 10, 0, 0, tzinfo=UTC)
    nxt = next_cron_occurrence(spec, base)
    assert nxt > base
    assert nxt.tzinfo is not None


def test_invalid_solar_specs():
    with pytest.raises(InvalidSolarSpec):
        parse_solar("not_solar:sunrise 0 0")
    with pytest.raises(InvalidSolarSpec):
        parse_solar("solar:moonrise 0 0")
    with pytest.raises(InvalidSolarSpec):
        parse_solar("solar:sunrise 95.0 0.0")
    with pytest.raises(InvalidSolarSpec):
        parse_solar("solar:sunrise 0.0 200.0")
    with pytest.raises(InvalidSolarSpec):
        parse_solar("solar:sunrise 0.0 0.0 bad_offset")
    assert describe_solar("*/5 * * * *") is None
