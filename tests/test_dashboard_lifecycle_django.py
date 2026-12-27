"""Tests for Django unified dashboard full-lifecycle job explorer, inspector, and retry APIs."""

import json
from datetime import timedelta

import pytest
from django.contrib.sessions.backends.db import SessionStore
from django.utils import timezone

from sqlery.django_sqlery.api_views import api_job_detail, api_jobs_explorer, api_retry_job
from sqlery.django_sqlery.models import JobAttempt, JobHistory, QueuedJob


class _StaffUser:
    is_active = True
    is_staff = True


def _attach_staff(request):
    request.user = _StaffUser()
    request.session = SessionStore()
    return request


@pytest.mark.django_db
def test_django_jobs_explorer_full_lifecycle(rf):
    now = timezone.now()

    QueuedJob.objects.create(
        task_path="app.tasks.send_welcome",
        queue_name="emails",
        priority=5,
        status="queued",
        kwargs={"user_id": 1},
        tags=["email"],
    )
    j_scheduled = QueuedJob.objects.create(
        task_path="app.tasks.future_digest",
        queue_name="emails",
        priority=1,
        status="queued",
        scheduled_at=now + timedelta(hours=2),
    )
    j_failed = JobHistory.objects.create(
        id=900001,
        task_path="app.tasks.charge_card",
        queue_name="billing",
        priority=10,
        status="failed",
        kwargs={"amount": 500},
        error="CardDeclined",
        traceback="Traceback (most recent call last):\nCardDeclined",
        created_at=now - timedelta(minutes=5),
        started_at=now - timedelta(minutes=4, seconds=50),
        finished_at=now - timedelta(minutes=4, seconds=45),
        duration_seconds=5.0,
        retry_count=2,
        max_retries=3,
    )
    JobAttempt.objects.create(
        job_id=j_failed.id,
        token="tok-1",
        worker_pid=4321,
        claimed_at=now - timedelta(minutes=4, seconds=50),
        finished_at=now - timedelta(minutes=4, seconds=45),
        outcome="failed",
    )

    # 1. Explorer: all jobs + counts
    req = _attach_staff(rf.get("/admin/api/sqlery/jobs/?status=all"))
    resp = api_jobs_explorer(req)
    assert resp.status_code == 200
    data = json.loads(resp.content)
    assert data["counts"]["failed"] >= 1
    assert data["counts"]["scheduled"] >= 1
    assert data["counts"]["queued"] >= 2

    # 2. Explorer: scheduled tab returns future job
    req_sched = _attach_staff(rf.get("/admin/api/sqlery/jobs/?status=scheduled"))
    data_sched = json.loads(api_jobs_explorer(req_sched).content)
    assert [i["id"] for i in data_sched["items"]] == [j_scheduled.id]
    assert data_sched["items"][0]["is_scheduled"] is True

    # 3. Explorer: search + queue filter
    req_q = _attach_staff(rf.get("/admin/api/sqlery/jobs/?status=failed&queue=billing&q=CardDeclined"))
    data_q = json.loads(api_jobs_explorer(req_q).content)
    assert [i["id"] for i in data_q["items"]] == [j_failed.id]
    assert data_q["items"][0]["queue_wait_seconds"] == pytest.approx(10.0, rel=1e-2)

    # 4. Job Inspector detail (from JobHistory + JobAttempt)
    req_det = _attach_staff(rf.get(f"/admin/api/sqlery/jobs/{j_failed.id}/detail/"))
    resp_det = api_job_detail(req_det, j_failed.id)
    assert resp_det.status_code == 200
    detail = json.loads(resp_det.content)
    assert detail["kwargs"] == {"amount": 500}
    assert "CardDeclined" in detail["traceback"]
    assert len(detail["attempts"]) == 1
    assert detail["attempts"][0]["worker_pid"] == 4321
    assert detail["attempts"][0]["outcome"] == "failed"

    # 5. Job Inspector 404 for unknown ID
    req_404 = _attach_staff(rf.get("/admin/api/sqlery/jobs/99999999/detail/"))
    assert api_job_detail(req_404, 99999999).status_code == 404

    # 6. Retry job creates a fresh queued job linked via parent_job_id
    req_retry = _attach_staff(rf.post(f"/admin/api/sqlery/jobs/{j_failed.id}/retry/"))
    resp_retry = api_retry_job(req_retry, j_failed.id)
    assert resp_retry.status_code == 200
    retry_data = json.loads(resp_retry.content)
    assert retry_data["success"] is True
    new_job = QueuedJob.objects.get(id=retry_data["new_job_id"])
    assert new_job.task_path == "app.tasks.charge_card"
    assert new_job.kwargs == {"amount": 500}
    assert new_job.parent_job_id == j_failed.id
    assert new_job.status == "queued"
