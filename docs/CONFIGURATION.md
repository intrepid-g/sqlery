# Configuration Guide

This guide covers all configuration options for sqlery.

## Table of Contents

- [Backend Configuration](#backend-configuration)
- [Queue Configuration](#queue-configuration)
- [Worker Configuration](#worker-configuration)
- [Job Options](#job-options)
- [Security](#security)
- [Performance Tuning](#performance-tuning)

---

## Backend Configuration

Standalone mode picks its backend from a database URL. Call `initialize()` once per
process. It builds the engine and creates the tables. (`sqlery.backends.BackendFactory`
was removed in v0.13.) In Django mode, use the Django `DATABASES` setting instead.

### Connection Strings

Sqlery supports PostgreSQL and SQLite via connection strings.

#### SQLite

```python
from sqlery.compat import initialize

# File-based (relative to the working directory)
initialize(database_url='sqlite:///jobs.db')

# Absolute path
initialize(database_url='sqlite:////absolute/path/to/jobs.db')

# In-memory (one process only, testing only)
initialize(database_url='sqlite:///:memory:')
```

#### PostgreSQL

```python
# Basic connection
initialize(database_url='postgresql://user:pass@localhost/dbname')

# With port
initialize(database_url='postgresql://user:pass@localhost:5432/dbname')

# With additional options
initialize(
    database_url='postgresql://user:pass@localhost/dbname?sslmode=require&connect_timeout=10'
)
```

Pool tuning: `initialize(..., pool_size=5, max_overflow=10, pool_timeout=30, pool_recycle=1800)`.

### Environment Variable

The `sqlery` and `sqlery-worker` commands read `SQLERY_DATABASE_URL`
(or `DATABASE_URL`). They initialize the database themselves:

```bash
export SQLERY_DATABASE_URL=sqlite:///jobs.db
sqlery-worker --queues default
sqlery jobs list
```

### Sync vs Async

`get_backend()` returns the sync backend that `@job`, `enqueue()` and the worker use.
For async code, use `sqlery.fastapi_sqlery.database.get_async_engine(url)`.

### Database Initialization

`initialize()` creates all tables. No extra step is needed:

```python
from sqlery.compat import initialize, get_backend

initialize(database_url='sqlite:///jobs.db')
backend = get_backend()
```

For schema changes on PostgreSQL, use `sqlery migrate upgrade` (Alembic).

---

## Queue Configuration

### Backend

Queues use the backend that `initialize()` set up. No `Queue.configure()` call is needed:

```python
from sqlery import get_queue

queue1 = get_queue('emails')
queue2 = get_queue('reports')
```

### Queue Naming

Choose descriptive queue names:

```python
get_queue('emails')        # Email sending tasks
get_queue('reports')       # Report generation
get_queue('high-priority') # Urgent tasks
get_queue('low-priority')  # Background cleanup
```

### Default Timeout

Set default timeout for all jobs in a queue:

```python
queue = Queue(
    name='emails',
    backend=backend,
    default_timeout=300  # 5 minutes
)
```

---

## Worker Configuration

### Basic Worker

```python
from sqlery import Worker

worker = Worker(
    queues=['default'],  # Queue names to process
    backend=backend
)
worker.run()  # Runs until SIGTERM / SIGINT
```

### Multiple Queues

Workers can process multiple queues:

```python
worker = Worker(
    queues=['high-priority', 'default', 'low-priority'],
    backend=backend
)
```

**Order matters**: Worker processes queues in order, giving priority to earlier queues.

### A Fixed Number of Jobs

Process some jobs, then exit:

```python
worker = Worker(queues=['default'], backend=backend)
worker.run(max_jobs=100)
```

### Poll Interval

Control how often worker checks for new jobs:

```python
# Django: a key of settings.DJANGO_SQL_JOBS. Standalone: set_config, before the worker starts.
from sqlery.compat import set_config

set_config('WORKER_POLL_INTERVAL', 1)  # Check every second (default: 5)
```

**Trade-offs**:
- Lower = more responsive, more database queries
- Higher = less responsive, fewer database queries

### Worker ID

Customize worker identification:

```bash
export NODE_ID=prod-1  # the worker is then named worker_prod-1_<pid>
```

**Default**: the hostname. See `NODE_ID` in [ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md).

### Async Worker

Runs `async` jobs in one event loop, up to `concurrency` at once:

```python
import asyncio
from sqlery.compat import initialize
from sqlery.core.async_worker import AsyncWorker
from sqlery.fastapi_sqlery.async_backend import SQLAlchemyAsyncBackend
from sqlery.fastapi_sqlery.database import get_async_engine

DATABASE_URL = 'sqlite:///jobs.db'

async def main():
    initialize(database_url=DATABASE_URL)  # creates the tables
    get_async_engine(DATABASE_URL)
    worker = AsyncWorker(
        SQLAlchemyAsyncBackend(),
        queues=['default'],
        poll_interval=1.0,
        concurrency=10,
    )
    await worker.run()  # Until SIGTERM / SIGINT; run(max_jobs=100) stops after 100 jobs

asyncio.run(main())
```

In Django mode pass `DjangoAsyncBackend()` (`sqlery.django_sqlery.async_backend`) instead; the two
database calls are not needed.

### Worker Pool: prefork or fork-per-job

`WorkerProcess` (what `sqlery-worker`, the daemon's pool and `manage.py daemon` run) never
executes a job in its own process. The parent claims jobs, heartbeats, renews leases, polls
revokes and enforces the timeout. `WORKER_POOL` decides what kind of child runs the job (#161):

| | `"prefork"` (default) | `"fork"` |
| --- | --- | --- |
| Modelled on | Celery's default `prefork` pool | RQ's work horse |
| Child process | One long-lived child per worker runs job after job | A new child is forked for every job |
| Recycled | After `WORKER_MAX_TASKS_PER_CHILD` jobs, or once its max RSS passes `WORKER_MAX_MEMORY_PER_CHILD` KiB (both default `None` = never, as in Celery) | After every job |
| Cost per job | Two pipe writes. Modules imported by a task and DB connections stay warm | A fork, a fresh DB connection in the child, and the parent reconnects |
| Isolation | Memory a task leaks stays until the child is recycled; module-level state carries over between jobs | Complete |
| Hard timeout, revoke, crash | The child's process group is killed and the next job gets a fresh child | The child's process group is killed |

```python
DJANGO_SQL_JOBS = {
    "WORKER_POOL": "prefork",              # or "fork" for RQ semantics
    "WORKER_MAX_TASKS_PER_CHILD": None,    # e.g. 1000 to bound leaks; 1 behaves like "fork"
    "WORKER_MAX_MEMORY_PER_CHILD": None,   # KiB, e.g. 200_000
    "WORKER_DB_REUSE_MAX": None,           # None = WORKER_MAX_TASKS_PER_CHILD, else 100; 0 = never; 1 = every job
}
```

Standalone mode reads the same keys from `SQLERY_WORKER_POOL`, `SQLERY_WORKER_MAX_TASKS_PER_CHILD`,
`SQLERY_WORKER_MAX_MEMORY_PER_CHILD` and `SQLERY_WORKER_DB_REUSE_MAX`.

**DB connections follow the recycle rate.** With prefork, the child and the parent keep their
connections across jobs and force-refresh them every `WORKER_DB_REUSE_MAX` jobs. Left unset,
that is `WORKER_MAX_TASKS_PER_CHILD`, so connections are renewed when the child is. When neither
is set, that is every 100 jobs. Set it to `1` for a new connection for every job, or to `0` to
never force-close them.

**Nothing leaks from one job to the next.** After each job the prefork child resets its PostgreSQL
sessions: settings changed with `SET`, the role, temporary tables and advisory locks are gone.
Django's connection setup then runs again (time zone, role and your `connection_created` handlers,
which therefore run after every job). After a failed job the connections are closed instead. In
standalone mode this covers sqlery's own engine; engines your tasks create are yours to clean.

Around each job, and on every
iteration of the worker loop, only Django connections that are unusable are closed (an idle
connection is probed with `SELECT 1` before the child runs a job; one inside a transaction is
never closed; one whose autocommit a job left off is). Workers keep their own connection regardless of `CONN_MAX_AGE`, even at Django's
default of 0, so a worker opens O(1) sessions rather than two per job; `CONN_MAX_AGE` still
applies to web requests. SQLAlchemy connections are left to `pool_pre_ping` and
`POOL_RECYCLE`. The fork pool keeps its old per-job behaviour and ignores `WORKER_DB_REUSE_MAX`.

**Losing the database connection.** Both pools handle it the same way:

- A lost connection is discarded entirely (Django connections closed, the SQLAlchemy pool
  disposed), never reused. Statement errors such as a lock timeout or a deadlock don't count
  as connection loss.
- Reconnection uses exponential backoff with full jitter: a random delay up to
  `DB_RECONNECT_BACKOFF_BASE * 2**attempt` seconds, capped at `DB_RECONNECT_BACKOFF_MAX`
  (defaults `0.5` and `30`).
- A job is never re-run because a connection failed. If the task itself fails on it, the job
  fails like any other error, and only its own retry policy (`max_retries`, `autoretry_for`)
  can run it again.
- If the child loses its connection while recording a finished job's outcome, it hands the
  outcome to the worker parent (the supervisor). The parent reconnects and persists it, still
  fenced against the job's attempt and creating the retry if one is due. Success and failure
  callbacks are task code, so they don't run in that case.
- While the database stays unreachable, the worker claims nothing new and only probes for a
  connection. A job that is already running continues; heartbeat, lease and revoke-poll
  failures are logged, and the outcome is persisted once the database is back. On shutdown
  the parent stops retrying after a few attempts; the job's attempt then stays open and
  recovery settles it.

**Concurrency.** A worker runs one job at a time. `MAX_WORKERS_PER_NODE` (Celery's
`worker_concurrency`) sets how many run per node. Unset, it is the number of CPUs, as in Celery,
except that sqlery caps it to the CPUs the process may use (CPU affinity and a container's
cgroup CPU quota). A 2-CPU container on a 64-core host gets 2 workers, not 64.

**Setting the options.** Every option has a Celery default and can be set in four places;
the first one set wins:

| Where | Pool / recycling | Concurrency |
| --- | --- | --- |
| `WorkerProcess(...)` arguments | `pool=`, `max_tasks_per_child=`, `max_memory_per_child=`, `db_reuse_max=` | n/a |
| CLI flags | `--pool/-P`, `--max-tasks-per-child`, `--max-memory-per-child`, `--db-reuse-max` on `manage.py daemon start`, `manage.py rqworker`, `sqlery daemon start`, `sqlery worker run` | `--concurrency/-c` (`--workers/-w` on the Django commands) |
| Environment | `SQLERY_WORKER_POOL`, `SQLERY_WORKER_MAX_TASKS_PER_CHILD`, `SQLERY_WORKER_MAX_MEMORY_PER_CHILD`, `SQLERY_WORKER_DB_REUSE_MAX` (both modes) | `SQLERY_WORKER_CONCURRENCY` |
| Settings | `WORKER_POOL`, `WORKER_MAX_TASKS_PER_CHILD`, `WORKER_MAX_MEMORY_PER_CHILD`, `WORKER_DB_REUSE_MAX` | `MAX_WORKERS_PER_NODE` |

A CLI flag is exported to the environment, so it also reaches the worker processes the daemon spawns.

**Memory.** `WORKER_MAX_MEMORY_PER_CHILD` works like Celery's `worker_max_memory_per_child`.
After each job the child compares its peak resident set size (`ru_maxrss`, KiB) with the limit.
A job that pushes it over still completes, and then the child exits with a warning
(`exiting after exceeding memory limit (NKiB / MKiB)`) and is replaced. If the RSS can't be
read, an error is logged and the child is not recycled. The limit applies to the job child,
not the worker parent, as in Celery.

**How the daemon starts workers (`WORKER_START_METHOD`, #163).** With `"fork"` (the default),
the daemon forks one *launcher* process. The launcher imports the task modules, drops every
DB connection, freezes the garbage collector (`gc.freeze()`) and then forks each worker. So
the workers share the interpreter, Django or SQLAlchemy and your task modules copy-on-write,
as Celery's pool children share its main process. The launcher holds no DB connection, lease
or scheduler state, so a worker inherits none of the daemon's. With `"spawn"`, each worker is
a fresh interpreter (`python -m sqlery.core.worker_runner`), the behaviour before #163.

| | `"fork"` (default) | `"spawn"` |
| --- | --- | --- |
| Memory | Shared copy-on-write; task modules loaded once | Each worker loads everything again |
| Code after a deploy | What the daemon loaded: restart the daemon (as with Celery) | A respawned worker runs the code on disk |
| Platforms | Needs `os.fork` | Everywhere |

The launcher preloads `WORKER_PRELOAD_MODULES` (a list, or a comma-separated
`SQLERY_WORKER_PRELOAD_MODULES`). Left unset in Django mode, it preloads the `tasks` module of
every installed app that has one, which is what Celery's `app.autodiscover_tasks()` imports.
`[]` preloads nothing. A module that fails to import is logged and skipped. Set the start method
with `WORKER_START_METHOD`, `SQLERY_WORKER_START_METHOD` or `--start-method` on the daemon
commands.

Total memory of the daemon's process tree (PSS, so shared pages are counted once), with every
worker running a job. Measured on Linux in standalone mode with SQLite (Python 3.13). "Heavy"
is a task module that builds about 60 MiB of objects at import, standing in for pandas, a
model or a large lookup table.

| Workers | `spawn`, light tasks | `fork`, light tasks | `spawn`, heavy module | `fork`, heavy module |
| --- | --- | --- | --- | --- |
| 1 | 167 MiB | 136 MiB | 267 MiB | 241 MiB |
| 2 | 245 MiB | 171 MiB | 444 MiB | 272 MiB |
| 4 | 400 MiB | 236 MiB (-41%) | 799 MiB | 336 MiB (-58%) |

Each extra worker costs about 33 MiB with `fork`, against about 78 MiB with `spawn`, or 178 MiB
when every worker imports the heavy module itself. Memory a task allocates while it runs stays
in its prefork child until the child is recycled. Set `WORKER_MAX_MEMORY_PER_CHILD` (or
`WORKER_MAX_TASKS_PER_CHILD`) to bound it, exactly as with Celery.

---

## Job Options

### Priority

Higher priority jobs execute first:

```python
@job(priority=10)  # High priority
def urgent_task():
    pass

@job(priority=0)  # Default priority
def normal_task():
    pass

@job(priority=-5)  # Low priority
def cleanup_task():
    pass
```

**Range**: Any integer (higher = more urgent)

### Timeout

Maximum execution time:

```python
@job(timeout=300)  # 5 minutes
def long_running_task():
    pass

@job(timeout=30)  # 30 seconds
def quick_task():
    pass
```

**Units**: Seconds

**Behavior**: Worker terminates job after timeout.

### Retries

Automatic retry on failure:

```python
@job(max_retries=3, retry_backoff=2.0)
def flaky_task():
    # Will retry 3 times
    # Delays: 1s, 2s, 4s (exponential backoff)
    pass
```

**Parameters**:
- `max_retries`: Number of retry attempts
- `retry_backoff`: Backoff multiplier (default: 1.0)

**Backoff calculation**: `delay = retry_backoff ^ retry_count`

#### Crashes are not retried by default

`max_retries` covers a job that raised an exception or ran into its timeout. It does not cover a
job whose process died (out of memory, `kill -9`, `os._exit()`, a lost machine): nobody knows how
far that job got, so running it again could, for example, send a payment twice. The job fails.
Two settings change that:

| Setting | A crashed job is | Limit |
| --- | --- | --- |
| `RETRY_ON_CRASH` (default `False`) | retried like a failed one: a new job after the backoff | `max_retries` |
| `TASK_ACKS_LATE` (default `False`), or `@job(acks_late=True)` | put back in the queue at once, as the same job. If only the job's child process died, this also needs `TASK_REJECT_ON_WORKER_LOST` / `reject_on_worker_lost=True` | `MAX_CRASH_REQUEUES` (default `3`) |

```python
DJANGO_SQL_JOBS = {
    "RETRY_ON_CRASH": True,   # standalone: SQLERY_RETRY_ON_CRASH=true (the variable wins in Django too)
}
```

- The rule is the same wherever a crash is noticed: both worker pools, `AsyncWorker`, `run_jobs`,
  the daemon and the clean-up of stale jobs. A job that Lambda or an HTTP trigger ran has no worker
  that could notice; one of these finds it later.
- With both settings on, `acks_late` decides alone about the crashes it covers: the job is requeued
  up to `MAX_CRASH_REQUEUES` times and then fails for good. `RETRY_ON_CRASH` decides about the
  others. One crash never costs both a requeue and a retry.
- `autoretry_for` is about exceptions and does not apply to a crash.
- If sqlery itself had to kill a job that ran too long and did not react to its timeout,
  `RETRY_ON_CRASH` applies and `acks_late` does not. A job killed by a revoke is not run again.
- A worker that dies while it is still claiming a job has not taken it: the job stays queued,
  whatever these settings say. Once the claim is stored, a crash counts as one even if the job's
  code had not started, because that cannot be told apart afterwards.

Only make crashes retry for jobs that may run twice.

### Allow Parallel

Control parallel execution within same queue:

```python
@job(allow_parallel=False)
def exclusive_task():
    # Only one instance runs at a time
    pass

@job(allow_parallel=True)  # Default
def parallel_task():
    # Multiple instances can run
    pass
```

A non-parallel job waits while any job of its queue is running. The wait is a skip at
claim time: later jobs, and jobs of other queues, still run. Every claim path enforces it:
fork and prefork workers, the async worker, Lambda and the HTTP trigger.

A running job stops blocking when its worker is marked dead or has been silent for
3 x `WORKER_ALIVE_TIMEOUT` (90 s by default). A job with no registered worker (Lambda,
trigger) stops blocking after its timeout plus 60 s. No zombie sweep is needed.

`enqueue()` uses `DEFAULT_ALLOW_PARALLEL` (default `False`) when `allow_parallel` is not
given. To keep jobs in one queue running at the same time on the async worker or a
serverless path, set `DEFAULT_ALLOW_PARALLEL = True` or pass `allow_parallel=True`.

### Queue Routing

Route job to specific queue:

```python
@job(queue='emails')
def send_email():
    pass

@job(queue='reports')
def generate_report():
    pass
```

### Combined Options

All options together:

```python
@job(
    queue='high-priority',
    priority=100,
    timeout=600,
    max_retries=3,
    retry_backoff=2.0,
    allow_parallel=False
)
def critical_task():
    pass
```

---

## Security

### Connection String Secrets

**Never hardcode credentials**:

```python
# Bad
initialize(database_url='postgresql://admin:secret123@localhost/db')

# Good - Use environment variables
import os

initialize(database_url=os.environ['DATABASE_URL'])
```

### Environment Variables

Create `.env` file:

```env
DATABASE_URL=postgresql://user:pass@localhost/dbname
SQLERY_POLL_INTERVAL=2.0
SQLERY_DEFAULT_TIMEOUT=300
```

Load in code:

```python
from dotenv import load_dotenv
import os

load_dotenv()

initialize(database_url=os.environ['DATABASE_URL'])
```

### Database Permissions

**Minimum required permissions**:
- `SELECT` on all sqlery tables
- `INSERT` on `sqlery_queued_job`, `sqlery_scheduled_task`
- `UPDATE` on `sqlery_queued_job`, `sqlery_worker`
- `DELETE` on `sqlery_queued_job` (for cleanup)

**Example PostgreSQL**:
```sql
CREATE USER sqlery_worker WITH PASSWORD 'secure_password';
GRANT SELECT, INSERT, UPDATE, DELETE ON sqlery_queued_job TO sqlery_worker;
GRANT SELECT, INSERT, UPDATE ON sqlery_worker TO sqlery_worker;
GRANT SELECT ON sqlery_scheduled_task TO sqlery_worker;
```

---

## Performance Tuning

### Connection Pooling

The `databases` library handles connection pooling automatically.

**Tune pool size** (if needed):
```python
# Currently not exposed in sqlery, but databases uses defaults:
# - min_size: 1
# - max_size: 10
```

### Database Indexes

For better performance, add indexes:

```sql
-- Index on status for faster job claiming
CREATE INDEX idx_queued_job_status ON sqlery_queued_job(status);

-- Index on queue_name and priority for faster claiming
CREATE INDEX idx_queued_job_queue_priority
    ON sqlery_queued_job(queue_name, priority DESC, id);

-- Index on scheduled_at for scheduled jobs
CREATE INDEX idx_queued_job_scheduled
    ON sqlery_queued_job(scheduled_at)
    WHERE scheduled_at IS NOT NULL;
```

### Worker Scaling

**Horizontal scaling**: Run multiple worker processes

```bash
# Terminal 1
python worker.py

# Terminal 2
python worker.py

# Terminal 3
python worker.py
```

Workers automatically coordinate using database locks (`SELECT FOR UPDATE SKIP LOCKED`).

**Vertical scaling**: Adjust poll interval

```python
# More responsive but more DB queries
worker = Worker(queues=['default'], poll_interval=0.5)

# Less responsive but fewer DB queries
worker = Worker(queues=['default'], poll_interval=5.0)
```

### Queue Separation

Separate queues by workload type:

```python
# Fast tasks
fast_worker = Worker(queues=['fast'], backend=backend)

# Slow tasks
slow_worker = Worker(queues=['slow'], backend=backend)

# Separate processes or machines
```

### Batch Enqueueing

Enqueue multiple jobs efficiently:

```python
from sqlery import Queue

queue = Queue(name='default', backend=backend)

# Enqueue many jobs
for user_id in range(1000):
    send_email.delay(user_id=user_id)
```

For truly massive enqueueing, consider batching SQL inserts (advanced).

---

## Example Configurations

### Development

```bash
# Simple SQLite, single worker
export SQLERY_DATABASE_URL=sqlite:///dev.db PYTHONPATH=.
sqlery-worker --queues default
```

### Production

```bash
# PostgreSQL with environment variables, several queues
export SQLERY_DATABASE_URL=postgresql://user:pass@host/dbname
sqlery-worker --queues critical,high,default,low
```

### Testing

```bash
# Process queued jobs, then exit
export SQLERY_DATABASE_URL=sqlite:///test.db PYTHONPATH=.
sqlery-worker --queues default --max-jobs 10
```

---

## Troubleshooting

### Jobs Not Processing

**Check**:
1. Worker is running
2. Queue names match
3. Backend is configured
4. Database tables exist

**Debug**:
```python
# Check job count
queue = Queue(name='default', backend=backend)
print(f"Queued jobs: {queue.count(status='queued')}")

# Check stats
stats = queue.get_stats()
print(f"Stats: {stats}")
```

### High Database Load

**Solutions**:
- Increase `poll_interval`
- Add database indexes
- Run fewer workers
- Separate queues by workload

### Memory Issues

**Solutions**:
- Set `WORKER_MAX_TASKS_PER_CHILD` or `WORKER_MAX_MEMORY_PER_CHILD` to recycle worker processes
- Monitor task memory usage
- Set reasonable timeouts
- Clean up old jobs regularly

---

## See Also

- [Getting Started Guide](getting-started.md) - Basic setup
- [Examples](../examples/) - Working examples
