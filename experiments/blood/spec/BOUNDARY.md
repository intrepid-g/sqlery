# Boundary and protocol proposal

A proposal, not a description. Item ids refer to [INVENTORY.md](INVENTORY.md).

## Three processes

```
native parent (Blood)  ──pipes──  Python host  ──fork──  Python job child
claims, stores, beats             imports the project     runs one job (fork)
leases, sweeps, supervises        no database, no jobs    or many (prefork)
```

Today the child is a **fork** of a parent that has already imported the project. A native parent cannot give it that. Starting Python per job would cost an interpreter plus Django start for every job in the `fork` pool and at every recycle, and would lose the shared memory. So one Python *host* process imports the project once, opens no database connection, and forks job children on request. It also answers the few questions that need Python.

## Who owns what

| Native parent | Python (host or child) | Why Python |
|---|---|---|
| Registration, heartbeats, pause (START-3..6, BEAT, PAUSE) | | |
| Claims with all checks (CLAIM, QLOCK, TAG, TTL, DEP-1..4, DEP-6) | | |
| Storing success and failure, `runs`, dependents, registry, ancestors (DONE) | **Fallback**: the child stores the outcome itself when the parent is gone (CRASH-5) | the parent may be killed at any moment and today's child still stores its result |
| Creating retries, delays, lost-retry sweep (RETRY-1..4, 7..9) | Whether to retry, and an explicit countdown (RETRY-5, 6) | exception classes, `autoretry_for`, `raise Retry` |
| Safety net, revoke, stop, exit status (LIMIT-2, REVOKE, STOP, CRASH) | Alarm and soft limit (LIMIT-1, 3..5) | they raise inside user code |
| LISTEN, idle waits, leases, cron ticks, sweeps, partitions (WAKE, LEASE, SCHED, MAINT, READY) | `SQLERY_PARTITION_ARCHIVE_HOOK` | a Python callable |
| | Import, arguments, `bind=True`, coroutines, result encoding, `pass_result`, checkpoints, result cache (BODY) | called from or around user code |
| | Callbacks, signals, webhooks (HOOK) | user code; the webhook checks and signature exist in Python |
| Applying the crash policy (CRASH-2, 3, MAINT-1) | Looking it up | values live on the task decorator |
| Its own connections and their limits | The session user code sees, and its cleaning (CONF-4, POOL-7) | the user's ORM connections |

The child still opens database connections (user code, checkpoints, cache). They are the user's connections, not the engine's.

## Protocol, version 1

**Transport.** Two pipes per child, created by the parent, on descriptors above 2, passed as `SQLERY_ENGINE_FDS=<read>,<write>`; the child sets close-on-exec on them. Stdin is `/dev/null`; stdout and stderr stay the user's (BODY-6). Nothing on them is ever parsed. The stderr markers (LOOP-6) are written by the parent.

**Frame.** `u32` big-endian body length, `u8` type, body in UTF-8 JSON. A string over 64 KiB is sent first as `blob` frames of at most 1 MiB (`{id, last}` then raw bytes) and referred to as `{"$blob": id}`. The parent uses non-blocking descriptors, so a 100 MB result does not stop its heartbeats. An unknown type, a length over the agreed limit or invalid JSON ends the child and counts as a crash.

**Row values are passed on as text.** `kwargs`, `meta`, `tags` and so on go to the child exactly as the database returned them. The parent never parses and re-writes user JSON: big integers, `NaN`, key order and escapes would change.

| Type | Direction | Fields |
|---|---|---|
| `hello` | host to parent | `protocol: [major, minor]`, `sqlery`, `python`, `mode`, `pid` |
| `welcome` | parent to host | chosen `protocol`, `worker_id`, `node_id`, limits |
| `spawn` / `spawned` | parent / host | `kind` (`prefork`, `fork`) / `pid` |
| `exited` | host to parent | `pid`, wait status |
| `job` | parent to child | every column of the job row, `attempt {id, token}`, `timeout` |
| `outcome` | child to parent | `ok`; `output` or `error` + `traceback`; `will_retry`, `countdown`; `seconds` |
| `stored` | parent to child | `result`: `stored`, `fenced`, or `rejected` + `error`; the final columns; `retry_id` |
| `retry` | child to parent | sent after `on_failure`: create the retry now |
| `done` | child to parent | `recycle`, `peak_kib`; the child is ready for the next job |
| `policy` / `policy_is` | parent / host | `task_path` / `acks_late`, `reject_on_worker_lost`, `max_crash_requeues` |
| `call` / `returned` | parent / host | archive hook, webhook of an outcome the parent decided |

