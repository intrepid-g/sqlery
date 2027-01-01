"""Reads every sqlery table and turns it into a value two engine runs can be compared by."""

from __future__ import annotations

import contextvars
import json
import re
import socket
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .databases import Database
from .rules import RULES, WATCH

SKEW = 5.0  # seconds a timestamp may lie outside the run (clock of the database container)


@dataclass(frozen=True)
class Approx:
    """A measured number: equal to another one within ``tol`` seconds."""

    value: float
    tol: float

    def matches(self, other: Any) -> bool:
        return isinstance(other, Approx) and abs(self.value - other.value) <= max(
            self.tol, other.tol
        )

    def __repr__(self) -> str:
        return f"~{self.value:.2f}s(+-{self.tol})"


@dataclass
class Names:
    """What the harness knows about a run: which ids, processes and times belong to what."""

    jobs: dict[int, str]
    tasks: dict[int, str]
    workers: dict[int, str]  # pid -> label of the worker processes the harness started
    started: float
    ended: float
    time_tol: float = 2.5
    delay_tol: float = 0.75
    worker_ids: dict[str, str] = field(default_factory=dict)
    friendly: dict[str, str] = field(default_factory=dict)
    child_pids: set[int] = field(default_factory=set)
    fired: dict[int, Any] = field(default_factory=dict)  # scheduled task -> its last job's creation
    violations: list[str] = field(default_factory=list)
    away: list[tuple[float, float]] = field(default_factory=list)  # the server's restarts
    away_busy: float = 0.0  # how much of that fell into jobs


#: The zone of a naive time: UTC, or TIME_ZONE of a project with USE_TZ=False.
ZONE: contextvars.ContextVar = contextvars.ContextVar("zone", default=timezone.utc)


def as_time(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=ZONE.get())


def as_json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def as_uuid(value: Any) -> str | None:
    return None if value is None else str(uuid.UUID(str(value)))


def diff(a: Any, b: Any, path: str = "") -> list[str]:
    """Differences between two normalized values, as readable lines."""
    if isinstance(a, Approx) or isinstance(b, Approx):
        ok = a.matches(b) if isinstance(a, Approx) else False
        return [] if ok else [f"{path}: reference={a!r} candidate={b!r}"]
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for key in sorted(set(a) | set(b), key=str):
            if key not in a or key not in b:
                side = "candidate" if key not in a else "reference"
                out.append(f"{path}/{key}: only in {side}: {_short(b.get(key, a.get(key)))}")
            else:
                out += diff(a[key], b[key], f"{path}/{key}")
        return out
    if isinstance(a, list) and isinstance(b, list):
        out = [] if len(a) == len(b) else [f"{path}: {len(a)} rows/items vs {len(b)}"]
        for i, (x, y) in enumerate(zip(a, b)):
            out += diff(x, y, f"{path}[{i}]")
        for i in range(min(len(a), len(b)), max(len(a), len(b))):
            side, value = ("reference", a[i]) if i < len(a) else ("candidate", b[i])
            out.append(f"{path}[{i}]: only in {side}: {_short(value)}")
        return out
    # bool == int in Python: compare the type as well
    if type(a) is type(b) and a == b:
        return []
    return [f"{path}: reference={_short(a)} candidate={_short(b)}"]


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 400 else f"{text[:200]} ...({len(text)} chars)... {text[-150:]}"


