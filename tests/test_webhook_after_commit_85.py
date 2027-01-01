"""#85: a webhook is sent when the outcome of the job is committed, not before (Django)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import connection, transaction

from sqlery.django_sqlery import timezone, webhooks
from sqlery.django_sqlery.backend import DjangoBackend
from sqlery.django_sqlery.models import JobHistory, JobReady, QueuedJob

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def send_webhook(job, event="success"):
        calls.append((job.id, event, connection.in_atomic_block))
        return True

    monkeypatch.setattr(webhooks, "send_webhook", send_webhook)
    return calls


def _job(**kw):
    return QueuedJob.objects.create(
        task_path="operator.add", webhook_url="https://hooks.example.com/x",
        webhook_events=["success", "failure"], **kw,
    )


def _expired_job():
    job = _job(ttl=1)
    old = timezone.now() - timedelta(hours=1)
    QueuedJob.objects.filter(id=job.id).update_in_place(created_at=old, scheduled_at=None)
    JobReady.objects.filter(job_id=job.id).update(created_at=old, scheduled_at=None)
    return job


def test_an_expired_job_is_reported_after_the_claim(sent):
    job = _expired_job()
    assert DjangoBackend().claim_job(["default"], "worker_node_1") is None
    assert sent == [(job.id, "failure", False)]
    assert JobHistory.objects.get(id=job.id).termination_reason == "expired"


def test_a_claim_that_fails_reports_nothing(sent, monkeypatch):
    from sqlery.core import claiming

    job = _expired_job()
    expire = claiming.expire_ttl_jobs

    def expire_then_fail(backend):
        expire(backend)
        raise RuntimeError("the claim fails")

    with monkeypatch.context() as patched:
        patched.setattr(claiming, "expire_ttl_jobs", expire_then_fail)
        with pytest.raises(RuntimeError, match="the claim fails"):
            DjangoBackend().claim_job(["default"], "worker_node_1")
    assert sent == []

    DjangoBackend().claim_job(["default"], "worker_node_1")
    assert sent == [(job.id, "failure", False)]


@pytest.mark.parametrize("event", ["success", "failure"])
def test_the_transaction_of_the_caller_decides(sent, event):
    job = _job()

    def finish():
        fresh = QueuedJob.objects.get(id=job.id)
        fresh.mark_success("3") if event == "success" else fresh.mark_failed("x")

    with transaction.atomic():
        finish()
        transaction.set_rollback(True)
    assert sent == []

    finish()
    assert sent == [(job.id, event, False)]


def test_a_delivery_that_raises_does_not_reach_the_caller(monkeypatch):
    def broken(job, event="success"):
        raise RuntimeError("broken")

    monkeypatch.setattr(webhooks, "send_webhook", broken)
    job = _job()
    job.mark_success("3")
    assert QueuedJob.objects.get(id=job.id).status == "success"
