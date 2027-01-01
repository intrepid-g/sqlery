"""Which engine a worker process ends up with, and every reason to stay with Python."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from sqlery.native import launch, originals

from .rig import PROJECT, ctl, environment, eventually

FAKE = str(PROJECT / "native_fake_engine")
BOOTSTRAP = {"SQLERY_WORKER_BOOTSTRAP": "native_refuse:apply"}
PROTOCOL = Path(launch.__file__).parent / "PROTOCOL.md"
PG = {"ENGINE": "django.db.backends.postgresql", "NAME": "x"}


@pytest.fixture(scope="module", params=["standalone", "django"])
def project(request, tmp_path_factory):
    folder = tmp_path_factory.mktemp(request.param)
    ctl(environment(request.param, folder), "create")
    return request.param, folder


def run(project, *command, **extra) -> subprocess.CompletedProcess:
    mode, folder = project
    env = {**environment(mode, folder), "SQLERY_ENGINE_BINARY": FAKE, "SQLERY_DEBUG": "1", **extra}
    command = command or ("-m", "sqlery.native", "--strict")
    return subprocess.run(
        [sys.executable, *command], env=env, capture_output=True, text=True, timeout=60
    )


def refusal(project, **extra) -> str:
    done = run(project, **extra)
    assert done.returncode == 2, (done.stdout, done.stderr)
    assert "ENGINE" not in done.stdout
    lines = [line for line in done.stderr.splitlines() if "Worker engine: python" in line]
    assert len(lines) == 1, done.stderr
    return lines[0].split("cannot run here: ", 1)[1]


def test_native_engine_replaces_the_process(project):
    mode, folder = project
    env = {**environment(mode, folder), "SQLERY_ENGINE_BINARY": FAKE}
    process = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-m", "sqlery.core.worker_runner"],
        env={**env, "SQLERY_WORKER_ENGINE": "native", "SQLERY_WORKER_QUEUES": '["a", "b"]'},
        stdout=subprocess.PIPE,
        text=True,
    )
    out = process.communicate(timeout=60)[0].splitlines()
    assert out[0].startswith(f'ENGINE {process.pid} ["a", "b"] 1')
    argv = json.loads(out[1].removeprefix("HOST "))
    assert argv[0] == sys.executable and argv[-2:] == ["-m", "sqlery.native.host"]
    adopted, only_child = out[2].removeprefix("ADOPT ").split()[:2]
    assert int(adopted.split(",")[0]) > 2 and adopted.split(",")[1] == only_child
    assert process.returncode == 0


def test_default_engine_is_python(project):
    code = "from sqlery.core import worker_runner as w; w.setup_project()\n" + (
        "from sqlery.native import launch; print(launch.engine_name(),"
        " launch.run_native_engine(['default'], configured_logging=False))"
    )
    assert run(project, "-c", code).stdout.split() == ["python", "None"]
    unknown = run(project, "-c", code, SQLERY_WORKER_ENGINE="rust")
    assert unknown.stdout.split() == ["python", "None"]


def test_setting_selects_the_engine(tmp_path):
    ctl(environment("django", tmp_path), "create")
    chosen = json.dumps({"WORKER_ENGINE": "native"})
    command = ("-m", "sqlery.core.worker_runner")
    assert "ENGINE" in run(("django", tmp_path), *command, NATIVE_SETTINGS=chosen).stdout


def test_without_strict_the_python_worker_runs(project):
    mode, folder = project
    env = {**environment(mode, folder), "SQLERY_ENGINE_BINARY": "/nowhere", "SQLERY_DEBUG": "1"}
    with open(folder / "err", "w") as err:
        process = subprocess.Popen([sys.executable, "-m", "sqlery.native"], env=env, stderr=err)
    try:
        text = eventually(
            lambda: "starting (queues=" in (folder / "err").read_text()
            and (folder / "err").read_text()
        )
        assert text.count("cannot run here: there is no engine binary at /nowhere") == 1
    finally:
        process.terminate()
        process.wait(30)


# --- reasons -----------------------------------------------------------------------------


def test_no_binary(project):
    assert "no engine binary at /nowhere" in refusal(project, SQLERY_ENGINE_BINARY="/nowhere")


def test_binary_that_may_not_run(project, tmp_path):
    (tmp_path / "engine").touch()
    reason = refusal(project, SQLERY_ENGINE_BINARY=str(tmp_path / "engine"))
    assert "is not executable" in reason


def test_binary_that_does_not_start(project, tmp_path):
    (tmp_path / "engine").write_bytes(b"\x7fELF nonsense")
    (tmp_path / "engine").chmod(0o755)
    assert "cannot be started" in refusal(project, SQLERY_ENGINE_BINARY=str(tmp_path / "engine"))


COMMON = {
    "patch": "the project replaces sqlery.core.worker.WorkerProcess._heartbeat",
    "subclass": "the project replaces sqlery.core.worker.WorkerProcess",
    "function": "the project replaces sqlery.core.liveness.pid_exists",
    "wrapped_function": "the project replaces sqlery.core.claiming.expire_ttl_jobs",
    "constant": "the project replaces sqlery.core.worker.WorkerProcess.WAIT_TICK_MAX",
    "default_argument": "sqlery.core.db_resilience.reconnect_delay (its defaults or decorators)",
    "standard_library": "the project replaces time.sleep (by native_refuse._noop)",
    "many": " more",
    "thread": "a thread is running (metrics)",
    "foreign_thread": "a thread that Python does not know is running",
    "process": "the project has started a process (helper)",
    "signal_handler": "the project handles the signal SIGHUP",
    "timer": "a timer is running",
    "backend": "a custom backend",
    "backend_object": "Backend.claim_job on the backend object",
    "bad_setting": "setting WORKER_POLL_INTERVAL is str 'often'",
    "bad_limits": "setting TAG_CONCURRENCY_LIMITS",
    "bad_crash_cap": "checking the project failed (ValueError",
}
STANDALONE = {
    "model_listener": "after_update listener of QueuedJob",
    "engine_listener": "before_cursor_execute listener of the engine",
}
DJANGO = {
    "model_receiver": "a post_save receiver of QueuedJob, native_refuse._noop",
    "any_model_receiver": "a pre_delete receiver of",
    "connection_receiver": "a connection_created receiver, native_refuse._noop",
    "wrapper": "execute_wrapper",
    "column": "replaces sqlery.django_sqlery.models.QueuedJob (its table)",
}


@pytest.mark.parametrize("name", [*COMMON, *STANDALONE, *DJANGO])
def test_project_code(project, name):
    mode = project[0]
    own = {**COMMON, **(DJANGO if mode == "django" else STANDALONE)}
    if name not in own:
        pytest.skip(f"does not exist in {mode} mode")
    extra = {} if mode == "django" else BOOTSTRAP
    assert own[name] in refusal(project, NATIVE_REFUSE=name, **extra)


@pytest.mark.parametrize(
    ("database", "reason"),
    [
        ({"ENGINE": "django.db.backends.dummy"}, "database engine"),
        ({"NAME": ":memory:"}, "in memory"),
        ({"NAME": "file:x?mode=memory&cache=shared"}, "in memory"),
        ({"OPTIONS": {"cached_statements": 5}}, "database option cached_statements"),
        ({**PG, "OPTIONS": {"pool": True}}, "database option pool"),
        ({**PG, "OPTIONS": {"assume_role": "r"}}, "database option assume_role"),
        ({**PG, "OPTIONS": {"isolation_level": 4}}, "database option isolation_level"),
        ({**PG, "OPTIONS": {"server_side_binding": True}}, "option server_side_binding"),
        ({**PG, "OPTIONS": {"no_such_option": "x"}}, "libpq does not accept"),
        ({**PG, "OPTIONS": {"autocommit": 1.5}}, "connection option autocommit is a float"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_django_database(tmp_path, database, reason):
    assert reason in refusal(("django", tmp_path), NATIVE_DATABASE=json.dumps(database))


def test_listen_connects_as_the_orm_does(tmp_path):
    """#84: OPTIONS are in the DSN for LISTEN; what only Django and psycopg know is not."""
    options = {"sslmode": "disable", "application_name": "a b", "connect_timeout": 7}
    database = {**PG, "OPTIONS": {**options, "prepare_threshold": 3}}
    code = (
        "from sqlery.core import worker_runner as w; w.setup_project(create_schema=False)\n"
        "from sqlery.native import config; from psycopg.conninfo import conninfo_to_dict\n"
        "found = config._django_database(); import json\n"
        "print(json.dumps([conninfo_to_dict(found[k]) for k in ('conninfo', 'listen_conninfo')]))"
    )
    extra = {"NATIVE_SETTINGS": json.dumps({"SQLERY_PG_NOTIFY": True})}
    done = run(("django", tmp_path), "-c", code, NATIVE_DATABASE=json.dumps(database), **extra)
    ours, listen = json.loads(done.stdout)
    assert options.items() <= {**listen, "connect_timeout": int(listen["connect_timeout"])}.items()
    assert "prepare_threshold" not in listen
    assert {k: v for k, v in ours.items() if k != "client_encoding"} == {
        k: v for k, v in listen.items() if k != "client_encoding"
    }


