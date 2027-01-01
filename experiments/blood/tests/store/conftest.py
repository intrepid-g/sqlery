"""Two identical databases, one driven by today's Python and one by the Blood store.

`SQLERY_STORE_PG15` and `SQLERY_STORE_PG18` are the URLs of the servers; a cell without one is skipped.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import psycopg
import pytest

HERE = Path(__file__).parent
PROBE = os.environ.get("SQLERY_STORE_PROBE", str(HERE.parent / "store_probe.bin"))
SOURCE = HERE.parents[3] / "src"
URLS = {"pg15": os.environ.get("SQLERY_STORE_PG15"), "pg18": os.environ.get("SQLERY_STORE_PG18")}
CELLS = ["django-sqlite", "django-libsql", "django-pg15", "django-pg18", "standalone-sqlite", "standalone-pg15", "standalone-pg18"]
SQLITE_SETUP = ["PRAGMA foreign_keys = ON", "PRAGMA legacy_alter_table = ON", "PRAGMA journal_mode=WAL", "PRAGMA busy_timeout=5000"]
WHO = {"unicode": int(unicodedata.unidata_version.split(".")[0]), "pid": 4242, "hostname": "host-a", "node_id": "node-a"}
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
AGE = re.compile(r"(?<=\()\d+(?=s (?:old|>))")  # how long a worker was silent, in the reason it is dead
SLACK = 5.0  # seconds between the same step on the two sides
MEASURED = ("duration_seconds", "/duration", "/ok")  # numbers that depend on when a step ran
JSON_COLUMNS = {"kwargs", "tags", "retry_intervals", "meta", "dependencies", "runs", "webhook_events", "queues", "metadata", "task_kwargs", "payload"}
RANDOM = re.compile(r"\d{13,}")  # the id of a job the store made


INJECTED = re.compile(r"[^:]*\bboom\b.*")  # a failure a test injects, as each driver words it


class Side:
    """One database and the process that works on it."""

    def __init__(self, name, mode, engine, where, folder):
        self.name, self.mode, self.engine, self.where, self.process = name, mode, engine, where, None
        self.made = {}  # random job id -> what the job is
        self.folder = folder  # standalone mode writes its dashboard key into the working directory

    def command(self, options):
        opening = {**WHO, "mode": self.mode, **options}
        if self.mode == "django":
            opening.setdefault("use_tz", True)
            opening["zone_paths"] = ["/usr/share/zoneinfo"]
        if self.name == "blood":
            opening |= {"engine": self.engine, "target": self.where}
            if self.mode == "django" and self.engine != "postgres":
                opening["setup"] = SQLITE_SETUP[:1] + SQLITE_SETUP[2:] if self.engine == "libsql" else SQLITE_SETUP
            return [PROBE], opening
        if self.mode == "standalone":
            opening["database"] = self.where if self.engine == "postgres" else f"sqlite:///{self.where}"
        elif self.engine == "postgres":
            p = urlparse(self.where)
            opening["database"] = {
                "ENGINE": "django.db.backends.postgresql", "NAME": p.path[1:], "USER": p.username,
                "PASSWORD": p.password, "HOST": p.hostname, "PORT": str(p.port), "CONN_MAX_AGE": 600,
            }  # fmt: skip
        else:
            backend = "sqlery.django_sqlery.libsql_backend" if self.engine == "libsql" else "django.db.backends.sqlite3"
            opening["database"] = {"ENGINE": backend, "NAME": self.where}
        return [sys.executable, str(HERE / "pyhost.py")], opening

    def start(self, options, **extra):
        self.stop()
        args, opening = self.command(options)
        env = {**os.environ, "PYTHONPATH": str(SOURCE)}
        self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env, cwd=self.folder)
        assert self.send({**opening, **extra}) is None

    def send(self, request):
        self.post(request)
        self.last = request, self.answer()
        return self.last[1]

    def post(self, request):
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()

    def answer(self):
        line = self.process.stdout.readline()
        assert line, f"the {self.name} process ended"
        return json.loads(line)

    def stop(self):
        if self.process:
            self.process.stdin.close()
            self.process.wait(10)
            self.process.stdout.close()
        self.process = None

    def connect(self):
        if self.engine == "postgres":
            return psycopg.connect(self.where, autocommit=True, options="-c timezone=UTC", prepare_threshold=None)
        return sqlite3.connect(self.where, timeout=20, isolation_level=None, check_same_thread=False)

    def tables(self):
        with_partitions = "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relispartition"
        sql = with_partitions if self.engine == "postgres" else "SELECT name FROM sqlite_master WHERE type = 'table'"
        return sorted(t for (t,) in self.db.execute(sql).fetchall() if t.startswith("sqlery"))

    def named(self, value):
        """The value with each random job id replaced by what the job is."""
        if type(value) is int:
            return self.made.get(str(value), value)
        if isinstance(value, str) and "-" not in value[:24]:
            return RANDOM.sub(lambda m: self.made.get(m[0], m[0]), value)
        return value

    def dump(self):
        """Every row of every sqlery table, with what is random named after what it belongs to."""
        out = {}
        for table in self.tables():
            cur = self.db.execute(f"SELECT * FROM {table}")
            names = [d[0] for d in cur.description]
            out[table] = [dict(zip(names, row)) for row in cur.fetchall()]
        for table in ("sqlery_queued_job", "sqlery_job_history", "sqlery_scheduled_job"):
            for row in sorted(out[table], key=lambda r: (str(r.get("created_at")), r["id"])):
                if row["id"] >= 10**12 and str(row["id"]) not in self.made:
                    self.made[str(row["id"])] = f"job {len(self.made)} of {row.get('parent_job_id')} {row.get('scheduled_task_id')} {row['task_path']}"
        workers = {uid(w["id"]): f"worker {w['node_id']} {w['pid']}" for w in out["sqlery_worker"]}
        for rows in out.values():
            for row in rows:
                for key, value in row.items():
                    row[key] = settle(key, named_all(value, self) if isinstance(value, (dict, list)) else self.named(value), workers)
            rows.sort(key=lambda r: [str(r.get(k)) for k in ("job_id", "id", "dependency_id", "name")] + [json.dumps({k: v for k, v in r.items() if not isinstance(v, (datetime, float))}, default=str, sort_keys=True)])
        if self.engine == "postgres":
            bounds = "SELECT p.relname, c.relname, pg_get_expr(c.relpartbound, c.oid) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent WHERE c.relkind = 'r' ORDER BY 1, 2"
            out["partitions"] = [list(r) for r in self.db.execute(bounds).fetchall()]
            out["generation"] = [r[0] for r in self.db.execute("SELECT last_value FROM sqlery_ready_gen_seq").fetchall()]
        return out


def uid(value):
    return None if value is None else str(uuid.UUID(str(value)))


def settle(key, value, workers):
    if value is None:
        return None
    if key == "token":
        return "token"
    if key in ("worker_id", "id") and isinstance(value, (str, uuid.UUID)) and not str(value).startswith("job "):
        return workers.get(uid(value), uid(value))
    if key in JSON_COLUMNS:
        try:
            value = json.loads(value, object_pairs_hook=list) if isinstance(value, str) else value
        except json.JSONDecodeError:
            pass  # psycopg has decoded a JSON string already
        return json.loads(UUID.sub(lambda m: workers.get(m[0], m[0]), json.dumps(value)))
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, str) and re.match(r"\d{4}-\d\d-\d\d[ T]\d\d:", value):
        return datetime.fromisoformat(value).replace(tzinfo=UTC) if len(value) < 27 else datetime.fromisoformat(value)
    return value


def same(a, b, path=""):
    """Differences between two values. Times may lie as far apart as the two runs do."""
    if type(a) in (int, float) and type(b) in (int, float) and (type(a) is float or type(b) is float):
        slack = SLACK if path.endswith(MEASURED) else 1e-9
        return [] if type(a) is type(b) and abs(a - b) <= slack else [f"{path}: {a!r} != {b!r}"]
    if isinstance(a, datetime) and isinstance(b, datetime):
        return [] if abs((a - b).total_seconds()) <= SLACK else [f"{path}: {a} != {b}"]
    if isinstance(a, dict) and isinstance(b, dict):
        return [d for k in sorted(set(a) | set(b)) for d in same(a.get(k, "absent"), b.get(k, "absent"), f"{path}/{k}")]
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [f"{path}: {len(a)} != {len(b)} items: {a!r} != {b!r}"]
        if len(a) == 2 and isinstance(a[0], str) and a[0] == b[0]:  # a key and its value, see settle
            return same(a[1], b[1], f"{path}/{a[0]}")
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in same(x, y, f"{path}[{i}]")]
    if isinstance(a, str) and isinstance(b, str) and a != b:
        if re.match(r"\d{4}-\d\d-\d\dT", a) and re.match(r"\d{4}-\d\d-\d\dT", b) and shape(a) == shape(b):
            return same(datetime.fromisoformat(a), datetime.fromisoformat(b), path)
        ages = [[int(n) for n in AGE.findall(x)] for x in (a, b)]
        if ages[0] and AGE.sub("n", a) == AGE.sub("n", b) and all(abs(x - y) <= SLACK for x, y in zip(*ages)):
            return []
        if UUID.sub("uuid", a) == UUID.sub("uuid", b):
            return []
    return [] if type(a) is type(b) and a == b else [f"{path}: {a!r} != {b!r}"]


def named_all(value, side):
    if isinstance(value, dict):
        return {k: named_all(v, side) for k, v in value.items()}
    if isinstance(value, list):
        return [named_all(v, side) for v in value]
    return RANDOM.sub(lambda m: side.made.get(m[0], m[0]), value) if isinstance(value, str) else side.named(value)


def shape(text):
    return re.sub(r"\d", "0", re.sub(r"\.\d+", "", text))


class Pair:
    def __init__(self, mode, engine, sides):
        self.mode, self.engine, self.sides, self.options = mode, engine, sides, None
        self.django, self.pg = mode == "django", engine == "postgres"

    def begin(self, **options):
        """Empty tables and running processes with these settings."""
        if options != self.options or any(s.process is None or s.process.poll() is not None for s in self.sides):
            self.options = None
            for s in self.sides:
                s.start(options)
            self.options = options
            if self.pg:
                self.level_partitions()
        for s in self.sides:
            s.made = {}
            for t in s.tables():
                s.db.execute(f"TRUNCATE {t} RESTART IDENTITY CASCADE" if self.pg else f"DELETE FROM {t}")
            if self.pg:
                s.db.execute("SELECT setval(c.oid, 1, false) FROM pg_class c WHERE c.relkind = 'S' AND c.relname LIKE 'sqlery%id_seq'")
            if not self.pg and s.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_sequence'").fetchone():
                s.db.execute("DELETE FROM sqlite_sequence")
        return self

    def level_partitions(self):
        """Python's start makes partitions, among them, after midnight, the one of yesterday that both
        sides had dropped. The probe makes none: in production the launcher does it for both."""
        sql = "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE c.relkind = 'r'"
        have = [{name for (name,) in s.db.execute(sql).fetchall()} for s in self.sides]
        for s, mine in zip(self.sides, have):
            for name in mine - set.intersection(*have):
                s.db.execute(f"DROP TABLE {name} CASCADE")

    def insert(self, table, **row):
        for s in self.sides:
            values = [self.bound(k, v) for k, v in row.items()]
            marks = ", ".join(["%s" if self.pg else "?"] * len(row))
            s.db.execute(f"INSERT INTO sqlery_{table} ({', '.join(row)}) VALUES ({marks})", values)

    def bound(self, key, value):
        if key in JSON_COLUMNS and value is not None:
            return json.dumps(value)
        if self.pg:
            return value
        if isinstance(value, datetime):
            o = self.options or {}
            zone = ZoneInfo(o.get("db_zone", "UTC") if o.get("use_tz", True) else o["zone"])
            return value.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S.%f")
        return value.hex if isinstance(value, uuid.UUID) else value

    def job(self, id, ready=True, **row):
        """A queued job, by default with its ready entry."""
        full = {
            "id": id, "task_path": "app.task", "kwargs": {}, "queue_name": "q", "priority": 0, "status": "queued", "retry_count": 0,
            "max_retries": 0, "retry_backoff": 1.0, "allow_parallel": True, "tags": [], "on_success_path": "", "on_failure_path": "",
            "version": 0, "runs": [], "created_at": ago(1000 - id % 1000), "output": "", "error": "", "traceback": "", "termination_reason": "",
        } | ({"dependencies": [], "webhook_events": [], "webhook_status": "pending", "webhook_retries": 0, "webhook_max_retries": 3} if self.django else {}) | row  # fmt: skip
        self.insert("queued_job", **full)
        if ready:
            self.insert("job_ready", slot=0, job_id=id, queue_name=full["queue_name"], priority=full["priority"], created_at=full["created_at"], scheduled_at=full.get("scheduled_at"))
        return full

    def task(self, id, **row):
        """A scheduled task, by default due since half a minute."""
        full = {"id": id, "name": f"task {id}", "task_path": "app.tick", "cron_expression": "* * * * *", "queue_name": "q", "priority": 0, "enabled": True, "next_run_at": ago(30), "created_at": ago(999), "updated_at": ago(999)}
        self.insert("scheduled_task", **full | ({"schedule_type": "cron", "task_kwargs": {}} if self.django else {}) | row)

    def attempt(self, job_id, **row):
        """An open attempt: the job runs."""
        self.insert("job_attempt", **{"job_id": job_id, "token": f"t{job_id}", "worker_pid": 77, "claimed_at": ago(60), "node_id": "node-b"} | row)

    def worker(self, id, **row):
        full = {"id": uuid.UUID(int=id), "node_id": "node-b", "pid": 100 + id, "status": "idle", "queues": [], "last_heartbeat": ago(1), "started_at": ago(500), "jobs_processed": 0}
        self.insert("worker", **full | ({"total_busy_seconds": 0.0} if self.django else {}) | row)
        return uuid.UUID(int=id)

    def do(self, op, *, fails=False, **args):
        """The same step on both sides: the answer, the log, the webhooks and every row must agree."""
        request = {"op": op, **args}
        python, blood = (s.send(request) for s in self.sides)
        if op in ("success", "failed"):  # the worker sends these itself
            python["webhooks"] = [w for w in python["webhooks"] if w[0] != args["job_id"]]
        assert fails is None or ("error" in python["result"]) == fails, f"{request}: {python['result']}"
        wrong = self.compare(python, blood)
        assert not wrong, f"{request}\n" + "\n".join(wrong) + f"\npython: {python}\nblood: {blood}"
        return python["result"].get("ok")

    def compare(self, python, blood):
        wrong = []
        if "error" in python["result"] and "error" in blood["result"]:  # the texts of two drivers differ
            python["result"] = blood["result"] = {}
        for answer in (python, blood):  # of a logged error only the first line is the same text
            answer["log"] = [[n, level, INJECTED.sub("boom", m.split("\n")[0])] for n, level, m in answer["log"]]
        rows = same(self.sides[0].dump(), self.sides[1].dump(), "rows")
        python, blood = named_all(python, self.sides[0]), named_all(blood, self.sides[1])
        return wrong + same(python, blood, "answer") + rows


def ago(seconds):
    return datetime.now(UTC) - timedelta(seconds=seconds)


def build(cell, folder):
    mode, place = cell.split("-")
    engine = "postgres" if place.startswith("pg") else place
    if engine == "postgres" and not URLS[place]:
        pytest.skip(f"no SQLERY_STORE_{place.upper()}")
    if engine == "libsql":
        pytest.importorskip("libsql")
    sides = []
    for name in ("python", "blood"):
        if engine == "postgres":
            where = urlparse(URLS[place])._replace(path=f"/store_{mode}_{name}").geturl()
            with psycopg.connect(URLS[place], autocommit=True) as admin:
                admin.execute(f"DROP DATABASE IF EXISTS store_{mode}_{name} WITH (FORCE)")
                admin.execute(f"CREATE DATABASE store_{mode}_{name}")
        else:
            where = str(folder / f"{name}.db")
        side = Side(name, mode, engine, where, folder)
        maker = Side("python", mode, engine, where, folder)
        maker.start({}, migrate=True)
        maker.stop()
        side.db = side.connect()
        sides.append(side)
    return Pair(mode, engine, sides)


@pytest.fixture(scope="session", params=CELLS)
def cell(request, tmp_path_factory):
    pair = build(request.param, tmp_path_factory.mktemp(request.param))
    yield pair
    for s in pair.sides:
        s.stop()
        s.db.close()
