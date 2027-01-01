"""Runs one scenario against one engine, and compares the outcomes of two runs."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .databases import Database, Factory, base_env
from .proxy import LostAnswer
from .snapshot import ZONE, Names, as_time, diff, take

REFERENCE = [sys.executable, "-m", "parity_worker"]

# Fast, deterministic settings; everything not listed keeps sqlery's default.
BASE_CONFIG: dict[str, Any] = {
    "TRIGGER_MODE": "disabled",
    "WORKER_POLL_INTERVAL": 1,
    "WORKER_HEARTBEAT_INTERVAL": 1,
    "WORKER_ALIVE_TIMEOUT": 20,
    "REVOKE_POLL_INTERVAL": 0.5,
    "RETRY_RECOVERY_INTERVAL": 1,
    "RETRY_JITTER": False,
}


class ScenarioFailed(AssertionError):
    """The engine under test did not get where the scenario needs it to be."""


@dataclass
class Engine:
    name: str
    command: list[str]
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class Scenario:
    id: str
    func: Callable[[Run], None]
    covers: tuple[str, ...]
    config: dict[str, Any]
    modes: tuple[str, ...]
    kinds: tuple[str, ...]
    multi: bool  # more than one worker: also run with mixed engines
    slow: bool
    exclusive: bool  # disturbs the database server: runs alone
    unordered: bool  # which worker runs which job is not determined
    time_tol: float
    delay_tol: float


SCENARIOS: dict[str, Scenario] = {}


def scenario(
    *covers: str,
    config: dict | None = None,
    modes=("django", "standalone"),
    kinds=("pg", "sqlite", "libsql"),
    multi=False,
    slow=False,
    exclusive=False,
    unordered=False,
    time_tol: float | None = None,
    delay_tol: float = 0.75,
):
    """Register a scenario. ``covers`` are the ids of the inventory items it exercises.

    ``time_tol`` is the allowed difference of a measured duration in seconds (default 2.5; 6 with
    several workers, where a job may wait for another worker to start). ``delay_tol`` is the one of
    a computed delay (retry back-off, delayed enqueue). Scenarios about timing also note or check
    tighter bounds of their own.
    """
    if time_tol is None:
        time_tol = 6 if multi else 2.5

    def register(func):
        assert func.__name__ not in SCENARIOS, func.__name__
        SCENARIOS[func.__name__] = Scenario(
            func.__name__, func, covers, config or {}, tuple(modes), tuple(kinds),
            multi, slow, exclusive, unordered, time_tol, delay_tol,
        )  # fmt: skip
        return func

    return register


@dataclass
class Outcome:
    """Everything observed in one run, normalized; two outcomes are compared field by field."""

    tables: dict[str, list[dict]] = field(default_factory=dict)
    notes: dict[str, Any] = field(default_factory=dict)
    violations: list[str] = field(default_factory=list)
    error: str | None = None
    seconds: float = 0.0
    times: list[str] = field(default_factory=list)  # one line per attempt, not compared
    workdir: Path | None = None

    def compare(self, other: Outcome) -> list[str]:
        out = [f"candidate failed: {other.error}"] if other.error else []
        out += [f"candidate violation: {v}" for v in other.violations]
        if not other.error:
            out += diff(self.tables, other.tables, "db")
            out += diff(self.notes, other.notes, "seen")
        return out


class Worker:
    def __init__(self, run: Run, label: str, engine: Engine, proc: subprocess.Popen, stderr: Path):
        self.run, self.label, self.engine, self.proc, self.stderr = run, label, engine, proc, stderr
        self.pid = proc.pid

    def send(self, sig: int) -> None:
        self.proc.send_signal(sig)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def wait_exit(self, timeout: float = 20) -> int:
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            raise ScenarioFailed(f"{self.label} did not exit within {timeout}s") from None

    def stop(self, sig: int = signal.SIGTERM, timeout: float = 20) -> None:
        """Ask the worker to stop and record how it ended."""
        self.send(sig)
        self.ended(timeout)

    def ended(self, timeout: float = 20) -> None:
        self.run.note(f"exit {self.label}", self.wait_exit(timeout))

    def kill(self) -> None:
        """kill -9 of the parent process only."""
        self.send(signal.SIGKILL)
        self.proc.wait()


class Run:
    """One scenario on one database with one assignment of engines to workers."""

    def __init__(
        self,
        spec: Scenario,
        mode: str,
        kind: str,
        engines: list[Engine],
        factory: Factory,
        workdir: Path,
        restart_command: str | None = None,
    ):
        self.spec, self.mode, self.kind, self.engines = spec, mode, kind, engines
        self.factory, self.workdir, self.restart_command = factory, workdir, restart_command
        self.outcome = Outcome()
        self.jobs: dict[str, int] = {}
        self.tasks: dict[int, str] = {}
        self.workers: list[Worker] = []
        self.db: Database = None  # type: ignore[assignment]
        self._ctl: subprocess.Popen | None = None
        self._ctl_lock = threading.Lock()
        self._snapshot = True
        self._split = True
        self.away: list[tuple[float, float]] = []  # from when to when the server was restarted

    # --- life cycle --------------------------------------------------------------------------

    def execute(self) -> Outcome:
        begin = time.monotonic()
        self.started = time.time()
        self.workdir.mkdir(parents=True)
        try:
            self.db = self.factory.fresh(self.mode, self.kind, self.workdir)
            self.configure()
            self.spec.func(self)
            for worker in self.workers:
                if worker.alive():
                    worker.stop()
            if self._snapshot:
                self._collect()
        except ScenarioFailed as e:
            self.outcome.error = f"{e}\n{self._debug()}"
        except Exception as e:
            self.outcome.error = f"{type(e).__name__}: {e}\n{self._debug()}"
        finally:
            self._record()
            self._cleanup()
            self.outcome.seconds = time.monotonic() - begin
        return self.outcome

    def _record(self) -> None:
        """Every row as it is, in ``rows.json``, and when each job was made, due and run."""
        self.outcome.workdir = self.workdir
        try:
            rows = {t: self.db.query(f'SELECT * FROM "{t}"') for t in self.db.tables()}
            (self.workdir / "rows.json").write_text(json.dumps(rows, indent=1, default=str))
            labels = {i: label for label, i in self.jobs.items()}

            def at(value) -> str:
                t = as_time(value)
                return "-" if t is None else f"{t.timestamp() - self.started:.3f}"

            attempts: dict[int, list] = {}
            for a in sorted(rows.get("sqlery_job_attempt", []), key=lambda a: a["id"]):
                attempts.setdefault(a["job_id"], []).append(
                    f"{at(a['claimed_at'])}..{at(a['finished_at'])}"
                )
            jobs = rows.get("sqlery_queued_job", []) + rows.get("sqlery_job_history", [])
            for j in sorted(jobs, key=lambda j: j["id"]):
                name = labels.get(j["id"]) or f"retry of {labels.get(j['parent_job_id'], '?')}"
                self.outcome.times.append(
                    f"{name}: made {at(j['created_at'])}, due {at(j['scheduled_at'])}, "
                    f"run {' '.join(attempts.get(j['id'], [])) or at(j['started_at'])}, "
                    f"{j['status']} {at(j['finished_at'])}"
                )
        except Exception as e:  # a record for the reader only
            self.outcome.times.append(f"no times: {type(e).__name__}: {e}")

    def configure(self, **extra) -> None:
        """Write the settings file; call it again to change settings for later workers."""
        config = {
            **BASE_CONFIG,
            "LOG_DIR": str(self.workdir / "tmp"),
            **self._own_config(),
            **extra,
        }
        self.config_path = self.workdir / f"config-{len(self.workers)}.json"
        self.config_path.write_text(json.dumps(config))

    def _own_config(self) -> dict[str, Any]:
        """The scenario's settings; those under the key ``standalone`` or ``django`` for that mode."""
        shared = {k: v for k, v in self.spec.config.items() if k not in ("django", "standalone")}
        return {**shared, **self.spec.config.get(self.mode, {})}

    def env(self) -> dict[str, str]:
        return {**base_env(self.workdir, self.config_path), **self.db.env()}

    def _collect(self) -> None:
        names = Names(
            jobs={i: label for label, i in self.jobs.items()},
            tasks=self.tasks,
            workers={w.pid: "w*" if self.spec.unordered else w.label for w in self.workers},
            started=self.started,
            ended=time.time(),
            time_tol=self.spec.time_tol,
            delay_tol=self.spec.delay_tol,
            away=self.away,
        )
        django = self._own_config().get("DJANGO_SETTINGS", {})
        if not django.get("USE_TZ", True):
            ZONE.set(ZoneInfo(django["TIME_ZONE"]))
        try:
            self.outcome.tables = take(self.db, names)
        finally:
            ZONE.set(timezone.utc)
        self.outcome.violations += names.violations
        if not self._split:
            for row in self.outcome.tables["sqlery_worker"]:
                row["jobs_processed"] = "<chance>"
                if "total_busy_seconds" in row:
                    row["total_busy_seconds"] = "<chance>"
        self._note_events(names)
        self._note_markers(names)

    def _note_events(self, names: Names) -> None:
        """What user code saw, per job, and that it ran in the process the attempt names."""
        attempts = self.db.query("SELECT child_pid FROM sqlery_job_attempt")
        recorded = {a["child_pid"] for a in attempts}
        events = self.events()
        parents = {e["ppid"] for e in events if e["pid"] in recorded}

        def role(e: dict) -> str:
            """The process an event came from, by what it does: engines divide it differently."""
            if e["event"] == "webhook":
                return "any"
            if e["pid"] in recorded:
                return "child"
            if e["pid"] in parents and (e["pid"] in names.workers or e["ppid"] in names.workers):
                return "forks the children"  # the worker, or a process that the worker started
            return "worker" if e["pid"] in names.workers else "unrecorded process"

        by_tag: dict[str, list] = {}
        for e in events:
            extra = {
                k: _label_ids(v, names.jobs) if k == "job" else v
                for k, v in e.items()
                if k not in ("event", "t", "pid", "ppid", "tag", "grandchild")
            }
            key = e.get("tag") or extra.get("job") or e["event"]
            by_tag.setdefault(key, []).append([e["event"], extra, role(e)])
        self.note("events", by_tag)

    def _note_markers(self, names: Names) -> None:
        """The progress lines a worker prints on stderr ([CLAIMED] / [SUCCESS] / [FAILED])."""
        seen: dict[str, list[str]] = {}
        for w in self.workers:
            text = w.stderr.read_text(errors="replace")
            for m in re.finditer(r"^\[(CLAIMED|SUCCESS|FAILED)\] Job #(\d+)(.*)$", text, re.M):
                line = f"{m[1]} {names.jobs.get(int(m[2]), '?')}{m[3]}"
                seen.setdefault(names.workers[w.pid], []).append(line)
        self.note("stderr", {k: sorted(v) if self.spec.unordered else v for k, v in seen.items()})

    def _debug(self) -> str:
        """Context for a failure report."""
        parts = []
        try:
            rows = self.db.query("SELECT id, status, error, termination_reason FROM sqlery_job_all")
            labels = {i: label for label, i in self.jobs.items()}
            parts.append(
                f"jobs: {[(labels.get(r['id'], r['id']), r['status'], r['error'][:200], r['termination_reason']) for r in rows]}"
            )
        except Exception as e:
            parts.append(f"jobs: unreadable ({e})")
        parts.append(f"events: {[(e['event'], e.get('tag')) for e in self.events()][-20:]}")
        for w in self.workers:
            parts.append(
                f"{w.label} exit={w.proc.poll()} stderr: {w.stderr.read_text(errors='replace')[-600:]}"
            )
        for log in sorted(self.workdir.rglob("sqlery_worker_*.log")):
            parts.append(f"{log.name}: ...{log.read_text(errors='replace')[-1200:]}")
        return "\n".join(parts)

    def processes(self) -> list[int]:
        """Live processes of this run (recognized by their environment), control one excluded."""
        needle = f"PARITY_WORKDIR={self.workdir}\0".encode()
        found = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit() or int(entry.name) == getattr(self._ctl, "pid", 0):
                continue
            try:
                if needle in (entry / "environ").read_bytes() + b"\0":
                    if (entry / "stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                        found.append(int(entry.name))
            except (OSError, IndexError):
                continue
        return found

    def _cleanup(self) -> None:
        if self._ctl is not None:
            self._ctl.kill()
            self._ctl.wait()
        for pid in self.processes():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for w in self.workers:
            w.proc.wait()
        if self.db is not None:
            try:
                self.db.drop()
            except Exception as e:
                self.outcome.violations.append(f"cannot drop the database: {e}")

    def skip_snapshot(self) -> None:
        """The scenario broke the schema on purpose: only its notes are compared."""
        self._snapshot = False

    def split_is_chance(self) -> None:
        """Do not compare how the jobs were divided among the workers (their sum is noted)."""
        self._split = False

    def age_job(self, label: str, seconds: int) -> None:
        """Move a live job's times into the past, as if ``seconds`` had gone by."""
        times = [("sqlery_queued_job", "id", c) for c in ("started_at", "finished_at")]
        times += [("sqlery_job_attempt", "job_id", c) for c in ("claimed_at", "finished_at")]
        for table, key, column in times:  # created_at is part of the primary key: left alone
            if self.kind == "pg":
                value = f"{column} - interval '{seconds} seconds'"
            else:
                value = f"strftime('%Y-%m-%d %H:%M:%f', {column}, '-{seconds} seconds')"
            self.db.query(
                f"UPDATE {table} SET {column} = {value} WHERE {key} = %s", (self.jobs[label],)
            )
        self.started -= seconds

    # --- producing ---------------------------------------------------------------------------

    def ctl(self, cmd: str, **args) -> Any:
        """Run one of parity_ctl's commands (sqlery's own Python API) and return its answer."""
        with self._ctl_lock:
            if self._ctl is None:
                read_fd, write_fd = os.pipe()
                self._ctl = subprocess.Popen(
                    [sys.executable, "-m", "parity_ctl"],
                    env={**self.env(), "PARITY_CTL_FD": str(write_fd)},
                    cwd=self.workdir, pass_fds=[write_fd], stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL, stderr=open(self.workdir / "ctl.log", "w"),
                )  # fmt: skip
                os.close(write_fd)
                self._answers = os.fdopen(read_fd)
                if not self._answers.readline():
                    raise RuntimeError("ctl: " + (self.workdir / "ctl.log").read_text()[-2000:])
            self._ctl.stdin.write((json.dumps({"cmd": cmd, "args": args}) + "\n").encode())
            self._ctl.stdin.flush()
            answer = json.loads(self._answers.readline())
        if "error" in answer:
            raise RuntimeError(f"ctl {cmd}: {answer['error']}\n{answer['traceback']}")
        return answer["ok"]

    def job(self, label: str, task: str, *, kwargs: dict | None = None, tag=True, **fields) -> int:
        """Enqueue ``parity_tasks.<task>``; the body logs under ``label``."""
        path = task if "." in task else f"parity_tasks.{task}"
        kwargs = dict(kwargs or {})
        if tag:
            kwargs.setdefault("tag", label)
        if "after" in fields:
            fields["dependencies"] = [self.jobs.get(x, x) for x in fields.pop("after")]
        if "parent" in fields:
            fields["parent_job_id"] = self.jobs[fields.pop("parent")]
        self.jobs[label] = self.ctl("create_job", task_path=path, kwargs=kwargs, **fields)
        return self.jobs[label]

    def scheduled(self, name: str, task: str, **fields) -> int:
        task_id = self.ctl(
            "create_scheduled_task", name=name, task_path=f"parity_tasks.{task}", **fields
        )
        self.tasks[task_id] = name
        return task_id

    # --- workers -----------------------------------------------------------------------------

    def worker(
        self, label: str = "w1", queues=("default",), env: dict | None = None, wait=True
    ) -> Worker:
        """Start a worker process. The n-th worker runs the n-th engine of this side."""
        engine = self.engines[len(self.workers) % len(self.engines)]
        stderr = self.workdir / f"{label}.stderr"
        proc = subprocess.Popen(
            engine.command,
            env={**self.env(), "SQLERY_WORKER_QUEUES": json.dumps(list(queues)), **engine.env, **(env or {})},
            cwd=self.workdir, stdin=subprocess.DEVNULL, start_new_session=True,
            stdout=open(self.workdir / f"{label}.stdout", "wb"), stderr=open(stderr, "wb"),
        )  # fmt: skip
        worker = Worker(self, label, engine, proc, stderr)
        self.workers.append(worker)
        if wait:
            self.wait(f"{label} to register", lambda: self.worker_row(worker), 30)
        return worker

    def worker_row(self, worker: Worker) -> dict | None:
        rows = self.db.query("SELECT * FROM sqlery_worker WHERE pid = %s", (worker.pid,))
        if not rows and not worker.alive():
            raise ScenarioFailed(f"{worker.label} exited with {worker.proc.returncode}")
        return rows[0] if rows else None

    def wait_idle(self, worker: Worker | None = None, timeout: float = 20) -> None:
        """Wait until the worker has written that it is idle (its last write for a job)."""
        worker = worker or self.workers[0]

        def idle():
            row = self.worker_row(worker)
            return row and row["status"] == "idle" and row["current_job_id"] is None

        self.wait(f"{worker.label} to be idle", idle, timeout)
        self._wait_busy_seconds(worker)

    def _wait_busy_seconds(self, worker: Worker) -> None:
        """Django: the child already wrote "idle"; a later beat of the parent adds the busy time."""
        if self.mode != "django":
            return
        first = self.worker_row(worker)["last_heartbeat"]
        end = time.monotonic() + 2.5  # bounded: some scenarios beat once a minute
        while time.monotonic() < end and worker.alive():
            if self.worker_row(worker)["last_heartbeat"] != first:
                return
            time.sleep(0.05)

    # --- observing ---------------------------------------------------------------------------

    def wait(self, what: str, test: Callable[[], Any], timeout: float = 30) -> Any:
        deadline = time.monotonic() + timeout
        while True:
            value = test()
            if value:
                return value
            if time.monotonic() > deadline:
                raise ScenarioFailed(f"timed out after {timeout}s waiting for {what}")
            time.sleep(0.03)

    def row(self, label: str) -> dict | None:
        rows = self.db.query("SELECT * FROM sqlery_job_all WHERE id = %s", (self.jobs[label],))
        return rows[0] if rows else None

    def in_history(self, *labels: str) -> bool:
        ids = [self.jobs[x] for x in labels]
        marks = ",".join(["%s"] * len(ids))
        rows = self.db.query(f"SELECT id FROM sqlery_job_history WHERE id IN ({marks})", ids)
        return len(rows) == len(ids)

    def wait_done(self, *labels: str, timeout: float = 30) -> None:
        """Wait until the jobs (default: all of them) are in history and no retry is left."""

        def done():
            if not self.in_history(*(labels or self.jobs)):
                return False
            return labels or not self.db.query("SELECT id FROM sqlery_queued_job LIMIT 1")

        self.wait(f"{', '.join(labels) or 'all jobs'} to finish", done, timeout)
        if self.workers and not self.spec.multi:
            self.wait_idle(next((w for w in self.workers if w.alive()), None))

    def wait_event(self, event: str, tag: str | None = None, count: int = 1, timeout=30) -> dict:
        def seen():
            found = self.events(event, tag)
            return found[count - 1] if len(found) >= count else None

        return self.wait(f"event {event}/{tag} x{count}", seen, timeout)

    def events(self, event: str | None = None, tag: str | None = None) -> list[dict]:
        path = self.workdir / "events.jsonl"
        if not path.exists():
            return []
        found = [json.loads(x) for x in path.read_text().splitlines() if x.endswith("}")]
        return [
            e for e in found
            if (event is None or e["event"] == event) and (tag is None or e.get("tag") == tag)
        ]  # fmt: skip

    def attempts(self, label: str) -> list[dict]:
        return self.db.query(
            "SELECT * FROM sqlery_job_attempt WHERE job_id = %s ORDER BY id", (self.jobs[label],)
        )

    def child_of(self, label: str) -> int:
        """The recorded child process of the job's open attempt."""

        def recorded():
            rows = [a for a in self.attempts(label) if a["finished_at"] is None]
            return rows[-1]["child_pid"] if rows else None

        return self.wait(f"the child of {label}", recorded)

    def open_gate(self, name: str) -> None:
        (self.workdir / f"gate-{name}").touch()

    def note(self, key: str, value: Any) -> None:
        """Record an observation that must be equal for both engines."""
        self.outcome.notes[key] = value

    def check(self, what: str, ok: Any, detail: Any = "") -> None:
        """A fact that must hold for every engine by itself."""
        if not ok:
            self.outcome.violations.append(f"{what}{f' ({detail})' if detail != '' else ''}")

    def intervals(self) -> list[tuple[float, float, str]]:
        """(start, end, tag) of every body that logged both."""
        opened: dict[tuple, float] = {}
        out = []
        for e in self.events():
            key = (e.get("tag"), e["pid"])
            if e["event"] == "start":
                opened[key] = e["t"]
            elif e["event"] == "end" and key in opened:
                out.append((opened.pop(key), e["t"], e["tag"]))
        return sorted(out)

    def overlaps(self) -> int:
        spans = self.intervals()
        return sum(1 for i, a in enumerate(spans) for b in spans[i + 1 :] if b[0] < a[1])

    def seconds_between(self, first: Any, second: Any) -> float:
        return (as_time(second) - as_time(first)).total_seconds()

    def no_leftovers(self, timeout: float = 5) -> None:
        """After every worker ended, no process of the run may be left."""
        try:
            self.wait("all processes to end", lambda: not self.processes(), timeout)
        except ScenarioFailed:
            self.outcome.violations.append(f"{len(self.processes())} process(es) left running")

    # --- disturbing --------------------------------------------------------------------------

    @contextmanager
    def locked(self, *statements: str) -> Iterator[Any]:
        """Hold locks in an open transaction (SQLite: the write lock) until the block ends."""
        conn = self.db.connect()
        try:
            if self.kind == "pg":
                conn.autocommit = False
                for sql in statements:
                    conn.execute(sql)
            else:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.rollback()
        finally:
            conn.close()

    def blocked_backends(self) -> int:
        """PostgreSQL sessions of this run that wait for a lock."""
        return self.db.query(
            "SELECT count(*) AS n FROM pg_stat_activity"
            " WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )[0]["n"]

    def cut_connections(self) -> None:
        self.db.query(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )

    @contextmanager
    def lost_claim_answer(self) -> Iterator[LostAnswer]:
        """Workers started inside lose their connection after the COMMIT of their first claim,
        before its answer reaches them."""
        proxy = LostAnswer(self.db.pg_url, b"sqlery_job_attempt")
        self.db.proxy_port = proxy.port
        try:
            yield proxy
        finally:
            self.db.proxy_port = None
            proxy.close()

    @contextmanager
    def outage(self, spare: int = 0) -> Iterator[None]:
        """The database refuses every connection until the block ends (PostgreSQL); the open ones
        are cut, but for the session ``spare``."""
        import psycopg

        with psycopg.connect(self.db.pg_url, autocommit=True) as admin:
            admin.execute(f'ALTER DATABASE "{self.db.name}" ALLOW_CONNECTIONS false')
            try:
                admin.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                    " WHERE datname = %s AND pid <> %s",
                    (self.db.name, spare),
                )
                yield
            finally:
                admin.execute(f'ALTER DATABASE "{self.db.name}" ALLOW_CONNECTIONS true')

    def restart_database(self) -> None:
        begin = time.time()
        subprocess.run(self.restart_command, shell=True, check=True, capture_output=True)
        self.wait("the database to accept connections", self._reachable, 60)
        self.away.append((begin, time.time()))

    def _reachable(self) -> bool:
        try:
            self.db.connect().close()
            return True
        except Exception:
            return False


def _label_ids(text: str, jobs: dict[int, str]) -> str:
    """``job.id`` as a callback saw it (a name, an id, or a composite key) without chance parts."""
    text = re.sub(r"datetime\.datetime\(.*?tzinfo=[\w.]+\)", "<time>", text)
    return re.sub(r"\d{15,}", lambda m: jobs.get(int(m[0]), "<unknown>"), text)


def kill(pid: int, sig: int = signal.SIGKILL) -> None:
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass
