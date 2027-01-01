"""Django project of the engine parity harness.

Everything a real project keeps in settings is Python; the harness passes the database and the
``DJANGO_SQL_JOBS`` dict as JSON files so that one settings module serves every scenario.
"""

import json
import os

SECRET_KEY = "engine-parity"
BASE_DIR = os.environ["PARITY_WORKDIR"]
INSTALLED_APPS = ["django.contrib.contenttypes", "sqlery.django_sqlery"]
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATABASES = {"default": json.loads(os.environ["PARITY_DJANGO_DB"])}

with open(os.environ["PARITY_CONFIG"]) as _f:
    DJANGO_SQL_JOBS = json.load(_f)

# Django's own settings, of a scenario that needs others
globals().update(DJANGO_SQL_JOBS.pop("DJANGO_SETTINGS", {}))

if DJANGO_SQL_JOBS.pop("PARITY_HOOKS", False):
    import parity_hooks

    parity_hooks.install()
