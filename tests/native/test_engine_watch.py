"""Alarms of the native engine and the switch back to Python, with real processes and faults (#97).

Every worker here is started by the real launcher and has a real host beside it. The engine is
the stand-in, or a program that only waits where nothing has to run. No test waits for time to
pass: the watcher is given a later time, or a row is made older.
"""

import json
import os
import signal
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from .rig import PROJECT, WAIT, ctl, environment, eventually

#: The stand-in, or the binary that SQLERY_ENGINE_BINARY names.
STAND_IN = os.environ.get("SQLERY_ENGINE_BINARY") or str(Path(__file__).parent / "stand_in_engine")
IDLE = str(PROJECT / "native_idle_engine")
STALLED = str(PROJECT / "native_stalled_engine")
NODE = "native-test"
#: Two looks this far apart are a continuous watch that is long enough for any verdict.
WATCHED = [-140, 0]


class Project:
    def __init__(self, mode: str, folder: Path):
        self.mode, self.folder = mode, folder
        self.env = {**environment(mode, folder), "SQLERY_WORKER_ENGINE": "native"}
        self.processes: list[subprocess.Popen] = []
        ctl(self.env, "create")

    def start(self, engine: str = IDLE, module: str = "sqlery.core.worker_runner", **extra):
        env = {**self.env, "SQLERY_ENGINE_BINARY": engine, "SQLERY_DEBUG": "1", **extra}
        with open(self.folder / "log", "a") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", module], env=env, stdout=log, stderr=log
            )
        self.processes.append(process)
        return process

    def started(self, process, engine: str = "native") -> dict:
        """The record of this start, once the worker is what it says."""

        def ready():
            run = self.row("SELECT * FROM sqlery_engine_run WHERE pid = ?", process.pid)
            if run is None or run["engine"] != engine:
                return None
            if engine == "python":
                return run
            # Python's own name is gone once the engine has replaced it, or its shell has.
            with open(f"/proc/{process.pid}/cmdline") as f:
                return run if "sqlery.core.worker_runner" not in f.read() else None

        return eventually(ready)

    def beating(self, process) -> dict:
        return eventually(
            lambda: self.row(
                "SELECT * FROM sqlery_worker WHERE pid = ? AND status = 'idle'", process.pid
            )
        )

    def ended(self, process) -> dict:
        """Its record; the process is reaped later, so that its host surely sees the status."""
        run = eventually(
            lambda: self.row(
                "SELECT * FROM sqlery_engine_run WHERE pid = ? AND ended_at IS NOT NULL",
                process.pid,
            )
        )
        process.wait(WAIT)
        return run

    def crash(self) -> dict:
        process = self.start()
        self.started(process)
        process.kill()
        return self.ended(process)

    def query(self, sql: str, *values) -> list[dict]:
        with sqlite3.connect(self.env["NATIVE_DB"], timeout=10) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute(sql, values)]
        db.close()
        return rows

    def row(self, sql: str, *values) -> dict | None:
        return next(iter(self.query(sql, *values)), None)

    def report(self, **options) -> dict:
        out = subprocess.run(
            [sys.executable, str(PROJECT / "native_watch.py")],
            input=json.dumps(options),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=WAIT * 2,
        )
        assert out.returncode == 0, out.stderr
        return {**json.loads(out.stdout.rsplit("=>", 1)[1]), "log": out.stderr}

    def kinds(self, **options) -> list[str]:
        return [alarm["kind"] for alarm in self.report(**options)["alarms"]]

    def log(self) -> str:
        return (self.folder / "log").read_text()

    def close(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.send_signal(signal.SIGCONT)
                process.terminate()
        for process in self.processes:
            try:
                process.wait(WAIT)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def ago(**delta) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S.%f")


@pytest.fixture(autouse=True)
def default_signals():
    """A background job (nohup, ``&``) hands down ignored signals; a service manager does not."""
    before = {n: signal.getsignal(n) for n in (signal.SIGINT, signal.SIGHUP)}
    for number, handler in before.items():
        if handler == signal.SIG_IGN:
            signal.signal(number, signal.SIG_DFL)
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


@pytest.fixture(params=["standalone", "django"])
def project(request, tmp_path):
    project = Project(request.param, tmp_path)
    yield project
    project.close()


# --- engine not in use ---


def test_missing_binary_raises_the_alarm_until_the_worker_stops(project):
    worker = project.start("/nowhere/engine")
    project.started(worker, "python")
    project.beating(worker)
    report = project.report()
    (alarm,) = report["alarms"]
    assert alarm["kind"] == "engine_not_used" and alarm["node"] == NODE
    assert alarm["workers"] == [f"worker_{NODE}_{worker.pid}"]
    assert "there is no engine binary at /nowhere/engine" in alarm["message"]
    (shown,) = report["workers"]
    assert shown["engine"] == "python" and "no engine binary" in shown["reason"]
    assert project.log().count("Alarm: Native engine not in use") == 1
    worker.terminate()
    worker.wait(WAIT)
    report = project.report()
    assert report["alarms"] == []
    assert [alarm["kind"] for alarm in report["recent"]] == ["engine_not_used"]


def test_no_alarm_and_no_record_when_the_engine_is_not_asked_for(project):
    worker = project.start("/nowhere/engine", SQLERY_WORKER_ENGINE="python")
    project.beating(worker)
    assert project.report(looks=WATCHED)["alarms"] == []
    assert project.query("SELECT * FROM sqlery_engine_run") == []


# --- normal use ---


def test_normal_use_planned_stop_and_restart_raise_no_alarm(project):
    for _ in range(2):
        worker = project.start(STAND_IN)
        project.beating(worker)
        ctl(project.env, "enqueue", job={"task_path": "native_tasks.mark", "kwargs": {"n": 1}})
        eventually(lambda: not project.query("SELECT id FROM sqlery_queued_job"))
        report = project.report(looks=WATCHED)
        assert report["alarms"] == [] and report["recent"] == []
        (shown,) = report["workers"]
        assert shown["engine"] == "native" and shown["version"].startswith("custom (")
        worker.terminate()
        assert project.ended(worker)["ended"] == "stopped"
    report = project.report(looks=WATCHED)
    assert report["alarms"] == [] and report["recent"] == [] and report["workers"] == []
    assert "Alarm" not in project.log()


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_stop_signal_without_a_handler_is_no_crash(project, number):
    """The engine may be told to stop before it has set its handlers."""
    worker = project.start()
    project.started(worker)
    worker.send_signal(number)
    assert project.ended(worker)["ended"] == "stopped"
    # The same with a parent that reaps at once. An old kernel may not tell the status then.
    worker = project.start()
    project.started(worker)
    worker.send_signal(number)
    worker.wait(WAIT)
    assert project.ended(worker)["ended"] in ("stopped", "unknown")
    assert project.kinds() == []


# --- engine crashed ---


def test_killed_engine_raises_the_alarm_without_a_daemon(project):
    worker = project.start(STAND_IN)
    project.beating(worker)
    worker.kill()
    run = project.ended(worker)
    assert (run["ended"], run["exit_code"]) == ("crashed", -signal.SIGKILL)
    report = project.report()
    (alarm,) = report["alarms"]
    assert alarm["kind"] == "engine_crashed"
    assert alarm["workers"] == [f"worker_{NODE}_{worker.pid}"]
    assert alarm["details"]["last_hour"] == alarm["details"]["in_window"] == 1
    assert "killed by SIGKILL" in alarm["message"]
    # Another worker does its work: the alarm ends ten minutes after the last crash.
    project.beating(project.start(STAND_IN))
    assert project.kinds() == ["engine_crashed"]
    with sqlite3.connect(project.env["NATIVE_DB"], timeout=10) as db:
        db.execute("UPDATE sqlery_engine_run SET ended_at = ? WHERE id = ?", (ago(minutes=11), run["id"]))
    db.close()
    report = project.report()
    assert report["alarms"] == []
    assert [alarm["kind"] for alarm in report["recent"]] == ["engine_crashed"]


def test_the_witness_logs_the_alarm_with_the_signal(project):
    worker = project.start()
    project.started(worker)
    worker.send_signal(signal.SIGSEGV)
    run = project.ended(worker)
    assert (run["ended"], run["exit_code"]) == ("crashed", -signal.SIGSEGV)
    assert "killed by SIGSEGV" in project.report()["alarms"][0]["message"]
    assert "Alarm: Native engine crashed" in project.log()  # nobody else was there to say it


def test_crash_that_kills_the_host_too_is_found_by_the_next_look(project):
    worker = project.start(STAND_IN)
    project.beating(worker)
    host = int(Path(f"/proc/{worker.pid}/task/{worker.pid}/children").read_text().split()[0])
    os.kill(worker.pid, signal.SIGSTOP)  # so that it starts no other host
    os.kill(host, signal.SIGKILL)
    worker.kill()
    worker.wait(WAIT)
    assert project.query("SELECT ended FROM sqlery_engine_run") == [{"ended": ""}]
    assert project.kinds() == ["engine_crashed"]


# --- engine silent ---


def freeze(project, process) -> None:
    """Stop ``process``, but not while it holds the write lock of the SQLite file."""

    def stopped():
        process.send_signal(signal.SIGSTOP)
        db = sqlite3.connect(project.env["NATIVE_DB"], timeout=2, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ROLLBACK")
            return True
        except sqlite3.OperationalError:
            process.send_signal(signal.SIGCONT)
            return False
        finally:
            db.close()

    eventually(stopped)


def test_stopped_process_raises_the_silent_alarm_and_a_live_one_does_not(project):
    frozen, live = project.start(STAND_IN), project.start(STAND_IN)
    project.beating(frozen), project.beating(live)
    freeze(project, frozen)
    with sqlite3.connect(project.env["NATIVE_DB"], timeout=10) as db:
        db.execute("UPDATE sqlery_worker SET last_heartbeat = ?", (ago(minutes=5),))
        db.execute("UPDATE sqlery_engine_run SET started_at = ?", (ago(minutes=9),))
    db.close()
    live.send_signal(signal.SIGUSR1)
    eventually(
        lambda: project.row(
            "SELECT 1 FROM sqlery_worker WHERE pid = ? AND last_heartbeat > ?", live.pid, ago(minutes=1)
        )
    )
    assert project.kinds(looks=[0]) == []  # one look proves nothing: the database may be back just now
    report = project.report(looks=WATCHED)
    (alarm,) = report["alarms"]
    assert alarm["kind"] == "engine_silent"
    assert alarm["workers"] == [f"worker_{NODE}_{frozen.pid}"]
    assert "Its process exists" in alarm["message"]
    frozen.send_signal(signal.SIGCONT)
    frozen.send_signal(signal.SIGUSR1)
    eventually(lambda: project.kinds(looks=WATCHED) == [])


# --- queue stalled ---

PATIENT = {"WORKER_ALIVE_TIMEOUT": 100_000}  # the looks run ahead of the beats


def test_engine_that_claims_nothing_raises_the_stalled_alarm(project):
    worker = project.start(STALLED)
    project.beating(worker)
    ctl(project.env, "enqueue", job={"task_path": "native_tasks.mark", "kwargs": {"n": 1}})
    assert project.kinds(looks=[0, 50], config=PATIENT) == []
    (alarm,) = project.report(looks=[100, 200], config=PATIENT)["alarms"]
    assert alarm["kind"] == "queue_stalled" and alarm["details"]["queue"] == "default"
    assert alarm["workers"] == [f"worker_{NODE}_{worker.pid}"]


def test_delayed_job_beside_an_idle_worker_is_no_stall(project):
    worker = project.start(STALLED)
    project.beating(worker)
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    ctl(project.env, "schedule", job={"task_path": "native_tasks.mark", "kwargs": {"n": 1}}, at=later)
    assert project.kinds(looks=[100, 200], config=PATIENT) == []


# --- the switch back to Python ---


def test_the_tenth_crash_switches_and_a_reset_switches_back(project):
    with_old = [project.crash() for _ in range(9)]
    assert "engine_switched_off" not in project.kinds()
    # One of them is more than a day old: the next crash is the tenth, but not in 24 hours.
    with sqlite3.connect(project.env["NATIVE_DB"], timeout=10) as db:
        db.execute(
            "UPDATE sqlery_engine_run SET ended_at = ? WHERE id = ?",
            (ago(hours=24, minutes=1), with_old[0]["id"]),
        )
    db.close()
    assert project.crash()["ended"] == "crashed"
    assert "engine_switched_off" not in project.kinds()

    assert project.crash()["ended"] == "crashed"
    (alarm,) = project.report()["alarms"]
    assert alarm["kind"] == "engine_switched_off" and alarm["can_reset"]
    assert "10 crashes" in alarm["message"] and "sqlery engine reset" in alarm["advice"]

    worker = project.start()
    assert "switched off" in project.started(worker, "python")["reason"]
    project.beating(worker)  # it works
    assert project.kinds(looks=WATCHED) == ["engine_switched_off"]
    elsewhere = project.start(NODE_ID="another-node")
    project.started(elsewhere)

    assert project.report(reset="another-node")["nodes"] == []
    assert project.report(reset=NODE)["nodes"] == [NODE]
    assert project.crash()["ended"] == "crashed"  # native again, and counted from zero
    assert "engine_switched_off" not in project.kinds()


def test_two_crashes_at_the_same_moment_count_twice_and_a_new_engine_ends_the_switch(project):
    project.env["SQLERY_NATIVE_ENGINE_CRASH_LIMIT"] = "2"
    pair = [project.start(), project.start()]
    for worker in pair:
        project.started(worker)
    for worker in pair:
        worker.kill()
    for worker in pair:
        assert project.ended(worker)["ended"] == "crashed"
    (alarm,) = eventually(
        lambda: [a for a in project.report()["alarms"] if a["kind"] == "engine_switched_off"]
    )
    assert alarm["details"]["crashes"] == 2

    fixed = project.folder / "fixed_engine"
    fixed.write_text(Path(IDLE).read_text() + "# fixed\n")
    fixed.chmod(0o755)
    project.started(project.start(str(fixed)))
    report = project.report()
    assert report["alarms"] == []
    assert "engine_switched_off" in [alarm["kind"] for alarm in report["recent"]]


def test_pool_under_load_loses_no_job_in_either_switch(project):
    """One crash, with a limit of one: the daemon replaces the healthy workers while jobs run."""
    project.env["SQLERY_NATIVE_ENGINE_CRASH_LIMIT"] = "1"
    del project.env["NODE_ID"]  # the daemon knows its workers by the host name
    with open(project.folder / "log", "a") as log:
        daemon = subprocess.Popen(
            [sys.executable, str(PROJECT / "native_daemon.py")],
            env={**project.env, "SQLERY_ENGINE_BINARY": STAND_IN},
            stdout=log,
            stderr=log,
        )
    project.processes.append(daemon)

    def workers(engine: str) -> list[dict] | None:
        """The three workers, once all of them beat and run ``engine``."""
        shown = project.report()["workers"]
        ready = [w for w in shown if w["status"] != "dead"]
        return ready if len(ready) == 3 and {w["engine"] for w in ready} == {engine} else None

    def all_ran_once(jobs: int) -> bool:
        done = project.query("SELECT * FROM sqlery_job_history")
        assert [r for r in done if r["status"] != "success" or r["retry_count"]] == []
        if len(done) < jobs:
            return False
        assert len(done) == jobs
        events = Path(project.env["NATIVE_EVENTS"]).read_text().splitlines()
        assert sorted(events) == sorted(f"{e} {n}" for e in ("start", "mark") for n in range(jobs))
        return True

    first = eventually(lambda: workers("native"), 90)
    os.kill(first[0]["pid"], signal.SIGKILL)
    ctl(project.env, "enqueue_many", range=[0, 150])
    eventually(lambda: workers("python"), 180)
    eventually(lambda: all_ran_once(150), 90)
    report = project.report()
    assert [alarm["kind"] for alarm in report["alarms"]] == ["engine_switched_off"]

    assert len(project.report(reset=None)["nodes"]) == 1
    ctl(project.env, "enqueue_many", range=[150, 300])
    eventually(lambda: workers("native"), 180)
    eventually(lambda: all_ran_once(300), 90)

    daemon.terminate()  # a deployment
    daemon.wait(WAIT)
    eventually(lambda: not project.query("SELECT 1 FROM sqlery_engine_run WHERE ended_at IS NULL"))
    ends = project.query("SELECT ended FROM sqlery_engine_run WHERE engine = 'native'")
    assert sorted(row["ended"] for row in ends).count("stopped") == len(ends) - 1
    assert project.report()["alarms"] == []


def test_libsql_leaves_no_threads_in_the_process_that_becomes_the_engine(project):
    if project.mode != "django":
        pytest.skip("the standalone mode has no libSQL")
    pytest.importorskip("libsql")
    project.env["NATIVE_DATABASE"] = '{"ENGINE": "sqlery.django_sqlery.libsql_backend"}'
    worker = project.start(STAND_IN)
    record = project.started(worker)
    assert record["pid"] == worker.pid and record["process_start"]
    project.beating(worker)
    worker.terminate()
    assert worker.wait(WAIT) == 0
    assert "Alarm" not in project.log()


def test_native_worker_runs_on_a_database_without_the_migration(project):
    with sqlite3.connect(project.env["NATIVE_DB"], timeout=10) as db:
        db.execute("DROP TABLE sqlery_engine_run")
        db.execute("DROP TABLE sqlery_engine_alarm")
    db.close()
    worker = project.start(STAND_IN)
    project.beating(worker)
    ctl(project.env, "enqueue", job={"task_path": "native_tasks.mark", "kwargs": {"n": 1}})
    eventually(lambda: Path(project.env["NATIVE_EVENTS"]).exists())
    worker.terminate()
    assert worker.wait(WAIT) == 0
    assert "Worker engine: native" in project.log()
    # A standalone worker creates the tables that are missing when it starts.
    assert ("Run sqlery's migrations" in project.log()) == (project.mode == "django")


def test_no_engine_without_its_record(project):
    """The database is away when the launcher asks: the worker starts in Python."""
    code = (
        "from sqlery.core import worker_runner as w; w.setup_project()\n"
        "from sqlery.core import engine_watch; from sqlery.native import launch\n"
        "def away(*a): raise OSError('postgresql://user:hidden@host/db')\n"
        "engine_watch.may_start = away; launch.RECORD_SECONDS = 0\n"
        "print(launch.run_native_engine(['default'], configured_logging=False))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        env={**project.env, "SQLERY_ENGINE_BINARY": IDLE},
        capture_output=True,
        text=True,
        timeout=WAIT * 2,
    )
    assert "the database did not say whether the engine may run (OSError)" in out.stdout
    assert "hidden" not in out.stdout + out.stderr
