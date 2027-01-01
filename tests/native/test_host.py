"""The Python host and its children, driven frame by frame over the real protocol."""

import json
import os
import shutil
import signal
import time
from pathlib import Path

import pytest

from sqlery.native import wire

from .rig import Rig, alive, ctl, environment, eventually


def refuse(name: str) -> dict:
    return {"NATIVE_REFUSE": name, "SQLERY_WORKER_BOOTSTRAP": "native_refuse:apply"}


DONE = {"exit": 0, "recycle": False, "peak_kib": None}


@pytest.fixture(scope="module", params=["standalone", "django"])
def template(request, tmp_path_factory):
    folder = tmp_path_factory.mktemp(request.param)
    ctl(environment(request.param, folder), "create")
    return request.param, folder


@pytest.fixture
def start(template, tmp_path):
    """Starts hosts on a fresh copy of the database."""
    mode, folder = template
    shutil.copytree(folder, tmp_path, dirs_exist_ok=True)
    rigs = []

    def start(opened: bool = True, logging: bool = False, **extra) -> Rig:
        rig = Rig(environment(mode, tmp_path, **extra), logging)
        rig.mode, rig.folder = mode, tmp_path
        rigs.append(rig)
        if opened:
            rig.open()
        return rig

    yield start
    for rig in rigs:
        rig.close()


@pytest.fixture
def rig(start):
    return start()


# --- start and end -----------------------------------------------------------------------


def test_opening(rig):
    assert rig.hello["protocol"] == [1, 0]
    assert rig.hello["pid"] == rig.process.pid
    assert rig.config["mode"] == rig.mode
    assert rig.config["database"]["path"] == rig.env["NATIVE_DB"]
    assert rig.config["settings"]["QUEUES"] == ["default"]
    rig.die()
    assert rig.process.wait(10) == 0


def test_another_major_version_ends_the_host(start):
    rig = start(opened=False)
    rig.expect(wire.HELLO)
    rig.send(wire.WELCOME, {"protocol": [2, 0], "pid": 1})
    assert rig.receive() is None
    assert rig.process.wait(10) == 3


def test_refusal(start):
    rig = start(opened=False, **refuse("patch"))
    rig.expect(wire.HELLO)
    rig.send(wire.WELCOME, {"protocol": [1, 0], "pid": 1})
    assert (
        "replaces sqlery.core.worker.WorkerProcess._heartbeat" in rig.expect(wire.REFUSE)["reason"]
    )
    assert rig.process.wait(10) == 3


@pytest.mark.parametrize(
    "given, expected",
    [
        ({}, ("prefork", None, None, 100)),
        (
            {
                "SQLERY_WORKER_POOL": " Fork ",
                "SQLERY_WORKER_MAX_TASKS_PER_CHILD": "7",
                "SQLERY_WORKER_MAX_MEMORY_PER_CHILD": "1000",
                "SQLERY_WORKER_DB_REUSE_MAX": "0",
            },
            ("fork", 7, 1000, None),
        ),
        ({"SQLERY_WORKER_MAX_TASKS_PER_CHILD": "7"}, ("prefork", 7, None, 7)),
        (
            {
                "SQLERY_WORKER_POOL": "threads",
                "SQLERY_WORKER_MAX_TASKS_PER_CHILD": "often",
                "SQLERY_WORKER_MAX_MEMORY_PER_CHILD": "-1",
                "SQLERY_WORKER_DB_REUSE_MAX": "x",
            },
            ("prefork", None, None, 100),
        ),
    ],
)
def test_pool_options(start, given, expected):
    """CONF-3: from the environment, and a value that cannot be used falls back."""
    settings = start(**given).config["settings"]
    names = ("POOL", "MAX_TASKS_PER_CHILD", "MAX_MEMORY_PER_CHILD", "DB_REUSE_MAX")
    assert tuple(settings[f"WORKER_{name}"] for name in names) == expected


def test_an_invalid_frame_ends_the_host(rig):
    rig.socket.sendall(b"\0\0\0\2\x63{}")
    assert rig.receive() is None
    assert rig.process.wait(10) == 1


def test_the_host_ignores_the_terminal(rig):
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1):
        rig.process.send_signal(signum)
    rig.send(wire.POLICY, {"id": 1, "task_path": "native_tasks.add"})
    assert rig.expect(wire.POLICY_IS)["max_crash_requeues"] == 3


# --- jobs --------------------------------------------------------------------------------


