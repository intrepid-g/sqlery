"""The databases a scenario runs on: one fresh database per engine run, copied from a template."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "project"
REPO = HERE.parent.parent
_template_lock = threading.Lock()


class Unavailable(RuntimeError):
    """The database cannot be used here (reported as a skip, never as a pass)."""


def base_env(workdir: Path, config: Path) -> dict[str, str]:
    """A closed environment: nothing of the caller's sqlery/Django settings leaks in."""
    keep = ("PATH", "HOME", "LANG", "TMPDIR", "LD_LIBRARY_PATH", "VIRTUAL_ENV")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(
        PYTHONPATH=os.pathsep.join([str(PROJECT), str(REPO / "src")]),
        PYTHONUNBUFFERED="1",
        PARITY_WORKDIR=str(workdir),
        PARITY_CONFIG=str(config),
        PARITY_EVENTS=str(workdir / "events.jsonl"),
        NODE_ID="parity-node",
        TZ="UTC",
    )
    return env


@dataclass
class Database:
    """One database, reachable by the workers (env) and by the harness (plain SQL)."""

    mode: str  # django | standalone
    kind: str  # pg | sqlite | libsql
    name: str  # database name, or file path
    pg_url: str | None = None
    _conn: object = field(default=None, repr=False)
    proxy_port: int | None = None  # the workers go through a proxy on this port, not the harness

    def env(self) -> dict[str, str]:
        if self.mode == "standalone":
            url = self.dsn if self.kind == "pg" else f"sqlite:///{self.name}"
            if self.proxy_port:
                p = urlparse(url)
                login = p.netloc.rpartition("@")[0]
                url = p._replace(netloc=f"{login}@127.0.0.1:{self.proxy_port}").geturl()
            return {"SQLERY_DATABASE_URL": url}
        if self.kind == "pg":
            p = urlparse(self.pg_url)
            settings = {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": self.name,
                "USER": unquote(p.username or ""),
                "PASSWORD": unquote(p.password or ""),
                "HOST": "127.0.0.1" if self.proxy_port else p.hostname or "",
                "PORT": str(self.proxy_port or p.port or ""),
                "CONN_MAX_AGE": 600,
            }
        else:
            engine = {
                "sqlite": "django.db.backends.sqlite3",
                "libsql": "sqlery.django_sqlery.libsql_backend",
            }[self.kind]
            settings = {"ENGINE": engine, "NAME": self.name}
        return {
            "DJANGO_SETTINGS_MODULE": "parity_settings",
            "PARITY_DJANGO_DB": json.dumps(settings),
        }

    @property
    def dsn(self) -> str:
        return urlparse(self.pg_url)._replace(path=f"/{self.name}").geturl()

    def connect(self):
        """A new harness connection (autocommit); used for snapshots, waits and locks."""
        if self.kind == "pg":
            import psycopg

            return psycopg.connect(
                self.dsn, autocommit=True, connect_timeout=5, application_name="parity-harness"
            )
        conn = sqlite3.connect(self.name, timeout=20, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=20000")
        return conn

    def query(self, sql: str, params=()) -> list[dict]:
        """Rows as dicts. Placeholders are written ``%s``. Survives a database restart."""
        deadline = time.monotonic() + 30
        while True:
            try:
                conn = self.connect()
                try:
                    cur = conn.execute(sql if self.kind == "pg" else sql.replace("%s", "?"), params)
                    if cur.description is None:
                        return []
                    names = [d[0] for d in cur.description]
                    return [dict(zip(names, row)) for row in cur.fetchall()]
                finally:
                    conn.close()
            except Exception as e:
                transient = type(e).__name__ == "OperationalError" and "syntax" not in str(e)
                if not transient or "no such" in str(e) or time.monotonic() > deadline:
                    raise
                time.sleep(0.1)

    def tables(self) -> list[str]:
        """Every sqlery relation holding rows (partitions are reported through their parent)."""
        if self.kind == "pg":
            rows = self.query(
                "SELECT c.relname AS name FROM pg_class c"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = 'public' AND c.relkind IN ('r','p') AND NOT c.relispartition"
            )
        else:
            rows = self.query("SELECT name FROM sqlite_master WHERE type = 'table'")
        return sorted(r["name"] for r in rows if r["name"].startswith("sqlery"))

    def drop(self) -> None:
        if self.kind == "pg":
            import psycopg

            with psycopg.connect(self.pg_url, autocommit=True) as conn:
                conn.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')
        else:
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(self.name + suffix).unlink(missing_ok=True)


class Factory:
    """Builds the schema once per (mode, kind) with sqlery's own migrations, then copies it."""

    def __init__(self, root: Path, pg_url: str | None):
        self.root = root
        self.pg_url = pg_url
        self._templates: dict[tuple[str, str], Database] = {}
        self._tag = uuid.uuid4().hex[:8]
        self._copy_lock = threading.Lock()

    def supported(self, mode: str, kind: str) -> str | None:
        """Why this combination cannot run, or None."""
        if kind == "libsql":
            if mode != "django":
                return "sqlery supports libSQL in Django mode only"
            try:
                import libsql  # noqa: F401
            except ImportError:
                return "the libsql extra is not installed"
        if kind == "pg" and not self.pg_url:
            return "no PostgreSQL URL (SQLERY_PARITY_PG_URL)"
        return None

    def _template(self, mode: str, kind: str) -> Database:
        with _template_lock:
            if (mode, kind) in self._templates:
                return self._templates[(mode, kind)]
            workdir = self.root / f"template-{mode}-{kind}"
            workdir.mkdir(parents=True)
            config = workdir / "config.json"
            config.write_text(json.dumps({"TRIGGER_MODE": "disabled", "LOG_DIR": str(workdir)}))
            if kind == "pg":
                import psycopg

                name = f"parity_{self._tag}_tpl_{mode}"
                with psycopg.connect(self.pg_url, autocommit=True) as conn:
                    conn.execute(f'CREATE DATABASE "{name}"')
            else:
                name = str(workdir / "db.sqlite3")
            db = Database(mode, kind, name, self.pg_url)
            env = {**base_env(workdir, config), **db.env()}
            if mode == "django":
                cmd = [sys.executable, "-m", "django", "migrate", "-v", "0"]
            else:
                code = (
                    "import os; from sqlery.compat import initialize;"
                    "initialize(database_url=os.environ['SQLERY_DATABASE_URL'], enable_daemon=False)"
                )
                cmd = [sys.executable, "-c", code]
            done = subprocess.run(cmd, env=env, cwd=workdir, capture_output=True, text=True)
            if done.returncode:
                raise Unavailable(f"cannot build the {mode}/{kind} schema:\n{done.stderr[-3000:]}")
            if kind != "pg":  # fold the WAL into the file so that a plain copy is complete
                conn = sqlite3.connect(name)
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.close()
            self._templates[(mode, kind)] = db
            return db

    def fresh(self, mode: str, kind: str, workdir: Path) -> Database:
        template = self._template(mode, kind)
        if kind == "pg":
            import psycopg

            name = f"parity_{self._tag}_{uuid.uuid4().hex[:10]}"
            with self._copy_lock, psycopg.connect(self.pg_url, autocommit=True) as conn:
                conn.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template.name}"')
        else:
            name = str(workdir / "db.sqlite3")
            shutil.copyfile(template.name, name)
        return Database(mode, kind, name, self.pg_url)

    def close(self) -> None:
        for db in self._templates.values():
            db.drop()
