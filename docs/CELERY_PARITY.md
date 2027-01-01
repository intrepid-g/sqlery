# Celery parity

What Sqlery offers compared with Celery, with a short example of each. Everything here works in
both Django and standalone modes, on SQLite and PostgreSQL, and needs no broker: the database
is the queue, the result store and the scheduler.

| Celery | Sqlery | Notes |
| --- | --- | --- |
| `task.delay()` / `apply_async()` | `job.delay()` / `job.apply_async()` | `apply_async` returns an `AsyncResult` |
| `AsyncResult` (`state`, `get()`) | `sqlery.AsyncResult` | follows retries; `REVOKED` state |
| `countdown` / `eta` / `expires` | `apply_async(countdown=, eta=, expires=)` | `expires` maps to the job TTL |
| `autoretry_for`, `retry_backoff`, `retry_jitter`, `self.retry()` | `@job(autoretry_for=, retry_backoff_max=, retry_jitter=, bind=True)` | needs `max_retries > 0` |
| `acks_late`, `reject_on_worker_lost` | `@job(acks_late=, reject_on_worker_lost=, max_crash_requeues=)` | global `TASK_ACKS_LATE`, `TASK_REJECT_ON_WORKER_LOST`, `MAX_CRASH_REQUEUES` (default `False`, `False`, `3`). Without them a crashed job fails, whatever its `max_retries`; `RETRY_ON_CRASH` makes `max_retries` cover it ([details](CONFIGURATION.md#crashes-are-not-retried-by-default)) |
| `chain`, `group`, `chord` | `sqlery.chain`, `group`, `chord` | built on job dependencies |
| `soft_time_limit` / `time_limit` | `@job(soft_time_limit=, timeout_seconds=)` | soft is catchable, hard kills |
| Signals (`task_prerun`, ...) | `sqlery.core.signals` | `prerun`, `postrun`, `success`, `failure`, `retry` |
| `revoke(terminate=True)` | `sqlery.revoke(job_id, terminate=True)` | works across hosts |
| `beat` crontab / interval | `ScheduledTask` cron / interval / once | built in |
| `beat` solar | `solar:sunset 40.71 -74.00 -15m` | in the cron field |
| Task rate limits / routing | tag limits + named queues | `TAG_RATE_LIMITS`, `TAG_CONCURRENCY_LIMITS` |
| Priority queues | `priority=` | higher runs first |
| `--pool=prefork`, `worker_max_tasks_per_child`, `worker_max_memory_per_child` | `WORKER_POOL="prefork"`, `WORKER_MAX_TASKS_PER_CHILD`, `WORKER_MAX_MEMORY_PER_CHILD` | same defaults; `"fork"` = RQ's fork-per-job |
| `CELERY_DB_REUSE_MAX` | `WORKER_DB_REUSE_MAX` | defaults to the child recycle rate, else 100 |
| pool children forked from a preloaded main process; `imports` / `autodiscover_tasks()` | `WORKER_START_METHOD="fork"` (default), `WORKER_PRELOAD_MODULES` | `"spawn"` keeps fresh interpreters |
| `-c` / `worker_concurrency` | `--concurrency` / `MAX_WORKERS_PER_NODE` | defaults to the CPU count, capped to the container quota |

Moving an existing project? [`sqlery.compat.celery`](#import-paths-sqlerycompatcelery) has Celery's
own import paths.

Not provided: exchanges and routing keys, Flower-style remote control (ping, pool grow/shrink,
broadcast), per-task `prefetch` or autoscale, and a pluggable result backend (results live in
the job row).

## Import paths: `sqlery.compat.celery`

Change `from celery` to `from sqlery.compat.celery` and keep the rest of the code. The behaviour
follows Celery 5.5; Celery itself is not needed. `sqlery.compat.rq` does the same for RQ.

Every name is one of three kinds:

* **works**: mapped onto what sqlery has;
* **no-op**: can be imported, set and called, does nothing, and gives a `CompatWarning` that says
  what to use instead, once per feature and calling line;
* **error**: raises `CompatNotSupportedError` (a `NotImplementedError`), because doing nothing
  would lose or misdirect work, or return a false answer.

```python
import warnings
from sqlery.compat.celery import CompatWarning

warnings.filterwarnings("error", category=CompatWarning)    # find them all, in CI for example
warnings.filterwarnings("ignore", category=CompatWarning)   # accept them
```

### Migrating a project

> **Check your long tasks first: a task without a time limit is stopped after 600 seconds.** Celery
> has no limit by default; sqlery has. Set `task_time_limit` (or `time_limit` on the task) above the
> longest run you expect. Tasks started by the beat schedule always get the 600 seconds: let such an
> entry start a short task that calls `.delay()` on the long one.

1. Replace the imports: `sed -i -E 's/^(\s*)(from|import) celery\b/\1\2 sqlery.compat.celery/'`. An
   `import celery` followed by `celery.x` needs `import sqlery.compat.celery as celery`.
2. Django: add `sqlery.django_sqlery` to `INSTALLED_APPS` and run `migrate`. Standalone: call
   `sqlery.compat.initialize(database_url=...)` before enqueueing, or set `SQLERY_DATABASE_URL`
   for the worker.
3. Start workers with `sqlery-worker --queues default,mail` or `python manage.py daemon start`
   instead of `celery worker`. There is no `celery beat` process: the scheduler runs in the workers.
   Do not use `AsyncWorker` for these tasks: it ignores the retry policy.
4. If you have a beat schedule, call `app.sync_beat_schedule()` at each deploy, after the
   migrations. Until then its entries do not run, and sqlery says so (see
   [Beat schedule](#beat-schedule)).
5. Let the Celery workers empty their queues before you stop them. Tasks waiting in the broker are
   not moved.
6. Run the tests with `CompatWarning` as an error and go through what it finds.

### Differences you may notice

* Task ids are integers. `AsyncResult(id)` takes the integer or its text.
* `get()` on a failed task raises `TaskFailedError` with the original message and traceback, not
  the original exception class: `except ValueError` around `get()` no longer matches. In eager mode
  the original exception is raised.
* Arguments must be plain JSON. A `datetime`, `UUID` or `Decimal`, which Celery's JSON serializer
  restores, raises `TypeError` when you enqueue. In a result they come back as text.
* The default queue is `default`, not `celery`.
* Of `priority`, the higher number runs first (as with RabbitMQ; with Redis it is the lower one).
* `Ignore` and `Reject` end the job as failed. `Reject(requeue=True)` on an `acks_late` task runs
  it again.
* With `acks_late`, a task whose worker keeps dying is requeued `MAX_CRASH_REQUEUES` times (3).
* All jobs of a chain, group or chord exist from the start. If one fails, those after it fail too.
* Retries run as new job rows. `self.request.id` and the result's id stay those of the first one.
* The worker imports the module of the task it runs, and in Django each app's `tasks` module. Signal
  receivers that live elsewhere need their module in `WORKER_PRELOAD_MODULES`.
* Tasks defined inside a function cannot be enqueued (`NotRegistered`): a worker cannot import them.
* Tasks started by the beat schedule do not overlap with themselves and ignore the task's
  `time_limit` (600 seconds apply).

### What each path does

| Path | Works | No-op with a warning | Error |
| --- | --- | --- | --- |
| `celery` | `Celery`, `shared_task`, `Task`, `current_app`, `current_task`, `signature`, `subtask`, `maybe_signature`, `chain`, `group`, `chord`, `uuid` | | `chunks`, `xmap`, `xstarmap` |
| `Celery(...)` | `main`, `include`, `config_source`, `namespace`, `task_cls`, `changes`, `set_as_current`, `strict_typing` | `broker`, `backend`, `loader`, `amqp`, `events`, `log`, `control`, `fixups` | |
| `app` | `task`, `register_task`, `tasks`, `send_task`, `signature`, `conf`, `config_from_object`, `config_from_envvar`, `add_defaults`, `autodiscover_tasks`, `add_periodic_task`, `AsyncResult`, `GroupResult`, `timezone`, `now`, `on_after_configure` and `on_after_finalize` (their handlers run in `sync_beat_schedule()`), and sqlery's own `sync_beat_schedule` |  | `start`, `worker_main`, `connection*`, `broker_connection`, `producer_*`, `pool`, `amqp`, `backend`, `events`, `log`, `bugreport`, `setup_security`, `select_queues`, `steps`, `Worker`, `WorkController`, `Beat` |
| Task options | `name`, `bind`, `base`, `max_retries`, `default_retry_delay`, `autoretry_for`, `dont_autoretry_for`, `retry_kwargs`, `retry_backoff`, `retry_backoff_max`, `retry_jitter`, `queue`, `priority`, `expires`, `time_limit`, `soft_time_limit`, `acks_late`, `reject_on_worker_lost`, `typing` | `rate_limit`, `ignore_result`, `store_errors_even_if_ignored`, `serializer`, `compression`, `send_events`, `throws`, `trail`, `acks_on_failure_or_timeout`, `delivery_mode`, `mandatory`, `immediate`, `resultrepr_maxsize`, `store_eager_result`, `request_stack` | `pydantic` |
| `apply_async` | `args`, `kwargs`, `queue`, `priority`, `countdown`, `eta`, `expires`, `time_limit`, `link`, and a `routing_key` that `task_queues` knows | `serializer`, `compression`, `headers`, `stamped_headers`, `shadow`, `argsrepr`, `kwargsrepr`, `retry`, `retry_policy`, `connection`, `producer`, `publisher`, `router`, `reply_to`, `delivery_mode`, `mandatory`, `immediate`, `exchange_type`, `add_to_parent`, `result_cls`, `ignore_result`, `soft_time_limit` (set it on the task), and `exchange` or `routing_key` next to a `queue` | `task_id`, `link_error`, `group_id`, `chord`, `chain`, and an `exchange` or `routing_key` that leads to no queue (`QueueNotFound`) |
| In a task | `request` (`id`, `retries`, `args`, `kwargs`, `task`, `hostname`, `delivery_info`, `called_directly`, `is_eager`), `retry`, `update_state`, `apply`, `delay_on_commit`, `apply_async_on_commit`, `on_success`, `on_failure`, `on_retry`, `after_return`, `before_start` | `send_event` | `replace`, `add_to_chord`, `map`, `starmap`, `chunks`, `backend`, `retry(throw=False)`, `retry` with other arguments or another queue, `update_state` with a built-in state or for another task |
| `celery.canvas` | `Signature` (`s`, `si`, `clone`, `set`, `link`, `apply`), `chain`, `group`, `chord`, nested | | `link_error`, `on_error`, `chunks`, `xmap`, `xstarmap` |
| `celery.result` | `AsyncResult` (`state`, `result`, `info`, `get`, `ready`, `successful`, `failed`, `traceback`, `revoke`, `date_done`, `retries`), `GroupResult`, `ResultSet`, `EagerResult`, `allow_join_result` | `forget` | `then`, `get(on_message=)`, `get(on_interval=)`, and `id`, `save`, `restore`, `delete` of a `GroupResult` |
| `celery.schedules` | `crontab`, `schedule`, `solar`, `crontab_parser`, `maybe_schedule` | `schedule(relative=True)` | in a beat schedule: `crontab` with both `day_of_month` and `day_of_week`, `crontab` in a time zone other than UTC (see below), an interval below a second |
| `celery.signals` | `task_prerun`, `task_postrun`, `task_success`, `task_failure`, `task_retry` | `after_setup_logger`, `after_setup_task_logger`, `after_task_publish`, `beat_embedded_init`, `beat_init`, `before_task_publish`, `celeryd_after_setup`, `celeryd_init`, `eventlet_pool_apply`, `eventlet_pool_postshutdown`, `eventlet_pool_preshutdown`, `eventlet_pool_started`, `heartbeat_sent`, `import_modules`, `setup_logging`, `task_internal_error`, `task_received`, `task_rejected`, `task_revoked`, `task_sent`, `task_unknown`, `user_preload_options`, `worker_before_create_process`, `worker_init`, `worker_process_init`, `worker_process_shutdown`, `worker_ready`, `worker_shutdown`, `worker_shutting_down` | |
| `celery.exceptions` | the exceptions that tasks and callers use | | |
| `celery.states`, `celery.utils.log` | all states; `get_task_logger`, `get_logger` | | |
| `app.control` | `revoke`, `terminate`, `ping`, `inspect().ping()`, `inspect().active()` | `autoscale`, `pool_grow`, `pool_shrink`, `rate_limit`, `time_limit`, `enable_events`, `disable_events`, `heartbeat` (an error with `reply=True`) | `purge`, `discard_all`, `shutdown`, `broadcast`, `add_consumer`, `cancel_consumer`, `pool_restart`, `election`, `revoke_by_stamped_headers`, every other `inspect()` command, `inspect(callback=)` |

Settings that work: `task_routes`, `task_queues` (to look up routing keys), `task_default_queue`,
`task_default_priority`, `task_always_eager`, `task_eager_propagates`, `task_time_limit`,
`task_soft_time_limit`, `task_acks_late`, `task_reject_on_worker_lost`, `beat_schedule`, `timezone`,
`enable_utc`, `include` and `imports`, also under their names from before Celery 4. Every other
setting of Celery (`broker_*`, `result_*`, `worker_*`, `beat_*`, `event_*` and the rest) is a no-op
with a warning, unless it asks for what sqlery does anyway (`task_serializer = "json"`).

Routing: an explicit `queue=` wins over the task's `queue`, which wins over `task_routes`, then
`task_default_queue`. Routes can be exact names, globs, compiled patterns, lists and functions.

### Beat schedule

`app.sync_beat_schedule()` writes `beat_schedule` and the `add_periodic_task` entries to the
`ScheduledTask` table under the names `celery:<entry>`, and disables entries that have been removed.
It checks every entry before it writes the first.

If the table does not match the app's schedule, because it was never synced or has changed since,
you are told: the scheduler (in the daemon, or in the worker that leads) gives a
`CompatWarning` and logs an error when it starts, and the first `delay()` or `apply_async()` of a process outside a job gives the
same warning. Both name the entries. The table is compared once per process, and only for an app
that has a schedule. The scheduler can only check an app that its process has loaded. In Django it
is loaded with the settings (`proj/__init__.py` imports it, as Celery's guide says); standalone, name
its module in `WORKER_PRELOAD_MODULES` and use the daemon, or rely on the warning at the first call.

It is not synced by itself when the daemon starts: during a deploy, a daemon that still runs the old
code would put the old schedule back, and a second project on the same database would disable the
first one's entries. For the same reason, call `sync_beat_schedule()` for one app per database.

* Django: crontabs, solar events and intervals of whole seconds, with `args` and `kwargs`.
* Standalone: no arguments, and only intervals that a cron expression can give (1, 5, 30 minutes,
  1, 2, 12 hours, a day). Others raise an error.
* Options other than `queue` and `priority` are a no-op with a warning.
* sqlery's scheduler works in UTC. With another `timezone`, a crontab that names hours or days
  raises an error, since it would run at the wrong hour: write it in UTC.

### `sqlery.compat.rq.timeouts` and `sqlery.compat.rq.cron`

| Path | Works | Error |
| --- | --- | --- |
| `rq.timeouts` | `JobTimeoutException` (the built-in `TimeoutError`, which is what a job that times out sees), `BaseTimeoutException`, `HorseMonitorTimeoutException`, `BaseDeathPenalty`, `UnixSignalDeathPenalty`, `get_default_death_penalty_class` | `TimerDeathPenalty` |
| `rq.cron` | `register`, `create_cron`, `CronJob`, `CronScheduler` (`register`, `get_jobs`, `enqueue_jobs`, `load_config_from_file`, `start`), in memory as in RQ; cron expressions are in UTC | `CronScheduler.fetch`, `CronScheduler.all`, `CronJob.get_job_ids` |

## Results

```python
from sqlery import job

@job(queue="default")
def add(a, b):
    return a + b

res = add.apply_async(args=(2, 3), countdown=10, expires=300)
res.state        # PENDING -> STARTED -> SUCCESS | FAILURE | REVOKED
res.ready()
res.get(timeout=60)                  # 5
res.get(timeout=60, propagate=False) # returns the error text instead of raising
```

`get()` raises `TimeoutError`, `sqlery.core.result.TaskFailedError` (with `.traceback`) or
`TaskRevokedError`. Task arguments are passed explicitly (`args=`, `kwargs=`), so option names can
never collide with your task's own keyword arguments. `.delay()` and `.enqueue()` behave as before.

Results are stored JSON-encoded in the job's `output` column (strings verbatim). A task returning
a string that is itself valid JSON, such as `"123"`, comes back from `get()` as `123`; read
`res.output` for the raw text.

## Retries

```python
from sqlery import job
from sqlery.core.retry import Retry

@job(max_retries=5, retry_backoff=2, retry_backoff_max=300, retry_jitter=True,
     autoretry_for=(ConnectionError, TimeoutError))
def fetch(url): ...

@job(bind=True, max_retries=3)
def upload(self, path):
    try:
        ...
    except ConnectionError as exc:
        self.retry(exc=exc, countdown=30)       # or: raise Retry(exc, countdown=30)
    print(self.request.retries)
```

Without `autoretry_for`, any exception retries while attempts remain (the previous behaviour).
`RETRY_BACKOFF_MAX` and `RETRY_JITTER` set the same options globally. A retry keeps the original
job's tags, metadata, callbacks, timeout and dependencies.

## Workflows

```python
from sqlery import chain, group, chord

(add.s(1, 2) | add.s(10) | add.si(0)).apply_async()    # 3 -> 13 -> 0 (.si ignores the input)
group(add.s(i, i) for i in range(5)).apply_async().get()
chord(group(add.s(i, 1) for i in range(3)), total.s()).apply_async().get()   # total([1, 2, 3])
chain(first.si(), group(a.s(), b.s()), merge.s())      # a group followed by a step is a chord
```

A step runs once its dependencies succeed and receives their results as the leading argument
(`.si()` opts out). A failed step, after its retries, fails everything downstream. All jobs of a
workflow are created up front without a cross-job transaction; if creating one fails part-way,
the earlier ones stay queued.

## Signals

```python
from sqlery.core.signals import task_failure

@task_failure.connect                                   # or connect(sender="myapp.tasks.fetch")
def alert(sender, job=None, exc=None, traceback=None, **kw):
    notify(f"{sender} failed: {exc}")
```

Receivers run in the process executing the job (the forked child under a worker), so register
them in code the worker imports. A receiver that raises is logged and never fails the job.

## Time limits

```python
from sqlery.core.execution import SoftTimeLimitExceeded

@job(soft_time_limit=50, timeout_seconds=60)
def report():
    try:
        ...
    except SoftTimeLimitExceeded:
        save_partial_results()
```

After 50 seconds `SoftTimeLimitExceeded` is raised inside the task; at 60 the hard limit stops it.
Both use `SIGALRM`, so they work on Unix in the main thread of the executing process.

## Revoke

```python
from sqlery import revoke

revoke(job_id)                       # queued/scheduled: cancelled
revoke(job_id, terminate=True)       # running: the worker kills it
add.apply_async(args=(1, 2)).revoke()
```

A terminate request is a flag the worker running the job polls (`REVOKE_POLL_INTERVAL`, default 2
seconds, `0` disables), so it works across hosts. The job's process group is killed and the job is
marked failed with no retry. Only jobs run by a `WorkerProcess` (daemon or `sqlery-worker`) can be
interrupted; inline execution (HTTP trigger, Lambda, direct `TaskExecutor`) cannot.

## Solar schedules

```python
from sqlery.solar import solar_spec

ScheduledTask.objects.create(
    name="evening report", task_path="myapp.tasks.report", schedule_type="cron",
    cron_expression=solar_spec("sunset", 40.7128, -74.0060, offset_minutes=-15),
)   # "solar:sunset 40.7128 -74.006 -15m"
```

Events are `sunrise`, `sunset`, `solar_noon`, `dawn` and `dusk` (civil twilight). Latitude is
positive north, longitude positive east, and the offset takes `s`, `m` or `h`. Times are computed in
UTC with the standard sunrise equation (about a minute of accuracy, no extra dependency). On
polar days and nights the next day the event occurs is used.

## Tag limits

```python
# settings.py (Django) or initialize(...) config
DJANGO_SQL_JOBS = {"TAG_CONCURRENCY_LIMITS": {"stripe": 2}, "TAG_RATE_LIMITS": {"stripe": "100/m"}}

@job(tags=["stripe"])
def charge(...): ...
```

At most 2 `stripe` jobs run at once, and at most 100 start per minute. Other queued jobs are
never blocked behind a limited one. On SQLite the check is best-effort under heavy concurrency; on
PostgreSQL it is serialised per tag.

## Settings added

| Setting | Default | Purpose |
| --- | --- | --- |
| `RETRY_BACKOFF_MAX` | none | cap on the retry delay (seconds) |
| `RETRY_JITTER` | `False` | randomise the retry delay |
| `MAX_WORKERS_PER_NODE` | CPU count | workers per node (was 1 / 3) |
| `WORKER_START_METHOD` | `"fork"` | `"spawn"` starts daemon workers as fresh interpreters |
| `WORKER_PRELOAD_MODULES` | Django: apps' `tasks` modules | modules the launcher imports before forking workers |
| `WORKER_POOL` | `"prefork"` | `"fork"` forks a child per job (RQ) |
| `WORKER_MAX_TASKS_PER_CHILD` | none | recycle the prefork child after N jobs |
| `WORKER_MAX_MEMORY_PER_CHILD` | none | recycle it once its max RSS exceeds N KiB |
| `WORKER_DB_REUSE_MAX` | none | force-refresh DB connections every N jobs (none = the recycle rate, else 100; 0 = never) |
| `DB_RECONNECT_BACKOFF_BASE` / `_MAX` | `0.5` / `30` | reconnect backoff (seconds, full jitter) after a lost DB connection |
| `REVOKE_POLL_INTERVAL` | `2.0` | seconds between terminate-flag checks (`0` disables) |
| `LOG_TASK_ARGUMENTS` | `False` | log task argument values (they can contain secrets) |
| `REQUIRE_BODY_SIGNATURE` | `False` | reject timestamp-only trigger signatures |
| `LAMBDA_SHARED_SECRET` | none | require signed Lambda events (`lambda_core.sign_event`) |
| `LAMBDA_SIGNATURE_MAX_AGE` | `300` | seconds a signed Lambda event stays valid |

See also [MIGRATION_FROM_CELERY.md](MIGRATION_FROM_CELERY.md) and [SECURITY.md](SECURITY.md).