def run(rig: Rig, child, job: dict) -> dict:
    """Run a job up to its outcome."""
    child.send(wire.JOB, job)
    kind, body = child.receive()
    assert kind == wire.OUTCOME
    return body


def test_prefork_child_runs_several_jobs(rig):
    child = rig.spawn()
    for number in range(2):
        job = rig.claim("add", {"a": number, "b": 1}, on_success_path="native_tasks.on_success")
        outcome = run(rig, child, job)
        assert (outcome["ok"], outcome["output"]) == (True, str(number + 1))
        child.send(wire.STORED, {"result": "stored", "row": rig.store(job, outcome)})
        assert child.receive() == (wire.DONE, DONE)
    assert rig.events() == ["add", "on_success success 1", "add", "on_success success 2"]
    child.close()
    exited = rig.expect(wire.EXITED)
    assert exited == {"pid": child.pid, "status": 0, "code": 0}


def test_fork_child_runs_one_job(rig):
    child = rig.spawn("fork")
    job = rig.claim("add", {"a": 1, "b": 1})
    outcome = run(rig, child, job)
    child.send(wire.STORED, {"result": "stored", "row": rig.store(job, outcome)})
    assert child.receive() == (wire.DONE, {**DONE, "recycle": True})
    assert rig.expect(wire.EXITED)["code"] == 0


def test_failure_and_retry(rig):
    child = rig.spawn()
    job = rig.claim("boom", max_retries=2, on_failure_path="native_tasks.on_failure")
    outcome = run(rig, child, job)
    assert (outcome["error"], outcome["will_retry"], outcome["delay"]) == ("no luck", True, 1.0)
    assert outcome["traceback"].endswith("ValueError: no luck\n")
    child.send(wire.STORED, {"result": "stored", "row": rig.store(job, outcome)})
    kind, body = child.receive()
    assert kind == wire.RETRY and body["delay"] == pytest.approx(1.0, abs=0.2)
    created = "2026-01-01T00:00:00.000000+00:00"
    child.send(wire.STORED, {"result": "stored", "retry_id": 5, "created_at": created})
    assert child.receive() == (wire.DONE, {**DONE, "exit": 1})
    assert rig.events() == ["boom", "on_failure failed no luck", "task_retry 1"]


def test_an_existing_retry_sends_no_signal(rig):
    child = rig.spawn()
    job = rig.claim("boom", max_retries=2)
    outcome = run(rig, child, job)
    child.send(wire.STORED, {"result": "stored", "row": rig.store(job, outcome)})
    assert child.receive()[0] == wire.RETRY
    created = "2026-01-01T00:00:00.000000+00:00"
    answer = {"result": "stored", "retry_id": 5, "created_at": created, "existed": True}
    child.send(wire.STORED, answer)
    assert child.receive()[0] == wire.DONE
    assert rig.events() == ["boom"]


def test_stored_without_callbacks(rig):
    child = rig.spawn()
    for task, code in (("add", 0), ("boom", 1)):
        kwargs = {"a": 1, "b": 1} if task == "add" else {}
        paths = {f"on_{end}_path": f"native_tasks.on_{end}" for end in ("success", "failure")}
        job = rig.claim(task, kwargs, max_retries=1, **paths)
        outcome = run(rig, child, job)
        row = rig.store(job, outcome)
        child.send(wire.STORED, {"result": "stored", "row": row, "callbacks": False})
        assert child.receive() == (wire.DONE, {**DONE, "exit": code})
    assert rig.events() == ["add", "boom"]


def test_fenced(rig):
    child = rig.spawn()
    job = rig.claim("add", {"a": 1, "b": 1}, on_success_path="native_tasks.on_success")
    run(rig, child, job)
    child.send(wire.STORED, {"result": "fenced", "error": "superseded"})
    assert child.receive() == (wire.DONE, DONE)
    assert rig.events() == ["add"]


def test_rejected_output_becomes_a_failure(rig):
    child = rig.spawn()
    run(rig, child, rig.claim("add", {"a": 1, "b": 1}))
    cause = {"type": "psycopg.DataError", "text": "no NUL"}
    refusal = {"result": "rejected", "error_type": "django.db.utils.DataError", "error": "no NUL"}
    child.send(wire.STORED, {**refusal, "cause": cause})
    kind, body = child.receive()
    assert kind == wire.OUTCOME and not body["ok"] and body["error"] == "no NUL"
    assert "django.db.utils.DataError: no NUL" in body["traceback"]
    assert "psycopg.DataError: no NUL" in body["traceback"]
    assert body["traceback"].count("Traceback (most recent call last):") == 2
    child.send(wire.STORED, refusal)  # nor can the failure be stored
    assert child.receive() == (wire.DONE, {**DONE, "exit": 1})


def test_a_refusal_by_the_projects_own_driver_reads_as_the_orms(rig):
    """The class is this driver's (SQLite), so Django or SQLAlchemy wraps it as in Python."""
    child = rig.spawn()
    run(rig, child, rig.claim("add", {"a": 1, "b": 1}))
    cause = {"type": "sqlite3.DataError", "text": "string or blob too big"}
    child.send(wire.STORED, {"result": "rejected", "error": "the parent's", "cause": cause})
    kind, body = child.receive()
    assert kind == wire.OUTCOME and not body["ok"]
    if rig.mode == "django":
        assert body["error"] == "string or blob too big"
        assert "django.db.utils.DataError: string or blob too big" in body["traceback"]
    else:
        assert body["error"].startswith("(sqlite3.DataError) string or blob too big")
        assert "sqlalchemy.exc.DataError: (sqlite3.DataError)" in body["traceback"]
    assert "\nsqlite3.DataError: string or blob too big" in body["traceback"]


def test_a_result_that_no_database_takes_is_sent_as_json(rig):
    """#85: nothing is lost. Before, a lone surrogate failed the job."""
    outcome = run(rig, rig.spawn(), rig.claim("surrogate"))
    assert outcome["ok"] and outcome["output"] == '"a\\ud800b"'


def test_an_error_text_that_no_database_takes_is_sent_as_it_is_stored(rig):
    """#83: the retry and the error survive; only the characters are replaced."""
    outcome = run(rig, rig.spawn(), rig.claim("unstorable_error", max_retries=1))
    assert outcome["error"] == "nul \ufffd and half ? a character"
    assert "ValueError: nul \ufffd and half ? a character" in outcome["traceback"]
    assert outcome["will_retry"]


def test_a_coroutine_has_run_before_its_outcome(rig):
    outcome = run(rig, rig.spawn(), rig.claim("later"))
    assert outcome["ok"] and outcome["output"] == "ran"


def test_exit_with_0_in_the_body_is_not_reported(rig):
    """#78: the parent sees an exit with 0 and no ``done``."""
    child = rig.spawn()
    child.send(wire.JOB, rig.claim("leave_with_0"))
    assert child.receive() is None
    assert rig.expect(wire.EXITED)["code"] == 0


@pytest.mark.parametrize("template", ["django"], indirect=True)
@pytest.mark.parametrize("zone", ["America/New_York", "Asia/Kolkata", "UTC", None])
def test_times_are_those_of_the_models(start, zone):
    """#88: aware also with USE_TZ=False, and equal down to the kind of time zone."""
    rig = start(**({"NATIVE_LOCAL_TIME": zone} if zone else {}))
    assert rig.config["times"]["kind"] == ("naive" if zone else "aware")
    outcome = run(rig, rig.spawn(), rig.claim("moments"))
    ours, theirs = json.loads(outcome["output"])
    assert ours == theirs


def test_system_exit_ends_the_child_without_an_outcome(rig):
    child = rig.spawn()
    child.send(wire.JOB, rig.claim("leave"))
    assert child.receive() is None
    assert rig.expect(wire.EXITED)["code"] == 1


def test_large_output_waits_for_a_slow_parent(rig):
    child = rig.spawn()
    child.send(wire.JOB, rig.claim("big", {"size": 3_000_000}))
    time.sleep(1)  # the pipe is full by now
    kind, body = child.receive()
    assert kind == wire.OUTCOME and body["output"] == "é" * 3_000_000


def test_large_arguments(rig):
    child = rig.spawn()
    job = rig.claim("add", {"a": "x" * 2_000_000, "b": "y"})
    assert run(rig, child, job)["output"] == "x" * 2_000_000 + "y"


def test_kill_reaches_the_group_and_only_known_children(rig):
    child = rig.spawn()
    child.send(wire.JOB, rig.claim("wait_for", {"path": "/nonexistent/never"}))
    eventually(rig.events)
    assert os.getpgid(child.pid) == child.pid
    rig.send(wire.KILL, {"pid": os.getpid(), "signal": signal.SIGKILL})  # not a child
    rig.send(wire.KILL, {"pid": child.pid, "signal": signal.SIGTERM})
    assert rig.expect(wire.EXITED) == {"pid": child.pid, "status": signal.SIGTERM, "code": 1}


