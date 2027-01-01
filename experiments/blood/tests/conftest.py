"""Servers and the probe for the integration tests of `db`. `make test` runs them."""

import json
import os
import subprocess
import time
from pathlib import Path

import psycopg
import pytest

PROBE = os.environ.get("SQLERY_DB_PROBE", str(Path(__file__).parent / "probe.bin"))
PREFIX = "blooddb_test"
IMAGES = {"pg15": "postgres:15", "pg18": "postgres:18-alpine"}
# Below 32768, where the kernel starts to hand out ports for outgoing connections.
PORTS = {"pg15": 15915, "pg18": 15918}
PASSWORD = "s3cret/p@ss word"

SETUP = """
set -e
cd "$PGDATA"
cp /certs/server.* .
chmod 600 server.key
cat > pg_hba.conf <<HBA
local all all trust
hostssl all tls_user all scram-sha-256
host all md5_user all md5
host all all all scram-sha-256
HBA
sed -i '/^host all all all/i host all tls_user all reject' pg_hba.conf
cat >> postgresql.conf <<CONF
ssl = on
deadlock_timeout = 200ms
CONF
psql -v ON_ERROR_STOP=1 -U postgres <<SQL
CREATE ROLE tls_user LOGIN PASSWORD 'tls';
SET password_encryption = 'md5';
CREATE ROLE md5_user LOGIN PASSWORD 'md5';
SQL
"""


def _docker(*args, **kw):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, **kw).stdout.strip()


class Server:
    def __init__(self, name, sockets):
        self.name, self.container, self.port = name, f"{PREFIX}_{name}", PORTS[name]
        self.sockets = sockets

    def start(self):
        subprocess.run(["docker", "rm", "-f", self.container], capture_output=True)
        init = self.sockets.parent / f"init_{self.name}"
        init.mkdir()
        (init / "10.sh").write_text(SETUP)
        subprocess.run(
            ["openssl", "req", "-new", "-x509", "-days", "2", "-nodes", "-subj", "/CN=localhost", "-out", init / "server.crt", "-keyout", init / "server.key"],
            check=True, capture_output=True,
        )  # fmt: skip
        os.chmod(init / "server.key", 0o644)
        os.chmod(self.sockets, 0o777)
        _docker(
            "run", "-d", "--name", self.container, "-e", f"POSTGRES_PASSWORD={PASSWORD}",
            "-p", f"127.0.0.1:{self.port}:5432", "-p", f"[::1]:{self.port}:5432",
            "-v", f"{init}:/docker-entrypoint-initdb.d:ro", "-v", f"{init}:/certs:ro", "-v", f"{self.sockets}:/var/run/postgresql",
            IMAGES[self.name],
        )  # fmt: skip
        self.wait()

    def wait(self):
        for _ in range(150):
            try:
                psycopg.connect(self.dsn(), connect_timeout=2).close()
                return
            except psycopg.OperationalError:
                time.sleep(0.2)
        raise RuntimeError(_docker("logs", self.container))

    def dsn(self, **extra):
        return psycopg.conninfo.make_conninfo(
            **{"host": "127.0.0.1", "port": self.port, "user": "postgres", "password": PASSWORD, "dbname": "postgres", **extra}
        )

    def kill(self):
        _docker("kill", self.container)

    def restart(self):
        _docker("start", self.container)
        self.wait()

    def stop(self):
        subprocess.run(["docker", "stop", self.container], capture_output=True)  # which also removes its socket files
        subprocess.run(["docker", "rm", "-f", "-v", self.container], capture_output=True)


class Failed(Exception):
    def __init__(self, answer):
        super().__init__(answer)
        self.kind, self.code, self.message = answer["error"], answer.get("code"), answer.get("message")
        self.transient, self.lost, self.constraint = answer.get("transient"), answer.get("lost"), answer.get("constraint")


class Probe:
    """One probe process with one connection."""

    def __init__(self, engine=None, target=None, env=None, **options):
        self.process = subprocess.Popen(
            [PROBE], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, **(env or {})}
        )
        if engine:
            self.open(engine, target, **options)

    def send(self, op, **request):
        self.process.stdin.write(json.dumps({"op": op, **request}) + "\n")
        self.process.stdin.flush()

    def receive(self):
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError(f"probe ended: {self.process.wait()} {self.process.stderr.read()}")
        answer = json.loads(line)
        if "error" in answer:
            raise Failed(answer)
        return answer

    def ask(self, op, **request):
        self.send(op, **request)
        return self.receive()

    def open(self, engine, target, **options):
        self.ask("open", engine=engine, target=str(target), **options)

    def run(self, sql, *params):
        return self.ask("run", sql=sql, params=list(params))

    def rows(self, sql, *params):
        return self.run(sql, *params)["rows"]

    def end(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.close()
                self.process.wait(10)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                self.process.kill()
                self.process.wait()
        self.process.stdout.close()
        self.process.stderr.close()


@pytest.fixture(scope="session", params=list(IMAGES))
def server(request, tmp_path_factory):
    sockets = tmp_path_factory.mktemp("s", numbered=True)
    s = Server(request.param, sockets)
    s.start()
    yield s
    s.stop()


@pytest.fixture
def probe():
    """Starts probes and ends them after the test."""
    started = []

    def start(*args, **kw):
        p = Probe.__new__(Probe)
        started.append(p)
        p.__init__(*args, **kw)
        return p

    yield start
    for p in started:
        p.end()


@pytest.fixture
def pg(server, probe):
    p = probe("postgres", server.dsn())
    p.server = server
    return p
