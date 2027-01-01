# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

## [0.39.4] - 2027-01-01

No new migrations since 0.39.0. An installed 0.39.3 works the same.

### Fixed

- The check for replaced sqlery code, which the Blood engine makes before it starts, can read the imports of a module on Python 3.15 (#114). Installed releases carry the result of this scan, so it only failed after a change to sqlery's own source.

### Tests

- A regression test for #117: a stop signal inside a log line stops worker and daemon.
- Four test files no longer fail when a Django test runs before them, and `tests/docker.sh` with `SHARDS` leaves the opt-in engine parity suite out.

## [0.39.3] - 2027-01-01

No new migrations since 0.39.0.

### Fixed

- **A worker or daemon that got SIGTERM or SIGINT while it wrote a log line did not stop (#117).** It went on claiming jobs until a second signal or SIGKILL, and a running job was not told either. The Blood engine was not affected.

## [0.39.2] - 2027-01-01

No change to the library itself since 0.39.1, and no new migrations.

### Changed

- **CI finds mistakes sooner.** It first checks the environment (Python, Django, PostgreSQL, inside Docker or not) and lists every test. Then one cell of the matrix runs, and the others only if it passes. Tests that failed in the last run go first.
- A hanging test stops after two minutes (five for the slowest one) and a job after 30. A new push to a pull request stops its old run.
- The tests run once per cell, with coverage, instead of twice. `tests/ci.sh` runs the same steps on any machine.

## [0.39.1] - 2027-01-01

No new migrations since 0.39.0. First published as `v0.39.1-blood`, with the same code. Release versions no longer carry a `-python` or `-blood` suffix: the wheels of a release have both engines.

### Fixed

- **Standalone on SQLite: several workers on one file no longer fail with "database is locked" as easily (#113).** sqlery now switches the file to WAL mode, as it already did in Django mode. Before, a worker could exit at its start, and a job that had run could end as `failed`. SQLite keeps `-wal` and `-shm` files next to the database while it is in use; copy them too, or use `sqlite3 .backup`. Set `SQLITE_WAL_MODE` to `False` to keep the old mode, for example on a network file system.
- Alembic migrations that run inside a process no longer switch off its loggers (#108).

## [0.39.0-blood] - 2027-01-01

**This release has migrations** (Django `0045`, Alembic `0026`: tables for the engine's starts and alarms). Run them before you start the new workers.

### Breaking

- **A job whose process died fails by default, everywhere (#98).** `run_jobs` and the stale-job clean-up used to retry it, other places did not. Set `RETRY_ON_CRASH` to let `max_retries` cover a crash. `acks_late` works as before.

### Added

- **The second worker engine, written in Blood, is now watched (#97).** It is still off by default (`SQLERY_WORKER_ENGINE=native`). Both dashboards show which engine runs, and an alarm when it misbehaves. After repeated crashes the workers go back to the Python engine on their own.
- Wheels with the engine for Linux on x86-64 and ARM64 (glibc 2.28 or later). An installation from git has the Python engine only.
- `sqlery.compat.celery` has Celery's module paths, and `rq.timeouts` and `rq.cron` have import paths too (#99).
- A warning when a Celery `beat_schedule` is not in the database (#99).

### Fixed

- **Two jobs of a serial queue could run at once** with `run_jobs` on PostgreSQL, and with a claim by job id (HTTP trigger, standalone Lambda) (#85).
- **Crash recovery could release another worker's attempt**, so a job ran twice at the same time (#85).
- A retry keeps its ttl, scheduled task and webhook settings. A ttl counts from the time the job is due (#85).
- A soft time limit keeps the default hard limit (#85).
- A five-argument `on_failure` callback gets the exception when the job ran in a worker's child process (#85).
- A result with a NUL character no longer makes the job fail (#85).
- The webhook of an expired job goes out after the commit (#85).
- Django: `LISTEN` works with PostGIS and custom PostgreSQL engines; the started registry lists only running jobs (#85).
- Standalone: the daemon deletes the rows of dead workers; `initialize()` keeps options that it is not given (#85).
- With `NODE_ID` set, every sweep uses it as the name of the node (#85).
- `manage.py cleanup_jobs` works again, and as documented (#100).
- `AsyncResult` does not report a failure while the retry is pending (#101).
- Blood engine: it starts on libSQL again.

### Known issues

- Standalone mode on SQLite, both engines: several workers that write to one file at once can fail with "database is locked". A worker can exit at its start, or a finished job can be saved as failed (#113). PostgreSQL and Django mode are not affected. Fixed in 0.39.1.

## [0.38.0rc1-blood] - 2026-12-31

### Added

- **Preview: a second worker engine, written in Blood.** It is off by default. Switch it on with `SQLERY_WORKER_ENGINE=native`, or `WORKER_ENGINE: "native"` in Django's `DJANGO_SQL_JOBS`. Your tasks stay Python; the engine claims the jobs, supervises the processes and writes the results. If it cannot run your configuration, the worker logs the reason and uses the Python engine.
- The engine is only in the wheel on the release page (Linux x86-64, glibc 2.28 or later). An installation from git has the Python engine only.

## [0.37.2-python] - 2026-12-31

### Fixed

- **Worker: a lost database connection does less harm.** The next job no longer fails on the dead connection (#104). A job whose claim lost its confirmation goes back to the queue instead of staying `running` (#105); the async worker does not do this yet. In Django mode `on_success` also runs when the connection was lost during the job (#107), unless the second attempt to save the result fails too.
- **Partition maintenance on PostgreSQL releases its advisory lock after an error inside a transaction (#109).** The caller now gets the original error.

## [0.37.1-python] - 2026-12-31

### Fixed

- **Standalone: the daemon no longer marks healthy jobs as failed (#102).** Its sweep for abandoned jobs could look just after a worker had claimed a job, while the worker's row still named the job before. The new job was then failed with "moved on to job … this job was abandoned", although it ran to its end. Django mode was not seen to be affected. *Look for failed jobs with `termination_reason = 'zombie_job'` and that text: their work was probably done, so check before you run them again. Jobs that depend on them may have failed too.*

### Development

- `make test-docker` runs the CI steps on your machine in Docker, with the Python, Django and PostgreSQL version you choose, and also the PostgreSQL tests that CI skips (#106).

## [0.37.0-python] - 2026-12-31

The last version before the first one with the Blood engine. The package itself reports `0.37.0+python`, because Python packaging does not accept the suffix with a hyphen.

### Changed

- **Workers spend less CPU per job (#77).** The queries a worker runs for every job and while idle no longer go through the ORM; their SQL lives in one file, `sqlery/sql/catalogue.json`. Claiming a no-op job takes about 2 to 4 times less client CPU, depending on the mode and database. The statements, the stored rows, the settings and the public API are unchanged. **Check this if you hook into sqlery's own queries:** SQLAlchemy `do_orm_execute` and `before_execute` listeners no longer see these statements (cursor events still do), and custom managers patched onto sqlery's Django models no longer affect them. Django signals still fire.

### Fixed

- **A task process that exits with status 0 before it reports its result is a crash (#78).** The job stayed `running` before. *Check tasks and libraries that call `os._exit(0)`: such a job now fails, or runs again under `acks_late` with `reject_on_worker_lost`.*
- **Django: jobs that depend on a failing job wait until its retries are used up (#79).** They failed at the first failed attempt before. If one dependency has failed for good while another is pending, the dependent now fails at once, as in standalone mode. *Look for jobs that failed with `dependency_failed` although the retry succeeded, and enqueue them again.*
- **Signals and the result cache of async tasks see the real result (#80).** They ran before the body of the task did. *Delete rows of `sqlery_result_cache` whose output contains `<coroutine object`, and review `task_success` receivers.*
- **Standalone on PostgreSQL creates its daily partitions again (#81).** Their rows went to the default partitions. *Rows already there stay: move or delete old ones in `sqlery_job_history_default` and the default partition of the attempt table by hand.*
- **A database error inside an open transaction is no longer retried on a new connection (#82).** On libSQL a write conflict could end the worker. *Code that calls the backend inside `atomic()` should retry the whole transaction.*
- **A failure whose message holds a NUL or invalid Unicode is recorded and retried (#83).** Those characters become U+FFFD or `?`. *Look for jobs stuck in `running`.*
- **Django: LISTEN connects with the database `OPTIONS` (#84),** such as `sslmode`, `sslrootcert` and `service`. *With `sslmode=verify-full`, the worker must be able to read the CA file; otherwise it logs a warning and polls.*
- **A process that runs the standalone `AsyncWorker` on SQLite exits when the worker is done (#92).** The standalone extra now needs SQLAlchemy 2.0.46 or later.

- **Django mode works with `USE_TZ=False` (#88).** Retries, sweeps for dead workers and stuck jobs, and claims from serial queues failed every time; on SQLite also rate limits and cron tasks. *Datetimes read from sqlery's models are now timezone-aware in this setup, with the same local time, and JSON timestamps carry an offset. Compare them with `sqlery.django_sqlery.timezone.now()`; subtracting them from `datetime.now()` or Django's `timezone.now()` raises `TypeError`. Stored data does not change.*
- **Django on SQLite and libSQL: a dependent job no longer stays blocked after its parent succeeds (#89).** sqlery's transactions now take the write lock before they read, so they no longer fail with "database is locked" when another process has just written. *They wait instead, up to the database timeout.*
- **Standalone on SQLite: several workers together keep to tag concurrency and rate limits (#90).**
- **Django on PostgreSQL: partition cleanup skips a partition that is locked and tries it again later (#91).** One locked partition stopped the whole cleanup. *Check for old partitions that were never removed.*
- **Django: `job.then(...)` works (#95).** It always failed with `ModuleNotFoundError`. It also takes the options of `enqueue()`, such as `max_retries` and `allow_parallel`.
- **Django on SQLite: two workers of the legacy pool no longer run jobs of one serial queue at the same time (#85).**

## [0.36.0] - 2026-12-31

### Added

- **Queue wait of the last 24 hours on the Django dashboard (#73).** For each task with priority above 0: job count, average wait and longest wait. An average above 30 s suggests more workers. API: `GET admin/api/sqlery/queue-health/`.

## [0.35.0] - 2026-12-31

### Fixed

- **The standalone `AsyncWorker` honors `allow_parallel=False`, dependencies, tag limits and `ttl` (#72).** Its claim had a loop of its own that ignored all four; it now runs the same claim as the sync worker. **Check this if you use it:** `enqueue()` makes jobs non-parallel by default, so a queue of such jobs now runs one at a time whatever `concurrency` is. Set `DEFAULT_ALLOW_PARALLEL=True` or pass `allow_parallel=True` to keep them concurrent.
- **Two standalone workers on SQLite can no longer start two non-parallel jobs of one queue at once (#72).** The claim checks the queue again once it holds the write lock.

## [0.34.0] - 2026-12-30

### Security

- **Database password in the logs (#68).** A standalone sync worker with `SQLERY_PG_NOTIFY` on and a `postgresql+psycopg://` URL logged the start of that URL, password included. LISTEN errors are now logged without credentials. If you ran that setup, check your worker logs and consider changing the password.

### Changed

- **Nothing a job does to its PostgreSQL session reaches the next job (#67).** The prefork child resets the session after each job (settings, role, temporary tables, advisory locks) and closes the connection after a failed job. In Django, `connection_created` handlers therefore run after every job as well. Engines that standalone tasks create themselves are not covered.
- **Connections are renewed every 100 jobs by default (#67)** when neither `WORKER_DB_REUSE_MAX` nor `WORKER_MAX_TASKS_PER_CHILD` is set. `1` gives every job a new connection; `0` never forces a renewal.

### Fixed

- **Adding workers no longer slows down a queue of `allow_parallel=False` jobs (#66).** Blocked workers read and locked every waiting job, which starved the one that could claim. On a local PostgreSQL with Django, four workers went from 2.5 to 14.5 no-op jobs per second. `get_claimable_jobs()` takes an optional `exclude_serial_queues`; custom backends without it scan as before.
- **Standalone workers no longer reconnect for every job (#67).** One worker went from about 8.6 to 14.5 no-op jobs per second on a local PostgreSQL.
- **Standalone sync workers wake on NOTIFY with `postgresql+psycopg://` URLs (#68)** instead of falling back to polling.

### Known issues

- The standalone `AsyncWorker` ignores `allow_parallel=False` (#72).

## [0.33.0] - 2026-12-30

### Added

- **Celery-compatible crash recovery (`acks_late` / `reject_on_worker_lost`, #64):**
  - Added `@job(acks_late=, reject_on_worker_lost=, max_crash_requeues=)` on core and Django decorators, plus global settings/env vars `TASK_ACKS_LATE` (default `False`), `TASK_REJECT_ON_WORKER_LOST` (default `False`), and `MAX_CRASH_REQUEUES` (default `3`).
  - Added pure contract clause `zombie_sweep.crash_recovery_action` (`ZS-6`) with precedents in `tests/precedents/test_zombie_sweep.py`.
  - When enabled, zombie sweeps and forked-child crashes requeue abandoned jobs via `release_job` up to `max_crash_requeues` (counted from existing `sqlery_job_attempt` rows — no DB migration), then fail as `zombie_job` to prevent OOM poison-pill loops. Late completions from dead workers remain fenced by `JobFencingError`.

## [0.32.0] - 2026-12-27

### Added

- **Pro Live Dashboard & Full-Lifecycle Explorer (FastAPI + Django):**
  - FastAPI Pro dashboard (`/pro`) with clickable full-lifecycle pipeline (Queued, Scheduled, Running, Succeeded, Failed, Stuck), live SSE throughput sparkline, tabbed Job Explorer (`/api/v2/jobs`), slide-over Job Inspector (`/api/v2/jobs/{id}`), single-job retry (`/api/v2/unclog/retry-job`), and unclog operations.
  - Django Unified Dashboard upgraded with full-lifecycle Job Explorer (`/admin/api/sqlery/jobs/`), slide-over Job Inspector (`/admin/api/sqlery/jobs/<id>/detail/` showing kwargs, output, full traceback, and `JobAttempt` history), one-click retry (`/admin/api/sqlery/jobs/<id>/retry/`), and visibility-aware polling.
  - Drop-in `CeleryDashboardBackend` and Celery solar event scheduling (`sqlery.solar`).
- **Dashboard Code-as-Contract Party (`sqlery.contract.dashboard`):**
  - Extracted 11 pure, zero-I/O dashboard clauses (`DSH-1`–`DSH-11`) covering snapshot cache TTL freshness, pagination bounds, lifecycle status normalization, queue wait/duration timings, stuck-job detection, system health status, error preview truncation, and search matching, with full precedents in `tests/precedents/test_dashboard.py`.
- **RQ 3.x compatibility (#34, #28):** Support RQ 3.x public API and submodule imports in `sqlery.compat.rq`.

### Changed

- **Snappier dashboard updates:** Eliminated duplicate DB queries in `SqleryDashboardBackend.get_snapshot()`, added a short-TTL snapshot cache invalidated on writes, and switched both UIs to fingerprint-gated DOM updates with `AbortController` and `visibilitychange` handling.

### Fixed

- **Dynamic tag concurrency limits:** Load dynamic tag concurrency limits lazily on tagged jobs during claiming.

## [0.31.0] - 2026-11-29

### Added

- **Workflow primitives (#54, #55):**
  - **Heartbeat Checkpoints:** `checkpoint(data)` / `get_checkpoint()` persisted in `job.meta["_checkpoint"]` and automatically inherited across retries.
  - **Result Caching:** `sqlery_result_cache` table + `compute_cache_key`, `get_cached_result`, `set_cached_result`, `invalidate_cache`, wired into `invoke_task` / `ainvoke_task`.
  - **Dynamic Tag Concurrency Limits:** `sqlery_tag_lock.concurrency_limit` + `set_tag_concurrency_limit`, `delete_tag_concurrency_limit`, `get_tag_concurrency_limits` (merges with and overrides static `TAG_CONCURRENCY_LIMITS` at runtime).
  - Migrations: Django `0044_workflow_primitives`, Alembic `20261129_0025_workflow_primitives`.

### Changed

- **Code-as-contract expansion (#56):** Extracted `retry_policy`, `result_cache`, and `tag_limits` into pure `src/sqlery/contract/` party modules with full precedents in `tests/precedents/`.

### Fixed

- **Async queues can look up jobs by ID.** `AsyncQueue.get_job()` now uses the default storage backend or a configured Django or SQLAlchemy async backend. Missing jobs return `None`.
- **A hung worker is now detected and killed with its job (#48).** The daemon no longer writes a heartbeat for every worker whose process exists, so a deadlocked or frozen worker stops holding its slot (and, with `allow_parallel=False`, its whole queue) forever. A worker the daemon started that stays silent for 3x `WORKER_ALIVE_TIMEOUT` is killed together with its job's process group and its job is failed. Silence only counts while the daemon can reach the database, so workers are not killed after a database outage, and a PID the daemon did not start is never signalled.
- **A web container no longer reaps or kills another container's job (#47).** With `ENABLE_DAEMON=False` and 2+ containers on one PostgreSQL, `run_jobs` in container B probed the PID of a job running in container A, found it missing in its own PID namespace, failed the live job and ran the retry alongside it. Its stale-job pass could also SIGTERM/SIGKILL an unrelated local process that reused the PID. Each attempt now records the claiming node (`sqlery_job_attempt.node_id`, Django migration `0043`, Alembic `20261126_0024`), and the orphan probe and the stale kill run only for attempts claimed on the current node (clause `ZS-1a`). A job of another node, or claimed before the upgrade, still fails at the time threshold, without a signal. Replicas that share a hostname must set a distinct `NODE_ID`.

## [0.30.0] - 2026-11-23

### Fixed

- **An async worker marked dead recovers on its next beat (#41).** `aupdate_heartbeat` wrote only `last_heartbeat`, so an async worker marked `dead` (for example after an `async def` job blocked the event loop for `WORKER_ALIVE_TIMEOUT`) kept beating and stayed dead, while a sync worker recovered. Both async backends now restore `dead` to `idle` in the same single UPDATE (no extra statement), and the sync worker heartbeat states the same rule. Clause `WRK-5`.
- **A paused worker now stops claiming jobs.** `paused_until` (set by the dashboard API `pause`, `pause_for` and `unpause` actions) was shown in the UI but nothing read it, so a "paused" worker kept working. The sync worker, the async worker and the legacy `django_sqlery.worker_process` runner now skip the claim while `paused_until` is in the future (clause `WRK-6`, `contract.worker.may_claim`). A running job is not interrupted. The worker reads `paused_until` once per heartbeat interval (`WORKER_HEARTBEAT_INTERVAL`, at least 1 s for the sync worker) and keeps it, so a pause or an unpause takes effect within one heartbeat interval; a pause that runs out ends at `paused_until` (an idle wait is at most `WORKER_POLL_INTERVAL` longer). The read is a plain SELECT through the new `DatabaseBackend.get_worker_paused_until` (`aget_paused_until` for async), not `is_worker_paused`, which writes. SQL per job is unchanged. Pause stays Django-only: the standalone worker table has no `paused_until` column, so a standalone worker is never paused (the column and an endpoint need an Alembic migration and Django parity; not done).

- **A stuck non-parallel job no longer freezes its queue (#35).** The `allow_parallel=False` check ran after the claim, so the worker claimed and released the same blocked head job in a loop: every job behind it starved, other queues too, and a dead holder blocked until a zombie sweep ran (8 hours in production). The claim scan now skips a non-parallel job while its queue has a live holder, so later jobs still run (clause `QL-2`). A holder stops blocking when its worker is marked dead or has been silent for 3 x `WORKER_ALIVE_TIMEOUT`; a holder with no registered worker (Lambda, trigger) stops after its timeout plus 60 s (clause `QL-1`). PostgreSQL serializes the check with the claim per queue; SQLite does not (as with tag limits).
- **BREAKING: every claim path honors `allow_parallel=False` (#35).** The async worker, Lambda, HTTP trigger and subprocess paths ignored it, so jobs enqueued with the default (`allow_parallel=False`) ran in parallel there. They now run one at a time per queue. New setting `DEFAULT_ALLOW_PARALLEL` (default `False`) sets the `enqueue()` default; set it to `True`, or pass `allow_parallel=True`, to keep parallel runs.

## [0.29.3] - 2026-11-23

### Changed

- **Another user's process counts as alive (#40).** `WorkerPoolManager._pid_exists` treated `PermissionError` (a live process of another OS user on the same node) as gone, so the reaper could mark that worker dead and the safety net could kill it. Only `ProcessLookupError` now means gone, in the pool, in the daemon's zombie-job probe and in `DaemonManager.is_process_running` (which marked such a worker dead every heartbeat cycle, and a live daemon of another user as stopped), through one clause (`DWR-3`) and one edge, `core.liveness.pid_exists`. Any other `OSError` from the probe now counts as alive too (the daemon used to read it as gone).
- **One rule for a dead worker (#40).** `WORKER_ALIVE_TIMEOUT` is now the only silence limit. `WorkerPoolManager.cleanup_dead_workers` (the reaper a bare worker runs) used a fixed 60s (`REAP_SILENCE_SECONDS`, removed) and ignored the setting; it now marks a worker dead after `WORKER_ALIVE_TIMEOUT` (default 30s), as `is_beating` and the daemon startup reaper already did. A beat exactly `WORKER_ALIVE_TIMEOUT` old now counts as dead in all three. The 3 x timeout limit stays for the kill of an unresponsive process and for the zombie-job sweep. Clause `DWR-1`.

## [0.29.2] - 2026-11-22

### Fixed

- **Releasing a worker costs no extra statement (#37).** The 0.29.1 fix for #35 added a second UPDATE to every job completion. Release now writes status and current job only, in one UPDATE (no heartbeat, no extra statement per job): a silent worker keeps its stale heartbeat and `cleanup_dead_workers` marks it `dead`; a live worker beats on its own every few seconds.
- **`sqlery.fastapi_sqlery` exports real names (#37).** It re-exported `create_app` and `FastAPIBackend`, which do not exist, and a bare `except Exception` turned the error into an `ImportWarning`, so only the async backend was exported. It now exports `default_app`, `SQLAlchemyBackend`, `cli_app` and `SQLAlchemyAsyncBackend`, and catches only `ImportError`. `docs/TROUBLESHOOTING.md` names the real classes.
- **A bare install no longer crashes the CLIs with a traceback (#37).** Console scripts now start in `sqlery._cli` and, when `typer`, `rich`, `uvicorn` or the web stack is missing, exit with `pip install "sqlery[cli]"` (or `[standalone]`).
- **Swallowed errors are logged (#37).** `mark_job_failed` after a timeout kill (worker), `QueuedJob.force_stop` and `QueuedJob._release_worker` ended in `except Exception: pass`. Each now calls `logger.exception`; none raises.
- **The dashboard always renders templates request-first (#37).** The check that chose the `TemplateResponse` form misread the signature on starlette 0.48 and used the legacy form that starlette 1.0 removes. The standalone extra now requires `starlette>=0.29`.
- **CI fails when it should (#37).** The chaos and PostgreSQL-claiming steps ended in `|| echo`, so they never failed. That hid 9 chaos tests that had failed since #157 (they build a running job the pre-#157 way); they are skipped with the reason beside them, and their rules are pinned in `tests/unit/test_daemon.py`, `tests/test_worker_maintenance_35.py` and `tests/test_attempt_fencing_138.py`. PostgreSQL steps now fail when a PG test skipped for a missing or wrong database.

### Added

- **Log of threads alive at fork (#37).** `ForkSafeExecutor.fork` logs a warning with the thread names when more than one thread is alive (Python 3.12+ also warns, without names).

### Changed

- **Pause is documented as Django-only (#37).** `SQLAlchemyBackend.is_worker_paused` always returns `False`: the standalone worker table has no `paused_until` column and nothing sets one.
- **The standalone extra declares `sqlalchemy>=2.0`, `pydantic>=2.0` and `starlette>=0.29.0` (#37).** The code imports them directly; they were only transitive through the pre-1.0 `sqlmodel`.
- **Pydantic V3 readiness (#37).** The `class Config` blocks in `sqlery.core.models` are gone (`indexes` was never a SQLModel option; the generated DDL is identical on SQLite and PostgreSQL), and so is `typing.Optional`. pytest runs with `asyncio_mode = "auto"`.
- **CI matrix (#37).** Python 3.13 and 3.14 (3.15 may fail), Django 5.2, 6.0 and 6.1, PostgreSQL 15 on every cell and 18 on the newest, `ubuntu-24.04`, `astral-sh/setup-uv@v10.4.0` (no major tags since v8) with uv pinned.

## [0.29.1] - 2026-11-22

### Fixed

- **A bare worker runs the daemon's housekeeping (#35).** A deploy that runs only `WorkerProcess` never failed zombie jobs, marked dead workers or dropped drained live partitions. After a host reboot, one zombie attempt blocked a queue for 8 hours. The worker that holds the scheduler lease now runs these sweeps when it wins the lease and then every `PARTITION_MAINTENANCE_INTERVAL_MINUTES`.
- **Failing a zombie job no longer brings its dead worker back (#35).** The Django `_release_worker` set the worker to `idle` with a fresh heartbeat, so `cleanup_dead_workers` skipped it. A worker whose heartbeat is older than `WORKER_ALIVE_TIMEOUT` is now marked `dead`.

## [0.29.0] - 2026-11-22

### Added

- **Experimental libsql backend for Django (#19).** Run sqlery on a libsql file through a small Django database backend over the `libsql` module. Experimental.
- **The standalone dashboard accepts HTTP Basic (#23).** Browsers cannot send `X-Sqlery-Key`, so the HTML pages were unusable. The password is the dashboard key; the user name is ignored.

### Changed

- **A job costs about a third fewer statements and half the commits in the worker (#172).** A noop job through the prefork pool took about 35 SQL statements and 15 PostgreSQL commits (37 statements on SQLite); it now takes about 24 and 7 (24.5 on SQLite); noop jobs per second at concurrency 1 went from about 28 to about 44 on a local PostgreSQL (64 to 70 on SQLite). The cuts: the child runs the job object the parent claimed instead of reading it back (twice), and completes it without reading it again; it applies its session settings (`lock_timeout`, SQLite pragmas) once per connection instead of per job (so a job that changes or resets `lock_timeout` leaves that for later jobs on the same child connection until it reconnects); the completion no longer closes the same attempt twice; the prefork child tells the parent the outcome it recorded, so the parent no longer reads the finished job back (a child that could not record it, or the per-job fork pool, still reads it); the Django claim opens no savepoint of its own inside the worker's idle transaction (which already is one; called from elsewhere it keeps its own), and the worker no longer sends a second "busy" heartbeat right after a claim that already set it. The child sets `child_pid` only on its own copy of the job (for the history row); the parent still records it on the live job with its own statement. Attempt fencing, job history, revoke, timeouts, heartbeats and the #161 reconnect are unchanged. A backend's `mark_job_success` may take an optional `job` keyword (the Django backend does); others read the job as before.

### Fixed

- **`@async_job` enqueue works (#24).** It failed with "No default backend configured" (standalone) or `'DjangoAsyncBackend' object has no attribute 'create_job'` (Django). Enqueue now writes the job through the sync backend, off the event loop, and returns the job row.
- **Standalone CLIs and `sqlery-web` read `SQLERY_DATABASE_URL` (#21).** `sqlery jobs/tasks/queues/daemon/cleanup`, `sqlery-web` and bare uvicorn raised "Database not initialized". `get_engine()` now builds the engine once from the configured URL.
- **Concurrent first start on an empty PostgreSQL database no longer crashes (#20).** Bootstrap DDL now runs under a session-level advisory lock, so parallel starts no longer collide with `UniqueViolation`.
- **`daemon status` sees a foreground daemon, and `rqworker --burst` drains the queue (#26).** A foreground `daemon start` now writes its PID file. `--burst` ran one job per queue, then spawned a detached worker; it now runs the queue empty in-process.
- **The `postgres` extra installs `psycopg[binary]` (#17).** Plain `psycopg` needs the system libpq, and Django migrations import it even on SQLite.
- **A fast job's history row no longer loses its `child_pid`.** The worker parent recorded the child PID on the attempt only after it had handed the job to the child. A job that finished first (seen on failing noop jobs under load) copied an empty `child_pid` to `sqlery_job_history`. The parent now records the PID before the child gets the job: the prefork parent before it sends the job, the fork-per-job child waits for the parent's go-ahead. Statements per job are unchanged.
- **Workers keep their DB connection between jobs at `CONN_MAX_AGE = 0` (#169).** The worker loop and the prefork child ran Django's request-cycle `close_old_connections()`, which closes a `CONN_MAX_AGE = 0` connection every time: about two new PostgreSQL sessions per job. They now close only connections that are unusable (never one inside a transaction), whatever `CONN_MAX_AGE` says; an idle child connection is probed with `SELECT 1` before each job (one extra round trip per job, far cheaper than the reconnect it replaces). Like Django's request cycle, a connection whose autocommit a job left off is still closed, so a leaked transaction never reaches the next job. `WORKER_DB_REUSE_MAX` and the #161 reconnect are unchanged, and `CONN_MAX_AGE` still applies to web requests.
- **A worker whose claim comes back empty while jobs are queued no longer sleeps a poll interval (#171).** With several workers, a claim can return nothing although jobs are ready: siblings hold the ready entries with `FOR UPDATE SKIP LOCKED` (each locks a page, claims one), won the race for the head, or a whole page of entries was stale. Right after work (a job finished, or a NOTIFY woke the worker) an empty claim is now followed by one plain read, `has_claimable_ready()`; only if due ready entries exist does the worker re-claim at once, up to 4 times with a jittered, doubling pause (10 to 160 ms), before falling back to the normal wait. A worker that was idle runs no probe and no retry, and when the queue really is empty the probe is the only extra query (once per job finish or NOTIFY), so idle queries and commits per second are unchanged. This also covers #167 (a stale page makes the claim return None): the retry re-claims once the stale entries are dropped; the claim itself is unchanged.
- **The worker parent wakes as soon as the job's child reports (#170).** It used to sleep-poll at 5, 15, 35, 75, 155 ... ms, so a finished job sat unnoticed for a mean ~15 ms (a 50 ms job was reaped at the 75 ms tick). The prefork parent now blocks on the result pipe and the fork-per-job parent on a pidfd where `os.pidfd_open` works and otherwise on its outcome pipe (EOF when the child exits), so the wake does not depend on `pidfd_open` being available, with the same tick as timeout (via `poll`, so no 1024-fd `select` limit). Median lag after a 50 ms job: 23 ms to 8 ms. Heartbeats, revoke polling, signals and the parent safety-net timeout keep their cadence.

## [0.28.0] - 2026-10-27

### Upgrade notes

- **Daemon workers are forked from a preloaded launcher (#163).** They run the code the daemon loaded, so restart the daemon after a deploy, as with Celery. Set `WORKER_START_METHOD = "spawn"` to start each worker as a fresh interpreter, as before. In Django mode the launcher imports each installed app's `tasks` module at startup (`WORKER_PRELOAD_MODULES = []` turns that off).
- **Workers now run jobs in a long-lived prefork child by default (#161).** Before, every job got its own forked child (RQ's model). Now each worker keeps one child that runs job after job (Celery's default `prefork` pool). Module-level state and leaked memory now carry over between jobs until the child is recycled. Set `WORKER_POOL = "fork"` for the old behaviour, or `WORKER_MAX_TASKS_PER_CHILD` to recycle every N jobs.
- **Concurrency now defaults to the number of CPUs, like Celery (#161).** `MAX_WORKERS_PER_NODE` used to default to 1 (Django) or 3 (standalone). Unset, it is now the number of CPUs this process may use (CPU affinity and the container's cgroup quota). Set `MAX_WORKERS_PER_NODE`, `SQLERY_WORKER_CONCURRENCY` or `--concurrency` to keep a fixed count. Each worker is a separate process of about 75 MiB plus its job child, so check memory limits on small hosts.

### Added

- **Workers share memory like Celery's pool (#163).** With `WORKER_START_METHOD = "fork"` (the default) the daemon forks a launcher that preloads the task modules (`WORKER_PRELOAD_MODULES`, or each Django app's `tasks` module), drops its DB connections, runs `gc.freeze()` and forks every worker. Measured total memory with four workers: 236 MiB instead of 400 MiB, and 336 MiB instead of 799 MiB with a 60 MiB task module. `--start-method fork|spawn` on the daemon commands.
- **Every worker option is settable, with Celery's defaults (#161).** Precedence: `WorkerProcess(...)` arguments, then CLI flags (`--pool/-P`, `--max-tasks-per-child`, `--max-memory-per-child`, `--db-reuse-max`, `--concurrency/-c`), then `SQLERY_WORKER_*` environment variables (both modes; spawned workers inherit them), then settings. A child recycled for memory logs Celery's warning.
- **Configurable worker pool (#161).** `WORKER_POOL` (`"prefork"`, default, or `"fork"`), `WORKER_MAX_TASKS_PER_CHILD` and `WORKER_MAX_MEMORY_PER_CHILD` (KiB), with Celery's defaults (never recycle). The parent keeps claiming, heartbeats, lease renewal, revoke polling and the two-layer timeout. A hard timeout, a revoke or a crashed child kills the child, and the next job gets a fresh one. A job that cannot be pickled to the child runs in a per-job fork.
- **Workers survive losing the database connection (#161).** A lost connection is discarded and reopened with exponential backoff and full jitter (`DB_RECONNECT_BACKOFF_BASE`, default `0.5` s; `DB_RECONNECT_BACKOFF_MAX`, default `30` s). A worker claims nothing while the database is unreachable, and a running job keeps running. If a child cannot record a finished job's outcome, the worker parent reconnects and persists it (callbacks are not run in that case). A job is never re-run because a connection failed; only its own retry policy can run it again.
- **DB connections are refreshed at the child recycle rate (#161).** `WORKER_DB_REUSE_MAX` (Celery's `CELERY_DB_REUSE_MAX`; default: `WORKER_MAX_TASKS_PER_CHILD`) force-closes the child's and the parent's connections every N jobs. With neither set, only unusable or `CONN_MAX_AGE`-expired Django connections are closed around each job, as Celery does. The prefork parent no longer reconnects after every job (#111). Standalone: `SQLERY_WORKER_POOL`, `SQLERY_WORKER_MAX_TASKS_PER_CHILD`, `SQLERY_WORKER_MAX_MEMORY_PER_CHILD`, `SQLERY_WORKER_DB_REUSE_MAX`.

### Fixed

- **The standalone daemon no longer kills itself (#163).** Its heartbeat row carried its own PID, so it sent itself SIGUSR1 on its first cycle (exit 138), and it counted itself as one of its workers, so at concurrency 1 it ran none. Daemon rows now use PID 0, as in Django mode.
- **Stopping workers never signals a process group (#163).** `stop_all_workers()` sent SIGTERM to every heartbeat row, including the daemon's own PID-0 row. `os.kill(0, SIGTERM)` signals the caller's whole process group: a foreground daemon's shutdown also terminated its shell, and in Django mode that had been the case since daemon rows got PID 0.

## [0.27.0] - 2026-10-26

### Upgrade notes

- **Stop all workers, migrate, then start workers.** New migrations: Django `0042_claim_without_update`, Alembic `20261026_0023`. A worker started before the migration still claims with the old row UPDATE and would not be seen as running.
- **BREAKING for direct table access: a running job's live row now reads `status = 'queued'`.** Running means "has an open `sqlery_job_attempt`". `QueuedJob.objects.filter(status='running')` and raw SQL for `running` on `sqlery_queued_job` no longer match; use `JobAll` / `sqlery_job_all`, which still report `running` with `started_at`, `worker_id`, `worker_pid` and `child_pid` taken from the attempt. The migration converts rows stored as `running`.
- **Live-table partitions no longer follow `SQLERY_PARTITION_RETENTION`.** Drained live partitions are dropped within about two hours (#156). New settings: `SQLERY_LIVE_PARTITION_INTERVAL` (default `1 hour`, new partitions only) and `SQLERY_LIVE_PARTITION_GRACE` (default `1 hour`). Standalone partition maintenance now runs every 5 minutes.

### Changed

- **A claim no longer updates the job row (#157, #159).** It deletes the ready entry and inserts an attempt; the job row is written only at enqueue and at completion. This removes the last per-job dead tuple from the claim path. A partial index of open attempts by job backs the running-state lookups.
- **Drained live-job partitions are dropped within about two hours, not after 30 days (#156).** On partitioned PostgreSQL, a `sqlery_queued_job` partition is dropped when its upper bound is older than `SQLERY_LIVE_PARTITION_GRACE` (new, default `1 hour`), it is not the DEFAULT partition and it holds no row at all (rows of any status pin it). The emptiness check and the drop run under `LOCK TABLE ... ACCESS EXCLUSIVE NOWAIT`, with a 50 ms `lock_timeout` for the parent lock `DETACH` needs, so claims and enqueues never queue behind it; a failure retries on the next tick. `SQLERY_PARTITION_RETENTION` no longer applies to the live table (history and attempts keep it). New partitions of the live table are one hour wide (`SQLERY_LIVE_PARTITION_INTERVAL`, new, default `1 hour`; set `1 day` for the old shape) with at least a day premade; existing partitions are not repartitioned and mixed widths never overlap or leave gaps. The standalone default of `PARTITION_MAINTENANCE_INTERVAL_MINUTES` is now 5 (was 1440).
- **Health reports drained live partitions that cannot be dropped (#156).** `xmin_horizon.live_partitions` gives their number and age and the number still holding rows, and health is `degraded` past `PG_LIVE_PARTITION_STUCK_DEGRADED_SECONDS` (default 900, 0 disables). See `docs/TROUBLESHOOTING.md` and `docs/design/queue-robustness.md`.

## [0.26.1] - 2026-10-26

### Fixed

- **Every claim is fenced on status and version (#30, #153).** The legacy Django helpers `atomic_claim_job_postgres` / `_sqlite` (re-exported as `sqlery.db_compat.atomic_claim_job`) now delete the ready entry first (rowcount 1 is the claim) and update with `status = 'queued' AND version = <read>`, rolling back on a lost race. Before this, a candidate cancelled by raw SQL could still be claimed. The other claim paths gain the same `version` predicate.
- **TTL expiry persists in standalone mode (#29, #154).** `expire_ttl_jobs` changed detached rows, so a queued job past its TTL stayed claimable (for example through `claim_job_by_id`). It now expires through the backend's fenced path: the job moves to history and its ready and blocked entries are removed. A naive `created_at` counts as UTC.

## [0.26.0] - 2026-10-26

### Upgrade notes

Read these before upgrading; this release changes the schema and where finished jobs live.

- **Stop all workers, migrate, then start workers.** New tables are required, and workers refuse to start without them (`sqlery_job_attempt`, `sqlery_job_ready`, `sqlery_job_blocked`, `sqlery_job_history`). Django: `0036_drop_redundant_job_indexes`, `0037_job_attempt`, `0038_job_ready_queue`, `0039_job_history`, `0040_move_terminal_jobs`, `0041_ready_rotation`. Alembic (standalone): `20261026_0019` (attempts), `20261026_0020` (ready queue), `20261026_0021` (history), `20261026_0022` (rotation sequences). Standalone start-up without Alembic creates the same objects.
- **BREAKING: finished jobs leave `sqlery_queued_job`.** Terminal jobs (`success`, `failed`, `archived`) are moved to the insert-only `sqlery_job_history`. `QueuedJob.objects` and raw SQL on `sqlery_queued_job` now see only queued, running and transiently-finished jobs (a failed job owing a retry, a finished job whose webhook is still being delivered). To read jobs in any state use the read-only `JobAll` model (Django and SQLModel) or the `sqlery_job_all` view. Retry changed with it: `retry_failed_jobs` can no longer re-queue a history row, it creates a fresh child job with `parent_job_id` set to the failed job (once per failure). `cleanup_jobs` now only touches history, aged from `finished_at`.
- **`worker_pid` / `child_pid` now live on `sqlery_job_attempt`**, one row per claim, not on the job row. Code reading the PIDs from the job must read the open attempt instead.
- **A raw `UPDATE sqlery_queued_job SET status = 'queued'` is no longer enough to make a job claimable.** It becomes claimable only when the ready-queue sweep restores it (within `READY_QUEUE_SWEEP_INTERVAL`, default 60 s). Go through the library (`retry_failed_jobs`, `QueuedJob.objects.update(status="queued")`, `release_job`) for immediate effect. Terminal rows left in the live table by raw SQL are moved to history by the same sweep after `HISTORY_SETTLE_GRACE_SECONDS` (60).
- **Standalone mode now applies PostgreSQL session timeouts to every pooled connection.** Previously a bug skipped them (the SQLAlchemy backend has no `vendor`, so resilience setup returned early): `statement_timeout` 30 s, `lock_timeout` 10 s and the new `idle_in_transaction_session_timeout` 60 s are now set on each new pooled connection. Long-running statements or sessions idling inside a transaction beyond these limits are now cancelled by PostgreSQL. Tune with `PG_STATEMENT_TIMEOUT_MS`, `PG_LOCK_TIMEOUT_MS`, `PG_IDLE_IN_TRANSACTION_TIMEOUT_MS` (env `SQLERY_<NAME>`; `0` disables). Job child processes still skip `statement_timeout` and the idle timeout. Django mode already applied the first two.
- **Migration time.** `0040_move_terminal_jobs` (and Alembic `20261026_0021`) copy every existing terminal row into history in batches of 1000, one transaction each; the time scales with the number of terminal rows. It is not atomic and is resumable: if interrupted, run it again. Consider running `cleanup_jobs` first to shrink the table. The reverse moves the rows back.
- **New opt-in:** ready-table rotation (`READY_ROTATION_ENABLED`, PostgreSQL only) is off by default; nothing changes until you enable it.

### Changed

- **Claiming reads a ready queue (#139, #146).** Workers claim from `sqlery_job_ready` (one narrow entry per claimable job; `PARTITION BY LIST (slot)` on PostgreSQL) instead of scanning `sqlery_queued_job`, and jobs waiting on dependencies sit in `sqlery_job_blocked` until a dependency finishes instead of being re-examined by every claim. Enqueue, retry, requeue, cancel, expiry and the other paths that make a job claimable or not write their entry in the same transaction as the job row; a periodic sweep run by the scheduler leader (`READY_QUEUE_SWEEP_INTERVAL`, default 60 s, `READY_QUEUE_SWEEP_TIMEOUT`, default 10 s) repairs entries lost to raw SQL. The claiming-only partial index `sqlery_job_pending_idx` is dropped.
- **Finished jobs move to insert-only history (#140, #148).** Success, final failure and archival are an `INSERT .. SELECT` into `sqlery_job_history` plus a `DELETE` from the live table, fenced by the row's `version`; a stale completion raises `JobFencingError` and writes nothing. `sqlery_job_all` (`JobAll`) is a read-only union of live and history; `get_job_by_id`, retry chains (`parent_job_id`), dependency judgement, `AsyncResult` and the dashboard read across both. A job with a `webhook_url` stays in the live table until delivery resolves. `cleanup_jobs` drops history only; on partitioned PostgreSQL the daemon creates and drops daily partitions of the live table, history and attempt table. The `started_at DESC` / `finished_at DESC` indexes of the live table are dropped (Django). The scheduler leader's sweep also settles terminal rows stuck in the live table. Data migration: Django 0039 (schema) and 0040 (data), Alembic `20261026_0021`.
- **Redundant indexes dropped (#136, #143).** `(task_path, status)` and `(created_at DESC)` on `sqlery_queued_job` are removed (Django migration 0036): neither served a query, and the first defeated HOT updates because `status` changes on every transition.
- **Jobs record fenced attempts (#138, #145).** Every claim inserts a `sqlery_job_attempt` row with a fresh token in the claim transaction; completions close exactly their own attempt in the same transaction as the job update and are rejected with `JobFencingError` if it is no longer open; recovery abandons the open attempt. Kill, zombie detection and the dashboard read the child PID from the attempt. Django `0037_job_attempt`, Alembic `20261026_0019`.
- **Health reports the xmin horizon and table bloat (#137, #144).** New `idle_in_transaction_session_timeout` (`PG_IDLE_IN_TRANSACTION_TIMEOUT_MS`, default 60000) on sqlery's own sessions, so an idle-in-transaction session cannot pin the xmin horizon and stop VACUUM. `/health` and the dashboard gain an `xmin_horizon` block and go `degraded` past `PG_XMIN_AGE_DEGRADED_SECONDS` (300), `PG_DEAD_TUPLE_RATIO_DEGRADED` (0.5, with at least `PG_DEAD_TUPLE_MIN` = 10000 dead tuples on `sqlery_queued_job`) or `PG_SLOT_XID_AGE_DEGRADED` (5000000 xids for a replication slot or standby). See `docs/TROUBLESHOOTING.md`.

### Added

- **Opt-in ready-table rotation (#141, #149).** With `READY_ROTATION_ENABLED` (default off, PostgreSQL only) the scheduler leader rotates `sqlery_job_ready` through three slots and reclaims drained ones with `TRUNCATE` instead of waiting for VACUUM, bounding its storage by the interval times the write rate. Tunables: `READY_ROTATION_INTERVAL` (60 s), `READY_ROTATION_DRAIN_BATCH` (1000), `READY_ROTATION_LAG_DEGRADED_SECONDS` (0 = 3 x interval + 60). Health gains a `ready_rotation` block with the lag and goes `degraded` past the threshold. Django `0041_ready_rotation` and Alembic `20261026_0022` create three sequences (reversible). If a slot cannot be reclaimed the ring stops switching and behaviour equals the non-rotating mode. Design: `docs/design/queue-robustness.md`.
- `run_jobs --max-jobs N` and `--idle-linger S`, plus the `SUBPROCESS_JOBS_PER_PROCESS` (default 1) and `SUBPROCESS_IDLE_LINGER_S` (default 0) settings passed through by the subprocess trigger. Defaults keep one job per process.

### Fixed

- **Claiming no longer starves behind blocked candidates, and tag locks are try-locks (#135, #142).** The claim loop pages through candidates until exhausted, excluding every inspected id, so jobs with unmet dependencies or tag limits at the head of the queue cannot hide runnable work. `acquire_tag_locks` no longer waits: a candidate whose tag lock is held by another worker is treated as tag-limited and skipped.
- **Staging promotion (#147, #150).** Promoting a due staged job into `sqlery_queued_job` now builds its INSERT from the table's real columns (read from the catalog) instead of a hard-coded list, so it works against both the standalone and the Django schema. A column the staged row lacks gets the default the normal enqueue path would give (Django field defaults, SQLModel/SQLAlchemy defaults), then its database default, then a neutral value with a warning. Webhook settings staged with the job (`webhook_url`, `webhook_events`, `webhook_max_retries`) are carried through promotion instead of being dropped. Promotion also writes its ready entry in the slot current writers use when rotation is enabled.
- `SubprocessTriggerMiddleware` no longer spawns `run_jobs` without bound (#113). New `MAX_SUBPROCESS_WORKERS` setting (default 2, `0` = unbounded, the old behaviour) caps the `run_jobs` processes alive at once, counting both middleware spawns and the `run_jobs` successor chain (a chain hands its slot to its successor, so it occupies one). Slots are `flock`ed files in `SUBPROCESS_SLOT_DIR` (default: a per-project directory under the system temp dir), released by the kernel even if a child is SIGKILLed; not enforced where `fcntl` is unavailable (Windows). When all slots are busy the running chains keep draining the queue.
- `AsyncWorker` now keeps up to `concurrency` jobs in flight (default 10, new constructor argument) as documented, instead of running one at a time, so I/O-bound coroutine jobs overlap on a single worker. Its jobs also go through `invoke_task` semantics (new `ainvoke_task`): chain/chord steps built with `.s()` receive the upstream result, `bind=True` tasks get a `TaskContext`, and `task_prerun`/`task_postrun`/`task_success`/`task_failure` fire. Signal receivers run on the event loop, so ORM work in them must be async-safe.
- Standalone mode applied none of the PostgreSQL session timeouts (see Upgrade notes); it now applies `statement_timeout`, `lock_timeout` and `idle_in_transaction_session_timeout` to every pooled connection.

## [0.25.0] - 2026-10-15

### Upgrade notes

Read these before upgrading; each is a deliberate behaviour change.

- **`croniter` is no longer a dependency.** It was declared but never imported: cron parsing and next-run calculation have always been done by Sqlery's own `sqlery.crontab`. If your own code imports `croniter`, install it yourself.
- **Webhooks use `httpx`, not `requests`.** `requests` was imported but never declared (and the error message pointed at a `sqlery[webhooks]` extra that did not exist). Webhooks now use `httpx`, which is already a declared dependency; install with `pip install sqlery[webhooks]`. Code or tests that patched `sqlery.webhooks.requests` must patch `sqlery.webhooks._post_pinned` (or `httpx`) instead.
- **Tag limits are now enforced.** `TAG_CONCURRENCY_LIMITS` and `TAG_RATE_LIMITS` were silently ignored in both modes. A deployment that already has them configured will start being throttled. Set tags with `@job(tags=[...])`.
- **Dashboard auth behind a proxy.** The FastAPI dashboard used to skip its API-key auth whenever `scope["root_path"]` was non-empty, so `uvicorn --root-path /x` left the admin API open. Only a real Starlette `Mount` (or `SQLERY_DASHBOARD_AUTH=inherit`) disables it now. If you relied on a bare `root_path` to skip auth, set `SQLERY_DASHBOARD_AUTH=inherit` or `disabled` explicitly.
- **Result output format.** Dict/list results are stored in `output` as JSON instead of a Python repr; strings are unchanged and falsy results (`0`, `False`, `[]`) are now kept.
- **Still opt-in (recommended):** `ALLOWED_TASK_MODULES` defaults to allow-all (anyone able to write job rows can run any importable function); set it. `REQUIRE_BODY_SIGNATURE=True` rejects legacy timestamp-only trigger signatures; enable it once your signers send `X-Signature-Version: 2`.

### Security

- Webhook delivery is now DNS-rebinding safe: the URL is resolved and validated once, and the request connects to *that* IP (original `Host` header and TLS SNI/certificate hostname preserved, redirects off). Previously the HTTP client re-resolved the name after validation.
- Task arguments are no longer written to the logs by default (only the number of positional args and the keyword *names*); set `LOG_TASK_ARGUMENTS=True` to log values while debugging.
- Optional Lambda event authentication: set `LAMBDA_SHARED_SECRET` (or `SQLERY_LAMBDA_SECRET`) on the worker and invoke with `sqlery.core.lambda_core.sign_event(event, secret)`; unsigned, tampered or stale (`LAMBDA_SIGNATURE_MAX_AGE`, default 300s) events get a 403. Off by default, so IAM-only setups are unchanged.
- Webhook delivery no longer follows HTTP redirects, closing an SSRF bypass where a validated public URL redirected to an internal address.
- HTTP trigger signatures can now bind the request body (`X-Signature-Version: 2`, `make_signed_request_headers(secret, body=...)`), so a captured header pair cannot be replayed with a different payload. Legacy timestamp-only signatures keep working; set `REQUIRE_BODY_SIGNATURE` (or `SQLERY_REQUIRE_BODY_SIGNATURE=1`) to reject them.
- Lambda handler no longer logs the full invocation event (only action and keys).

### Fixed

- Django mode: `claim_job` returned nothing for any claimer whose id was not `worker_<node>_<pid>` or a registered UUID, so the Lambda handler's and the HTTP trigger's queue claims (`lambda-<uuid>`, `trigger-<uuid>`) silently processed no jobs. The Lambda and HTTP-trigger claimers now claim normally; any other unregistered worker id is still refused.
- A worker killed between failing a job and creating its retry silently lost the retry: the job stayed `failed` with retries left, indistinguishable from an ordinary failure, and no sweeper looked for it. A job that will be retried is now failed with a `retry_pending` marker (stored in the existing `termination_reason`, original reason preserved as `retry_pending:<reason>`), and `recover_lost_retries()` creates the retry for any such job older than a grace period. Workers run it every `RETRY_RECOVERY_INTERVAL` seconds (default 30, `0` disables; Django's stale-job sweep calls it too). `_retry_job` is now idempotent, so a recovery sweep racing the original worker, or the stale-job sweeper, never creates a duplicate; the marker is cleared (original reason restored) once the retry exists. Failures that must not retry (`autoretry_for` mismatch, retries exhausted, revoked) are never marked, so they are never resurrected. `mark_job_failed` gains an optional `termination_reason`; backends that lack it keep working without the marker. The new `DatabaseBackend` hooks (`get_jobs_pending_retry`, `settle_retry_pending`) and `get_latest_retry` default to harmless no-ops.

- `on_success` / `on_failure` job callbacks never ran under the standalone `JobExecutor`, which also serves `WorkerProcess` (daemon and `sqlery-worker`), the HTTP trigger and Lambda; only the Django `TaskExecutor` invoked them. Both executors now share `run_success_callback` / `run_failure_callback` (`sqlery.core.execution`) with identical semantics: `cb(job, None, result)` after success and `cb(job, None, None)` after each failed attempt, before the retry decision, with `job.id` returning the `job_name`. A callback that raises is logged and never changes the job's outcome. `_RQCompatJob` moved to `sqlery.core.execution.RQCompatJob` (the old name is kept as an alias).

- Dashboard authentication was skipped for any non-empty `root_path` (e.g. `uvicorn --root-path /x` behind a proxy). Auto-`inherit` now requires a real Starlette `Mount` (`scope["app_root_path"]`).
- A job whose dependency failed and has a pending retry (or was archived after retrying) was either failed immediately or blocked forever. Dependencies are now judged by their newest retry attempt in both modes. Retry jobs also keep their `dependencies`.
- Retry jobs dropped part of the original job spec. Standalone retries lost `retry_intervals`, `tags`, `meta`, `on_success_path`/`on_failure_path`, `result_ttl` and `failure_ttl`; Django retries lost `timeout_seconds`, `allow_parallel`, `tags`, `meta`, callbacks, TTLs and webhook settings (so a retried job could lose its timeout or tag limits). All are now carried over, and Django retries record `parent_job_id` so `AsyncResult` can follow them. Extra fields are only passed to backends whose `create_job` accepts them.
- Falsy task results (`0`, `False`, `[]`) were recorded as empty output (`result or ""`). Results are now stored via `serialize_result`: strings verbatim, `None` as empty, everything else as JSON (dict results appear in the dashboard as JSON rather than a Python repr).
- `TAG_CONCURRENCY_LIMITS` and `TAG_RATE_LIMITS` were never applied: the shared claim path defaulted both to `{}` and the standalone claim path skipped them entirely. Both now read config and enforce the limits (standalone serializes the check with a per-tag advisory lock on PostgreSQL).
- A tag-limited job at the head of the queue no longer starves everything behind it; the claim loop now walks a window of candidates instead of re-fetching the same blocked job.
- Tag counting no longer uses JSON `contains`, which is unsupported on SQLite (Django raised `NotSupportedError`) and wrong for PostgreSQL `json` columns in standalone mode.
- HTTP-trigger and serverless `job_id` paths now claim the job atomically (`DatabaseBackend.claim_job_by_id`) before executing, instead of running it without a claim; a duplicate trigger or an already-running job is rejected (409) rather than executed twice.
- Standalone `claim_job` now enforces `dependencies` (`depends_on`) and `ttl`, matching Django mode: a child no longer runs before its parent, and failed/missing dependencies fail the child.
- Standalone job retries now honour `retry_intervals`.

### Added

- Solar schedules (Celery's `solar`): a `cron_expression` of `solar:<event> <lat> <lon> [<offset>]` (events `sunrise`, `sunset`, `solar_noon`, `dawn`, `dusk`; offset like `-15m`, `+1h`) runs a scheduled task relative to the sun, e.g. `solar:sunset 40.7128 -74.0060 -15m`. `sqlery.solar.solar_spec(...)` builds one. It lives in the existing field, so there is no schema change and every scheduler/CLI/admin/API path that takes a cron string accepts it. Computed in pure standard-library Python (about a minute of accuracy, no new dependency); polar day/night skips to the next day the event occurs.
- `revoke(job_id, terminate=False)` / `AsyncResult.revoke()`: cancels a queued or scheduled job; with `terminate=True` also stops a *running* job. The request is a flag in the existing `termination_reason` column; the worker executing the job polls it (`REVOKE_POLL_INTERVAL`, default 2s, 0 disables), kills the job's process group, and marks it failed without retrying, so it works across hosts. `AsyncResult` gains a `REVOKED` state and `get()` raises `TaskRevokedError`. Running jobs are only interruptible under a `WorkerProcess` (daemon / `sqlery-worker`). New non-abstract `DatabaseBackend.request_job_revoke()` / `is_job_revoke_requested()`.
- Workflow primitives `chain`, `group`, `chord` (`from sqlery import chain, group, chord`) with task signatures `task.s(...)` / `task.si(...)` (immutable) and the `a.s() | b.s()` operator. Built on job `dependencies`, so no schema change and identical in Django and standalone modes. Non-immutable steps receive upstream results as leading arguments (chain: previous result; chord body or step after a group: list of results in order). A failed step fails everything downstream. `apply_async()` returns an `AsyncResult` (or `GroupResult`) with `.parent` linking back through the workflow. Jobs are created up front without a cross-job transaction.
- Celery-style task signals in `sqlery.core.signals`: `task_prerun`, `task_postrun`, `task_success`, `task_failure`, `task_retry`. `@signal.connect` / `connect(sender="module.task")`; receivers run in the process executing the job, and a receiver that raises is logged without failing the job. Fired from both the standalone and Django executors.
- `@job(soft_time_limit=N)` (core and Django): raises a catchable `SoftTimeLimitExceeded` inside the task after N seconds so it can clean up; the job's `timeout_seconds` remains the hard limit and still fires afterwards for the remaining time if the task keeps running.
- Celery-style retry policy on `@job` (core and Django): `autoretry_for=(Exc, ...)` (retry only matching exceptions; unset keeps retry-on-any), `retry_backoff_max`, `retry_jitter`, and `bind=True` which passes a `TaskContext` as the first argument (`self.request.retries`, `self.retry(exc=, countdown=)`). The `sqlery.core.retry.Retry` exception can also be raised directly. Retries still honour `max_retries`. The policy is read from the task function when a job fails, so it applies to enqueue, `delay`, `apply_async` and scheduled runs without extra storage.
- Celery-style results API: `job.apply_async(args, kwargs, countdown=, eta=, expires=, ...)` returns an `AsyncResult` (`sqlery.AsyncResult`) with `state`/`status`, `ready()`, `successful()`, `failed()`, `result`, `error`, `traceback` and a blocking `get(timeout=, propagate=)` that follows retry attempts. Available on core `@job` and Django `@job` functions. `expires` maps to the job `ttl`. Task arguments are passed explicitly, so option names can't collide with task kwargs. `.delay()`/`.enqueue()` are unchanged. New non-abstract `DatabaseBackend.get_latest_retry()` (both backends).
- `@job(tags=[...])` (core and Django decorators) and `create_job(tags=...)` on both backends, so `TAG_CONCURRENCY_LIMITS` / `TAG_RATE_LIMITS` are usable from the public API. Core `enqueue` takes the tags as `_tags` so a task's own `tags` kwarg is never shadowed. Staged (far-future) jobs keep their tags on promotion.
- Opt-in Celery-style retry tuning via config: `RETRY_BACKOFF_MAX` (cap) and `RETRY_JITTER` (full jitter). Defaults leave behaviour unchanged.

## [0.24.14] - 2026-08-13

### Fixed

- Daemon-free deployments no longer fail healthy jobs while reaping. The `ENABLE_DAEMON=False` reaper called `cleanup_dead_workers()`, which also sweeps "ghost" running jobs that no active worker row points at — but in this path jobs are claimed by a bare `manage.py run_jobs` process that never creates a worker row, so every genuinely running job matched the sweep. The reaper now marks dead worker rows only; orphaned jobs stay the job of `_reap_orphaned_running_jobs()`, which checks the claiming PID.
- `cleanup_dead_workers()` raised `FieldError` on every call and did nothing. It filtered on `current_job__isnull` after the field was demoted from a foreign key to a plain id column; it now filters on `current_job_id__isnull`.

## [0.24.13] - 2026-08-13

### Added

- `WORKER_ALIVE_TIMEOUT` (default 30 seconds) is now the single definition of worker liveness, shared by the dashboard counts, the row list, and the reapers via `is_worker_beating()`.
- `SUBPROCESS_TRIGGER_LOG` setting: subprocess-trigger children now write stdout/stderr to `BASE_DIR/tmp/sqlery_subprocess_trigger.log` instead of `DEVNULL`, so a crashed `run_jobs` child leaves a traceback somewhere. Set it to `""` to restore the old discard behaviour.

### Fixed

- The dashboard counted the workers of a destroyed container as active indefinitely. Worker counts read only the `status` column, and the sole writer of `status='dead'` runs in the daemon — so with `ENABLE_DAEMON=False` nothing ever reaped and rows stayed `idle`. Because `has_active_workers` feeds stuck-queue detection, a queue with zero real workers was reported healthy. Every count is now bounded by `last_heartbeat`. The 24h window on the row list is a "recently seen" filter only, and each row now carries its own `is_alive`.
- Running jobs whose claiming process died mid-job are now failed rather than left `running` forever. The PID check treats uncertainty as "still alive", so a job is only failed when its claimer is provably gone.
- Workers that stop beating are now marked dead in daemon-free deployments, where the daemon-only reaper never runs.

## [0.24.12] - 2026-08-13

### Changed

- Django compatibility is now exercised in CI on both Django 5.2 and Django 6.1, and package metadata advertises Django 6.1 support.

### Fixed

- Async shutdown no longer skips drain handling when shutdown starts immediately after a job is registered as in-flight.
- Job decorator wrappers preserve `__annotations__` on Python 3.14, where `functools.update_wrapper()` no longer copies them by default.

## [0.24.11] - 2026-08-13

### Fixed

- Postgres E2E test rail (issue #23): three independent root causes behind failing `test_mode_e2e[postgres-*]` cells and CI-runner orphan processes. Standalone http-trigger tests now send the required `X-Sqlery-Key` dashboard-auth header; standalone postgres cells get per-test queue isolation (previously shared one persistent queue with no cleanup); the Django http-trigger postgres cell is skipped with a documented reason (subprocess resolves the wrong test database). Both postgres CI steps now carry `--timeout=90` so a hang fails cleanly through pytest instead of forcing GitHub's external, uncatchable job cancellation.

## [0.24.10] - 2026-08-11

### Fixed

- SQLAlchemy backend job-completion fencing is now atomic: `mark_job_success`/`mark_job_failed` perform a CAS `UPDATE ... WHERE version = expected_version` instead of a read-then-commit check, closing the race left open in 0.24.9 (tracked as #17).
- `django-tasks` compatibility restored against its latest (API-breaking 0.10) release; CI no longer pinned below it.
- Daemon E2E tests no longer leak orphan worker processes, unblocking CI runs.
- Daemon no longer closes the Django persistent DB connection out from under the process.
- Dropped a legacy-table foreign key that was blocking PostgreSQL test-suite flush/teardown.

## [0.24.9] - 2026-08-10

### Fixed

- Job-completion fencing: workers now pass the post-claim `expected_version` to `mark_job_success`/`mark_job_failed`, so a stale worker whose job was reclaimed by the zombie sweep can no longer clobber the reclaimed job's outcome. A rejected late write raises `JobFencingError`, which is logged and discarded instead of double-recording a result. (Note: the SQLAlchemy backend's check is read-then-commit, not atomic CAS — tracked in #17.)
- Async worker retry-requeue: `arequeue_retry` is now implemented on both async backends. Previously a hard-coded `isinstance` check made retries a silent no-op on the Django async backend.
- Unawaited-coroutine guard: `mark_success`/`amark_success` on both backends now reject a coroutine object as a job result instead of persisting its repr.
- `select_for_update` call sites in the Django backend are guarded by `assert_in_atomic_block`, catching lock-less claims at the seam instead of failing silently on Postgres. The SQLite no-op claim path is exempt.

## [0.24.7] - 2026-07-14

### Fixed

- `JobExecutor._kill_worker_process()` (used by the admin "Stop Job" action) never reaped the killed child, leaking it as a permanent zombie under a PID-1 worker container. Its `os.kill(pid, 0)` liveness check couldn't tell a live process from an un-reaped zombie (both answer signal-0 successfully), so termination was never actually observed. Liveness now goes through `os.waitpid(pid, os.WNOHANG)`, which detects exit and reaps in the same call.

## [0.24.5] - 2026-07-08

### Fixed

- `QueuedJob.parent_job_id` widened from `IntegerField` (int4) to `BigIntegerField` (int8). It stores a 64-bit `_generate_job_id()` value, so when a failed job spawned a retry the INSERT raised `integer out of range` — swallowed by the worker's mark-failed handler, silently preventing retries. Postgres migration `0033` runs the real `ALTER COLUMN … TYPE bigint` (cascades across partitions); SQLite is state-only. SQLModel `parent_job_id` aligned to `BigInteger` for parity (the fastapi raw DDL was already `BIGINT`).

## [0.22.0] - 2026-05-25

### Added

- RQ compatibility layer (`sqlery.compat.rq`) now works in **standalone mode** — Django is no longer required to import or use it. The `Queue` wrapper, utility functions, and `Job`/`Worker` stubs route through the framework-agnostic `DatabaseBackend` ABC via `get_backend()`, with the Django fast-path preserved. Closes the strategic gap that left standalone RQ migrants without a migration path.
- `refresh_worker_heartbeat()` on the SQLAlchemy (standalone) backend — previously missing, leaving standalone worker heartbeats un-refreshed.
- IP/origin allowlist for internal trigger endpoints (`INTERNAL_ALLOWED_IPS` for Django, `SQLERY_INTERNAL_ALLOWED_IPS` for standalone), defense-in-depth on top of the existing HMAC check. Matches the real socket peer (`REMOTE_ADDR` / `request.client.host`), never `X-Forwarded-For`; loopback-only by default.

### Changed

- Daemon zombie detection is now **mode-agnostic**: the five-heuristic liveness logic lives once in `sqlery.core` and consumes structured data via two new backend methods (`get_running_jobs_for_liveness`, `fail_zombie_job`). Standalone mode now gets worker crash/zombie recovery that was previously Django-only. Django behavior is unchanged.
- Lambda/serverless handlers marked **EXPERIMENTAL** (docstring warnings, one-time runtime log per warm container, and doc callouts). Handler logic unchanged.
- Coverage gate `fail_under` raised 13 → 20.

### Fixed

- Corrected stale `__version__` in `sqlery/__init__.py` (was `0.13.0`, now tracks the real release version).

## [0.21.2] - 2026-05-25

### Added

- Scheduled tasks guide and migration index rename
- Dialect-aware atomic claiming: `SELECT FOR UPDATE SKIP LOCKED` for PostgreSQL, optimistic version-CAS for SQLite

### Fixed

- Auto-register workers on-demand to fix jobs waiting with idle workers
- Dashboard no longer spams console errors when session expires
- Dashboard no longer polls `/admin/sqlery/undefined` when config is missing

## [0.21.1] - 2026-05-18

### Fixed

- Wrap `claim_job` in `transaction.atomic` to fix worker crash-loop on PostgreSQL

## [0.21.0] - 2026-05-18

v0.21 milestone: 4 phases, 137 commits, full execution-mode parity across Django and standalone.

### Breaking

- **BREAKING:** Django minimum version raised to 5.2 LTS. Users on Django 4.2 must upgrade before installing this release. Required for native async ORM features used in the async worker rebuild.

### Added — Phase 01: Core Unification

- Framework-agnostic core in `sqlery.core` — all business logic decoupled from Django
- Standalone import verification in CI (no Django required for core imports)
- Dated deprecation stubs for moved modules (`worker_claiming.py`, `executor.py`)

### Added — Phase 02: Execution Modes

- `AsyncDatabaseBackend` ABC for hot-path async methods
- `DjangoAsyncBackend` — async implementation backed by Django 5.2 ORM
- `SQLAlchemyAsyncBackend` — async implementation backed by aiosqlite/asyncpg
- `AsyncWorker` rewrite with drain-with-deadline shutdown
- `shutting_down` job status for graceful drain
- Parametrized E2E test matrix for all existing execution modes
- Django daemon `--once` flag for CI/testing

### Added — Phase 03: Testing & CI

- PostgreSQL CI matrix with marker routing (`@pytest.mark.postgres`)
- Coverage gate with `fail_under` threshold
- Real-subprocess chaos tests for zombie detection, lease lifecycle
- Hypothesis-based property test infrastructure (stubbed pending pipeline rewrite)

### Added — Phase 04: Security & Cleanup

- `ALLOWED_TASK_MODULES` allowlist for task module imports (SEC-04)
- Dashboard auth middleware: `standalone` (API key), `disabled`, or `inherit` (SEC-01)
- SSRF defense for webhook URLs — blocks private IP ranges (SEC-02)
- CSRF protection restored on 10 state-changing admin endpoints (SEC-03)
- 22 backward-compatibility stubs date-stamped with `Remove after 2027-05-14`
- Drop-in RQ/django-tasks-scheduler compatibility declared permanent first-class feature

### Fixed

- `claim_next_job_with_queue_priority` arity mismatch (found during gap-closure)
- `worker_process.py:71` arity bug — pass `(worker, backend, queues)`
- Webhooks module moved to `django_sqlery/` with dated BC stub

## [0.20.4] - 2026-03-19

### Added

- Bulk archive scheduled jobs from dashboard

## [0.20.3] - 2026-03-19

### Fixed

- Increase job output truncation limits

## [0.20.2] - 2026-03-19

### Changed

- Finish top-level import migration in `core/`

## [0.20.1] - 2026-03-18

### Added

- Daemon watchdog and intervention API
- TTL retention tests, subprocess lifecycle tests

### Fixed

- Import cleanup in core modules

## [0.20.0] - 2026-03-16

Initial release — core library with Django and FastAPI integrations.

### Added

- Database-backed job queue with PostgreSQL and SQLite support
- `@job` decorator and `enqueue()` / `enqueue_at()` API
- Django integration: ORM models, admin, management commands
- Standalone integration: SQLModel models, FastAPI dashboard, Alembic migrations
- Daemon mode with worker pool, scheduler, heartbeats, and lease management
- Subprocess (fork-per-job) execution mode
- HTTP trigger execution mode
- Lambda/serverless handler
- Synchronous thread execution mode
- RQ and django-tasks-scheduler compatibility layers
- Typer-based CLI (`sqlery`, `sqlery-worker`, `sqlery-web`, `sqlery-daemon`, etc.)
- GitHub Actions CI with stress tests
- Job dependencies, retry with exponential backoff, rate limiting
- Cron-based scheduled tasks via `croniter`
- Optimistic locking (SQLite) and `SKIP LOCKED` (PostgreSQL) for concurrent claiming