def test_django_router(tmp_path):
    assert "a database router sends" in refusal(("django", tmp_path), NATIVE_ROUTER="1")


def test_a_password_is_never_logged(tmp_path):
    database = {**PG, "PASSWORD": "s3cret", "OPTIONS": {"no_such_option": "x"}}
    done = run(("django", tmp_path), NATIVE_DATABASE=json.dumps(database))
    assert done.returncode == 2 and "s3cret" not in done.stdout + done.stderr


def test_django_configured_in_code(tmp_path):
    code = (
        "from django.conf import settings; import django\n"
        "settings.configure(INSTALLED_APPS=['django.contrib.contenttypes',"
        " 'django.contrib.auth', 'sqlery.django_sqlery'],"
        " DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': 'x.db'}})\n"
        "django.setup()\n"
        "from sqlery.native import launch\n"
        "print(launch.run_native_engine(['default'], configured_logging=False))"
    )
    done = run(("standalone", tmp_path), "-c", code, SQLERY_WORKER_ENGINE="native")
    assert "without DJANGO_SETTINGS_MODULE" in done.stdout, done.stderr


IN_CODE = """
from sqlery.compat import initialize, set_config
initialize({url!r}, enable_daemon=False)
{more}
from sqlery.native import launch
print(launch.run_native_engine(['default'], configured_logging=False, max_jobs={jobs}))
"""


