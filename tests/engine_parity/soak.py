"""Minutes of work with random kills: no job lost, none run twice, nothing leaked.

    python -m tests.engine_parity.soak --candidate '<command>' --mode django --db pg --seconds 180

``--workers 3`` starts that many candidates, ``--mixed`` adds as many of today's workers. One more
candidate is never killed itself (only its children and its host are); its descriptors, memory and
children are watched. Exit status 1 if anything is wrong.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shlex
import shutil
import signal
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from .databases import Factory
from .runner import REFERENCE, Engine, Run, Scenario


def children(pid: int) -> list[int]:
    try:
        return [int(p) for p in Path(f"/proc/{pid}/task/{pid}/children").read_text().split()]
    except OSError:
        return []


def usage(pid: int) -> tuple[int, int, int]:
    """Descriptors, resident KiB, zombie children."""
    status = Path(f"/proc/{pid}/status").read_text()
    rss = int(status.split("VmRSS:")[1].split()[0])
    dead = 0
    for child in children(pid):
        try:
            dead += Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
        except OSError:
            pass
    return len(os.listdir(f"/proc/{pid}/fd")), rss, dead


def tasks(run: Run, worker, depth: int = 2) -> list[int]:
    """The processes that run jobs, below a worker (Python: children; native: grandchildren)."""
    found, level = [], [worker.pid]
    for _ in range(depth):
        level = [c for p in level for c in children(p)]
        found += level
    recorded = {a["child_pid"] for a in run.db.query("SELECT child_pid FROM sqlery_job_attempt")}
    return [p for p in found if p in recorded]


KINDS = {  # task, arguments, retries, how often
    "ok": ({}, 0, 40),
    "ok_slow": ({"seconds": 0.3}, 0, 20),
    "boom": ({}, 0, 10),
    "fail_until": ({"succeed_at": 1}, 2, 15),
    "big": ({"size": 400_000}, 0, 10),
    "leave": ({}, 0, 5),
}


def soak(run: Run, options) -> list[str]:
    dice = random.Random(options.seed)
    end = time.monotonic() + options.seconds
    count = options.workers
    steady = run.worker("steady")
    for i in range(count * (2 if options.mixed else 1)):
        run.worker(f"w{i}")
    killable = run.workers[1:]
    samples, kills, number, started = [], Counter(), 0, len(run.workers)
    next_kill, next_sample = time.monotonic() + 3, time.monotonic() + options.seconds * 0.2
    weights = [k[2] for k in KINDS.values()]
    while time.monotonic() < end:
        for _ in range(dice.randint(1, 6)):
            kind = dice.choices(list(KINDS), weights)[0]
            kwargs, retries, _ = KINDS[kind]
            name = "ok" if kind == "ok_slow" else kind
            path = "os._exit" if kind == "leave" else name
            fields = {"kwargs": {"_args": [3]}, "tag": False} if kind == "leave" else {"kwargs": kwargs}
            run.job(f"{kind}-{number}", path, max_retries=retries, retry_backoff=0.2, **fields)
            number += 1
        time.sleep(dice.uniform(0.05, 0.4))
        now = time.monotonic()
        if now >= next_sample:
            samples.append(usage(steady.pid))
            next_sample = now + 5
        if now < next_kill:
            continue
        next_kill = now + dice.uniform(0.5, 3)
        what = dice.choice(["child", "child", "worker", "stop", "middle", "session"])
        if what == "child":
            victims = tasks(run, dice.choice(run.workers[:1] + killable))
            if victims:
                _kill(dice.choice(victims))
                kills[what] += 1
        elif what == "middle":  # the native engine's Python host; a Python worker has none
            worker = dice.choice([steady, *killable])
            hosts = [p for p in children(worker.pid) if b"sqlery-engine" in _exe(worker.pid)]
            if hosts:
                _kill(hosts[0])
                kills[what] += 1
        elif what == "session" and run.kind == "pg":
            run.db.query(
                "SELECT pg_terminate_backend(pid) FROM (SELECT pid FROM pg_stat_activity WHERE "
                "datname = current_database() AND pid <> pg_backend_pid() ORDER BY random() LIMIT 1) x"
            )
            kills[what] += 1
        elif what in ("worker", "stop"):
            i = dice.randrange(len(killable))
            old = killable[i]
            if what == "worker":
                old.kill()
            else:
                old.send(signal.SIGTERM)
                if (code := old.wait_exit(40)) != 0:
                    raise AssertionError(f"{old.label} ended with {code} after SIGTERM")
            kills[what] += 1
            # the same engine again: the n-th worker gets the n-th engine
            fresh = Run.worker
            engines, run.engines = run.engines, [old.engine]
            killable[i] = fresh(run, f"w{started}")
            run.engines = engines
            started += 1
    trouble = settle(run, options.settle)
    samples.append(usage(steady.pid))
    print(f"{number} jobs, kills {dict(kills)}, steady worker (fds, KiB, zombies): {samples[0]} -> {samples[-1]}")
    if not steady.alive():
        trouble.append("the steady worker is gone")
    if samples[-1][0] > samples[0][0] + 2:
        trouble.append(f"descriptors grow: {[s[0] for s in samples]}")
    if samples[-1][1] > samples[0][1] * 1.3 + 2048:
        trouble.append(f"memory grows: {[s[1] for s in samples]} KiB")
    if samples[-1][2] > 1:
        trouble.append(f"zombie processes: {samples[-1][2]}")
    for worker in run.workers:
        if worker.alive():
            worker.send(signal.SIGTERM)
            if (code := worker.wait_exit(40)) != 0:
                trouble.append(f"{worker.label} ended with {code} after SIGTERM")
    time.sleep(1)
    left = run.processes()
    if left:
        trouble.append(f"processes left: {[(p, _exe(p)) for p in left]}")
    return trouble + verify(run)


def _exe(pid: int) -> bytes:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return b""


def _kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def settle(run: Run, seconds: float) -> list[str]:
    """Wait until nothing is queued or running."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        left = run.db.query("SELECT id FROM sqlery_queued_job")
        if not left:
            return []
        time.sleep(1)
    rows = run.db.query("SELECT id, status, termination_reason FROM sqlery_job_all")
    left_ids = {r["id"] for r in left}
    return [f"never finished: {[r for r in rows if r['id'] in left_ids][:10]} ({len(left)} in all)"]


