"""Times through sqlery's real Django models. Reads one JSON request on stdin: engine, target, use_tz, zone, act, ...

act "write": stores `utc` (instants, as `timezone.now()` gives them) and `wall` (naive walls, in the project's zone) from id `first` on.
act "read": what Django makes of every row: [id, instant, wall, fold, isoformat]."""

import json
import os
import sys
import types
from datetime import datetime, timedelta, timezone

ask = json.load(sys.stdin)
import django

ENGINES = {"sqlite": "django.db.backends.sqlite3", "libsql": "sqlery.django_sqlery.libsql_backend", "postgres": "django.db.backends.postgresql"}
db = {"ENGINE": ENGINES[ask["engine"]], **(ask["target"] if ask["engine"] == "postgres" else {"NAME": ask["target"]})}
if ask["use_tz"] and ask["zone"]:
    db["TIME_ZONE"] = ask["zone"]
# A module, not settings.configure(): only then does Django set TZ, as in a real project.
sys.modules["project"] = module = types.ModuleType("project")
vars(module).update(
    INSTALLED_APPS=["sqlery.django_sqlery"], USE_TZ=ask["use_tz"], TIME_ZONE="Asia/Tokyo" if ask["use_tz"] else ask["zone"],
    DEFAULT_AUTO_FIELD="django.db.models.BigAutoField", DATABASES={"default": db},
)  # fmt: skip
os.environ["DJANGO_SETTINGS_MODULE"] = "project"
django.setup()
from django.db import connection
from django.utils import timezone as dj

from sqlery.django_sqlery.backend import aware_or_none
from sqlery.django_sqlery.models import JobAttempt

EPOCH, US = datetime(1970, 1, 1), timedelta(microseconds=1)
if ask["act"] == "write":
    if JobAttempt._meta.db_table not in connection.introspection.table_names():
        with connection.schema_editor() as editor:
            editor.create_model(JobAttempt)
    times = []
    for us in ask["utc"]:
        t = EPOCH.replace(tzinfo=timezone.utc) + us * US
        # What datetime.now() does with the clock's reading.
        times.append(t if ask["use_tz"] else datetime.fromtimestamp(us // 10**6).replace(microsecond=us % 10**6))
    for us in ask["wall"]:
        times.append((EPOCH + us * US).replace(tzinfo=connection.timezone))
    for i, t in enumerate(times):
        JobAttempt.objects.create(id=ask["first"] + i, job_id=1, token="x", claimed_at=t)
    print("[]")
else:
    out = []
    for x in JobAttempt.objects.order_by("id"):
        t = x.claimed_at
        us = (aware_or_none(t).astimezone(timezone.utc).replace(tzinfo=None) - EPOCH) // US
        out.append([x.id, us, (t.replace(tzinfo=None) - EPOCH) // US, bool(t.fold), t.replace(tzinfo=None).isoformat()])
    print(json.dumps(out))
