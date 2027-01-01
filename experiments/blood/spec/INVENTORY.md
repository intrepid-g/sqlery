# What the worker engine does today

Source: `src/sqlery` at `ad8ab5b`. Every item has a stable id; scenarios in `tests/engine_parity/scenarios.py` cite these ids. `file:line` is relative to `src/sqlery/`. "D" is Django mode, "S" standalone (SQLAlchemy) mode. Where the source and older prose disagree, the source was followed. Oddities marked **(Bn)** are listed in [BUGS.md](BUGS.md): parity copies them.

The one idea to hold on to: **a job is running when its `sqlery_queued_job` row says `queued` and it has an open attempt** (`sqlery_job_attempt.finished_at IS NULL`). A claim does not write the job row at all. `running` exists only in the view `sqlery_job_all`.

## 1. Start-up and configuration

| Id | Behavior | Where |
|---|---|---|
| START-1 | The process is `python -m sqlery.core.worker_runner`. With `DJANGO_SETTINGS_MODULE` it calls `django.setup()`. Mode detection: `SQLERY_FORCE_STANDALONE=1` wins, then Django if it is imported and its settings are configured, else standalone. In S, `SQLERY_DATABASE_URL` triggers `initialize(..., enable_daemon=False)`, which also creates or upgrades the schema on every start (idempotent, under a PG advisory lock). | `core/worker_runner.py:14-44`, `compat/__init__.py:1149-1171`, `compat/__init__.py:1315-1394`, `fastapi_sqlery/database.py:451-483` |
| START-2 | Queues: `SQLERY_WORKER_QUEUES` (JSON list), else `WORKER_QUEUES`, else `["default"]`. `initialize()` keeps a value set before it (B8, fixed). | `core/worker_runner.py:47-78` |
| START-3 | Identity: `node_id` = `NODE_ID` or the host name; `worker_id` = `worker_<node>_<pid>`. The worker row says the same in both modes (B7, fixed). | `core/worker.py:848-930`, `fastapi_sqlery/backend.py:1437-1479` |
| START-4 | Refuses to start (exception, exit 1) when the attempt, ready/blocked or history tables are missing. S creates them first, so it never refuses. | `core/attempts.py:197-207`, `core/ready.py:60-70`, `core/history.py:82-88` |
| START-5 | Deletes a leftover registration with its own id, then writes an `idle` row (this registers it). | `core/worker.py:932-1218`, `django_sqlery/backend.py:896-906` |
| START-6 | Tries to take the scheduler lease of each of its queues, TTL = 3 x poll interval. Failure is logged and retried by the tick. | `core/worker.py:932-1218` |
| START-7 | Warns when `ALLOWED_TASK_MODULES` is not set. Rejects a heartbeat interval that does not fit the alive timeout. | `core/liveness.py:122-129` |
| START-8 | Logs: `SQLERY_DEBUG` = 1/true/yes sends DEBUG to stderr; otherwise a rotating file (5 MB x 3) in `BASE_DIR/tmp` (D) or `LOG_DIR` (S, default `/tmp/sqlery`). | `core/log_config.py:61-93`, `core/log_config.py:47-58` |
| START-9 | SIGTERM and SIGINT set a stop flag and pass SIGTERM to the running child's process group. SIGUSR1 only sets a flag (no database call in a signal handler). | `core/worker.py:932-1218` |
| CONF-1 | D configuration is `settings.DJANGO_SQL_JOBS`, read afresh at every use. `get_config` does **not** consult `DEFAULTS`; `get_setting` does. The two can give different defaults for one key, see section 13. | `django_sqlery/config.py:27-29`, `django_sqlery/settings.py:8` |
| CONF-2 | S configuration is an in-memory dict: built-in defaults, then a fixed list of environment variables, then `initialize(...)` / `set_config(...)`. Many worker settings have no environment variable. | `fastapi_sqlery/config.py:175-318` |
| CONF-3 | Pool options: constructor argument > `SQLERY_WORKER_POOL`, `SQLERY_WORKER_MAX_TASKS_PER_CHILD`, `SQLERY_WORKER_MAX_MEMORY_PER_CHILD`, `SQLERY_WORKER_DB_REUSE_MAX` > settings > default. An unusable value falls back. | `core/pool.py:173-195`, `core/pool.py:87-109` |
| CONF-4 | PostgreSQL session limits: `lock_timeout` 10 s for every session; `statement_timeout` 30 s and `idle_in_transaction_session_timeout` 60 s for the parent, lifted for the job child. | `core/db_resilience.py:277-322`, `core/db_resilience.py:345-350` |
| CONF-5 | SQLite: D sets WAL and `busy_timeout` (5000 ms) on each new connection. S sets WAL too (`init_database`; the mode stays in the file, so the engine gets it as well); the driver default of 5 s applies. | `fastapi_sqlery/database.py`, `django_sqlery/apps.py:11-30`, `core/db_resilience.py:353-369` |

## 2. The parent loop