class Normalizer:
    def __init__(self, names: Names):
        self.n = names
        self._tokens: set[str] = set()

    def bad(self, message: str) -> None:
        self.n.violations.append(message)

    # --- one value ---------------------------------------------------------------------------

    def value(self, kind: str, value: Any, row: dict, where: str) -> Any:
        if value is None:
            return None
        return getattr(self, "k_" + kind)(value, row, where)

    def k_exact(self, v, row, where):
        return v

    def k_bool(self, v, row, where):
        return bool(v)

    def k_surrogate(self, v, row, where):
        return "<id>"

    def k_job(self, v, row, where):
        return self.n.jobs.get(v) or self.bad(f"{where}: unknown job id {v}")

    def k_task(self, v, row, where):
        return self.n.tasks.get(v) or self.bad(f"{where}: unknown scheduled task {v}")

    def k_worker(self, v, row, where):
        label = self.n.worker_ids.get(as_uuid(v))
        return label or self.bad(f"{where}: worker id {v} belongs to no known process")

    def k_worker_pid(self, v, row, where):
        return f"<pid {self.n.workers[v]}>" if v in self.n.workers else "<pid of no worker>"

    def k_child_pid(self, v, row, where):
        if v in self.n.workers:
            return f"<pid {self.n.workers[v]}>"
        if not isinstance(v, int) or v <= 1:
            self.bad(f"{where}: {v!r} is not a process id")
        self.n.child_pids.add(v)
        return "<child pid>"

    def k_pid_name(self, v, row, where):
        match = re.fullmatch(r"(.*_)(\d+)", v)
        if not match:
            return v
        return match[1] + self.k_worker_pid(int(match[2]), row, where)

    def k_host(self, v, row, where):
        return "<hostname>" if v == socket.gethostname() else v

    def k_time(self, v, row, where):
        t = as_time(v).timestamp()
        if not self.n.started - SKEW <= t <= self.n.ended + SKEW:
            self.bad(f"{where}: {v} is outside the run")
        return "<time>"

    def k_time_any(self, v, row, where):
        as_time(v)
        return "<time>"

    def _after(self, v, reference, tol=None) -> Any:
        delta = (as_time(v) - as_time(reference)).total_seconds()
        return Approx(delta, tol or self.n.time_tol)

    def k_scheduled(self, v, row, where):
        """Seconds after the row was created. For a retry that is its back-off delay."""
        return self._after(v, row["created_at"], tol=self.n.delay_tol)

    def k_lease_expiry(self, v, row, where):
        as_time(v)  # renewed at a moment that depends on the phase of the loop
        ahead = as_time(v).timestamp() - self.n.started
        if ahead < 0:
            self.bad(f"{where}: lease expired before the run began")
        return "<time>"

    def k_cache_expiry(self, v, row, where):
        return self._after(v, row["created_at"])

    def k_next_run(self, v, row, where):
        """The next run relative to the row's last change (cron: which minute boundary)."""
        t = as_time(v)
        if row.get("schedule_type", "cron") == "cron":
            if t.second or t.microsecond:
                return "<not on a minute>"
            return "<next minute>" if t.timestamp() <= self.n.ended + 60 else "<later>"
        fired = self.n.fired.get(row["id"], row["updated_at"])  # an advance leaves updated_at alone
        return self._after(v, fired, tol=2.0)

    def k_seconds(self, v, row, where):
        """A duration without the time a restart of the server took: that is not the engine's."""
        seconds = float(v)
        if "total_busy_seconds" in row:  # a worker: the sum over its jobs
            seconds -= self.n.away_busy
        else:
            seconds -= away_during(row, self.n.away)
        return Approx(seconds, self.n.time_tol)

    def k_token(self, v, row, where):
        if uuid.UUID(v).version != 4 or v in self._tokens:
            self.bad(f"{where}: {v} is not a fresh uuid4")
        self._tokens.add(v)
        return "<token>"

    def k_json(self, v, row, where):
        return self._labels_in(as_json(v))

    def _labels_in(self, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, int) and v in self.n.jobs:
            return f"<job {self.n.jobs[v]}>"
        if isinstance(v, list):
            return [self._labels_in(x) for x in v]
        if isinstance(v, dict):
            return {k: self._labels_in(x) for k, x in v.items()}
        return self.k_text(v, {}, "") if isinstance(v, str) else v

    def k_text(self, v, row, where):
        def as_set(m):
            # texts come out of a Python set in an order that differs in every process
            return m[1] + ", ".join(sorted(m[2].split(", "))) + "]" if "'" in m[2] else m[0]

        v = re.sub(r"(Dependencies failed: \[)(.*?)\]", as_set, v)

        def number(m):
            n = int(m[0])
            if n in self.n.jobs:
                return f"<job {self.n.jobs[n]}>"
            return m[0]

        v = re.sub(r"\d{10,}", number, v)
        v = re.sub(
            r"\b(Child PID|child PID|PID|pid) (\d+)",
            lambda m: f"{m[1]} {self._pid(int(m[2]))}",
            v,
        )
        for friendly, label in self.n.friendly.items():
            v = v.replace(friendly, f"<{label}>")
        v = v.replace(socket.gethostname(), "<hostname>")
        v = re.sub(r" at 0x[0-9a-f]{6,}", " at <address>", v)
        # SQLAlchemy appends the statement and its values to a database error
        v = re.sub(r"(?m)^\[parameters: .*$", self._parameters, v)
        v = re.sub(r"\((\d+)s old", "(<age>s old", v)
        return re.sub(r"running for \d+s", "running for <age>s", v)

    def _parameters(self, match) -> str:
        """The values of a statement without those that differ between two runs of one engine."""
        text = match[0]
        text = re.sub(r"datetime\.datetime\([^()]*\)", "<time>", text)
        text = re.sub(r"UUID\('[0-9a-f-]{36}'\)", "<uuid>", text)
        text = re.sub(r"'[0-9a-f]{32}'", "<uuid>", text)  # SQLite
        text = re.sub(r"'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(\.\d+)?'", "<time>", text)
        text = re.sub(r"\b\d+\.\d+(e-\d+)?\b", "<seconds>", text)
        # a shortened value says how long it was, which depends on the digits of a duration
        text = re.sub(r"\((\d+) (chars|characters) truncated\)", r"(<n> \2 truncated)", text)
        text = re.sub(r"\.\.\. \(\d+ chars\)", "... (<n> chars)", text)
        for pid, label in self.n.workers.items():
            text = re.sub(rf"\b{pid}\b", f"<pid {label}>", text)
        for pid in self.n.child_pids:
            text = re.sub(rf"\b{pid}\b", "<child pid>", text)
        return text

    def _pid(self, pid: int) -> str:
        return f"<pid {self.n.workers[pid]}>" if pid in self.n.workers else "<child pid>"

    def k_traceback(self, v, row, where):
        out: list[str] = []
        user_frame = True
        for line in v.splitlines():
            frame = re.match(r'  File "([^"]+)", line (\d+), in (.*)', line)
            if frame:
                user_frame = "/engine_parity/project/" in frame[1]
                if user_frame:
                    name = frame[1].rsplit("/", 1)[1]
                    out.append(f'  File "{name}", line {frame[2]}, in {frame[3]}')
                elif not out or out[-1] != "<engine frames>":
                    out.append("<engine frames>")
            elif line.startswith("    ") and not user_frame:
                continue  # the source line (and ^^^^ marks) of an engine frame
            else:
                out.append(line)
        return self.k_text("\n".join(out), row, where)

    def k_runs(self, v, row, where):
        kinds = {
            "attempt_number": "exact", "started_at": "time", "finished_at": "time",
            "status": "exact", "duration": "seconds", "output": "text", "error": "text",
        }  # fmt: skip
        out = []
        for run in as_json(v):
            unknown = set(run) - set(kinds)
            if unknown:
                self.bad(f"{where}: run record has unknown fields {sorted(unknown)}")
            out.append(
                {k: self.value(kinds.get(k, "exact"), x, run, where) for k, x in run.items()}
            )
        return out

    def k_registry_metadata(self, v, row, where):
        data = dict(as_json(v))
        out = {}
        for key, x in data.items():
            kind = {"started_at": "time", "finished_at": "time", "worker_id": "worker",
                    "duration": "seconds"}.get(key, "json")  # fmt: skip
            out[key] = self.value(kind, x, data, f"{where}.{key}")
        return out


