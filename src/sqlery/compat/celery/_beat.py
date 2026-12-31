"""``beat_schedule`` as sqlery ``ScheduledTask`` rows.

Celery's beat reads the schedule from the app each time it starts. sqlery's scheduler, which runs
inside the workers and the daemon, reads it from the database, so it has to be written there:
once per deploy, with ``app.sync_beat_schedule()``.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlery.compat.noop import unsupported, warn_noop
from sqlery.solar import SolarSchedule

from ._task import _dumps, path_of
from .schedules import crontab, maybe_schedule, schedule

logger = logging.getLogger(__name__)

#: Rows written by ``sync_beat_schedule`` are named ``celery:<entry name>``.
PREFIX = "celery:"

_STANDALONE = "Use Django mode, or a task without arguments on a crontab."


def _interval_as_cron(seconds: int) -> str | None:
    """A cron expression that runs as often as every ``seconds``, if there is one."""
    if seconds == 86400:
        return "0 0 * * *"
    if seconds % 3600 == 0 and 86400 % seconds == 0:
        return "0 * * * *" if seconds == 3600 else f"0 */{seconds // 3600} * * *"
    if seconds % 60 == 0 and 3600 % seconds == 0:
        return "* * * * *" if seconds == 60 else f"*/{seconds // 60} * * * *"
    return None


def _timing(name: str, when: Any) -> tuple[str | None, int | None]:
    """``(cron expression, None)`` or ``(None, seconds)`` of an entry's schedule."""
    if isinstance(when, crontab):
        return when.to_cron(), None
    if isinstance(when, SolarSchedule):
        return when.to_spec(), None
    if isinstance(when, schedule):
        if when.seconds < 1 or when.seconds % 1:
            raise unsupported(f"Interval of {name!r}: {when.seconds}s", "Use whole seconds.")
        return None, int(when.seconds)
    raise unsupported(f"Schedule of {name!r}: {when!r}", "Use a number, crontab() or solar().")


def _rows(app: Any) -> list[dict]:
    """The rows for the app's ``beat_schedule``. Writes nothing, raises on what cannot be kept."""
    from sqlery.compat import get_config, is_django_mode

    rows = []
    for name, entry in app.conf.beat_schedule.items():
        task = app._find_task(entry["task"])
        args = tuple(entry.get("args") or ())
        kwargs = dict(entry.get("kwargs") or {})
        options = app._route(
            getattr(task, "name", task), args, kwargs,
            {"queue": getattr(task, "queue", None), **(entry.get("options") or {})}, task,
        )
        queue, priority = options.pop("queue", None), options.pop("priority", None)
        for option, value in options.items():
            if value is not None:
                warn_noop(f"beat_schedule option {option}", "Only queue and priority are kept.")
        cron, seconds = _timing(name, maybe_schedule(entry["schedule"], app=app))
        payload = dict(kwargs)
        if args:
            payload["_args"] = list(args)
        if not is_django_mode():
            if payload:
                raise unsupported(f"beat_schedule entry {name!r} with arguments", _STANDALONE)
            if seconds is not None:
                cron = _interval_as_cron(seconds)
                if cron is None:
                    raise unsupported(f"beat_schedule entry {name!r} every {seconds}s", _STANDALONE)
        rows.append({
            "name": PREFIX + name,
            "task_path": path_of(task),
            "cron_expression": cron,
            "interval": seconds,
            "task_kwargs": json.loads(_dumps(payload)),
            "queue_name": str(
                getattr(queue, "name", queue) or get_config("DEFAULT_QUEUE", "default")
            ),
            "priority": priority if priority is not None else get_config("DEFAULT_PRIORITY", 0),
        })
    return rows


def sync_beat_schedule(app: Any) -> list[str]:
    """Write the app's ``beat_schedule`` to the database; returns the names of its entries.

    An entry that is already there keeps its next run unless its timing changed. One that has left
    the schedule is disabled. Every entry is checked before the first is written.
    """
    from sqlery.compat import is_django_mode

    app._run_configure_hooks()
    rows = _rows(app)
    (_write_django if is_django_mode() else _write_standalone)(rows)
    logger.info(f"Synced {len(rows)} beat_schedule entries")
    return [row["name"].removeprefix(PREFIX) for row in rows]


def _write_django(rows: list[dict]) -> None:
    from django.db import transaction

    from sqlery.django_sqlery.models import ScheduledTask

    with transaction.atomic():
        for row in rows:
            task = ScheduledTask.objects.filter(name=row["name"]).first() or ScheduledTask()
            for field, value in row.items():
                setattr(task, field, value)
            task.schedule_type = "cron" if row["cron_expression"] else "interval"
            task.interval_unit = "seconds"
            task.enabled = True
            task.save()  # computes next_run_at when the timing is new
        ScheduledTask.objects.filter(name__startswith=PREFIX).exclude(
            name__in=[row["name"] for row in rows]
        ).update(enabled=False)


def _write_standalone(rows: list[dict]) -> None:
    from sqlery.core.scheduler import Scheduler

    scheduler = Scheduler()
    known = {
        t.name: t for t in scheduler.get_scheduled_tasks() if t.name.startswith(PREFIX)
    }
    for row in rows:
        old = known.pop(row["name"], None)
        cron = row["cron_expression"]
        fields = {k: row[k] for k in ("task_path", "queue_name", "priority")}
        if old is None:
            scheduler.register_scheduled_task(row["name"], cron_expression=cron, **fields)
        else:
            changed = old.cron_expression != cron or not old.enabled
            scheduler.update_scheduled_task(
                old.id, cron_expression=cron if changed else None, enabled=True, **fields
            )
    for old in known.values():
        scheduler.update_scheduled_task(old.id, enabled=False)
