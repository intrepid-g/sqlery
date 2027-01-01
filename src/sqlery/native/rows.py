"""Job objects from the rows of the protocol (PROTOCOL.md, section 4), without a query.

The objects are what today's worker child holds: a Django ``QueuedJob`` in the state
``Model.from_db`` leaves it in, or a detached SQLModel row.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from ..compat import is_django_mode
from ..core.attempts import AttemptHandle, AttemptInfo, attach_attempt
from ..core.retry import is_retry_pending

JSON_COLUMNS = frozenset(
    {"kwargs", "meta", "tags", "dependencies", "runs", "retry_intervals", "webhook_events"}
)
TIME_COLUMNS = frozenset({"created_at", "scheduled_at", "started_at", "finished_at"})
#: What a running job shows from its attempt instead of its row.
DERIVED = ("status", "started_at", "worker_id", "worker_pid", "child_pid")
_STORED = {"status": "queued"}


def time_value(text: str | None) -> datetime | None:
    """A protocol time as the active mode's models hold it."""
    if text is None:
        return None
    value = datetime.fromisoformat(text)
    if not is_django_mode():
        return value
    from django.conf import settings
    from django.db import connection
    from django.utils.timezone import get_default_timezone

    if settings.USE_TZ:
        return value.astimezone(connection.timezone)
    # Aware all the same, with the fixed offset that AwareDateTimeField gives it (#88).
    value = value.astimezone(get_default_timezone())
    return value.replace(tzinfo=timezone(value.utcoffset()), fold=0)


def _value(column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in JSON_COLUMNS:
        return json.loads(value)
    if column in TIME_COLUMNS:
        return time_value(value)
    if column == "worker_id":
        return uuid.UUID(value)
    return value


def _values(row: dict) -> dict[str, Any]:
    return {column: _value(column, value) for column, value in row.items()}


def _build(model, row: dict):
    """A ``model`` object that looks read from the database; unknown columns are ignored."""
    values = _values(row)
    if is_django_mode():
        fields = [f for f in model._meta.concrete_fields if f.attname in values]
        return model.from_db(
            "default", [f.attname for f in fields], [values[f.attname] for f in fields]
        )
    from sqlalchemy import inspect
    from sqlalchemy.orm import make_transient_to_detached

    mapper = inspect(model)
    job = mapper.class_manager.new_instance()
    keys = [attr.key for attr in mapper.column_attrs]
    job.__dict__.update((key, values[key]) for key in keys if key in values)
    make_transient_to_detached(job)
    return job


def _models():
    if is_django_mode():
        from ..django_sqlery.models import QueuedJob, ScheduledJob

        return QueuedJob, None, ScheduledJob
    from ..core.models import JobHistory, QueuedJob, ScheduledJob

    return QueuedJob, JobHistory, ScheduledJob


def claimed_job(body: dict):
    """The job of a ``job`` frame: running, and carrying the handle of its attempt."""
    row, attempt = body["row"], body["attempt"]
    queued_job, _, _ = _models()
    stored = {**dict.fromkeys(DERIVED), **_STORED, **(body.get("stored_row") or {})}
    job = _build(queued_job, {**row, **stored})
    worker_id = _value("worker_id", attempt.get("worker_id"))
    claimed_at = time_value(attempt["claimed_at"])
    info = AttemptInfo(
        attempt["id"], row["id"], worker_id, attempt.get("worker_pid"), None, claimed_at
    )
    if is_django_mode():
        job.show_running(info)
    else:
        from ..fastapi_sqlery.attempt_sql import overlay_running

        overlay_running(job, info)
    handle = AttemptHandle(
        attempt["id"],
        attempt["token"],
        row["id"],
        claimed_at,
        worker_id,
        attempt.get("worker_pid"),
    )
    return attach_attempt(job, handle)


def finished_job(row: dict | None, job=None):
    """The job of a ``stored`` frame, as ``mark_job_success`` / ``mark_job_failed`` return it.

    Args:
        row: The final row, or None when the job was deleted.
        job: Django only: the caller's object, which then takes the final state (#172).
    """
    if row is None:
        return None
    queued_job, history, _ = _models()
    in_place = is_retry_pending(row.get("termination_reason"))
    if not is_django_mode():
        return _build(queued_job if in_place else history, row)
    if job is None:
        job = _build(queued_job, row)
    else:
        job._forget_running()
        for column, value in _values(row).items():
            setattr(job, column, value)
    job._in_history = not in_place and not job.webhook_url
    return job


def created_job(fields: dict, job_id: int, created_at: datetime, staged: bool):
    """The retry that the parent created from ``fields`` (the arguments of ``create_job``)."""
    queued_job, _, scheduled_job = _models()
    if staged:
        kept = ("task_path", "queue_name", "priority", "scheduled_at", "max_retries")
        spec = {k: v for k, v in fields.items() if k not in kept and k != "kwargs"}
        values = {k: fields[k] for k in kept}
        values["payload"] = {"kwargs": fields["kwargs"], "job_spec": spec}
        model = scheduled_job
    else:
        values = {k: v for k, v in fields.items() if v is not None}
        values["status"] = "queued"
        model = queued_job
    job = model(**values)
    job.id, job.created_at = job_id, created_at
    if is_django_mode():
        job._state.adding, job._state.db = False, "default"
    else:
        from sqlalchemy.orm import make_transient_to_detached

        make_transient_to_detached(job)
    return job
