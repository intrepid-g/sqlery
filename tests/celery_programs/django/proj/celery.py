import os

from celery import Celery
from celery.schedules import crontab

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "proj.settings")

app = Celery("proj")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

app.conf.beat_schedule = {
    "restock-every-30s": {
        "task": "shop.tasks.restock",
        "schedule": 30.0,
        "args": ("apple",),
        "kwargs": {"count": 3},
        "options": {"queue": "beat"},
    },
    "report-monday-morning": {
        "task": "report",
        "schedule": crontab(hour=7, minute=30, day_of_week=1),
    },
}


@app.on_after_finalize.connect
def setup_periodic_tasks(sender, **kwargs):
    from shop.tasks import restock

    sender.add_periodic_task(crontab(minute="*/10"), restock.s("pear"), name="pears")
