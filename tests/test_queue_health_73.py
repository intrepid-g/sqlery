"""The dashboard shows how long prioritized jobs waited in the last 24 h (#73)."""

import json
from datetime import timedelta
from itertools import count

import pytest
from django.core.cache import caches
from django.utils import timezone

from sqlery.django_sqlery.api_views import api_queue_health
from sqlery.django_sqlery.models import JobHistory
from sqlery.django_sqlery.queue_health import compute_queue_health

_ids = count(730001)


def _finished(task, wait_s, priority=10, delay_s=0, ago=timedelta(hours=1), status="success"):
    """A job that waited ``wait_s`` after it was due; due ``delay_s`` after its enqueue."""
    created = timezone.now() - ago
    due = created + timedelta(seconds=delay_s)
    started = due + timedelta(seconds=wait_s)
    JobHistory.objects.create(
        id=next(_ids), task_path=task, queue_name="default", priority=priority, status=status,
        created_at=created, scheduled_at=due if delay_s else None,
        started_at=started, finished_at=started + timedelta(seconds=1),
    )


@pytest.mark.django_db
def test_average_and_longest_wait_per_task():
    _finished("app.chat", 10)
    _finished("app.chat", 80, status="failed")
    _finished("app.fast", 1)
    health = compute_queue_health()
    chat, fast = health["tasks"]
    assert (chat["task_path"], chat["jobs"]) == ("app.chat", 2)
    assert (chat["avg_wait_seconds"], chat["max_wait_seconds"], chat["slow"]) == (45.0, 80.0, True)
    assert fast["slow"] is False
    assert health["slow_queues"] == ["default"]


@pytest.mark.django_db
def test_a_delayed_job_waits_from_its_due_time():
    _finished("app.later", 2, delay_s=600)
    assert compute_queue_health()["tasks"][0]["avg_wait_seconds"] == 2.0


@pytest.mark.django_db
def test_background_and_old_jobs_are_left_out():
    _finished("app.background", 500, priority=0)
    _finished("app.low", 500, priority=-10)
    _finished("app.old", 500, ago=timedelta(hours=26))
    health = compute_queue_health()
    assert health["tasks"] == [] and health["slow_queues"] == []


@pytest.mark.django_db
def test_exactly_the_threshold_is_not_slow():
    _finished("app.edge", 30)
    assert compute_queue_health()["tasks"][0]["slow"] is False


@pytest.mark.django_db
def test_api_is_for_staff_only(rf):
    class User:
        is_active = is_authenticated = True
        is_staff = False

    caches["default"].clear()
    _finished("app.chat", 40)
    request = rf.get("/admin/api/sqlery/queue-health/")
    request.user = User()
    assert api_queue_health(request).status_code in (302, 401, 403)
    request.user.is_staff = True
    response = api_queue_health(request)
    assert response.status_code == 200
    assert json.loads(response.content)["tasks"][0]["slow"] is True
