"""How long prioritized jobs waited before they started, over the last 24 hours (#73)."""

from datetime import timedelta

from django.core.cache import caches
from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Max
from django.db.models.functions import Coalesce, Greatest
# Old: from django.utils import timezone  (naive with USE_TZ=False, #88)
from sqlery.django_sqlery import timezone

from .models import JobHistory

WINDOW_HOURS = 24
#: An average wait above this suggests more workers.
SLOW_WAIT_SECONDS = 30
CACHE_KEY = "sqlery_queue_health"
CACHE_SECONDS = 60


def compute_queue_health(now=None) -> dict:
    """Wait per (task, queue) of finished jobs with priority above 0.

    A delayed job waits from its due time, not from its enqueue. Jobs still waiting or running
    are not in the numbers yet: they count once they finish.
    """
    now = now or timezone.now()
    due_at = Greatest(F("created_at"), Coalesce(F("scheduled_at"), F("created_at")))
    rows = (
        JobHistory.objects.filter(
            status__in=["success", "failed"],
            finished_at__gte=now - timedelta(hours=WINDOW_HOURS),
            started_at__isnull=False,
            priority__gt=0,
        )
        .annotate(wait=ExpressionWrapper(F("started_at") - due_at, output_field=DurationField()))
        .order_by()
        .values("task_path", "queue_name")
        .annotate(jobs=Count("id"), avg_wait=Avg("wait"), max_wait=Max("wait"))
        .order_by("-avg_wait")
    )
    tasks = []
    for row in rows:
        avg_wait = max(row["avg_wait"].total_seconds(), 0.0)
        tasks.append({
            "task_path": row["task_path"],
            "queue_name": row["queue_name"],
            "jobs": row["jobs"],
            "avg_wait_seconds": round(avg_wait, 1),
            "max_wait_seconds": round(max(row["max_wait"].total_seconds(), 0.0), 1),
            "slow": avg_wait > SLOW_WAIT_SECONDS,
        })
    return {
        "window_hours": WINDOW_HOURS,
        "threshold_seconds": SLOW_WAIT_SECONDS,
        "tasks": tasks,
        "slow_queues": sorted({t["queue_name"] for t in tasks if t["slow"]}),
    }


def get_queue_health() -> dict:
    """``compute_queue_health`` cached for a minute: every open dashboard polls it."""
    cache = caches["default"]
    health = cache.get(CACHE_KEY)
    if health is None:
        health = compute_queue_health()
        cache.set(CACHE_KEY, health, timeout=CACHE_SECONDS)
    return health