def verify(run: Run) -> list[str]:
    trouble = []
    rows = run.db.query("SELECT id, parent_job_id, status, error, retry_count FROM sqlery_job_all")
    seen = Counter(r["id"] for r in rows)
    trouble += [f"job {i} has {n} rows" for i, n in seen.items() if n > 1]
    by_id = {r["id"]: r for r in rows}
    lost = [label for label, i in run.jobs.items() if i not in by_id]
    if lost:
        trouble.append(f"lost: {lost[:10]} ({len(lost)} in all)")
    retries = Counter(r["parent_job_id"] for r in rows if r["parent_job_id"])
    trouble += [f"job {i} has {n} retries" for i, n in retries.items() if n > 1]
    starts, ends = Counter(), Counter()
    for e in run.events():
        starts[e.get("tag")] += e["event"] == "start"
        ends[e.get("tag")] += e["event"] == "end"
    heirs = {r["parent_job_id"]: r["id"] for r in rows if r["parent_job_id"]}
    attempts = Counter(
        a["job_id"] for a in run.db.query("SELECT job_id FROM sqlery_job_attempt")
    )
    for label, i in run.jobs.items():
        chain, at = [], i
        while at in by_id and at not in chain:
            chain.append(at)
            at = heirs.get(at)
        runs = sum(attempts[j] for j in chain)
        if starts[label] > runs or runs > len(chain):
            trouble.append(f"{label}: ran {starts[label]} times, {runs} attempts, {len(chain)} rows")
        last = by_id[chain[-1]]["status"] if chain else None
        if last == "success" and starts[label] < 1:
            trouble.append(f"{label}: success without a run")
        if label.startswith("ok") and last == "success" and ends[label] != 1:
            trouble.append(f"{label}: success with {ends[label]} ends")
        if label.startswith("fail_until") and last != "success":
            error = by_id[chain[-1]]["error"]
            if "attempt" in error:  # a kill may end a chain, an exception must not
                trouble.append(f"{label}: its retry is missing ({error})")
    print("results", dict(Counter((r["status"], r["error"][:40] if r["status"] == "failed" else "") for r in rows)))
    return trouble


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--mode", default="django")
    parser.add_argument("--db", default="sqlite")
    parser.add_argument("--seconds", type=float, default=180)
    parser.add_argument("--settle", type=float, default=150)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--mixed", action="store_true")
    parser.add_argument("--pool", default="prefork")
    parser.add_argument("--recycle", type=int, default=50, help="WORKER_MAX_TASKS_PER_CHILD")
    parser.add_argument("--notify", action="store_true")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--keep", action="store_true")
    options = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="sqlery-soak-"))
    factory = Factory(root, os.environ.get("SQLERY_PARITY_PG_URL"))
    candidate = Engine("candidate", shlex.split(options.candidate))
    engines = [candidate] * (1 + options.workers)
    if options.mixed:
        engines += [Engine("reference", REFERENCE)] * options.workers
    config = {
        "WORKER_ALIVE_TIMEOUT": 8,
        "WORKER_POOL": options.pool,
        "WORKER_MAX_TASKS_PER_CHILD": options.recycle,
        "PARTITION_MAINTENANCE_INTERVAL_MINUTES": 1,
        "SQLERY_PG_NOTIFY": options.notify,
    }
    spec = Scenario("soak", lambda run: None, (), config, (options.mode,), (options.db,), True, True, True, True, 60, 60)
    trouble: list[str] = []
    spec.func = lambda run: trouble.extend(soak(run, options))
    run = Run(spec, options.mode, options.db, engines, factory, root / "run")
    run.skip_snapshot()
    outcome = run.execute()
    if outcome.error:
        trouble.append(outcome.error)
    trouble += outcome.violations
    factory.close()
    print(json.dumps(trouble[:40], indent=1) if trouble else "OK", f"seed {options.seed}")
    if options.keep:
        print(root)
    else:
        shutil.rmtree(root, ignore_errors=True)
    return 1 if trouble else 0


if __name__ == "__main__":
    sys.exit(main())
