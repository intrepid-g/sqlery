"""``sqlery.compat.celery`` without a worker: names, warnings, errors, routing, schedules (#99).

The programs that run with a real worker are in ``test_compat_celery_programs.py``.
"""

import subprocess
import sys
import warnings
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from sqlery.compat import celery as compat
from sqlery.compat import noop
from sqlery.compat.celery import (
    Celery,
    CompatNotSupportedError,
    CompatWarning,
    _app,
    _beat,
    _task,
    chain,
    chord,
    group,
    shared_task,
    signature,
)
from sqlery.compat.celery.exceptions import (
    Ignore,
    MaxRetriesExceededError,
    NotRegistered,
    QueueNotFound,
    Reject,
)
from sqlery.compat.celery.result import AsyncResult, EagerResult, GroupResult
from sqlery.compat.celery.schedules import crontab, crontab_parser, maybe_schedule, schedule

MONDAY = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """No app, no task and no warning of another test."""
    monkeypatch.setattr(_app, "_current", None)
    monkeypatch.setattr(noop, "_seen", set())
    saved = dict(_task.registry)
    yield
    _task.registry.clear()
    _task.registry.update(saved)


@pytest.fixture
def jobs(monkeypatch):
    """What would be enqueued: ``(path, payload, options)``."""
    calls = []

    def fake(path, payload, **options):
        calls.append((path, payload, options))
        return SimpleNamespace(id=len(calls))

    monkeypatch.setattr(_task, "apply_async_job", fake)
    return calls


def body(x=0, y=0):
    return x + y


def task(app, name="mod.body", **options):
    return app.task(name=name, **options)(body)


def queue_of(jobs):
    return jobs[-1][2]["queue"]


# --- import cost -----------------------------------------------------------


