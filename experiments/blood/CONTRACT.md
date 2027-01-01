# Contract for the lean Python engine and the Blood engine

The owner's rule: **100% parity or it is not done. Comparisons are like for like. No half measures.**

## What is being built

1. **Lean Python.** sqlery's hot paths without the ORM, same behavior, for everyone.
2. **Blood engine.** The same engine as a native binary: claims, completions, retries, heartbeats, housekeeping and child supervision. Python only runs the user's job functions. Opt-in. The public Python API does not change.

Both cover the Django and standalone modes, on PostgreSQL and SQLite, and libSQL where sqlery supports it today (embedded file, Django mode).

## Parity means

- Same statements, or fewer only when the result, the locking and the failure behavior are provably the same. State every such case.
- Same stored rows, in every table the engine touches.
- Same behavior on every path: success, failure, retry, timeout, crash, `kill -9`, revoke, lost connection, stale attempt, shutdown, pause, dependencies, tags, ttl, `allow_parallel=False`, scheduled jobs, dead-worker recovery.
- Same settings honored, same log and error meaning, same connection options accepted (every DSN libpq accepts today must keep working).
- Existing tests pass **unchanged**. If one can only pass by editing it, stop and report it.
- Anything not at parity is written down as a gap. A gap is never hidden, and never described as done.

## Decisions already made

- **One SQL catalogue.** Lean Python keeps its SQL text in one place, per dialect, with stable names. Blood generates its queries from that file, so the two cannot drift.
- **PostgreSQL from Blood goes through libpq (FFI)**, not Blood's own `pg` package, which has no Unix sockets, IPv6 or md5 auth and an unaudited TLS stack.
- **SQLite from Blood uses the real SQLite C library (FFI)**, not `bsqlite`: the file is shared with Python processes, so locking and durability must be the same engine.
- **libSQL from Blood** uses libSQL's own SQLite-compatible C API, behind the same driver.
- **Prepared statements stay as today by default.** They are effectively not reused now (psycopg discards them on ROLLBACK). Reusing them could break users behind PgBouncer, so it may only be an opt-in setting.
- Blood is pinned to 0.0.28.

## Working rules

- Work only in your own worktree. Commit there in small steps. Do not push, open PRs or issues, merge, tag or release.
- Commit trailer: `Co-Authored-By: Claude Code <noreply@anthropic.com>`.
- Start your own database containers under your own name prefix, and remove them when you finish. Never touch containers you did not start.
- The machine has 8 cores and is shared: timings taken while others run are noise. Do not report a speedup unless both sides did identical work, interleaved, with the spread shown.
- Known failures on unmodified `main` on this machine: `test_hot_path_statements_172[pg]`, `test_prefork_wait_wakeup_170[pg-fork]`, and `test_r4_back_pressure_today_partition_not_dropped` while the local and UTC dates differ. Confirm against `main` before blaming either side.
- Report what you ran and what it said. Say plainly what you did not run.

## The engine (second phase)

Three parts, built in parallel in separate worktrees, all following `spec/INVENTORY.md` (behavior) and `spec/BOUNDARY.md` (processes and protocol version 1):

| Part | Where | Owns |
|---|---|---|
| Store | `experiments/blood/store/` | Every database operation of the native parent, as functions over `db.Conn`, named after the methods of `DatabaseBackend` and the modules they come from. Its queries are generated from `src/sqlery/sql/catalogue.json`; queries the catalogue lacks are added there, with their drift test, never written in Blood only |
| Host | `src/sqlery/native/` | The Python host and job child: configuration frame, import, forking, user code, callbacks, the fallback that stores an outcome when the parent is gone, and the launcher that picks the engine |
| Supervisor | `experiments/blood/engine/` | The native process: event loop, pipes, children, timeouts, revoke, pause, signals, waits, and the calls into the store at the right moments. It also owns the final integration |

Decisions:

- **Opt-in.** Without the setting (`WORKER_ENGINE`, environment `SQLERY_WORKER_ENGINE`, default `python`), nothing changes.
- **No silent difference.** Where a project uses something the native engine cannot honor (receivers on sqlery's own Django models, a `WorkerProcess` subclass, database routers for sqlery's tables, a custom pool, and whatever else BOUNDARY.md lists), it is not run at half parity: the launcher logs why and uses the Python worker.
- **Logs.** The native parent's log records go through the host into Python `logging`, under the same logger names and levels, so the project's handlers see them.
- **Bugs.** `spec/BUGS.md` lists bugs of today's worker. Parity copies them for now. Keep each one in a single, named place that cites its id, since some will be fixed in Python and then here.
- **The gate** is `python -m tests.engine_parity run --slow --candidate ...` in full, on every database, plus sqlery's own worker tests run against the native engine where they drive a worker process.
