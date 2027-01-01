import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = "test"
USE_TZ = True
INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    *json.loads(os.environ.get("EXTRA_APPS", "[]")),
    "shop",
]
DATABASES = {"default": json.loads(os.environ["DATABASE"])}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DJANGO_SQL_JOBS = {"TRIGGER_MODE": "disabled", "ENABLE_MIDDLEWARE_TRIGGER": False}

CELERY_BROKER_URL = "redis://localhost:6379/0"
CELERY_RESULT_BACKEND = "redis://localhost:6379/0"
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = "UTC"
CELERY_TASK_ROUTES = {"shop.tasks.send_mail": {"queue": "mail"}}
CELERY_TASK_TIME_LIMIT = 50