@pytest.mark.parametrize(
    ("more", "jobs", "reason"),
    [
        ("set_config('WORKER_POLL_INTERVAL', 1)", 0, "WORKER_POLL_INTERVAL is set in code"),
        ("set_config('POOL_SIZE', 9)", 0, "POOL_SIZE is set in code"),
        ("", 5, "max_jobs"),
        ("import os; del os.environ['SQLERY_DATABASE_URL']", 0, "the database URL is not given"),
    ],
    ids=["set_config", "pool size", "max_jobs", "no url"],
)
def test_standalone_configuration_in_code(tmp_path, more, jobs, reason):
    url = f"sqlite:///{tmp_path}/jobs.db"
    code = IN_CODE.format(url=url, more=more, jobs=jobs)
    done = run(("standalone", tmp_path), "-c", code, SQLERY_WORKER_ENGINE="native")
    assert reason in done.stdout, done.stderr


def test_standalone_drivers(tmp_path):
    done = refusal(("standalone", tmp_path), SQLERY_DATABASE_URL="sqlite://")
    assert "in memory" in done


def test_every_replacement_is_noticed(project):
    """Each function, method, class, constant and import of the reproduced modules in turn."""
    done = run(project, str(PROJECT / "native_patches.py"))
    assert done.returncode == 0, done.stderr
    tried, missed, unclassified, left = json.loads(done.stdout.rsplit("=>", 1)[1])
    assert tried > 2000
    assert missed == [] and unclassified == [] and left == []