| Id | Behavior | Where |
|---|---|---|
| LOOP-1 | Order of one pass: refresh connections; heartbeat asked for by signal; tick if due; lost-retry sweep if due; pause check; claim; maintenance if due; run the job or wait. | `core/worker.py:932-1218` |
| LOOP-2 | Tick, sweep and claim share one transaction. Each step has a savepoint, so one failing step neither undoes the others nor poisons the transaction. State that describes committed work is applied only after the commit. | `core/worker.py:2126-2138`, `django_sqlery/backend.py:362-368` |
| LOOP-3 | `max_jobs` stops the loop after N jobs (0/None = no limit). Only Python callers can pass it. | `core/worker.py:932-1218` |
| LOOP-4 | After a job the next claim follows at once. If that finds nothing while a claimable entry exists (someone holds the row), it retries up to 4 times with a doubling, jittered pause from 10 ms. | `core/worker.py:2070-2075`, `core/worker.py:2077-2079` |
| LOOP-5 | An unexpected error is logged, connections are reset, and the loop sleeps one poll interval. A lost connection goes to DBCON-1 instead. | `core/worker.py:932-1218` |
| LOOP-6 | stderr markers: `\n[CLAIMED] Job #<id> (<path>)\n`, then `[SUCCESS] Job #<id>\n` or `[FAILED] Job #<id>\n`. | `core/worker.py:932-1218` |

## 3. Claiming

| Id | Behavior | Where |
|---|---|---|
| CLAIM-1 | Order: priority descending, then `created_at`, then id, over all served queues together. The order of the queue list and `QUEUE_PRIORITIES` do not matter to this worker. | `core/ready_sql.py:196-231`, `django_sqlery/backend.py:1702-1781` |
| CLAIM-2 | An entry whose `scheduled_at` is in the future is not claimable. | `core/ready_sql.py:196-231` |
| CLAIM-3 | The mutex is the ready entry: delete it, lock and judge the job row, insert the attempt, all in one transaction. A crash before the commit leaves the job queued with its entry. | `django_sqlery/backend.py:1783-1809`, `fastapi_sqlery/backend.py:577-657` |
| CLAIM-4 | The attempt row: fresh uuid4 token, worker id and pid, `node_id`, `claimed_at`; `child_pid` empty until POOL-5. | `django_sqlery/models.py:1965-1988`, `fastapi_sqlery/backend.py:463-505` |
| CLAIM-5 | PostgreSQL uses `FOR UPDATE SKIP LOCKED`; a locked row is passed over. On SQLite and libSQL the transaction is an ordinary (deferred) one: it gets the write lock at its first write, and the row count of the entry's DELETE decides the race. | `django_sqlery/backend.py:1783-1809`, `fastapi_sqlery/backend.py:577-657` |
| CLAIM-6 | An entry without a claimable job (finished, cancelled, running, missing) is deleted and the search goes on. | `core/attempts.py:74-95` |
| CLAIM-7 | D only, in the claim's transaction: the worker row becomes `busy` with `current_job_id`, and with `ENABLE_REGISTRIES` a `started` registry row `{started_at, worker_id}` is written. S writes no registry row and marks itself busy with a heartbeat just after the claim. | `core/claiming.py:368-454`, `core/registry.py:201-211` |
| CLAIM-8 | Only the worker's own queues are looked at. | `core/ready_sql.py:196-231` |
| CLAIM-9 | D: claiming for an unknown worker id registers a worker row for it. | `django_sqlery/backend.py:611-645` |
| CLAIM-10 | Checks per candidate. D: known-locked queue, tag locks, tag concurrency, tag rate, dependencies, queue lock, claim; ttl is swept beforehand in one query. S: stale entry, ttl, dependencies, tags, queue lock, delete, attempt. D reads candidates in pages of 10; S walks one entry at a time. | `core/claiming.py:368-454`, `fastapi_sqlery/backend.py:686-708` |
| QLOCK-1 | `allow_parallel=False`: not claimed while another job of the queue runs. It is the default for `enqueue()`. | `core/claiming.py:88-107`, `fastapi_sqlery/backend.py:783-802` |
| QLOCK-2 | An `allow_parallel=True` job is never held back, but while it runs it does hold back serial ones. | `core/claiming.py:88-107` |
| QLOCK-3 | A holder counts only while alive: worker row fresh within `WORKER_ALIVE_TIMEOUT`, or no longer than the job's own time limit without a row. | `django_sqlery/backend.py:1563-1591`, `fastapi_sqlery/backend.py:2531-2534` |
| QLOCK-4 | After the claim the parent checks again and releases the job if it lost a race (ready entry back, attempt `abandoned`), then waits. On SQLite the claim itself checks under the write lock (S again after it has the lock, D because it takes the lock first). | `core/worker.py:812-820`, `django_sqlery/backend.py:1853-1869` |
| TAG-1 | `TAG_CONCURRENCY_LIMITS`: at most N running jobs with the tag. | `core/claiming.py:110-138`, `fastapi_sqlery/backend.py:804-844` |
| TAG-2 | `TAG_RATE_LIMITS` (`"60/m"`, `"2/6s"`): at most N attempts claimed within the period. | `core/claiming.py:141-185`, `core/utils.py:135-197` |
| TAG-3 | A limit stored in `sqlery_tag_lock.concurrency_limit` overrides the setting. | `core/tag_limits.py:46-68` |
| TAG-4 | D creates and locks a `sqlery_tag_lock` row per limited tag. S counts inside the claim and writes no lock row (`acquire_tag_locks` does nothing). | `django_sqlery/backend.py:1677-1700`, `fastapi_sqlery/backend.py:2722-2726` |
| TTL-1 | A job queued longer than `ttl` seconds fails without running: `Job expired after <n>s in queue`, reason `expired`. S appends ` (ttl)` to the text. | `core/claiming.py:264-296`, `fastapi_sqlery/backend.py:686-708` |
| DEP-1 | A job with unfinished dependencies has no ready entry; `sqlery_job_blocked` has one row per open dependency. Finishing a dependency releases it. | `django_sqlery/ready.py:208-230`, `django_sqlery/ready.py:266-303`, `fastapi_sqlery/backend.py:2821-2843` |
| DEP-2 | A failed or cancelled dependency fails the dependent (`Dependency failed: job <id>`, reason `dependency_failed`). | `django_sqlery/models.py:1474-1512`, `core/ready.py:199-245` |
| DEP-3 | A dependency that does not exist fails the dependent. | `core/ready.py:199-245` |
| DEP-4 | A dependency that failed but owes a retry: the dependents wait for the retry, and the last attempt decides. | `django_sqlery/models.py:1163-1268`, `core/ready.py:199-245` |
| DEP-5 | `meta.canvas.pass_result` (`single` or `list`) puts the dependencies' results before the arguments; read in the child. | `core/execution.py:145-159` |
| DEP-6 | Failure spreads transitively. | `django_sqlery/models.py:1474-1512` |

