# What looks wrong today

Found while writing the inventory. Parity copies what Python does. What Python has fixed since says so, and the native engine follows the fixed behavior. "D" is Django, "S" standalone.

To reproduce, run the scenario with today's worker on both sides and look at the rows it keeps:
`python -m tests.engine_parity run -k '^<scenario>\[' --dbs sqlite --keep`

## Reproduced

| Id | What happens | Where | Scenario |
|---|---|---|---|
| B1 | **Fixed in 0.37.0 (#78).** Before: A task that ends its process with status 0 (`os._exit(0)`) stays `running` for good; the worker prints `[SUCCESS]` and carries on. The worker's own sweep does not catch it. It also holds the queue lock while its worker lives. | `core/worker.py:1576` | `child_exits_zero` |
| B2 | **Fixed after 0.37.0 (#85).** Before: A five-argument `on_failure` callback gets `None` for exception type, value and traceback. The in-process path (`execute_job`) passes them. | `core/worker.py:473` | `callbacks` |
| B3 | **Fixed in 0.37.0 (#79).** D: a job that fails once and is going to be retried fails its dependents at once, even if the retry succeeds. S: they wait and run. | `django_sqlery/models.py` `mark_failed` | `dependency_that_retries` |
| B4 | **Fixed in 0.37.0 (#80).** Before: Coroutine tasks: signals fire before the coroutine runs, so a failing one reports `task_success` and `task_postrun` with `SUCCESS`, and never `task_failure`. With `_cache_key` the cache stores `"<coroutine object ... at 0x...>"`, and the next job **succeeds with that text as its result**. | `core/worker.py:389`, `core/execution.py:162` | `coroutine_signals`, `cached_coroutine` |
| B5 | **Fixed after 0.37.0 (#98: `RETRY_ON_CRASH`, off by default, makes `max_retries` cover crashes).** Before: A crash of the child is never retried, whatever `max_retries` says. The same holds for the parent safety net. Only `acks_late` with `reject_on_worker_lost` runs a crashed job again. Possibly intended. A signal is reported as "exited with status 1". | `core/worker.py:1609`, `:1425` | `child_crashes`, `parent_safety_net` |
| B6 | **Fixed after 0.37.0 (#85).** Before: `soft_time_limit` on a job without a timeout of its own removes the default hard limit. If the task catches the soft limit it can run on until the safety net. | `core/execution.py:117` | `soft_limit_drops_default_limit` |
| B7 | **Fixed after 0.37.0 (#85).** Before: With `NODE_ID` set, "is this worker's process gone?" is not asked where it should be, in both modes, because two names for the node are in use. The zombie sweep compares the worker row with `NODE_ID`, the dead-worker sweep compares it with the host name. S writes the host name into the row (zombie sweep blind); D writes `NODE_ID` (dead-worker sweep blind). Both then wait for silence, and a worker's sweep comes only every 5 minutes. | `fastapi_sqlery/backend.py:1437`, `core/worker_pool.py:75`, `core/daemon.py:913` | `lease_takeover`, `crash_body_both` (compare D and S) |
| B8 | **Fixed after 0.37.0 (#85).** Before: S: `initialize()` resets `WORKER_QUEUES` to `["default"]`, so a value set earlier with `set_config` is lost and a worker without `SQLERY_WORKER_QUEUES` serves `default` only. | `compat/__init__.py` `initialize` | script below |
| B10 | **Fixed after 0.37.0 (#85).** Before: A retry loses `ttl` (and, from reading, webhook settings and `scheduled_task_id`). | `core/worker.py:627` | `retry_backoff` |
| B12 | **Fixed after 0.37.0 (#85).** Before: S: the daemon's purge of dead worker rows calls `worker.delete()`, which SQLModel rows do not have; the error is swallowed and rows pile up. | `core/daemon.py:1114` | script below |
| B13 | **Fixed after 0.37.0 (#85).** Before: D: `job.id` in a callback is the text of a tuple, `(datetime.datetime(...), 814692263582544285)`, when the job has no `job_name`. The primary key became composite. | `core/execution.py:45` | `callbacks` |
| B14 | **Fixed after 0.37.0 (#85: the leader's sweep closes them).** Before: D: the claim writes a `started` registry row that this worker never closes: `exited_at` stays empty and no `finished` / `failed` row follows. The closing code (`core/claiming.py` `release_job`) has no caller here. | `core/claiming.py:546` | `results` |
| B15 | **Fixed in 0.37.0 (#83).** Before: PostgreSQL: if the error text contains a NUL character, storing the failure fails as well. The job ends as `Child process exited with status 1`; the real error is lost and retries are skipped (B5). | `core/worker.py:488` | `unstorable_results` |
| B16 | **Fixed in 0.37.0 (#82).** **libSQL: a write conflict can kill the worker** (exit 1). `retry_on_db_error` answers `database is locked` by closing all connections, also when it sits inside a transaction, and calls the function again on the closed one. On SQLite that second call fails with an ordinary error which is logged. The libSQL driver panics instead (`pyo3_runtime.PanicException`, a `BaseException`), which nothing catches. Seen 3 times out of 3 when another process wrote to the worker's row during its tick. | `core/db_resilience.py:110`, `django_sqlery/libsql_backend/base.py:160` | script below |
| B17 | **Fixed in 0.37.0 (#81).** **S on PostgreSQL: the worker never creates a partition after start-up.** `CREATE TABLE ... FOR VALUES FROM (%s) TO (%s)` is sent with bound parameters, which PostgreSQL refuses in DDL (`there is no parameter $1`). D's cursor puts the values into the text, so it works there. The step is logged as an error on every pass. Partitions are only made when a process starts; one that runs longer than `SQLERY_PARTITION_PREMAKE` days (7) puts its rows into the default partition. The daemon calls the same function. | `core/partitioning.py:240` | `partitions_standalone` (`--slow`) |
| B18 | **Fixed after 0.37.0 (#102).** Before: S: the daemon's zombie sweep fails a healthy job that was just claimed, because a claim does not write the worker row, which still names the job before. Now "moved on" counts only if the worker's last beat is not older than the claim (ZS-4a); a missing time counts as before. **The native engine never had this**: its sweep is the worker's own (MAINT-1), which in Python too leaves ZS-4 out. But the Python daemon judges native workers as well, so with the old daemon their jobs were failed. | `contract/zombie_sweep.py` `beat_after_claim`, `core/maintenance.py:58` | `sweep_after_claim` |

B8 and B12, before they were fixed:

```python
# PYTHONPATH=src SQLERY_DATABASE_URL=sqlite:////tmp/x.db python this.py
import os
from sqlery.compat import get_config, initialize, set_config
from sqlery.core.models import Worker

set_config("WORKER_QUEUES", ["mail"])
initialize(database_url=os.environ["SQLERY_DATABASE_URL"], enable_daemon=False)
print(get_config("WORKER_QUEUES"))  # ['default']
print(hasattr(Worker, "delete"))    # False
```

B16:

```python
# PYTHONPATH=src NODE_ID=n python this.py sqlery.django_sqlery.libsql_backend
#   -> PanicException; with django.db.backends.sqlite3 -> ProgrammingError
import sys, tempfile
from pathlib import Path
from django.conf import settings

path = Path(tempfile.mkdtemp()) / "q.db"
settings.configure(
    DATABASES={"default": {"ENGINE": sys.argv[1], "NAME": str(path)}},
    INSTALLED_APPS=["sqlery.django_sqlery"], USE_TZ=True, BASE_DIR=path.parent, DJANGO_SQL_JOBS={},
)
import django
django.setup()
from django.core.management import call_command
from django.db import connection
from sqlery.compat import get_backend
from sqlery.django_sqlery.models import Worker

call_command("migrate", verbosity=0)
backend = get_backend()
backend.update_worker_heartbeat("worker_n_1", "idle")
other = connection.copy("other")
with backend.idle_transaction():
    connection.cursor().execute("COMMIT")
    connection.cursor().execute("BEGIN")
    list(Worker.objects.all())                       # reads first, as a tick does
    with other.cursor() as cur:
        cur.execute("UPDATE sqlery_worker SET jobs_processed = 1")
    backend.update_worker_heartbeat("worker_n_1", "idle")
```

## From reading only, not reproduced

| Id | What | Where |
|---|---|---|
| B9 | **Fixed in 0.37.0 (#85, #89): the claim is one transaction that holds the write lock from its start.** D on SQLite does not check the queue lock again under the write lock. Two workers could both claim a serial job in the same instant; the check after the claim (QLOCK-4) should release one of them, or both. | `core/claiming.py:415` |
| B11 | **Fixed in 0.37.0 (#84).** Before: D: the LISTEN connection is built from NAME, HOST, PORT, USER and PASSWORD. `OPTIONS` (`sslmode`, `service`, `passfile`...) is left out, so NOTIFY can fail, or connect without the required TLS, where the ORM works. | `core/worker.py:1919` |

## Worth knowing, not bugs

- A result refused by the version fence alone (someone raised `version` but left the attempt open) leaves the job `running` until its worker is gone (`version_moved_on`).
- S stores SQLAlchemy's error text, including the statement and its parameters, as the job's error when a result cannot be stored. A native engine will not produce that text by itself. The harness replaces the statement by a mark but expects the mark.
- `DEFAULTS` says a worker serves `high, default, low`; the worker's own reader does not use `DEFAULTS` and serves `default`.
- The error texts for ttl, and the length kept in `runs`, differ between the modes.