def test_every_module_beside_a_worker_is_classified(project):
    """A new module of sqlery is either reproduced by the engine or called by it."""
    known = {*originals.REPRODUCED["django"], *originals.REPRODUCED["standalone"]}
    assert not known & set(originals.CALLED)
    done = run(project, str(PROJECT / "native_modules.py"))
    assert done.returncode == 0, done.stderr
    loaded, later = json.loads(done.stdout.rsplit("=>", 1)[1])
    for modules in (loaded, later):
        new = set(modules) - known - set(originals.CALLED)
        assert [m for m in sorted(new) if not m.startswith("sqlery.native")] == []


def test_the_manifest_is_current(tmp_path, monkeypatch):
    """After a change of a constant: python -m sqlery.native.originals, and change the engine."""
    committed = originals.MANIFEST.read_text()
    monkeypatch.setattr(originals, "MANIFEST", tmp_path / "originals.json")
    originals.write()
    assert (tmp_path / "originals.json").read_text() == committed


@pytest.mark.skipif(not os.environ.get("SQLERY_TEST_PG_URL"), reason="needs PostgreSQL")
@pytest.mark.parametrize("keep", [True, False])
def test_connection_kept_across_forks(tmp_path, keep):
    """Refused only when the project has a session that today's worker would keep."""
    url = urlsplit(os.environ["SQLERY_TEST_PG_URL"])
    database = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": url.path.lstrip("/"),
        "USER": url.username,
        "PASSWORD": url.password or "",
        "HOST": url.hostname,
        "PORT": url.port or "",
    }
    extra = {
        "NATIVE_DATABASE": json.dumps(database),
        "NATIVE_SETTINGS": json.dumps({"KEEP_PG_CONNECTION_ACROSS_FORK": keep}),
    }
    project = ("django", tmp_path)
    assert "ENGINE" in run(project, **extra).stdout
    if keep:
        reason = refusal(project, NATIVE_REFUSE="session", **extra)
        assert "KEEP_PG_CONNECTION_ACROSS_FORK is on and the project has opened" in reason
    else:
        assert "ENGINE" in run(project, NATIVE_REFUSE="session", **extra).stdout


# --- start points ------------------------------------------------------------------------


def test_worker_command(tmp_path):
    ctl(environment("standalone", tmp_path), "create")
    url = f"sqlite:///{tmp_path}/jobs.db"
    code = "from sqlery.fastapi_sqlery.cli import worker_main; worker_main()"
    arguments = ("-q", "a,b", "--pool", "fork", "--database-url", url)
    project = ("standalone", tmp_path)
    out = run(project, "-c", code, *arguments, SQLERY_WORKER_ENGINE="native").stdout
    line = next(line for line in out.splitlines() if line.startswith("ENGINE"))
    assert re.fullmatch(rf'ENGINE \d+ \["a", "b"\] 0 fork {re.escape(url)}', line)


def test_persistent_subprocess_worker(tmp_path):
    ctl(environment("standalone", tmp_path), "create")
    code = (
        "from sqlery.fastapi_sqlery.subprocess_executor import spawn_subprocess_worker as s\n"
        f"s('sqlite:///{tmp_path}/jobs.db', ['q'], one_shot=False)"
    )
    run(("standalone", tmp_path), "-c", code, SQLERY_WORKER_ENGINE="native")
    events = tmp_path / "events"
    assert '["q"]' in eventually(lambda: events.exists() and events.read_text())