**Order of one job.** The order is behavior, because callbacks and signals can see the database:

```
success:  job -> body -> outcome -> [parent commits] -> stored -> on_success, webhook -> done
failure:  job -> body -> outcome -> [failed, retry_pending] -> stored -> on_failure
              -> retry -> [retry row, original archived] -> stored(retry_id) -> task_retry -> done
```

- The PID is on the attempt **before** `job` is sent (POOL-5).
- `fenced`: the child runs no callback (DONE-3, DONE-4).
- `rejected`: the database refused the *data* (for example a NUL character on PostgreSQL). Today that turns a success into a failure, so the child must now send a failure outcome with that error.
- `job` and `stored` carry the full row, so callbacks and `bind=True` get a real model object without a query.

**Versions.** Major must match, else the worker refuses to start with a clear message. Minor is the lower of the two; unknown fields are ignored. The host comes from the installed sqlery and the binary ships with it, so a mismatch means a broken install.

## Crash cases

| What happens | What must follow |
|---|---|
| Child dies before `outcome` | parent: crash policy (CRASH-1..3) |
| Child dies after `outcome` | the outcome counts; callbacks are lost, as today; a retry marked but not created is created by the sweep (RETRY-8) |
| Child exits 0 without `outcome` | today: B1. Parity says keep it; the owner should decide |
| Parent dies during the body | child sees end-of-file or `EPIPE` when it sends `outcome`, stores the result itself, runs callbacks, creates the retry, exits (CRASH-5) |
| Parent dies while storing | unknown whether it committed. The child stores again; the attempt's compare-and-set makes the second write a no-op, but the child must then read the job back: closed by *this* outcome means go on with the callbacks, anything else means fenced |
| Host dies | running children go on; the parent starts a new host for the next spawn |
| Host and parent die | children finish alone, as above |
| Database lost at storing | the parent keeps the outcome and retries (DBCON-4). Today callbacks are skipped then (DONE-8): answer `stored` with `callbacks: false` |

The host, not the parent, is the parent process of the job children. It reaps them, so only the host may signal them safely after they exit; the parent asks for a kill through `spawn`'s pidfd where available, otherwise through the host.

## How the binary learns the configuration

Settings are Python code, so Python has to evaluate them. The host does it once at start, before `hello`, and sends one `config` frame:

- **Django**: `django.setup()` with the caller's `DJANGO_SETTINGS_MODULE`, then every key of the settings table with the value *today's reader* of that key would get (`get_config` and `get_setting` differ, CONF-1), pool options after CONF-3, and the default database from `connection.get_connection_params()`.
- **Standalone**: the same steps as `worker_runner` (START-1, B8 included). A project that configures sqlery in code names its function: `--bootstrap package.module:function`, run before the values are read.
- **Database**: PostgreSQL as a conninfo string from `psycopg.conninfo.make_conninfo(...)`, so `service`, `sslmode`, `passfile`, several hosts and socket directories are libpq's business. SQLite and libSQL as an absolute path plus pragmas.
- **Refuse, do not guess**: an engine that is not one of Django's own (or sqlery's libSQL), a custom pool, `assume_role`, database routers for sqlery's tables, or a password from a callable that expires. The worker says so and exits; it never runs with half the options.
- Values that are Python objects (the archive hook) are sent as `{"$python": true}` and used through `call`.
- The frame holds the database password. It travels only on the inherited pipe: never in arguments, environment, logs or files.

Django reads settings afresh on each use; a project that changes `DJANGO_SQL_JOBS` at run time would no longer be seen. That is a known gap of this design.

## Gaps this design leaves

- Django `pre_save` / `post_save` receivers on sqlery's models fire for ORM writes in today's worker. Native writes send none.
- `logging` handlers a project attaches to the `sqlery.core.worker` logger get only what the host and child log, unless the parent forwards its records.
- Subclasses and monkeypatches of `WorkerProcess` (and `register_post_fork_child` hooks) do not apply.
- Copy-on-write sharing now starts at the host; memory use per worker is one process higher.