def away_during(row: dict, away: list[tuple[float, float]]) -> float:
    """Seconds of ``away`` between the start and the end of a job, a run or a registry entry."""
    if not (away and row.get("started_at") and row.get("finished_at")):
        return 0.0
    start, end = (as_time(row[k]).timestamp() for k in ("started_at", "finished_at"))
    return sum(max(0.0, min(end, b) - max(start, a)) for a, b in away)


def label_jobs(rows: list[dict], names: Names) -> None:
    """Name the jobs the engine created: retries after their parent, others after their task."""
    todo = sorted(
        (r for r in rows if r["id"] not in names.jobs),
        key=lambda r: (as_time(r["created_at"]), r["id"]),
    )
    taken: dict[str, int] = {}
    while todo:
        left = []
        for r in todo:
            if r["parent_job_id"] in names.jobs:
                base = f"{names.jobs[r['parent_job_id']]}>r"
            elif r["parent_job_id"] is None and r["scheduled_task_id"] in names.tasks:
                base = f"task:{names.tasks[r['scheduled_task_id']]}#"
            else:
                left.append(r)
                continue
            taken[base] = taken.get(base, 0) + 1
            names.jobs[r["id"]] = f"{base}{taken[base]}"
        if len(left) == len(todo):
            return  # reported by the 'job' rule as unknown ids
        todo = left