@pytest.mark.parametrize("method", ["fork", "spawn"])
def test_workers_of_the_daemon(project, method):
    """The pool sees the engine under the PID it started."""
    log = project[1] / f"{method}.out"
    code = (
        "import os, time\n"
        "from sqlery.core import worker_runner, worker_pool; worker_runner.setup_project()\n"
        "from sqlery.compat import get_backend\n"
        "from pathlib import Path\n"
        f"os.makedirs({str(log)!r})\n"
        "pool = worker_pool.WorkerPoolManager(1, ['default'], get_backend())\n"
        f"pool._get_log_dir = lambda: Path({str(log)!r})\n"
        "print('PID', pool.spawn_worker().pid); end = time.time() + 45\n"
        "while pool._child_processes and time.time() < end:\n"
        "    time.sleep(0.2); pool.reap_children()\n"
        "print('LEFT', len(pool._child_processes))"
    )
    extra = {"SQLERY_WORKER_ENGINE": "native", "SQLERY_WORKER_START_METHOD": method}
    done = run(project, "-c", code, **extra)
    pid = re.search(r"PID (\d+)", done.stdout).group(1)
    text = "".join(path.read_text() for path in log.iterdir())
    assert f"ENGINE {pid} " in text, (done, text)
    assert "LEFT 0" in done.stdout


def test_worker_started_in_code_says_so(tmp_path):
    ctl(environment("standalone", tmp_path), "create")
    code = (
        "import logging, os, signal; logging.basicConfig(level='INFO')\n"
        "from sqlery import Worker; from sqlery.compat import initialize\n"
        "initialize(os.environ['SQLERY_DATABASE_URL'])\n"
        "signal.alarm(20)\nworker = Worker(queues=['default'])\n"
        "worker.shutdown_requested = True\nworker.run()"
    )
    done = run(("standalone", tmp_path), "-c", code, SQLERY_WORKER_ENGINE="native")
    assert done.stderr.count("Worker engine: python") == 1, done.stderr
    assert "Worker engine" not in run(("standalone", tmp_path), "-c", code).stderr


# --- the settings table ------------------------------------------------------------------


def test_the_protocol_lists_every_setting(tmp_path):
    table = PROTOCOL.read_text().split("`settings`. The value is", 1)[1].split("## 7.", 1)[0]
    listed = re.findall(r"^\| `(\w+)` \|", table, re.M)
    code = (
        "from sqlery.core import worker_runner as w; w.setup_project(create_schema=False)\n"
        "from sqlery.native import config; import json\n"
        "print(json.dumps(config.build(['default'])))"
    )
    for mode in ("standalone", "django"):
        done = run((mode, tmp_path), "-c", code)
        frame = json.loads(done.stdout)
        assert list(frame["settings"]) == listed
        example = json.loads((Path(__file__).parent / "frames" / "config.json").read_text())
        assert set(frame) == set(example["body"])
        assert set(frame["settings"]) == set(example["body"]["settings"])
        assert set(frame["database"]) == set(example["body"]["database"])
        assert set(frame["times"]) == set(example["body"]["times"])
    assert not (tmp_path / "jobs.db").exists()  # reading the configuration opens no database


def test_host_variables_are_named_once():
    text = PROTOCOL.read_text()
    for name in (launch.HOST_ENV, launch.HOST_ARGV_ENV, launch.SYS_PATH_ENV, launch.LOGGING_ENV):
        assert name in text
    assert os.path.basename(launch.PACKAGED_BINARY) == "sqlery-engine"


def test_a_path_in_the_manifest_reads_the_same_on_every_python():
    """Python 3.13 calls the class pathlib._local.PosixPath, 3.14 pathlib.PosixPath."""
    from sqlery.native import originals

    assert list(originals.of_module("sqlery.sql")) == []
