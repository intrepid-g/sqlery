"""Writes rows through sqlery's own models: rows_writer.py standalone|django|libsql FILE SEED [USE_TZ ZONE]. Prints the values it stored, typed."""

import json
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone

mode, path, rng = sys.argv[1], sys.argv[2], random.Random(int(sys.argv[3]))
ROWS = 200
use_tz, zone = (sys.argv[4] == "1", sys.argv[5]) if len(sys.argv) > 4 else (True, None)


def stamp():
    d = datetime(1990, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=rng.randrange(3 * 10**9), microseconds=rng.randrange(10**6))
    if not use_tz:
        return rng.choice([None, d.replace(tzinfo=None), d.replace(tzinfo=None, microsecond=0)])
    return rng.choice([None, d, d.replace(microsecond=0), d.replace(microsecond=rng.randrange(1000) * 1000), d.astimezone(timezone(timedelta(hours=-3)))])


def text():
    return "".join(rng.choice(["a", "é", "😀", "\n", "'", '"', "\\", "\x7f", " ", "{", "0"]) for _ in range(rng.randrange(12)))


def tree(depth=0):
    kind = rng.randrange(7 if depth < 3 else 5)
    if kind == 5:
        return [tree(depth + 1) for _ in range(rng.randrange(4))]
    if kind == 6:
        return {text(): tree(depth + 1) for _ in range(rng.randrange(4))}
    return [None, rng.random() < 0.5, rng.randrange(-(10**20), 10**20), rng.gauss(0, 1) * 10 ** rng.randrange(-9, 20), text() + rng.choice(["", "", "\ud800", "\udfff"])][kind]


def number():
    return rng.choice([0.0, 1.0, 2.5, 1e-7, 1e18, rng.random(), rng.gauss(0, 1e6)])


def job(i):
    return dict(
        task_path="app.tasks." + text(), kwargs={text(): tree() for _ in range(3)}, queue_name="q", priority=rng.randrange(-9, 9), status="queued",
        retry_count=i, retry_backoff=number(), allow_parallel=rng.random() < 0.5, timeout_seconds=rng.choice([None, 5]), job_name=f"n{i}-" + text(),
        tags=[text()], retry_intervals=rng.choice([None, [1, 2.0]]), meta=rng.choice([None, {}, {"x": tree()}]), dependencies=[2**60 + i], parent_job_id=rng.choice([None, 2**62]),
        runs=[tree()], scheduled_at=stamp(), started_at=stamp(), finished_at=stamp(), duration_seconds=rng.choice([None, number()]), output=text(), error=text(),
    )  # fmt: skip


def attempt(i):
    return dict(job_id=2**61 + i, token=str(uuid.uuid4()), worker_id=rng.choice([None, uuid.uuid4()]), worker_pid=i, claimed_at=stamp() or datetime.now(timezone.utc if use_tz else None),
                finished_at=stamp(), outcome=rng.choice([None, "success"]), node_id=rng.choice([None, text()]))  # fmt: skip


def typed(kind, v):
    if kind == "json":
        return [kind, json.dumps(v, ensure_ascii=any("\ud800" <= c <= "\udfff" for c in json.dumps(v, ensure_ascii=False)), separators=(" , ", ":"))]  # not as it is stored
    if v is None:
        return None
    if kind == "time" and v.tzinfo is None:
        return ["local", str((v - datetime(1970, 1, 1)) // timedelta(microseconds=1))]
    return [kind, {"bool": lambda: str(v).lower(), "time": lambda: v.isoformat(), "float": lambda: repr(float(v))}.get(kind, lambda: str(v))()]


out = {}
if mode == "standalone":
    from sqlalchemy import JSON, Boolean, Float, Integer, Uuid
    from sqlmodel import Session, select

    from sqlery.compat import initialize
    from sqlery.core.models import JobAttempt, QueuedJob
    from sqlery.core.sqltypes import UTCDateTime
    from sqlery.fastapi_sqlery.database import get_engine

    initialize(database_url=f"sqlite:///{path}")
    kinds = [(JSON, "json"), (UTCDateTime, "time"), (Boolean, "bool"), (Float, "float"), (Integer, "int"), (Uuid, "uuid")]
    with Session(get_engine()) as s:
        for i in range(ROWS):
            s.add(QueuedJob(**job(i)))
            s.add(JobAttempt(**attempt(i)))
        s.commit()
        for model in (QueuedJob, JobAttempt):
            columns = [(c.name, next((k for t, k in kinds if isinstance(c.type, t)), "text")) for c in model.__table__.columns]
            out[model.__tablename__] = columns, [[typed(k, getattr(x, n)) for n, k in columns] for x in s.exec(select(model).order_by(model.id))]
else:
    import django
    from django.conf import settings

    engine = "django.db.backends.sqlite3" if mode == "django" else "sqlery.django_sqlery.libsql_backend"
    settings.configure(
        INSTALLED_APPS=["sqlery.django_sqlery"], USE_TZ=use_tz, TIME_ZONE="Asia/Tokyo" if use_tz else zone, DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        DATABASES={"default": {"ENGINE": engine, "NAME": path, "TIME_ZONE": zone if use_tz else None}},
    )  # fmt: skip
    django.setup()
    from django.core.management import call_command

    from sqlery.django_sqlery.models import JobAttempt, QueuedJob

    call_command("migrate", verbosity=0)
    kinds = {"JSONField": "json", "DateTimeField": "time", "BooleanField": "bool", "FloatField": "float", "UUIDField": "uuid"}
    for i in range(ROWS):
        QueuedJob.objects.create(**job(i))
        JobAttempt.objects.create(**attempt(i))
    for model in (QueuedJob, JobAttempt):
        fields = [f for f in model._meta.concrete_fields]
        columns = [(f.column, kinds.get(f.get_internal_type(), "int" if "Integer" in f.get_internal_type() or "AutoField" in f.get_internal_type() or f.is_relation else "text")) for f in fields]
        columns = [(c, "uuid" if c == "worker_id" else k) for c, k in columns]
        rows = [[None if getattr(x, f.attname) is None else typed(k, getattr(x, f.attname)) for f, (_, k) in zip(fields, columns)] for x in model.objects.order_by("id")]
        out[model._meta.db_table] = columns, rows
print(json.dumps(out))
