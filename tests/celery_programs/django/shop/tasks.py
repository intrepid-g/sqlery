from celery import shared_task
from celery.utils.log import get_task_logger
from django.contrib.auth import get_user_model
from django.db import transaction

logger = get_task_logger(__name__)


@shared_task
def create_user(name):
    return get_user_model().objects.create(username=name).pk


@shared_task(bind=True, max_retries=3)
def rename_user(self, pk, name):
    user = get_user_model().objects.get(pk=pk)
    try:
        if self.request.retries == 0:
            raise ConnectionError("first try")
    except ConnectionError as exc:
        raise self.retry(exc=exc, countdown=0)
    user.username = name
    user.save()
    return user.pk


@shared_task(ignore_result=False)
def send_mail(pk):
    logger.info("mail")
    user = get_user_model().objects.get(pk=pk)
    user.first_name = "mailed"
    user.save()
    return f"mailed {user.username}"


@shared_task
def restock(what, count=1):
    return f"{count} {what}"


@shared_task
def join(lines):
    return ", ".join(sorted(lines))


@shared_task(name="report")
def weekly_report():
    return "report"


@shared_task(bind=True, max_retries=2)
def retried_from_beat(self):
    if self.request.retries < 2:
        raise self.retry(countdown=0)
    return self.request.retries


def signup(name):
    with transaction.atomic():
        user = get_user_model().objects.create(username=name)
        send_mail.delay_on_commit(user.pk)