# --- questions and logs ------------------------------------------------------------------


def test_policy_of_an_unknown_task(rig):
    rig.send(wire.POLICY, {"id": 9, "task_path": "no.such.task"})
    assert rig.expect(wire.POLICY_IS) == {
        "id": 9,
        "acks_late": False,
        "reject_on_worker_lost": False,
        "max_crash_requeues": 3,
        "may_retry": True,
        "backoff_max": None,
        "jitter": False,
    }


def test_call_that_fails_reports_the_error(start):
    rig = start(SQLERY_PARTITION_ARCHIVE_HOOK="native_tasks.add")
    rig.send(wire.CALL, {"id": 4, "name": "nonsense"})
    assert "unknown call" in rig.expect(wire.RETURNED)["error"]
    rig.send(wire.CALL, {"id": 5, "name": "archive", "partition": "p"})
    answer = rig.expect(wire.RETURNED)
    assert answer["id"] == 5 and answer["error"]


def test_log_records_keep_logger_level_and_process(start):
    rig = start(logging=True)
    record = {"logger": "sqlery.core.worker", "time": 1772357400.125}
    rig.send(wire.LOG, {**record, "level": 10, "message": "too low"})
    rig.send(wire.LOG, {**record, "level": 30, "message": "100% {seen}", "exc": "Trace\nback"})
    folder = rig.folder / "tmp" if rig.mode == "django" else Path("/tmp/sqlery")
    path = folder / f"sqlery_worker_{os.getpid()}.log"
    try:
        text = eventually(lambda: path.exists() and "seen" in path.read_text() and path.read_text())
        assert "[WARNING] sqlery.core.worker: 100% {seen}\nTrace\nback\n" in text
        assert "too low" not in text
    finally:
        path.unlink(missing_ok=True)


# --- descriptors -------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["prefork", "fork"])
def test_user_code_sees_no_descriptor_of_the_engine(rig, kind):
    rig.spawn()  # a second child, whose pipes must not appear in the first
    child = rig.spawn(kind)
    outcome = run(rig, child, rig.claim("descriptors"))
    assert outcome["ok"], outcome
    seen = json.loads(outcome["output"])
    own = [what for fd, what in seen["own"].items() if int(fd) > 2]
    assert sum(what.startswith("pipe:") for what in own) == 2, own  # its own two
    assert not [what for what in own if what.startswith("socket:")]
    program = [what for fd, what in seen["program"].items() if int(fd) > 2]
    assert not [what for what in program if what.startswith(("pipe:", "socket:"))], program


def test_user_code_sees_no_engine_variables(rig):
    assert run(rig, rig.spawn(), rig.claim("environment"))["output"] == "{}"


def test_stdout_is_the_users(rig):
    child = rig.spawn()
    job = rig.claim("noise")
    outcome = run(rig, child, job)
    child.send(wire.STORED, {"result": "stored", "row": rig.store(job, outcome)})
    assert child.receive()[0] == wire.DONE
    rig.die()
    rig.process.wait(10)
    eventually(lambda: not alive(child.pid))
    assert rig.process.stdout.read() == b"to stdout\nraw stdout\n"


def test_descriptors_closed_by_the_job(rig):
    """The child then works alone, and never writes into the job's own files."""
    child = rig.spawn()
    path = rig.folder / "mine"
    child.send(wire.JOB, rig.claim("close_pipes", {"path": str(path)}))
    assert child.receive() is None
    assert rig.expect(wire.EXITED)["code"] == 0
    assert rig.jobs() == [("success", 0, "closed", "")]
    assert path.read_bytes() == b""


# --- the parent ends ---------------------------------------------------------------------


def finished(rig: Rig, child) -> None:
    eventually(lambda: not alive(child.pid))


def test_parent_ends_while_the_child_is_idle(rig):
    child = rig.spawn()
    rig.die()
    finished(rig, child)
    assert rig.process.wait(10) == 0


@pytest.mark.parametrize("kind", ["prefork", "fork"])
def test_parent_ends_during_the_body(rig, kind):
    child = rig.spawn(kind)
    go = rig.folder / "go"
    paths = {"on_success_path": "native_tasks.on_success"}
    child.send(wire.JOB, rig.claim("wait_for", {"path": str(go)}, **paths))
    eventually(rig.events)
    rig.die()
    assert rig.process.wait(10) == 0  # the host does not wait for the child
    assert alive(child.pid)
    go.touch()
    finished(rig, child)
    assert rig.jobs() == [("success", 0, "done", "")]
    assert rig.events() == ["waiting", "on_success success done"]