## 4. The child

| Id | Behavior | Where |
|---|---|---|
| POOL-1 | `prefork` (default): one long-lived child runs the worker's jobs one after another. It is forked at the first job, inherits what the parent has imported, and is its own process group. | `core/worker.py:1688-1715`, `core/worker.py:1769-1831` |
| POOL-2 | `fork`: one child per job. It waits on a "go" pipe until the parent has stored its PID. | `core/worker.py:1246-1317` |
| POOL-3 | `WORKER_MAX_TASKS_PER_CHILD`: the child reports `recycle` and exits after N jobs. | `core/pool.py:148-154` |
| POOL-4 | `WORKER_MAX_MEMORY_PER_CHILD` (KiB, peak RSS), checked after each job. | `core/pool.py:299-306` |
| POOL-5 | `child_pid` is on the attempt before the body starts, so a revoke or sweep can always find the process. | `core/worker.py:1337-1348` |
| POOL-6 | A job object that cannot be pickled runs in a fork of its own. A broken job pipe gets one new child. | `core/worker.py:1688-1715` |
| POOL-7 | Between jobs the child cleans its PostgreSQL sessions; after a failure, or if one is still in a transaction, it closes them. | `core/session_reset.py:27-51` |
| POOL-8 | A child that died while idle is noticed and replaced; the job is not lost. | `core/worker.py:1730-1739` |
| BODY-1 | The task is imported by dotted path in the child. With `ALLOWED_TASK_MODULES` a path outside it is refused; that is an ordinary failure. | `core/utils.py:99-130` |
| BODY-2 | Arguments are `kwargs`; its key `_args` holds the positional ones. | `core/worker.py:330-505` |
| BODY-3 | A returned coroutine is run with `asyncio.run` inside `invoke_task`, before the signals and the cache write, which see its result or its exception (#80; before: B4). | `core/worker.py:330-505` |
| BODY-4 | Results: `None` is stored as `""`, a string as it is, anything else as JSON with `default=str`. | `core/result.py:58-75` |
| BODY-5 | Failure stores `str(exc)` and the full traceback, with NUL and lone surrogates replaced (#83). `runs` keeps the first 2000 (D) or 1000 (S) characters. | `django_sqlery/models.py:1325-1347`, `core/models.py:261-276` |
| BODY-6 | User code owns stdin, stdout and stderr. The pipes to the parent are other descriptors, so noise or closing 0-2 does no harm. | `core/worker.py:1741-1767` |
| BODY-7 | `checkpoint()` stores into `meta._checkpoint` at once; the retry reads it. | `core/checkpoint.py:47-76`, `django_sqlery/backend.py:2036-2046` |
| BODY-8 | `meta._cache_key` / `_cache_ttl`: a stored result is returned without running the body; a new one is stored after it. | `core/cache.py:47-70`, `core/cache.py:102-130` |
| BODY-9 | `bind=True` passes a `TaskContext` (`request`, `retry()`) first. | `core/execution.py:162-207`, `core/retry.py:101-134` |
| BODY-10 | No size limit on arguments, results or errors other than the database's. Frame lengths are 32 bits. | `core/pool.py:387-390` |
| LIMIT-1 | `timeout_seconds`: SIGALRM in the child raises `TimeoutError("Job <id> exceeded timeout of <n> seconds")`. It is an ordinary failure and may be retried. | `core/worker.py:330-505` |
| LIMIT-2 | Parent safety net at timeout + 60 s: TERM to the group, KILL after 5 s, job failed with `... (parent safety net at <n>s)`. Retried only with `RETRY_ON_CRASH` (#98); `acks_late` does not cover it. | `core/worker.py:1350-1617` |
| LIMIT-3 | `soft_time_limit` raises `SoftTimeLimitExceeded`; the rest of the job's own timeout still applies. | `core/execution.py:117-142` |
| LIMIT-4 | Without a timeout of its own a job gets `DEFAULT_TIMEOUT_SECONDS` (600). | `core/worker.py:330-505` |
| LIMIT-5 | A soft limit on such a job keeps the default hard limit (B6, fixed). | `core/execution.py:117-142` |

## 5. Completion

| Id | Behavior | Where |
|---|---|---|
| DONE-1 | The **child** stores the outcome, in one transaction: close the attempt (compare-and-set on id and token), copy the row to `sqlery_job_history` with version + 1, delete the live row, release dependents. | `django_sqlery/models.py:1065-1144`, `django_sqlery/history.py:60-170`, `fastapi_sqlery/backend.py:2051-2115` |
| DONE-2 | Failure is the same with `error`, `traceback` (`termination_reason` stays empty); dependents are failed. | `django_sqlery/models.py:1163-1268`, `fastapi_sqlery/backend.py:1992-2036` |
| DONE-3 | Attempt fence: if the attempt was closed by someone else the result is thrown away with a warning. Nothing is written; the marker still says `[SUCCESS]` or `[FAILED]` from the exit code. | `core/attempts.py:183-194` |
| DONE-4 | Version fence: the same if `version` moved on. | `django_sqlery/backend.py:1249-1284`, `fastapi_sqlery/backend.py:2051-2115` |
| DONE-5 | With `parent_job_id`, the final status is passed up to ancestors that are still live. | `django_sqlery/backend.py:1344-1376`, `fastapi_sqlery/backend.py:2151-2192` |
| DONE-6 | D sets the worker row back to idle with the completion. `jobs_processed` and `total_busy_seconds` (D only) come from the parent's heartbeats. | `django_sqlery/models.py:1303-1323`, `core/worker.py:2240-2254` |
| DONE-7 | `runs` (JSON list) gets one record per attempt: times, duration, status, error, worker. | `django_sqlery/models.py:1325-1347`, `core/models.py:261-276` |
| DONE-8 | If the connection is lost while storing, the child hands the outcome to the parent, which stores it with reconnects. Callbacks are then not run. | `core/worker.py:516-551`, `core/worker.py:1646-1671` |
| HOOK-1 | `on_success_path(job, connection, result)` runs in the child after the commit. | `core/execution.py:71-75` |
| HOOK-2 | `on_failure_path(job, connection, exc_type, exc, tb)` runs in the child before the retry is created. The three describe the exception (B2, fixed). | `core/execution.py:78-106`, `core/worker.py:473` |
| HOOK-3 | A callback that raises or cannot be imported is logged and changes nothing. | `core/execution.py:60-68` |
| HOOK-4 | Signals `task_prerun`, `task_success` / `task_failure`, `task_postrun`, `task_retry`, in the child. | `core/execution.py:162-207`, `core/signals.py:34-75` |
| HOOK-5 | D webhooks: sent by the child after the commit, HMAC with `WEBHOOK_SECRET`, `WEBHOOK_TIMEOUT` 10 s, private addresses refused. A job with a pending webhook stays in the live table until it is settled. | `django_sqlery/webhooks.py:205-260`, `django_sqlery/models.py:1146-1149` |

## 6. Retries

| Id | Behavior | Where |
|---|---|---|
| RETRY-1 | Delay = `retry_backoff` x 2^`retry_count` seconds. | `core/worker.py:128-150` |
| RETRY-2 | `retry_intervals` win outright; the last one repeats. No cap, no jitter. | `core/worker.py:128-150` |
| RETRY-3 | When the budget is spent the last failure is final (`failed`); each earlier one is `archived`. | `core/worker.py:619-625`, `django_sqlery/backend.py:1320-1342` |
| RETRY-4 | A retry is a **new job** with `parent_job_id`, `retry_count` + 1 and the name `<base>:retry:<n>`. It carries queue, priority, tags, dependencies, meta, callbacks, timeouts, `result_ttl`, `failure_ttl`; also `ttl`, `scheduled_task_id` and, in D, the webhook fields (B10, fixed). | `core/worker.py:627-698`, `core/retry.py:208-252` |
| RETRY-5 | `autoretry_for` / `dont_autoretry_for` on the task decide by exception class. | `core/retry.py:172-187` |
| RETRY-6 | `raise Retry(countdown=...)` and `self.retry()` choose the delay but still need budget. | `core/retry.py:190-192`, `core/retry.py:76-97` |
| RETRY-7 | `RETRY_BACKOFF_MAX` caps the exponential delay; `RETRY_JITTER` replaces it by a random value from 0 to it. | `core/worker.py:128-150`, `core/retry.py:195-205` |
| RETRY-8 | A crash between "failed" and "retry created" is repaired: every `RETRY_RECOVERY_INTERVAL` (30 s) any worker looks for jobs marked for more than 60 s and creates the missing retry, once. | `core/worker.py:595-617`, `core/worker.py:1231-1244` |
| RETRY-9 | The marker is `termination_reason` = `retry_pending...`; such a job stays in the live table and is moved as `archived` once its retry exists. | `core/retry.py:51-53`, `django_sqlery/backend.py:478-498` |

## 7. Crashes and dead workers

| Id | Behavior | Where |
|---|---|---|
| CRASH-1 | The child ends without a report: the parent fails the job, `Child process exited with status <n>` (a signal counts as 1). Retried within `max_retries` only with `RETRY_ON_CRASH` (#98), off by default. | `core/worker.py:1350-1617` |
| CRASH-2 | With `acks_late` and `reject_on_worker_lost` it is released instead and runs again. Policy: decorator > `SQLERY_*` environment > settings. The **parent imports the task module** to read it. | `core/liveness.py:71-119`, `contract/zombie_sweep.py:130-151` |
| CRASH-3 | At most `max_crash_requeues` (3) abandoned attempts, then it fails. | `contract/zombie_sweep.py:130-151` |
| CRASH-4 | `sys.exit()` in a task is a crash, even with status 0. | `core/worker.py:1741-1767` |
| CRASH-5 | Parent killed: the child finishes its job, stores the result, then sees the closed pipe and exits. | `core/worker.py:1769-1831` |
| CRASH-6 | Both killed: the attempt stays open until MAINT-1. | `core/daemon.py:883-964` |
| CRASH-7 | Killed inside the claim: the transaction rolls back; the job is still queued. | see CLAIM-3 |
| CRASH-8 | A running job that is released is claimed again, possibly while the old body still runs; DONE-3 rejects the older result. | `django_sqlery/backend.py:1853-1869` |
| CRASH-9 | A child that ends with status 0 before it has reported the job is a crash (`Child process exited with status 0`; #78; before: B1). With a report and no recorded outcome (superseded) nothing is done. | `core/worker.py:1576` |
| REVOKE-1 | Revoking a queued job cancels it (history, `cancelled`). | `core/result.py:222-241`, `django_sqlery/backend.py:688-729` |
| REVOKE-2 | Revoking a running one with `terminate` sets a flag in `meta`; the parent reads it every `REVOKE_POLL_INTERVAL` (2 s, 0 = never), stops the child, fails the job with `Revoked by user`. No retry. | `core/worker.py:1350-1617`, `django_sqlery/backend.py:447-455` |
| REVOKE-3 | Stopping means SIGTERM to the process group, up to 5 s, then SIGKILL. | `core/worker.py:1853-1887` |
| PAUSE-1 | D: `sqlery_worker.paused_until` stops claiming until it passes; read once per heartbeat interval. S has no such column. | `core/worker.py:2208-2218`, `django_sqlery/backend.py:647-650` |
| STOP-1 | A stop request takes effect at the next slice (at most 1 s) when idle. | `core/worker.py:2016-2064` |
| STOP-2 | When busy, the child's group gets SIGTERM at once; the job then follows CRASH-1 or CRASH-2. There is no grace period for the job. | `core/worker.py:932-1218` |
| STOP-3 | At the end: pool child stopped (2 s, then killed), row `dead`, leases deleted. | `core/worker.py:1833-1851`, `core/worker.py:932-1218` |
| STOP-4 | Exit status 0 and no process left. | `core/worker.py:932-1218` |

## 8. Time: heartbeats, waits, leases, schedules, sweeps

| Id | Behavior | Where |
|---|---|---|
| BEAT-1 | Idle: one beat per tick (the smaller of half the lease and `WORKER_HEARTBEAT_INTERVAL`), and after a job. | `core/worker.py:2095-2103`, `core/worker.py:2240-2254` |
| BEAT-2 | Busy: one per `WORKER_HEARTBEAT_INTERVAL` with `current_job_id`. | `core/worker.py:1350-1617` |
| BEAT-3 | SIGUSR1 asks for one at the next slice. | `core/worker.py:2220-2238` |
| BEAT-4 | If a pass took over 3 poll intervals without a child, connections are reset. | `core/worker.py:2220-2238` |
| WAKE-1 | Idle wait: `WORKER_POLL_INTERVAL` (5 s) in slices of 1 s. | `core/worker.py:2016-2064` |
| WAKE-2 | Shortened to the next delayed job (+ 50 ms, at least 100 ms), as known at the last tick. | `core/worker.py:2081-2093` |
| WAKE-3 | `SQLERY_PG_NOTIFY`: an extra autocommit connection LISTENs on one channel per queue; a NOTIFY ends the wait. | `core/worker.py:1889-1963`, `core/pg_notify.py:87-119` |
| WAKE-4 | A lost LISTEN connection falls back to polling and is reopened, at most every 30 s. D uses the parameters of the ORM connection, `OPTIONS` included (`django_pg_dsn`, #84; before: B11). | `core/worker.py:1998-2014` |
| LEASE-1 | One leader per queue: `sqlery_daemon_lease`. Taken at start, deleted on a clean stop. | `django_sqlery/backend.py:1962-2004`, `fastapi_sqlery/backend.py:1004-1171` |
| LEASE-2 | An expired lease is taken over by whoever ticks first. | same |
| LEASE-3 | Renewed at half its life when idle, and twice a second while a child runs. | `core/worker.py:2154-2199`, `core/worker.py:1350-1617` |
| SCHED-1 | The leader enqueues due cron tasks. Advancing `next_run_at` and creating the job is one compare-and-set step. | `core/scheduler.py:133-241`, `django_sqlery/backend.py:1390-1433` |
| SCHED-2 | D: `interval` tasks. | `django_sqlery/models.py:291-305` |
| SCHED-3 | D: `once` tasks disable themselves. | `core/scheduler.py:133-241` |
| SCHED-4 | A tick fires once however many workers there are. | `django_sqlery/backend.py:1390-1433` |
| SCHED-5 | `interval` and `once`: skipped while an earlier job of the task is unfinished (check, then act: not atomic). | `django_sqlery/backend.py:1378-1383` |
| SCHED-6 | Missed runs are not replayed; the next one is in the future. Tasks changed by others are noticed within `SCHEDULER_RECHECK_INTERVAL` (10 s). | `core/scheduler.py:257-304`, `core/worker.py:2154-2199` |
| SCHED-7 | Jitter: `SCHEDULER_JITTER_SECONDS` (D), `scheduler_jitter_seconds` (S). | `core/scheduler.py:243-255` |
| MAINT-1 | The leader, right after winning and then every `PARTITION_MAINTENANCE_INTERVAL_MINUTES` (5): fails or requeues jobs whose worker is gone (PID, row, status, beat older than 3 x the alive timeout). It never goes by the job that the worker row names (ZS-4 is left out, as a worker may run several jobs). Only the daemon does, and only if the row was written at or after the claim (ZS-4a, #102, **B18**). | `core/maintenance.py:54-73`, `core/daemon.py:883-964`, `contract/zombie_sweep.py` |
| MAINT-2 | Marks worker rows `dead` when they were silent for `WORKER_ALIVE_TIMEOUT` or their local process is gone. | `core/worker_pool.py:219-290` |
| MAINT-3 | PostgreSQL: creates partitions ahead, drops those past retention, after calling `SQLERY_PARTITION_ARCHIVE_HOOK` (Python). | `core/maintenance.py:30-51`, `core/history.py:460-482`, `core/history.py:485-518` |
| READY-1 | One entry per claimable queued job; every enqueue, requeue, cancel and finish keeps it so. | `core/ready_sql.py:75-98`, `django_sqlery/ready.py:97-116` |
| READY-2 | One blocked row per open dependency, instead of an entry. | `django_sqlery/ready.py:208-230` |
| READY-3 | Repair by the leader every `READY_QUEUE_SWEEP_INTERVAL` (60 s): entries restored, ghosts dropped, blocked jobs judged again, 200 at a time. | `core/scheduler.py:61-87`, `django_sqlery/ready.py:346-394` |
| READY-4 | PostgreSQL, `READY_ROTATION_ENABLED`: two slots of the ready table are switched and truncated in turn. | `core/rotation.py` |
| READY-5 | The same sweep moves finished jobs stranded in the live table into history after `HISTORY_SETTLE_GRACE_SECONDS` (60). | `django_sqlery/history.py:235-287`, `fastapi_sqlery/backend.py:2995-3038` |

## 9. Losing the database

| Id | Behavior | Where |
|---|---|---|
| DBCON-1 | Lost while idle: nothing is claimed; connections are thrown away and probed anew after a jittered, doubling delay (`DB_RECONNECT_BACKOFF_BASE` 0.5, `_MAX` 30). | `core/worker.py:1619-1644`, `core/db_resilience.py:448-453` |
| DBCON-2 | Lost while a job runs: the body goes on; see DONE-8. | `core/worker.py:330-505` |
| DBCON-3 | A server restart is survived in both states, by the same process. | `core/db_resilience.py:421-445` |
| DBCON-4 | During an outage at completion the parent retries for ever, or 3 more times once asked to stop. | `core/worker.py:1646-1671` |
| DBCON-5 | Lock waits, deadlocks and `database is locked` are retried 3 times from 0.1 s at the decorated calls. | `core/db_resilience.py:110-156` |

## 10. The daemon

`sqlery daemon` / `manage.py daemon` is a second program around the worker. A native *worker* does not replace it, so the harness does not cover these items; they are listed as gaps.

| Id | Behavior | Where |
|---|---|---|
| DAEMON-1 | Every `DAEMON_CHECK_INTERVAL` (10 s): own row `daemon_<node>`, leases, SIGUSR1 to local workers, scheduler, sweeps. | `core/daemon.py:433-876` |
| DAEMON-2 | Starts workers up to the configured number as `python -m sqlery.core.worker_runner`; a native engine must be selectable here. | `core/worker_pool.py:100-188`, `core/worker_pool.py:336-386` |
| DAEMON-3 | Moves staged `sqlery_scheduled_job` rows into the queue 30 s ahead, under an advisory lock. **Only the daemon does this**: a worker alone never runs a job scheduled beyond `SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS`. | `core/scheduler.py:548-752` |
| DAEMON-4 | Retention cleanup every 6 h; dead worker rows purged after 120 s (B12, fixed). | `core/daemon.py:1114-1156`, `core/cleanup.py` |
| DAEMON-5 | Finds and repairs irregular workers; kills job children whose worker is gone. | `core/worker_pool.py:666-772` |

`MIX-1` is not a behavior of one engine but a requirement: workers of both engines share one database and every rule above holds between them.

Other executors that write the same tables and are **not** this engine: `django_sqlery/_executor_impl.py` (`run_jobs`: runs in the same process, writes `Job timed out after <n> seconds (SIGALRM)`, reason `timeout_<n>s`, retries that keep webhook fields and `scheduled_task_id`, orphans marked `orphaned_claimer`), `core/async_worker.py`, the Lambda handlers. They stay in Python; a native worker must live beside them.

## 11. Tables written

"Parent" is the worker's main process, "leader" the parent while it holds the queue's lease, "child" the process running the job. Table names without the `sqlery_` prefix.

| Table | Writer and moment | Columns |
|---|---|---|
| `queued_job` | producer (enqueue); leader (due scheduled task) | whole row, `status='queued'`, `version=0` |
| | child: failure that owes a retry | `status`, `error`, `traceback`, `runs`, `termination_reason='retry_pending...'`, times, `version`+1; stays live |
| | child, or any parent in the lost-retry sweep | new retry row |
| | child: completion; parent: safety net, revoke, crash; leader: sweep | row deleted, moved to history |
| | child: checkpoint, `save_meta`; revoke caller | `meta` |
| | **never by a claim or a release** | |
| `job_history` | whoever finishes the job, same transaction as the delete | full row, final `status`, `started_at`, `finished_at`, `duration_seconds`, `worker_id`, `worker_pid`, `child_pid` (from the attempt), `version`+1 |
| `job_attempt` | parent at the claim | insert: `job_id`, `token`, `worker_id`, `worker_pid`, `node_id`, `claimed_at` |
| | parent before the body | `child_pid` |
| | whoever finishes or releases | `finished_at`, `outcome` (`success`, `failed`, `abandoned`, ...) |
| `job_ready` | enqueue, release, dependency finished, sweep | insert |
| | claim, cancel, finish, ghost sweep | delete |
| `job_blocked` | enqueue with open dependencies / release, failure, sweep | insert / delete |
| `worker` | parent: start, beats, stop | `status`, `last_heartbeat`, `current_job_id`, `jobs_processed`, `total_busy_seconds` (D), `queues`, `pid`, `node_id` |
| | D: claim / D: child at completion | `busy` + `current_job_id` / `idle` (no beat) |
| | leader: dead-worker sweep | `status='dead'` |
| `registry` | D only: claim | a `started` row with `metadata`; the leader's ready queue sweep sets `exited_at` once the attempt has ended (B14, fixed) |
| `daemon_lease` | parent | insert or take over, `expires_at`, delete |
| `tag_lock` | D claim of a limited tag; `set_tag_concurrency_limit()` | `tag`; `concurrency_limit` |
| `result_cache` | child | upsert by `cache_key` |
| `scheduled_task` | leader | `last_run_at`, `next_run_at`, `updated_at`; D `once`: `enabled` |
| `scheduled_job` | producers; deleted by the daemon (DAEMON-3) | staged jobs |
| `daemon_command` (D), `lease` (S), `queued_job_legacy` (PG) | not by the worker | |

PostgreSQL sequences the engine draws from: job id, attempt id, ready generation, and the two rotation sequences. Job ids are not consecutive numbers in either mode; they are derived from a UUID.

## 12. Differences

| Topic | Django | Standalone |
|---|---|---|
| Claim | pages of 10 candidates, checks in Python, then the atomic claim | one entry at a time; expiring, failing or blocking a candidate commits by itself, the claim proper is one transaction |
| Worker row at claim | in the claim's transaction | separate beat |
| Registry, webhooks, pause, busy seconds, `interval`/`once` tasks | yes | no |
| `runs` text limit | 2000 | 1000 |
| ttl text | `Job expired after <n>s in queue` | the same + ` (ttl)` |
| Dependents of a job that will be retried | failed at once (B3) | wait |
| Schema | migrations by the user; refuses to start | created and upgraded at every start |
| `scheduled_at` staging threshold | 1 day | 7 days |
| Callback `job.id` without `job_name` | the id (B13, fixed) | the id |

| Topic | PostgreSQL | SQLite / libSQL |
|---|---|---|
| Claim lock | row locks, `SKIP LOCKED` | one writer for the whole file |
| Partitions, rotation, NOTIFY, session limits | yes | no |
| Reconnect (section 9) | yes | not needed; `database is locked` is retried |
| libSQL | | D only, embedded file, through `django_sqlery/libsql_backend` |

## 13. Settings read by the worker

Default "D / S" is what the worker gets when the key is not set. Django keys go into `DJANGO_SQL_JOBS`; the environment column is for standalone unless marked "both".

| Key | Default D / S | Environment | Used for |
|---|---|---|---|
| `WORKER_QUEUES` | `["default"]` / same | `SQLERY_WORKER_QUEUES` (both) | START-2. `DEFAULTS` says `high, default, low`, which this reader never sees |
| `WORKER_POLL_INTERVAL` | 5 | none | WAKE-1, START-6 |
| `WORKER_HEARTBEAT_INTERVAL` | 5 | none | BEAT |
| `WORKER_ALIVE_TIMEOUT` | 30 | none | QLOCK-3, MAINT |
| `WORKER_POOL` | `prefork` | `SQLERY_WORKER_POOL` (both) | POOL-1, 2 |
| `WORKER_MAX_TASKS_PER_CHILD`, `WORKER_MAX_MEMORY_PER_CHILD`, `WORKER_DB_REUSE_MAX` | none, none, 100 or the recycle rate | `SQLERY_` + name (both) | POOL-3, 4 |
| `KEEP_PG_CONNECTION_ACROSS_FORK` | false | none | connections around a fork (D) |
| `DEFAULT_TIMEOUT_SECONDS` | 600 | none | LIMIT-4 |
| `REVOKE_POLL_INTERVAL` | 2.0 | none | REVOKE-2 |
| `RETRY_BACKOFF_MAX`, `RETRY_JITTER` | none, false | none | RETRY-7 |
| `RETRY_RECOVERY_INTERVAL` | 30 | none | RETRY-8 |
| `TASK_ACKS_LATE`, `TASK_REJECT_ON_WORKER_LOST`, `MAX_CRASH_REQUEUES` | false, false, 3 | `SQLERY_` + name (both) | CRASH-2, 3 |
| `ALLOWED_TASK_MODULES` | none | `SQLERY_ALLOWED_TASK_MODULES` (commas) | BODY-1 |
| `LOG_TASK_ARGUMENTS` | false | none | arguments in the log |
| `LOG_DIR` | `BASE_DIR/tmp` / `/tmp/sqlery` | none | START-8 |
| `TAG_CONCURRENCY_LIMITS`, `TAG_RATE_LIMITS` | `{}` | none | TAG |
| `ENABLE_REGISTRIES` | true / not used | none | CLAIM-7 |
| `SQLERY_PG_NOTIFY` | false | `SQLERY_PG_NOTIFY` | WAKE-3 |
| `SCHEDULER_RECHECK_INTERVAL` | 10 | none | SCHED-6 |
| `SCHEDULER_JITTER_SECONDS` / `scheduler_jitter_seconds` | 0 | `SQLERY_SCHEDULER_JITTER_SECONDS` | SCHED-7 |
| `READY_QUEUE_SWEEP_INTERVAL`, `READY_QUEUE_SWEEP_TIMEOUT` | 60, 10 | none | READY-3 |
| `READY_ROTATION_ENABLED`, `_INTERVAL`, `_DRAIN_BATCH` | false, 60, 1000 | `SQLERY_` + name | READY-4 |
| `HISTORY_SETTLE_GRACE_SECONDS` | 60 | none | READY-5 |
| `PARTITION_MAINTENANCE_ENABLED`, `PARTITION_MAINTENANCE_INTERVAL_MINUTES` | true, 5 | interval: `SQLERY_` + name | MAINT |
| `SQLERY_PARTITION_INTERVAL`, `_PREMAKE`, `_RETENTION`, `_ARCHIVE_HOOK` | `1 day`, 7, `30 days`, none | same names | MAINT-3 |
| `SQLERY_LIVE_PARTITION_INTERVAL`, `_GRACE` | `1 hour`, `1 hour` | same names | MAINT-3, live table |
| `PG_STATEMENT_TIMEOUT_MS`, `PG_LOCK_TIMEOUT_MS`, `PG_IDLE_IN_TRANSACTION_TIMEOUT_MS` | 30000, 10000, 60000 | `SQLERY_` + name | CONF-4 |
| `SQLITE_WAL_MODE`, `SQLITE_BUSY_TIMEOUT_MS` | true, 5000 / S: true, not used | none | CONF-5 |
| `DB_RETRY_MAX_ATTEMPTS`, `DB_RETRY_BACKOFF_BASE` | 3, 0.1 | none | DBCON-5 |
| `DB_RECONNECT_BACKOFF_BASE`, `DB_RECONNECT_BACKOFF_MAX` | 0.5, 30 | `SQLERY_` + name | DBCON-1 |
| `POOL_SIZE`, `MAX_OVERFLOW`, `POOL_TIMEOUT`, `POOL_RECYCLE` | S: 5, 10, 30, 1800 | `SQLERY_` + name | SQLAlchemy pool |
| `DATABASE_URL` | S: none | `SQLERY_DATABASE_URL` | the database |
| `WEBHOOK_SECRET`, `WEBHOOK_TIMEOUT` | D: none, 10 | none | HOOK-5 |

Environment only: `DJANGO_SETTINGS_MODULE`, `SQLERY_FORCE_STANDALONE`, `NODE_ID`, `SQLERY_DEBUG`, and everything libpq reads (`PGHOST`, `PGSSLMODE`, `PGPASSFILE`, `PGSERVICE`...).

## 14. What user code can reach

These must stay Python: task functions and their import; `bind=True` and `TaskContext`; `autoretry_for`, `dont_autoretry_for`, `Retry`; `acks_late`, `reject_on_worker_lost`, `max_crash_requeues`, `soft_time_limit` on the decorator; `on_success_path`, `on_failure_path`; the five lifecycle signals; `meta` with `save_meta()`; `checkpoint()`; the result cache; `get_current_job()`; `str()` of results and exceptions; the partition archive hook; Django's `connection_created` receivers and database wrappers on the user's connection; the project's `LOGGING`.

What can move to native code and how the two sides talk is proposed in [BOUNDARY.md](BOUNDARY.md).