def test_importing_sqlery_does_not_import_the_compat_modules_nor_they_celery():
    code = (
        "import sys, sqlery\n"
        "bad = [m for m in sys.modules if m.startswith(('sqlery.compat.celery', "
        "'sqlery.compat.noop', 'sqlery.compat.rq'))]\n"
        "import sqlery.compat.celery\n"
        "bad += [m for m in sys.modules if m.split('.')[0] in ('celery', 'kombu')]\n"
        "from sqlery import compat\n"
        "bad += [compat._backend] if compat._backend else []\n"
        "print(bad)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_all_names_exist():
    from sqlery.compat.celery import canvas, exceptions, result, schedules, signals, states

    for module in (compat, canvas, exceptions, result, schedules, signals, states):
        for name in module.__all__:
            assert hasattr(module, name), (module.__name__, name)


# --- no-ops ----------------------------------------------------------------


def test_warns_once_per_feature_and_place():
    app = Celery("t")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for _ in range(3):
            app.conf.worker_prefetch_multiplier = 1
            app.conf.broker_url = "redis://"
        app.conf.broker_url = "redis://"
    assert [str(w.message).split()[0] for w in caught] == [
        "worker_prefetch_multiplier",
        "broker_url",
        "broker_url",
    ]
    assert {w.filename for w in caught} == {__file__}
    assert all(w.category is CompatWarning for w in caught)


def test_warning_can_be_an_error_every_time():
    app = Celery("t")
    with warnings.catch_warnings():
        warnings.simplefilter("error", CompatWarning)
        for _ in range(2):
            with pytest.raises(CompatWarning, match="broker_url does nothing"):
                app.conf.broker_url = "redis://"


def test_what_sqlery_does_anyway_is_silent():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        app = Celery("t")
        app.conf.update(
            task_serializer="json",
            accept_content=["json"],
            enable_utc=True,
            timezone="UTC",
            task_track_started=True,
            task_default_queue="q",
            my_own_key=1,
        )
        task(app, queue="x", max_retries=5, serializer="json", ignore_result=False)
    assert app.conf.my_own_key == 1


@pytest.mark.parametrize("name", sorted(_task.NOOP_OPTIONS))
def test_no_op_call_option_warns_and_enqueues(jobs, name):
    app = Celery("t")
    app.conf.task_queues = {"mail": {"routing_key": "value"}}
    options = {"queue": "q", name: "value"}
    with pytest.warns(CompatWarning, match=f"{name}="):
        task(app).apply_async((1, 2), **options)
    assert len(jobs) == 1


def test_no_op_task_option_warns_at_definition():
    with pytest.warns(CompatWarning, match="rate_limit="):
        task(Celery("t"), rate_limit="10/m")


@pytest.mark.parametrize(
    "command",
    [
        "autoscale",
        "disable_events",
        "enable_events",
        "heartbeat",
        "pool_grow",
        "pool_shrink",
        "rate_limit",
        "time_limit",
    ],
)
def test_tuning_commands_warn_and_refuse_to_reply(command):
    control = Celery("t").control
    with pytest.warns(CompatWarning, match=command):
        getattr(control, command)()
    with pytest.raises(CompatNotSupportedError):
        getattr(control, command)(reply=True)


def test_signal_that_is_never_sent_warns():
    from sqlery.compat.celery.signals import NEVER_SENT, worker_process_init

    with pytest.warns(CompatWarning, match="worker_process_init"):
        worker_process_init.connect(lambda **kwargs: None)
    assert "worker_process_init" in NEVER_SENT


# --- errors ----------------------------------------------------------------


@pytest.mark.parametrize("option", sorted(_task.UNSUPPORTED_OPTIONS))
def test_option_whose_loss_would_lose_work_is_refused(jobs, option):
    with pytest.raises(CompatNotSupportedError, match=f"{option}="):
        task(Celery("t")).apply_async(**{option: "x"})
    assert jobs == []


@pytest.mark.parametrize(
    "call",
    [
        lambda app: app.control.purge(),
        lambda app: app.control.shutdown(),
        lambda app: app.control.add_consumer("q"),
        lambda app: app.control.broadcast("x"),
        lambda app: app.control.inspect().reserved(),
        lambda app: app.control.inspect().scheduled(),
        lambda app: app.control.inspect().registered(),
        lambda app: app.control.inspect().stats(),
        lambda app: app.worker_main(),
        lambda app: app.connection(),
        lambda app: app.amqp,
        lambda app: signature("a.b").link_error(signature("a.c")),
        lambda app: compat.chunks([1], 1),
        lambda app: GroupResult(results=[]).save(),
    ],
)
def test_false_answers_are_refused(call):
    with pytest.raises(CompatNotSupportedError):
        call(Celery("t"))


def test_unknown_attributes_are_attribute_errors():
    app = Celery("t")
    for owner in (app, app.control, app.control.inspect(), app.conf, task(app)):
        assert not hasattr(owner, "no_such_thing")


def test_foreign_result_id():
    with pytest.raises(ValueError, match="integers"):
        AsyncResult("d9078da5-9915-40a0-bfa1-392c7bde42ed")


def test_argument_that_is_not_json(jobs):
    with pytest.raises(TypeError, match="JSON"):
        task(Celery("t")).delay(MONDAY)
    assert jobs == []


def test_task_defined_in_a_function(jobs):
    @Celery("t").task
    def inner():
        pass

    with pytest.raises(NotRegistered, match="defined in a function"):
        inner.delay()


def test_arguments_are_checked_when_called(jobs):
    app = Celery("t")
    with pytest.raises(TypeError):
        task(app).delay(1, 2, 3)
    task(app, typing=False).delay(1, 2, 3)
    assert len(jobs) == 1


# --- calling ---------------------------------------------------------------


def test_job_row_of_a_call(jobs):
    app = Celery("t")
    t = task(app, max_retries=None, time_limit=7.5)
    result = t.apply_async((1,), {"y": 2}, countdown=5, eta=MONDAY, priority=3, queue="q")
    path, payload, options = jobs[0]
    assert (path, payload, result.id) == (f"{__name__}.body", {"y": 2, "_args": [1]}, 1)
    assert options["countdown"] == 5 and options["eta"] is None  # as in Celery
    assert options["max_retries"] == 2**31 - 1
    assert options["timeout_seconds"] == 8
    assert (options["queue"], options["priority"]) == ("q", 3)
    assert options["allow_parallel"] is True


def test_naive_eta_is_in_the_app_time_zone(jobs):
    app = Celery("t")
    app.conf.timezone = "Europe/Madrid"
    task(app).apply_async(eta=datetime(2026, 7, 1, 12, 0))
    assert jobs[0][2]["eta"].utcoffset() == timedelta(hours=2)


def test_shared_task_uses_the_current_app(jobs):
    t = shared_task(name="shared.body")(body)
    Celery("one").conf.task_default_queue = "one"
    t.delay()
    assert queue_of(jobs) == "one"
    Celery("two").conf.task_default_queue = "two"
    t.delay()
    assert queue_of(jobs) == "two"


def test_send_task(jobs):
    app = Celery("t")
    task(app, name="custom", queue="q")
    app.send_task("custom", (1,))
    assert (jobs[0][0], queue_of(jobs)) == (f"{__name__}.body", "q")
    app.send_task("other_code_base.tasks.run")  # the worker has it, this process does not
    assert jobs[1][0] == "other_code_base.tasks.run"
    for missing in ("undotted", f"{__name__}.missing"):
        with pytest.raises(NotRegistered):
            app.send_task(missing)


# --- routing, as in Celery's Router ----------------------------------------


def route_task(name, args, kwargs, options, task=None, **kw):
    return {"queue": "from-function"} if name == "fn.x" else None


@pytest.mark.parametrize(
    ("name", "queue"),
    [
        ("exact.name", "exact"),
        ("glob.anything", "glob"),
        ("re12", "regex"),
        ("fn.x", "from-function"),
        ("unrouted", "fallback"),
    ],
)
def test_task_routes(jobs, name, queue):
    import re

    app = Celery("t")
    app.conf.task_default_queue = "fallback"
    app.conf.task_routes = (
        {"exact.name": "exact", "glob.*": {"queue": "glob"}, re.compile(r"re\d+"): "regex"},
        f"{__name__}:route_task",
    )
    task(app, name=name).delay()
    assert queue_of(jobs) == queue


def test_queue_precedence(jobs):
    app = Celery("t")
    app.conf.task_routes = {"mod.*": {"queue": "routed", "priority": 4}}
    task(app).delay()
    assert (queue_of(jobs), jobs[-1][2]["priority"]) == ("routed", 4)
    task(app, queue="own").delay()
    assert queue_of(jobs) == "own"
    task(app, queue="own").apply_async(queue="given")
    assert queue_of(jobs) == "given"


def test_routing_key_finds_its_queue_or_is_refused(jobs):
    app = Celery("t")
    app.conf.task_queues = [SimpleNamespace(name="videos", routing_key="media.video")]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        task(app).apply_async(routing_key="media.video", exchange="media")
    assert queue_of(jobs) == "videos"
    with pytest.raises(QueueNotFound, match="media.audio"):
        task(app).apply_async(routing_key="media.audio")
    assert len(jobs) == 1


# --- configuration ---------------------------------------------------------


def test_config_from_object_is_lazy_and_warns_at_its_line():
    app = Celery("t")
    source = SimpleNamespace(
        CELERY_BROKER_URL="redis://",
        CELERY_TASK_DEFAULT_QUEUE="q",
        OTHER=1,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app.config_from_object(source, namespace="CELERY")
        assert caught == []
        assert app.conf.task_default_queue == "q"
    assert [w.filename for w in caught] == [__file__]


def test_old_setting_names():
    app = Celery("t")
    app.config_from_object(
        SimpleNamespace(CELERY_DEFAULT_QUEUE="q", CELERYD_TASK_TIME_LIMIT=9, DEBUG=True)
    )
    assert (app.conf.task_default_queue, app.conf.task_time_limit) == ("q", 9)
    assert "DEBUG" not in app.conf and "debug" not in app.conf


# --- a beat schedule that was never synced ----------------------------------


def beat_app():
    app = Celery("t")
    task(app, name="add")
    app.conf.beat_schedule = {"nightly": {"task": "add", "schedule": crontab(0, 3), "args": (1,)}}
    return app


def compat_warnings(call):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        call()
    return [(str(w.message), w.filename) for w in caught if w.category is CompatWarning]


@pytest.mark.django_db
def test_unsynced_beat_schedule_warns_on_the_first_call(jobs):
    app = beat_app()
    [(message, filename)] = compat_warnings(lambda: app.tasks["add"].delay(1))
    assert "nightly" in message and "sync_beat_schedule()" in message
    assert filename == __file__
    assert compat_warnings(lambda: app.tasks["add"].delay(1)) == []
    assert len(jobs) == 2


@pytest.mark.django_db
def test_synced_beat_schedule_is_silent_until_it_changes(jobs):
    assert compat_warnings(lambda: beat_app().sync_beat_schedule()) == []
    # The next process, with the same schedule.
    assert compat_warnings(lambda: beat_app().tasks["add"].delay()) == []

    changed = beat_app()
    changed.conf.beat_schedule["nightly"]["schedule"] = crontab(0, 4)
    changed.conf.beat_schedule["new"] = {"task": "add", "schedule": 60}
    [(message, _)] = compat_warnings(lambda: changed.tasks["add"].delay())
    assert "new, nightly" in message


@pytest.mark.django_db
def test_unsynced_on_after_configure_handler_warns(jobs):
    app = Celery("t")
    add = task(app, name="add")

    @app.on_after_configure.connect
    def setup(sender, **kwargs):
        sender.add_periodic_task(60, add.s(), name="often")

    [(message, _)] = compat_warnings(add.delay)
    assert "often" in message


@pytest.mark.django_db
def test_schedule_that_cannot_be_synced_warns_and_the_call_goes_through(jobs):
    app = beat_app()
    app.conf.beat_schedule["nightly"]["schedule"] = 0.5
    [(message, _)] = compat_warnings(lambda: app.tasks["add"].delay())
    assert "cannot be synced" in message and len(jobs) == 1


@pytest.mark.django_db
def test_scheduler_logs_an_unsynced_schedule_once(caplog):
    from sqlery.core.scheduler import Scheduler

    app = beat_app()
    scheduler = Scheduler()
    scheduler.run_due_tasks()
    scheduler.run_due_tasks()
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "nightly" in errors[0] and "sync_beat_schedule()" in errors[0]
    app.sync_beat_schedule()
    caplog.clear()
    beat_app()
    scheduler.run_due_tasks()
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []


def test_app_without_a_schedule_costs_no_query(jobs):
    task(Celery("t"), name="add").delay()  # no database in this test: a query would fail


# --- eager mode ------------------------------------------------------------


def eager_app():
    app = Celery("t")
    app.conf.task_always_eager = True
    return app


def test_eager_workflows():
    app = eager_app()
    add = task(app, name="add")
    total = app.task(name="total")(lambda xs: sum(xs))
    assert add.delay(1, 2).get() == 3
    assert chain(add.s(1, 1), add.s(3), add.si(9, 1))().get() == 10
    assert group(add.s(i, i) for i in range(3))().get() == [0, 2, 4]
    assert chord([add.s(1, 1), add.s(2, 2)])(total.s()).get() == 6
    assert (group(add.s(1, 1), add.s(2, 2)) | total.s()).delay().get() == 6


def test_eager_retry_and_failure():
    app = eager_app()
    seen = []

    @app.task(bind=True, max_retries=2, name="fails")
    def fails(self):
        seen.append(self.request.retries)
        raise self.retry(exc=KeyError("x"))

    result = fails.delay()
    assert isinstance(result, EagerResult)
    assert (seen, result.state) == ([0, 1, 2], "FAILURE")
    with pytest.raises(KeyError):
        result.get()
    app.conf.task_eager_propagates = True
    with pytest.raises(KeyError):
        fails.delay()


def test_eager_max_retries_ignore_and_reject():
    app = eager_app()

    @app.task(bind=True, max_retries=0, name="never")
    def never(self):
        raise self.retry()

    @app.task(name="ends")
    def ends(how):
        raise {"ignore": Ignore, "reject": Reject}[how]()

    with pytest.raises(MaxRetriesExceededError):
        never.delay().get()
    assert ends.delay("ignore").state == "IGNORED"
    assert ends.delay("reject").state == "REJECTED"


def test_get_inside_a_task_is_refused():
    app = eager_app()

    @app.task(name="waits")
    def waits():
        return AsyncResult(1).get()

    with pytest.raises(RuntimeError, match="within a task"):
        waits.delay().get()


# --- signatures ------------------------------------------------------------


def test_signature_forms():
    app = Celery("t")
    add = task(app, name="add")
    assert add.s(1, y=2) == signature("add", args=(1,), kwargs={"y": 2})
    assert add.signature((1, 2), countdown=3).options == {"countdown": 3}
    assert add.si(1).clone((5,)).args == (1,)
    assert add.s(2).clone((5,)).args == (5, 2)
    assert signature({"task": "add", "args": (1,)}) == add.s(1)
    assert repr(add.s(1, y=2)) == "add(1, y=2)"
    sig = add.s(1)
    assert sig.set(queue="q") is sig and sig.options["queue"] == "q"


def test_starting_a_workflow_leaves_its_signatures_alone(jobs):
    add = task(Celery("t"), name="add")
    first, second = add.s(1), add.s(2)
    chain(first, second).apply_async((5,), queue="q", link=add.s(9))
    assert (first.args, first.options, second.options) == ((1,), {}, {})
    assert [j[1].get("_args") for j in jobs] == [[5, 1], [2], [9]]
    assert [j[2]["queue"] for j in jobs] == ["q", None, None]
    assert [j[2]["dependencies"] for j in jobs] == [None, [1], [2]]


def test_link_on_a_group_is_refused():
    add = task(Celery("t"), name="add")
    with pytest.raises(TypeError, match="chord"):
        group(add.s(), add.s()).link(add.s())


# --- schedules -------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "expression"),
    [
        ({}, "* * * * *"),
        ({"minute": "*/15"}, "*/15 * * * *"),
        ({"minute": 0, "hour": 7, "day_of_week": 1}, "0 7 * * 1"),
        ({"minute": 0, "hour": "8,20", "day_of_month": "1-7"}, "0 8,20 1-7 * *"),
        ({"minute": [30, 0], "hour": 0}, "0,30 0 * * *"),
        ({"minute": 0, "hour": 0, "day_of_week": "fri-mon"}, "0 0 * * 0,1,5,6"),
    ],
)
def test_crontab_to_cron(args, expression):
    assert crontab(**args).to_cron() == expression


def test_crontab_argument_order_is_celerys():
    assert crontab("0", "1", "2", "3", "4").to_cron.__self__.day_of_week == {2}
    assert crontab.from_string("0 1 3 4 2") == crontab("0", "1", "2", "3", "4")


@pytest.mark.parametrize("spec", ["60", "x", "1-", "*/x", ""])
def test_bad_crontab(spec):
    with pytest.raises(Exception):  # noqa: B017 - Celery raises several kinds
        crontab(minute=spec)


def test_crontab_parser():
    assert crontab_parser(7).parse("sat-mon") == {6, 0, 1}
    assert crontab_parser(31, 1).parse("*/10") == {1, 11, 21, 31}


def test_crontab_that_sqlery_would_run_at_other_times_is_refused():
    with pytest.raises(CompatNotSupportedError, match="day_of_month and day_of_week"):
        crontab(0, 0, day_of_month=13, day_of_week=5).to_cron()
    app = Celery("t")
    app.conf.timezone = "Europe/Madrid"
    with pytest.raises(CompatNotSupportedError, match="UTC"):
        crontab(0, 7).to_cron()
    assert crontab(minute="*/5").to_cron() == "*/5 * * * *"
    app.conf.timezone = "Asia/Kolkata"  # half an hour off: minutes differ too
    with pytest.raises(CompatNotSupportedError):
        crontab(minute=0).to_cron()


def test_is_due():
    daily = crontab(minute=0, hour=7, nowfun=lambda: MONDAY)
    assert daily.is_due(MONDAY - timedelta(hours=1)) == (False, 19 * 3600)
    assert daily.is_due(MONDAY - timedelta(hours=6)) == (True, 19 * 3600)
    every = schedule(60, nowfun=lambda: MONDAY)
    assert every.is_due(MONDAY - timedelta(seconds=20)) == (False, 40)
    assert every.is_due(MONDAY - timedelta(seconds=60)) == (True, 60)
    assert maybe_schedule(30) == schedule(timedelta(seconds=30))


def test_beat_entries_that_would_run_wrongly_are_refused(monkeypatch):
    app = Celery("t")
    monkeypatch.setattr("sqlery.compat.is_django_mode", lambda: False)
    task(app, name="add")

    def rows(**entry):
        app.conf["beat_schedule"] = {"e": {"task": "add", **entry}}
        return _beat._rows(app)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert rows(schedule=60)[0]["cron_expression"] == "* * * * *"
        assert rows(schedule=7200)[0]["cron_expression"] == "0 */2 * * *"
        for bad in (
            {"schedule": 45},
            {"schedule": 0.5},
            {"schedule": "daily"},
            {"schedule": 60, "args": (1,)},
        ):
            with pytest.raises(CompatNotSupportedError):
                rows(**bad)
