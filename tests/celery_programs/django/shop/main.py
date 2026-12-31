import time

from celery import chain, chord, current_app, group
from celery.result import AsyncResult
from django.contrib.auth import get_user_model
from django.db import transaction

from shop import tasks

WAIT = 120


def get(result):
    return result.get(timeout=WAIT, interval=0.05)


def run():
    out = {}
    pk = get(tasks.create_user.delay("ann"))
    out["chain"] = get(chain(tasks.rename_user.s(pk, "bea"), tasks.send_mail.s())())
    out["group"] = get(group(tasks.restock.s("fig", count=i) for i in range(3))())
    out["chord"] = get(chord([tasks.restock.s("fig"), tasks.restock.s("kiwi")])(tasks.join.s()))
    out["by_name"] = get(current_app.send_task("report"))
    out["retried"] = get(tasks.retried_from_beat.delay())
    out["time_limit"] = current_app.conf.task_time_limit

    failed = tasks.rename_user.delay(-1, "nobody")
    try:
        get(failed)
    except Exception as exc:  # noqa: BLE001
        out["failure"] = [str(exc), AsyncResult(failed.id).state]

    tasks.signup("cat")
    users = get_user_model().objects
    end = time.monotonic() + WAIT
    while not users.filter(username="cat", first_name="mailed").exists():
        assert time.monotonic() < end
        time.sleep(0.05)

    try:
        with transaction.atomic():
            tasks.signup("dan")
            raise RuntimeError
    except RuntimeError:
        pass
    out["users"] = sorted(users.values_list("username", "first_name"))
    return out
