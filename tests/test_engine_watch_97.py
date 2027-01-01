"""The rules of the native engine's alarms, on both modes and databases (#97).

Real faults of real processes are in ``tests/native/test_engine_watch.py``.
"""

import json
import signal
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from sqlery.core import engine_watch as ew
from tests.pg_url import sqlalchemy_pg_url
from tests.test_ready_queue_139 import PG_URL, StandaloneMode, mode, needs_pg  # noqa: F401

NODE = "node-97"


# --- rules ---


@pytest.mark.parametrize(
    ("code", "told", "ended"),
    [
        (0, False, "stopped"),
        (-signal.SIGTERM, False, "stopped"),
        (-signal.SIGINT, False, "stopped"),
        (-signal.SIGHUP, False, "stopped"),
        (-signal.SIGKILL, True, "stopped"),
        (-signal.SIGKILL, False, "crashed"),
        (-signal.SIGSEGV, False, "crashed"),
        (1, False, "crashed"),
        (None, False, "crashed"),
    ],
)
def test_how_an_exit_is_judged(code, told, ended):
    assert ew.judge_exit(code, told) == ended


def test_failures_are_compared_like_with_like():
    # Clearly worse for the same task at the same time.
    assert ew.compare_failures([(100, 30, 100, 2)] * 2)["clear"]
    # The same share of failures, and less than Python's.
    assert not ew.compare_failures([(100, 30, 100, 30)] * 2)["clear"]
    assert not ew.compare_failures([(100, 2, 100, 30)] * 2)["clear"]
    # Too few jobs to tell.
    assert not ew.compare_failures([(20, 15, 20, 0)])["clear"]
    # Native ran only the task that always fails, or only the bad hour (Simpson's paradox).
    assert not ew.compare_failures([(500, 500, 0, 0), (0, 0, 500, 0)])["clear"]
    assert not ew.compare_failures([(400, 200, 40, 20), (40, 0, 400, 0)])["clear"]
    # A small but certain difference is not worth an alarm.
    assert not ew.compare_failures([(100_000, 11_500, 100_000, 10_000)])["clear"]


def test_equal_engines_raise_no_alarm_by_chance():
    import random

    rng = random.Random(97)
    for _ in range(300):
        bad = [sum(rng.random() < 0.1 for _ in range(60)) for _ in range(8)]
        assert not ew.compare_failures([(60, a, 60, b) for a, b in zip(bad[::2], bad[1::2])])["clear"]


def test_reasons_hold_no_secrets():
    text = ew.without_secrets("postgresql://me:hunter2@db/x failed, password=hunter3 " + "x" * 900)
    assert "hunter" not in text and "db/x" in text and len(text) == 500


# --- with a database ---


@pytest.fixture
def watched(mode, monkeypatch):  # noqa: F811
    """``mode`` with a node that has workers, and a clock that the test moves."""
    if isinstance(mode, StandaloneMode):
        from sqlery.fastapi_sqlery.engine_store import StandaloneEngineStore as Store
    else:
        from sqlery.django_sqlery.engine_store import DjangoEngineStore as Store
    store = Store()
    monkeypatch.setattr(ew, "_store", lambda: store)
    monkeypatch.setenv("NODE_ID", "somewhere-else")  # so the PIDs mean nothing here
    return Watched(mode, store)