def take(db: Database, names: Names) -> dict[str, list[dict]]:
    """Every row of every sqlery table, normalized. Violations are collected in ``names``."""
    raw: dict[str, list[dict]] = {}
    for table in db.tables():
        if table in WATCH:
            if table == "sqlery_engine_alarm":
                sql = f"SELECT details FROM {table} WHERE kind = 'engine_not_used'"
                for row in db.query(sql):
                    names.violations.append(f"the engine was not in use: {row['details']}")
            continue
        if table not in RULES:
            names.violations.append(f"table {table} has no comparison rule")
            continue
        raw[table] = db.query(f'SELECT * FROM "{table}"')
        for row in raw[table][:1]:
            missing = set(row) - set(RULES[table])
            if missing:
                names.violations.append(f"{table}: no rule for columns {sorted(missing)}")

    jobs = raw["sqlery_queued_job"] + raw["sqlery_job_history"]
    label_jobs(jobs, names)
    names.away_busy = sum(away_during(job, names.away) for job in jobs)
    for job in sorted(jobs, key=lambda j: j["id"]):
        if job["scheduled_task_id"] is not None:
            names.fired[job["scheduled_task_id"]] = job["created_at"]
    for row in raw["sqlery_worker"]:
        names.worker_ids[as_uuid(row["id"])] = names.workers.get(row["pid"], "<not started here>")
    for row in raw["sqlery_job_attempt"]:
        if row["worker_id"] is not None:
            names.worker_ids.setdefault(
                as_uuid(row["worker_id"]),
                names.workers.get(row["worker_pid"], "<not started here>"),
            )
    try:
        from sqlery.django_sqlery.friendly_name import uuid_to_friendly

        names.friendly = {uuid_to_friendly(uuid.UUID(k)): v for k, v in names.worker_ids.items()}
    except ImportError:
        pass

    norm = Normalizer(names)
    out: dict[str, list[dict]] = {}
    for table, rows in raw.items():
        rules = RULES[table]
        cooked = [
            {c: norm.value(rules[c], v, row, f"{table}.{c}") for c, v in row.items() if c in rules}
            for row in rows
        ]
        order = [r for r in zip(cooked, rows)]
        order.sort(key=lambda p: _sort_key(table, *p))
        out[table] = [c for c, _ in order]
    _invariants(raw, names)
    for row in out["sqlery_registry"] if "sqlery_registry" in out else ():
        # A sweep closes the entry later: whether one came by before the run ended is chance.
        # started_entries_are_closed compares the sweep itself.
        row["exited_at"] = "<closed by a sweep, or not yet>"
    return out


def _sort_key(table: str, cooked: dict, row: dict) -> tuple:
    if table == "sqlery_job_attempt":
        return (str(cooked["job_id"]), row["id"])
    if table == "sqlery_registry":
        return (str(cooked["job_id"]), cooked["registry_type"], row["id"])
    keys = ("id", "job_id", "dependency_id", "queue_name", "tag", "cache_key", "slot")
    return tuple(str(cooked[k]) for k in keys if k in cooked)


def _invariants(raw: dict[str, list[dict]], names: Names) -> None:
    """Facts that hold for every engine whatever the scenario."""
    bad = names.violations.append
    live = {r["id"] for r in raw["sqlery_queued_job"]}
    history = [r["id"] for r in raw["sqlery_job_history"]]
    if len(history) != len(set(history)):
        bad("a job is in sqlery_job_history twice")
    if live & set(history):
        bad(f"jobs both live and in history: {[names.jobs.get(i) for i in live & set(history)]}")
    opened: dict[int, int] = {}
    for a in raw["sqlery_job_attempt"]:
        if a["finished_at"] is None:
            opened[a["job_id"]] = opened.get(a["job_id"], 0) + 1
        elif as_time(a["finished_at"]) < as_time(a["claimed_at"]):
            bad(f"attempt of {names.jobs.get(a['job_id'])} finished before it was claimed")
        if (a["finished_at"] is None) != (a["outcome"] is None):
            bad(f"attempt of {names.jobs.get(a['job_id'])}: finished_at and outcome disagree")
    for job_id, count in opened.items():
        if count > 1:
            bad(f"{names.jobs.get(job_id)} has {count} open attempts")
        if job_id in history:
            bad(f"{names.jobs.get(job_id)} is finished but still has an open attempt")
    ends: dict = {}
    for a in sorted(raw["sqlery_job_attempt"], key=lambda a: a["id"]):
        ends[a["job_id"]] = as_time(a["finished_at"])
    for r in raw.get("sqlery_registry", ()):
        if r["exited_at"] is not None and as_time(r["exited_at"]) != ends.get(r["job_id"]):
            bad(f"registry entry of {names.jobs.get(r['job_id'])} does not end with its attempt")
    ready = {r["job_id"] for r in raw["sqlery_job_ready"]}
    for job_id in ready & set(opened):
        bad(f"{names.jobs.get(job_id)} is running and also in the ready queue")
    for r in raw["sqlery_job_history"] + raw["sqlery_queued_job"]:
        start, end = as_time(r["started_at"]), as_time(r["finished_at"])
        if start and end:
            if end < start:
                bad(f"{names.jobs.get(r['id'])} finished before it started")
            took = (end - start).total_seconds()
            if r["duration_seconds"] is None or abs(took - r["duration_seconds"]) > 0.05:
                bad(
                    f"{names.jobs.get(r['id'])}: duration_seconds {r['duration_seconds']} != {took}"
                )