def test_parent_ends_during_a_body_that_fails(rig):
    child = rig.spawn()
    go = rig.folder / "go"
    fields = {"max_retries": 1, "on_failure_path": "native_tasks.on_failure"}
    child.send(wire.JOB, rig.claim("wait_for", {"path": str(go), "then": "fail"}, **fields))
    eventually(rig.events)
    rig.die()
    go.touch()
    finished(rig, child)
    first, retry = rig.jobs()
    assert first == ("archived", 0, "", "no luck") and retry[:2] == ("queued", 1)
    assert rig.events() == ["waiting", "on_failure failed no luck", "task_retry 1"]


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("task", ["add", "boom"])
def test_parent_ends_before_it_answers_an_outcome(rig, task, committed):
    child = rig.spawn()
    ok = task == "add"
    paths = {f"on_{end}_path": f"native_tasks.on_{end}" for end in ("success", "failure")}
    job = rig.claim(task, {"a": 1, "b": 1} if ok else {}, max_retries=1, **paths)
    outcome = run(rig, child, job)
    if committed:
        rig.store(job, outcome)
    rig.die()
    finished(rig, child)
    if ok:
        assert rig.jobs() == [("success", 0, "2", "")]
        assert rig.events() == ["add", "on_success success 2"]
    else:
        assert [row[:2] for row in rig.jobs()] == [("archived", 0), ("queued", 1)]
        assert rig.events() == ["boom", "on_failure failed no luck", "task_retry 1"]


def test_another_failure_of_the_attempt_is_not_ours(rig):
    """The parent gave up on the job (safety net, revoke) and ended."""
    child = rig.spawn()
    job = rig.claim("boom", max_retries=1, on_failure_path="native_tasks.on_failure")
    run(rig, child, job)
    rig.store(job, {"ok": False, "error": "revoked", "will_retry": False})
    rig.die()
    finished(rig, child)
    assert rig.jobs() == [("failed", 0, "", "revoked")]
    assert rig.events() == ["boom"]


@pytest.mark.parametrize("created", [False, True])
def test_parent_ends_before_it_answers_a_retry(rig, created):
    child = rig.spawn()
    job = rig.claim("boom", max_retries=1)
    outcome = run(rig, child, job)
    row = rig.store(job, outcome, retry=created)
    row = {**row, "status": "failed", "termination_reason": "retry_pending"}
    child.send(wire.STORED, {"result": "stored", "row": row})
    assert child.receive()[0] == wire.RETRY
    rig.die()
    finished(rig, child)
    assert [row[:2] for row in rig.jobs()] == [("archived", 0), ("queued", 1)]
    assert rig.events() == (["boom"] if created else ["boom", "task_retry 1"])


@pytest.mark.parametrize(
    "answer",
    [b"\0\0\0\2\x63{}", b"\xff\xff\xff\xff\x22", b"\0\0\0\2\x20{}", b"\0\0\0\x50\x22{"],
    ids=["unknown type", "oversized", "wrong frame", "cut off"],
)
def test_a_parent_that_breaks_the_protocol_counts_as_gone(rig, answer):
    child = rig.spawn()
    run(rig, child, rig.claim("add", {"a": 1, "b": 1}))
    child.send_raw(answer)
    os.close(child.write_fd)  # for the frame that never ends
    finished(rig, child)
    child.write_fd = os.open(os.devnull, os.O_WRONLY)
    assert rig.jobs() == [("success", 0, "2", "")]


# --- the host ends -----------------------------------------------------------------------


def test_host_ends_while_a_job_runs(rig):
    child = rig.spawn()
    go = rig.folder / "go"
    job = rig.claim("wait_for", {"path": str(go)})
    child.send(wire.JOB, job)
    eventually(rig.events)
    rig.process.kill()
    assert rig.receive() is None
    go.touch()
    kind, outcome = child.receive()
    assert kind == wire.OUTCOME and outcome["output"] == "done"
    child.send(wire.STORED, {"result": "stored", "row": rig.store(job, outcome)})
    assert child.receive() == (wire.DONE, DONE)
    child.close()
    finished(rig, child)


def test_a_second_host_serves_the_same_parent(start):
    first = start()
    first.process.kill()
    assert first.receive() is None
    second = start()
    assert second.config == first.config
    second.spawn()