class Watched:
    def __init__(self, mode, store):  # noqa: F811
        self.mode, self.store, self.watch = mode, store, ew.Watch()
        self.start = self.now = ew.utcnow()
        self.workers: list[int] = []

    def worker(self, pid, engine="native", reason="", queues=("default",)):
        self.mode.backend.update_worker_heartbeat(f"worker_{NODE}_{pid}", "idle")
        self.workers.append(pid)
        return self.store.add_run(
            node_id=NODE, pid=pid, queues=list(queues), engine=engine, version="v1",
            reason=reason, started_at=self.start - timedelta(seconds=1),
        )

    def job(self, **fields):
        defaults = dict(
            task_path="app.t", kwargs={"secret": "s3cret"}, queue_name="default", priority=0,
            scheduled_at=None, max_retries=0, retry_backoff=1.0, allow_parallel=True,
            timeout_seconds=None,
        )
        return self.mode.backend.create_job(**{**defaults, **fields})

    def beat(self, pid):
        row = next(
            w for w in self.store.workers()
            if self.store.address_of(w) == self.store.address(NODE, pid)
        )
        if isinstance(self.mode, StandaloneMode):
            from sqlalchemy import update

            from sqlery.core.models import Worker

            self.store._write(
                update(Worker).where(Worker.id == row.id).values(last_heartbeat=self.now)
            )
        else:
            type(row).objects.filter(id=row.id).update(last_heartbeat=self.now)

    def look(self, seconds, beating=None):
        """Let time pass in steps of 30 s, with a beat of every worker (or of ``beating``)."""
        for _ in range(seconds // 30):
            self.now += timedelta(seconds=30)
            for pid in self.workers if beating is None else beating:
                self.beat(pid)
            self.watch.look(self.now)
        return [a.kind for a in self.store.alarms(self.now) if not a.ended_at]


def test_silent_worker_and_recovery(watched):
    watched.worker(11), watched.worker(12)
    assert watched.look(120) == []
    assert watched.look(60, beating=[12]) == ["engine_silent"]
    (alarm,) = watched.store.alarms(watched.now)
    assert alarm.details["workers"] == [f"worker_{NODE}_11"] and alarm.details["process"] is None
    assert watched.look(30) == []


def test_an_outage_of_the_database_silences_nobody(watched):
    watched.worker(11)
    watched.look(60)
    watched.now += timedelta(minutes=20)  # nobody could look, nobody could beat
    watched.watch.look(watched.now)
    assert watched.look(30, beating=[]) == []
    assert watched.look(90) == []


def test_stalled_queue(watched):
    watched.worker(11)
    watched.job()
    watched.look(30)
    assert watched.look(60) == []
    assert watched.look(60) == ["queue_stalled"]
    (alarm,) = watched.store.alarms(watched.now)
    assert "s3cret" not in json.dumps(alarm.details)


@pytest.mark.parametrize("why", ["serial", "tag", "dependency", "delayed", "other queue", "working"])
def test_a_queue_that_waits_for_a_reason_is_not_stalled(watched, why):
    watched.worker(11)
    backend = watched.mode.backend
    if why == "serial":
        backend.update_worker_heartbeat(f"worker_{NODE}_12", "busy")
        watched.job()
        assert backend.claim_job(["default"], f"worker_{NODE}_12") is not None
        watched.job(allow_parallel=False)
    elif why == "tag":
        watched.mode.limit_tag("gpu", 1)
        watched.job(tags=["gpu"])
    elif why == "dependency":
        parent = watched.job(queue_name="unserved")
        watched.job(dependencies=[parent.id])
        # An idle worker's next poll moves the job out of the ready queue.
        assert backend.claim_job(["default"], f"worker_{NODE}_11") is None
    elif why == "delayed":
        watched.job(scheduled_at=watched.start + timedelta(days=1))
    elif why == "other queue":
        watched.job(queue_name="unserved")
    else:  # the same job waits, but the worker finishes others
        watched.job(priority=-1)
        for done in range(8):
            backend.update_worker_heartbeat(f"worker_{NODE}_11", "idle", jobs_processed=done)
            assert watched.look(30) == []
        return
    assert watched.look(240) == []


def test_paused_worker_is_not_stalled(watched):
    if not watched.store.can_pause:
        pytest.skip("standalone workers cannot be paused")
    watched.worker(11)
    watched.job()
    (row,) = watched.store.workers()
    type(row).objects.update(paused_until=watched.now + timedelta(days=1))
    assert watched.look(240) == []


def test_python_worker_beside_a_waiting_job_is_not_this_alarm(watched):
    watched.worker(11, engine="python", reason="no binary")
    watched.job()
    assert watched.look(240) == ["engine_not_used"]


def _attempts(watched, monkeypatch, native_bad, python_bad):
    """100 finished jobs per engine, in the present quarter of an hour."""
    rows, tries = [], {}
    for pid, first, bad in ((11, 0, native_bad), (12, 1000, python_bad)):
        for n in range(first, first + 100):
            outcome = "failed" if n - first < bad else "success"
            rows.append((n, NODE, pid, watched.start, outcome))
            tries[n] = ("app.t", "default")
    monkeypatch.setattr(watched.store, "attempts", lambda since, limit: rows)
    monkeypatch.setattr(
        watched.store, "first_tries", lambda ids, since: {i: tries[i] for i in ids}
    )


def test_more_failures_than_python(watched, monkeypatch):
    watched.worker(11)
    _attempts(watched, monkeypatch, native_bad=30, python_bad=2)
    assert watched.look(30) == ["more_failures"]
    (alarm,) = watched.store.alarms(watched.now)
    assert alarm.details["tasks"] == ["app.t"]
    _attempts(watched, monkeypatch, native_bad=3, python_bad=2)
    assert watched.look(330) == []


def test_as_many_failures_as_python(watched, monkeypatch):
    watched.worker(11)
    _attempts(watched, monkeypatch, native_bad=30, python_bad=28)
    assert watched.look(60) == []


def test_failures_are_read_from_finished_jobs(watched):
    """The two queries behind the comparison, with real rows."""
    backend = watched.mode.backend
    watched.worker(11)
    job = watched.job()
    claimed = backend.claim_job(["default"], f"worker_{NODE}_11")
    backend.mark_job_success(claimed.id, output="1")
    since = watched.start - timedelta(minutes=1)
    ((job_id, *_, outcome),) = watched.store.attempts(since, 10)
    assert (job_id, outcome) == (job.id, "success")
    assert watched.store.first_tries([job.id], since) == {job.id: ("app.t", "default")}


# --- the switch ---


def _crash(watched, pid, node=NODE, at=None, version="v1"):
    at = at or watched.now
    run = watched.store.add_run(
        node_id=node, pid=pid, engine="native", version=version, started_at=at, queues=["default"]
    )
    watched.store.update_run(run, ended="crashed", ended_at=at, exit_code=-11)
    return ew.check_switch(watched.store, node, watched.now)


def test_ninth_and_tenth_crash_and_two_nodes(watched):
    for pid in range(1, 10):
        assert _crash(watched, pid) is None
        assert _crash(watched, pid, node="other") is None
    assert _crash(watched, 10) is not None
    assert ew._switch_of(watched.store.alarms(watched.now), "other") is None


def test_crashes_spread_over_more_than_the_window(watched):
    for hours in range(25, 0, -3):  # nine, of which the first is out of the window
        assert _crash(watched, hours, at=watched.now - timedelta(hours=hours)) is None
    assert _crash(watched, 101) is None  # the tenth, the ninth in 24 hours
    assert _crash(watched, 102) is not None


def test_reset_counts_from_zero_and_the_switch_does_not_end_by_itself(watched):
    for pid in range(1, 11):
        _crash(watched, pid)
    assert watched.look(150) == ["engine_switched_off"]
    later = watched.now + timedelta(days=30)
    assert ew.Watch().look(later) is None
    assert ew._switch_of(watched.store.alarms(later), NODE) is not None
    assert ew.reset(NODE) == [NODE] and ew.reset(NODE) == []
    watched.now = ew.utcnow() + timedelta(seconds=1)
    assert all(_crash(watched, pid) is None for pid in range(20, 29))
    assert _crash(watched, 29) is not None


def test_only_one_of_two_witnesses_opens_the_switch(watched, caplog):
    fields = dict(
        kind="engine_switched_off", key="engine_switched_off:n", node_id="n", details={},
        started_at=watched.now,
    )
    assert watched.store.open_alarm(**fields) is True
    assert watched.store.open_alarm(**fields) is False


def test_stops_that_are_no_crash(watched, monkeypatch):
    monkeypatch.setenv("NODE_ID", NODE)
    for pid, told, code in ((1, False, 0), (2, False, -15), (3, True, -9)):
        watched.worker(pid)
        if told:
            ew.note_told([pid])
        ew.note_end(pid, code)
    assert {r.ended for r in watched.store.runs(watched.start, 10)} == {"stopped"}
    assert ew.check_switch(watched.store, NODE, watched.now) is None


def test_the_daemons_status_corrects_the_hosts_word(watched, monkeypatch):
    monkeypatch.setenv("NODE_ID", NODE)
    watched.worker(1)
    ew.note_end(1, 0)  # the engine closed its channel in order ...
    ew.note_end(1, 1)  # ... and then exited with an error
    (run,) = watched.store.runs(watched.start, 10)
    assert (run.ended, run.exit_code) == ("crashed", 1)


def test_hung_worker_that_the_daemon_kills_counts(watched, monkeypatch):
    monkeypatch.setenv("NODE_ID", NODE)
    watched.worker(1)
    ew.note_end(1, None, hung=True)
    ew.note_end(1, -15)
    (run,) = watched.store.runs(watched.start, 10)
    assert (run.ended, run.exit_code) == ("hung", -15)


# --- replacing workers ---


@pytest.fixture
def pool(watched, monkeypatch):
    monkeypatch.setenv("NODE_ID", NODE)
    monkeypatch.setattr(ew, "_process_exists", lambda run: True)
    sent = []
    monkeypatch.setattr(ew.os, "kill", lambda pid, number: sent.append((pid, number)))
    return SimpleNamespace(started_pids=lambda: set(watched.workers), sent=sent)


def test_idle_workers_are_replaced_and_busy_ones_are_not(watched, pool):
    watched.worker(11), watched.worker(12), watched.worker(13)
    backend = watched.mode.backend
    watched.job()
    assert backend.claim_job(["default"], f"worker_{NODE}_12") is not None
    backend.update_worker_heartbeat(f"worker_{NODE}_12", "busy")
    assert ew.replace_workers(pool, seconds=0) == 0  # nothing is switched
    for pid in range(1, 11):
        _crash(watched, pid)
    pool.started_pids = lambda: {11, 12}  # 13 was not started by this daemon
    assert ew.replace_workers(pool, seconds=0) == 1
    assert pool.sent == [(11, signal.SIGTERM)]
    told = {r.pid for r in watched.store.runs(watched.start, 50) if r.told_at}
    assert told == {11}


def test_worker_with_callbacks_still_running_is_not_replaced(watched, pool):
    """The row is idle once the outcome is stored; only a later beat shows the main loop."""
    watched.worker(11)
    backend = watched.mode.backend
    watched.job()
    job = backend.claim_job(["default"], f"worker_{NODE}_11")
    backend.mark_job_success(job.id, output="1")
    for pid in range(1, 11):
        _crash(watched, pid)
    watched.now = watched.start - timedelta(seconds=30)
    if any(w.status != "idle" for w in watched.store.workers()):
        pytest.skip("this backend leaves the row busy until the next beat")
    watched.beat(11)
    assert ew.replace_workers(pool, seconds=0) == 0
    backend.update_worker_heartbeat(f"worker_{NODE}_11", "idle")
    assert ew.replace_workers(pool, seconds=0) == 1


# --- old schema ---


def test_without_the_migration_the_engine_runs_and_nothing_is_written(watched, monkeypatch, caplog):
    monkeypatch.setattr(watched.store, "available", lambda: False)
    monkeypatch.setattr(watched.store, "add_run", lambda **f: pytest.fail("no table"))
    assert ew.may_start("v1") is True
    assert ew.add_start(["default"], "v1", None) is None
    ew.note_end(1, -9), ew.note_told([1])
    ew.Watch().look()
    assert ew.build_report()["available"] is False
    assert ew.reset() == []


@pytest.mark.parametrize("server", ["sqlite", pytest.param("pg", marks=needs_pg)])
def test_alembic_adds_what_the_models_say(server, tmp_path, monkeypatch):
    """From an existing schema at the previous head, up, down and up again."""
    pytest.importorskip("alembic.config")
    import sqlalchemy as sa
    from alembic.config import Config

    from alembic import command
    from sqlery.core.models import EngineAlarm, EngineRun

    schema = "sqlery_alembic_97"
    if server == "pg":
        base = sa.create_engine(sqlalchemy_pg_url(PG_URL))
        with base.begin() as conn:
            conn.execute(sa.text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            conn.execute(sa.text(f"CREATE SCHEMA {schema}"))
        url = sa.make_url(sqlalchemy_pg_url(PG_URL)).update_query_dict(
            {"options": f"-csearch_path={schema}"}
        ).render_as_string(hide_password=False)
    else:
        url = f"sqlite:///{tmp_path / 'old.db'}"
    engine = sa.create_engine(url)
    tables = [EngineRun.__table__, EngineAlarm.__table__]

    def shape():
        found = sa.inspect(engine)
        return {
            t.name: (
                {(c["name"], str(c["type"]), c["nullable"]) for c in found.get_columns(t.name)},
                {(i["name"], tuple(i["column_names"]), bool(i["unique"]))
                 for i in found.get_indexes(t.name)},
            )
            for t in tables
            if found.has_table(t.name)
        }

    root = Path(__file__).resolve().parent.parent
    config = Config()  # not alembic.ini: its logging setup silences the loggers of later tests
    config.set_main_option("script_location", str(root / "alembic"))
    monkeypatch.setenv("SQLERY_DATABASE_URL", url)
    try:
        for table in tables:
            table.create(engine)
        wanted = shape()
        for table in tables:
            table.drop(engine)
        command.stamp(config, "20261129_0025")
        command.upgrade(config, "head")
        assert shape() == wanted
        command.downgrade(config, "20261129_0025")
        assert shape() == {}
        command.upgrade(config, "head")
        assert shape() == wanted
    finally:
        engine.dispose()
        if server == "pg":
            with base.begin() as conn:
                conn.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
            base.dispose()


def test_a_crashed_native_worker_is_not_shown_as_python(watched):
    """Its row stays in the worker lists, which call a worker without a record "Python"."""
    run, reused = watched.worker(11), watched.worker(12)
    for number, at in ((run, ew.utcnow()), (reused, watched.start - timedelta(hours=1))):
        watched.store.update_run(number, ended_at=at, ended="crashed", exit_code=-9)
    report = ew.build_report()  # worker 12 has beaten since: another process with that PID
    assert report["workers"] == []
    (shown,) = report["ended_workers"]
    assert (shown["pid"], shown["engine"], shown["version"]) == (11, "native", "v1")


def test_a_crashed_native_worker_is_still_native_once_it_is_marked_dead(watched):
    """The standalone sweep that marks a worker dead also moves its last_heartbeat."""
    run = watched.worker(11)
    watched.store.update_run(run, ended_at=watched.start - timedelta(seconds=17), ended="crashed")
    watched.mode.backend.update_worker_heartbeat(f"worker_{NODE}_11", "dead")
    assert [w["engine"] for w in ew.build_report()["ended_workers"]] == ["native"]


# --- dashboards ---

HOSTILE = "<img src=x onerror=alert(1)>"


@pytest.fixture
def django_client(db, client, django_user_model, settings, monkeypatch):
    from sqlery.django_sqlery.engine_store import DjangoEngineStore

    settings.ROOT_URLCONF = "tests.urls_dashboard"
    store = DjangoEngineStore()
    monkeypatch.setattr(ew, "_store", lambda: store)
    ew.watch.forget()
    client.store = store
    client.staff = django_user_model.objects.create_user("staff", password="x", is_staff=True)
    client.other = django_user_model.objects.create_user("other", password="x")
    yield client
    ew.watch.forget()


def _switch(store, node=NODE):
    details = {
        "crashes": 10, "window_hours": 24.0, "version": "v1", "exit": "killed by SIGSEGV",
        "workers": ["w"], "still_native": [],
    }
    key = f"engine_switched_off:{node}"
    store.open_alarm(
        kind="engine_switched_off", key=key, node_id=node, details=details, started_at=ew.utcnow()
    )


def test_django_alarms_are_for_staff_and_the_reset_needs_a_token(django_client, django_user_model):
    from django.test import Client

    url, reset = "/admin/api/sqlery/engine/", "/admin/api/sqlery/engine/reset/"
    _switch(django_client.store)
    assert django_client.get(url).status_code == 403
    django_client.force_login(django_client.other)
    assert django_client.get(url).status_code == 403
    assert django_client.post(reset, "{}", content_type="application/json").status_code == 403
    django_client.force_login(django_client.staff)
    (alarm,) = django_client.get(url).json()["alarms"]
    assert alarm["can_reset"] is True
    assert django_client.get(reset).status_code == 405
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(django_client.staff)
    assert strict.post(reset, "{}", content_type="application/json").status_code == 403
    done = django_client.post(reset, json.dumps({"node": NODE}), content_type="application/json")
    assert done.json() == {"success": True, "nodes": [NODE]}
    assert django_client.get(url).json()["alarms"] == []


def test_django_page_has_the_banner_and_no_markup_from_a_worker(django_client):
    django_client.store.add_run(
        node_id=NODE, pid=5, queues=[], engine="python", version="", reason=HOSTILE,
        started_at=ew.utcnow(),
    )
    django_client.force_login(django_client.staff)
    page = django_client.get("/admin/sqlery/").content.decode()
    assert 'id="engine-alarms"' in page and "engine_alarms.js" in page
    assert HOSTILE not in page
    answer = django_client.get("/admin/api/sqlery/engine/")
    assert answer["Content-Type"] == "application/json"
    assert HOSTILE in answer.json()["alarms"][0]["message"]  # as data; the script sets text


def test_the_script_never_writes_html():
    from sqlery.fastapi_sqlery.app import ENGINE_SCRIPT

    script = ENGINE_SCRIPT.read_text()
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script


def test_the_script_shows_ended_workers_and_the_time_zone():
    """The worker lists beside the banner are in UTC, the banner is in the reader's time."""
    import shutil
    import subprocess

    from sqlery.fastapi_sqlery.app import ENGINE_SCRIPT

    if not (node := shutil.which("node")):
        pytest.skip("node is not installed")
    page = """
    const made = [];
    const make = () => { const e = {style: {}, dataset: {}, textContent: '', kids: [],
        setAttribute() {}, addEventListener() {}, querySelector() {},
        append(...k) { e.kids.push(...k); }, prepend() {}, replaceChildren() {}};
        made.push(e); return e; };
    const box = make(); box.dataset.url = '/api';
    global.window = {location: {origin: 'http://x'}}; global.setInterval = () => {};
    global.document = {createElement: make, getElementById: () => box, querySelectorAll: () => [],
        addEventListener() {}};
    const alarm = {id: 1, title: 'T', message: 'm', advice: 'a', node: 'n', workers: ['w'],
        started_at: '2026-12-31T20:25:13+00:00'};
    const worker = {id: '7', engine: 'native', version: 'v1', reason: ''};
    global.fetch = async () => ({ok: true, json: async () => (
        {workers: [], ended_workers: [worker], alarms: [alarm], recent: []})});
    require(process.argv[1]);
    setTimeout(() => console.log(JSON.stringify([window.sqleryEngineLabel('7'),
        made.map((e) => e.textContent).find((t) => t.startsWith('Since'))])), 50);
    """
    out = subprocess.run([node, "-e", page, str(ENGINE_SCRIPT)], capture_output=True, text=True,
                         timeout=30, env={"TZ": "America/New_York", "LANG": "en_US.UTF-8"})
    label, since = json.loads(out.stdout)
    assert label == "Native v1"
    assert "3:25:13" in since and "EST" in since


def test_standalone_dashboard(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from sqlery.fastapi_sqlery import app as app_module
    from sqlery.fastapi_sqlery import database as db_mod
    from sqlery.fastapi_sqlery.auth import DashboardAuthMiddleware
    from sqlery.fastapi_sqlery.backend import SQLAlchemyBackend
    from sqlery.fastapi_sqlery.engine_store import StandaloneEngineStore

    monkeypatch.setenv("SQLERY_DASHBOARD_AUTH", "standalone")
    (key,) = [m.kwargs["expected_key"] for m in app_module.app.user_middleware
              if m.cls is DashboardAuthMiddleware]
    monkeypatch.setattr(db_mod, "_engine", None)
    db_mod.init_database(f"sqlite:///{tmp_path / 'dash.db'}")
    backend, store = SQLAlchemyBackend(), StandaloneEngineStore()
    monkeypatch.setattr(app_module, "get_backend", lambda: backend)
    monkeypatch.setattr(ew, "_store", lambda: store)
    ew.watch.forget()
    try:
        backend.update_worker_heartbeat(f"worker_{NODE}_7", "idle")
        _switch(store, HOSTILE)
        with TestClient(app_module.app) as client:
            assert client.get("/api/engine").status_code == 401
            client.headers["X-Sqlery-Key"] = key
            page = client.get("/workers").text
            assert 'id="engine-alarms"' in page and "data-engine-of=" in page
            assert HOSTILE not in page
            assert "engine-alarms" in client.get("/engine-alarms.js").text
            (alarm,) = client.get("/api/engine").json()["alarms"]
            assert alarm["node"] == HOSTILE
            assert client.post("/api/engine/reset", json={}).status_code == 403
            header = {"X-Sqlery-Action": "engine-reset"}
            done = client.post("/api/engine/reset", json={"node": HOSTILE}, headers=header)
            assert done.json()["nodes"] == [HOSTILE]
            assert client.get("/api/engine").json()["alarms"] == []
    finally:
        ew.watch.forget()
        db_mod.get_engine().dispose()


def test_the_command_resets(django_client):
    from io import StringIO

    from django.core.management import call_command

    _switch(django_client.store)
    out = StringIO()
    call_command("sqlery_engine", "status", stdout=out)
    call_command("sqlery_engine", "reset", stdout=out)
    call_command("sqlery_engine", "reset", stdout=out)
    text = out.getvalue()
    assert "ALARM since" in text and f"allowed again on: {NODE}" in text and "nothing to" in text
