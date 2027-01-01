"""Django settings of the host tests; the database is NATIVE_DB."""

import json
import os

SECRET_KEY = "native-tests"
BASE_DIR = os.path.dirname(os.environ["NATIVE_DB"])
USE_TZ = "NATIVE_LOCAL_TIME" not in os.environ
TIME_ZONE = os.environ.get("NATIVE_LOCAL_TIME", "UTC")
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ["NATIVE_DB"],
        **json.loads(os.environ.get("NATIVE_DATABASE", "{}")),
    }
}
INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "sqlery.django_sqlery",
    "native_app.NativeApp",
]
DJANGO_SQL_JOBS = json.loads(os.environ.get("NATIVE_SETTINGS", "{}"))
if os.environ.get("NATIVE_ROUTER"):
    DATABASES["jobs"] = DATABASES["default"]
    DATABASE_ROUTERS = ["native_router.Router"]
