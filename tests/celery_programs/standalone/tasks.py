import os

from celery import Celery, current_task
from celery.exceptions import MaxRetriesExceededError, Reject, SoftTimeLimitExceeded
from celery.signals import task_failure, task_postrun, task_prerun, task_retry, task_success
from celery.utils.log import get_task_logger

app = Celery(
    "tasks",
    broker=os.environ.get("BROKER_URL", "redis://localhost"),
    backend=os.environ.get("RESULT_BACKEND", "redis://localhost"),
)
app.conf.update(
    task_routes={"tasks.routed": {"queue": "mail"}, "tasks.glob_*": "mail"},
    task_track_started=True,
)
logger = get_task_logger(__name__)


def note(line):
    with open(os.environ["NOTES"], "a") as notes:
        notes.write(line + "\n")


class Noisy(app.Task):
    def on_success(self, retval, task_id, args, kwargs):
        note(f"on_success {self.name} {retval}")

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        note(f"on_failure {self.name} {exc!r}")

    def on_retry(self, exc, task_id, args, kwargs, einfo):
        note(f"on_retry {self.name} {exc!r}")

    def after_return(self, status, retval, task_id, args, kwargs, einfo):
        note(f"after_return {self.name} {status}")


@app.task
def add(x, y):
    logger.info("adding")
    return x + y


@app.task(name="total.of.it")
def total(numbers):
    return sum(numbers)


@app.task(bind=True)
def who(self, x):
    same = self.request.id == current_task.request.id
    return [self.name, self.request.retries, x, same, self.request.called_directly]


@app.task(bind=True, base=Noisy, max_retries=2, default_retry_delay=0)
def flaky(self, succeed_on):
    try:
        if self.request.retries < succeed_on:
            raise ConnectionError(f"try {self.request.retries}")
    except ConnectionError as exc:
        raise self.retry(exc=exc)
    return [self.request.retries, self.request.id]


@app.task(bind=True, max_retries=1)
def gives_up(self):
    try:
        self.retry(countdown=0)
    except MaxRetriesExceededError:
        return "gave up"


@app.task(bind=True)
def more_retries(self):
    if self.request.retries < 5:
        raise self.retry(countdown=0, max_retries=5)
    return self.request.retries


@app.task(
    bind=True,
    autoretry_for=(OSError,),
    retry_kwargs={"max_retries": 4, "countdown": 0},
)
def auto(self):
    if self.request.retries < 4:
        raise OSError("again")
    return self.request.retries


@app.task(base=Noisy)
def broken():
    note("broken ran")
    raise ValueError("not retried")


@app.task(bind=True, acks_late=True)
def rejects(self):
    if self.request.retries == 0 and not os.path.exists(os.environ["NOTES"] + ".seen"):
        open(os.environ["NOTES"] + ".seen", "w").close()
        raise Reject("later", requeue=True)
    return "second time"


@app.task
def routed():
    return current_task.request.delivery_info["routing_key"]


@app.task
def glob_routed():
    return current_task.request.delivery_info["routing_key"]


@app.task(soft_time_limit=1)
def slow():
    import time

    try:
        time.sleep(60)
    except SoftTimeLimitExceeded:
        return "cleaned up"


@app.task(bind=True)
def progress(self, gate):
    import time

    self.update_state(state="PROGRESS", meta={"done": 1})
    while not os.path.exists(gate):
        time.sleep(0.05)
    return "done"


class ByClass(app.Task):
    name = "by-class"

    def run(self, x):
        return x * 2


by_class = app.register_task(ByClass())


@task_prerun.connect(sender=add)
def on_prerun(sender=None, task_id=None, task=None, args=None, kwargs=None, **extra):
    note(f"prerun {sender.name} {task is sender} {list(args)} {kwargs}")


@task_postrun.connect
def on_postrun(sender=None, retval=None, state=None, **extra):
    if sender.name == "tasks.flaky":
        note(f"postrun {sender.name} {state}")


@task_success.connect(sender=add)
def on_success(sender=None, result=None, **extra):
    note(f"success {sender.name} {result}")


@task_failure.connect
def on_failure(sender=None, exception=None, einfo=None, **extra):
    note(f"failure {sender.name} {exception!r} {'ValueError' in str(einfo.traceback)}")


@task_retry.connect(sender=flaky)
def on_task_retry(sender=None, request=None, reason=None, einfo=None, **extra):
    note(f"retry {sender.name} {request.retries}")
