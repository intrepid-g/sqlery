# Engine protocol, version 1.0

Between the native worker process (the **parent**), the Python **host** it starts, and the job **children** the host forks. It makes `experiments/blood/spec/BOUNDARY.md` exact; where the two differ, this file wins, and the section "Changes from BOUNDARY.md" says why. Ids such as POOL-5 are those of `INVENTORY.md`, B1 those of `BUGS.md`.

Examples that both sides test against are in `tests/native/frames/`: one JSON file per frame type, and `wire.json` with complete byte streams.

## 1. Starting

The project is imported once. sqlery's launcher, a Python process that has it imported and has checked it, forks: the **fork becomes the host**, and the **process itself becomes the parent** with `execve`, so its PID is the PID of the process the user, the pool or systemd started, and the host is its child.

```
launcher (PID n) --fork--> host (PID m, child of n), waits for `welcome`
        |
        +--execve(binary)--> parent (PID n), one end of the socket pair on an inherited descriptor
```

### What the binary receives

**Arguments**: none (`argv[0]` is its path).

**Environment**: the user's, plus:

| Variable | Content |
|---|---|
| `SQLERY_ENGINE_HOST` | `<fd>,<pid>`, two decimal numbers: the descriptor (above 2) of the parent's end of an `AF_UNIX` `SOCK_STREAM` socket pair, and the PID of the host that holds the other end |
| `SQLERY_WORKER_QUEUES` | JSON list of the queues to serve. The `queues` setting of the `config` frame is the resolved value; use that |
| `SQLERY_ENGINE_HOST_ARGV` | JSON list: the command that starts a **fresh** host, for example `["/venv/bin/python", "-m", "sqlery.native.host"]`. Without it: `["python3", "-m", "sqlery.native.host"]` |
| `SQLERY_ENGINE_SYS_PATH`, `SQLERY_ENGINE_LOGGING`, `SQLERY_WORKER_BOOTSTRAP` | For a fresh host. Pass them on as they are |

**First things to do**, before anything can fork:

1. Read `SQLERY_ENGINE_HOST`, remove it from the environment, set `FD_CLOEXEC` and `O_NONBLOCK` on the descriptor. It is the only descriptor the launcher adds; it arrives **without** close-on-exec and blocking.
2. Read `hello` and go on as in section 3. `hello` is usually there already. `hello.pid` equals `<pid>`.
3. If the variable is missing (the binary was started by hand), start a fresh host, below.

**Descriptors**: 0, 1 and 2 are the worker's. Python opens everything close-on-exec, so nothing else of the launcher arrives. What a caller of the worker had left open for it, or C code of the project has opened without close-on-exec, is still open, in the host as well, as today. Leave it alone.

**Signals**: Python ignores SIGPIPE and SIGXFSZ, and `execve` keeps that. SIGINT, SIGTERM, SIGUSR1 and SIGCHLD are at their default. The mask is the one the worker was started with, normally empty; the launcher blocks all signals only from just before the fork until just before `execve`. A signal that arrived in between is delivered then and ends the process, as it ends the Python worker at that point; the host sees the channel close and ends. Install your handlers early. Ignore SIGPIPE yourself anyway: `EPIPE` is part of this protocol.

**Group and session**: those of the worker, for the parent and the host alike. Do not call `setsid` or `setpgid`. Children have groups of their own.

**Children of the process** (`waitpid`): the host is one. A process may have others that it did not start: `exec worker` in a shell script keeps the script's background jobs, and the project may have started a program at import. Wait for the host's PID and not for any process, or ignore PIDs you do not know.

**Database**: no connection is open in either process.

### The host

**The forked host** ignores SIGINT, SIGTERM and SIGUSR1 from its first instruction (they stay blocked until it does): a Ctrl-C reaches the whole foreground group, and only the parent decides what it means. It has closed the parent's end of the pair. Its standard input, output and error are the worker's. It has the launcher's `sys.argv`, environment and logging, and none of the variables above, so user code sees what it sees in a Python worker.

**A fresh host** is started by the parent, only when the host has died, has broken the protocol, or was never there. It imports the project again. It gets exactly the command in `SQLERY_ENGINE_HOST_ARGV`, the parent's environment and working directory, and

- `SQLERY_ENGINE_FDS=<read>,<write>`: decimal descriptors above 2. For the host both numbers are the **same** descriptor, one end of a socket pair;
- standard input, output and error of the parent, **not** `/dev/null`;
- the parent's process group, the signal mask the parent was started with, and default signal dispositions (a parent that uses `signalfd` must reset the mask of what it starts);
- no other inherited descriptor above 2: open everything close-on-exec.

It sets close-on-exec on its descriptor, ignores the same signals and removes `SQLERY_ENGINE_FDS`, `_HOST`, `_HOST_ARGV`, `_SYS_PATH` and `_LOGGING` from its environment.

Either host lives until its socket closes. If the parent has closed it and waits, the host returns to the start point, and the project's exit handlers (`atexit`) run, once, as at the end of a Python worker. If the parent has died, they do not run, as today.

### When the engine does not start

- The launcher's checks find a reason: no fork happens, one log line says why, the Python worker runs.
- `fork` fails, `execve` fails, or a thread is running that Python does not know and that its library does not stop for a fork: the launcher closes the channel, waits up to 2 s for the host to end (then SIGKILL) and reaps it, restores the signal mask, logs the reason, and the Python worker runs in the same process. The project's exit handlers do not run in that host.
- The binary starts and then ends by itself: that is the end of the worker, whatever its status. The host sees the channel close and ends.

### Children

**Children** are forked by the host on request. Each has two pipes of its own, created by the parent, whose child ends travel to the host with the `spawn` frame. The parent closes its copies of the child ends as soon as `spawn` is sent.

## 2. Frames

```
u32 big-endian   length of the body in bytes (the type byte not counted)
u8               type
body             a JSON object in UTF-8, or for type 127 a blob piece
```

- A body is a JSON **object**. Unknown fields are ignored. A field that is missing where no default is given here is an invalid frame. `null` and "missing" mean the same where a default is given.
- Integers are written without fraction or exponent and fit `i64`. A number described as *number* may be either; whether it was an integer is kept (`30` is not `30.0`), because error texts show it.
- Both sides may write any character escaped (`\u0000`, `😀`) or as UTF-8. **No string ever holds a lone surrogate.** In `error` and `traceback` the child has replaced it by `?`, and NUL by U+FFFD, as Python does before it stores a failure (#83). In `output` it refuses to send one, with the exception Python's database drivers raise today, and the job fails with that. NUL is allowed, also in `output`: PostgreSQL then refuses it (`rejected`).
- **Blobs.** A string whose UTF-8 is longer than 65536 bytes is sent before the frame that uses it, and stands in that frame as `{"$blob": <id>}`. Shorter strings may be sent so as well. It may replace any string value at any depth. User data can never be confused with it: user JSON only travels inside strings. A `blob` body is `u32` big-endian id, `u8` last (0 or 1), then 0 to 1048576 bytes. Pieces of one blob are in order; pieces may split a UTF-8 character; the joined bytes must be UTF-8. An id is used by one string and one frame, then forgotten. The sender numbers from 1, per direction and per channel. Blobs of one frame may be interleaved only with each other: nothing but blobs comes between the first piece and the frame that uses them.
- **Limits.** JSON body: 16 MiB (16777216). Blob body: 1048581. One joined blob: 1 GiB (1073741824), which is also PostgreSQL's limit for a value. A length above the limit is an error as soon as the header is read; do not allocate for it. A sender whose string is over 1 GiB must not send it: the child treats it as data the database refused.
- **Errors.** An unknown type, a type sent in the wrong direction, a length over the limit, a body that is not a JSON object, a missing field, an unknown blob id or an unused blob all end the channel. The reader stops reading and closes it. What follows is the crash case of that channel (section 8).

The parent's descriptors are non-blocking; those of host and child are blocking. Neither host nor child writes without the parent reading, and the parent never waits for a write to finish, so a slow reader on either side only delays that channel. A child reads only while it waits for `job` or `stored`.

### Types

| Code | Name | From, to |
|---|---|---|
| 1 | `hello` | host to parent |
| 2 | `welcome` | parent to host |
| 3 | `config` | host to parent |
| 4 | `refuse` | host to parent |
| 5 | `spawn` | parent to host, with 2 descriptors |
| 6 | `spawned` | host to parent |
| 7 | `exited` | host to parent |
| 8 | `kill` | parent to host |
| 9 | `policy` | parent to host |
| 10 | `policy_is` | host to parent |
| 11 | `call` | parent to host |
| 12 | `returned` | host to parent |
| 13 | `log` | parent to host |
| 32 | `job` | parent to child |
| 33 | `outcome` | child to parent |
| 34 | `stored` | parent to child |
| 35 | `retry` | child to parent |
| 36 | `done` | child to parent |
| 127 | blob piece | any |

## 3. Host channel

**Opening.** The host sends `hello` first, waits for `welcome`, then sends `config` or `refuse`. A fresh host imports the project between `welcome` and `config` (section 7); the forked one has it. Both finish every import of sqlery's own before `config` (in Django mode that includes the standalone mode, as in today's worker), so a job claimed after `config` does not wait for one. The parent sends nothing but `welcome` and `log` before `config`. Importing a project may take long: the parent puts no limit on it, but answers signals meanwhile.

`hello`

| Field | Type | |
|---|---|---|
| `protocol` | `[int, int]` | `[1, 0]` |
| `sqlery`, `python` | string | versions, for messages |
| `pid` | int | the host |

`welcome`

| Field | Type | |
|---|---|---|
| `protocol` | `[int, int]` | what both speak: the same major, the lower minor |
| `pid` | int | the parent; the host names the log file after it (START-8) and stamps forwarded records with it |

A parent that does not speak the host's major closes the socket, writes `sqlery engine: the host speaks protocol <a>.<b>, this binary <c>.<d>; reinstall sqlery` to stderr and exits 1. The host exits 3 when `welcome` has another major.

`config`: section 6. Sent exactly once per host. A host started later (section 8) sends it again; the parent keeps the values of the first.

`refuse`: `reason` (string). Only a fresh host sends it: the project uses something the native engine cannot honor. The launcher has checked the same list before, so this is a change in between. The host exits 3; the parent logs `sqlery.native: <reason>` to stderr and exits 1.

**Children.**

`spawn`, sent with `sendmsg` carrying exactly two descriptors in one `SCM_RIGHTS` message attached to the **first byte** of the frame: first the end the child reads from, then the end it writes to.

| Field | Type | |
|---|---|---|
| `id` | int | chosen by the parent, unique in this host's life |
| `kind` | `"prefork"` or `"fork"` | many jobs, or exactly one |

`spawned`: `id`, and `pid` (int) or `error` (string: the fork failed; the host has closed both descriptors). The child is its own process group leader from before `spawned` is sent, so its group id is `pid`.

`exited`

| Field | Type | |
|---|---|---|
| `pid` | int | |
| `status` | int | raw wait status |
| `code` | int | the exit status, or 1 when a signal ended it: the number today's messages show (B5) |

Sent once per child, when the host has reaped it. It may overtake frames the child wrote before it died: after `exited`, first read that child's pipe until it would block or ends, then judge.

`kill`: `pid` (int), `signal` (int). The host sends the signal to the child's process group, unless it has reaped the child already. No answer. The parent asks for SIGTERM, waits up to 5 s for `exited`, then asks for SIGKILL (LIMIT-2, REVOKE, STOP). Only the host may do this while it lives: it alone knows that the PID is still the child's.

**Questions.** The parent may have several open at once; answers carry the question's `id` and may come in another order. The host stays responsive while a `call` runs.

`policy`: `id` (int), `task_path` (string). `policy_is`:

| Field | Type | |
|---|---|---|
| `id` | int | |
| `acks_late`, `reject_on_worker_lost` | bool | CRASH-2: decorator, environment, setting |
| `max_crash_requeues` | int | |
| `may_retry` | bool | whether a failure *without an exception* may be retried: false for a task with `autoretry_for`. For the zombie sweep; the retry budget is the parent's to check |
| `backoff_max` | number or null | the task's `retry_backoff_max` |
| `jitter` | bool or null | the task's `retry_jitter`, already false where the global `RETRY_JITTER` applies |

A task that cannot be imported gives the global values, as today. Never an error.

`call`: `id` (int), `name`, and the fields of that call. The host runs each in a forked helper process with database connections of its own.

| `name` | Fields | When |
|---|---|---|
| `webhook` | `job_id` (int), `event` (`success` or `failure`) | Django: the parent itself gave a job with a `webhook_url` its final state (timeout, revoke, crash, ttl, a dependent that fails, cancelled). Not for the job whose outcome a living child waits for: the child delivers that one. Dependents that fail with it are the parent's. Send it also when `webhook_events` leaves the event out: the call then sends nothing but moves the job to history |
| `archive` | `partition` (string) | `SQLERY_PARTITION_ARCHIVE_HOOK` is set and the partition is detached and committed; `DROP` follows whatever the answer is |

`returned`: `id`, `error` (string or null). For `archive` the parent logs the error as today: `archive_hook failed for partition <name>: <error> — proceeding with DROP`. A helper that dies answers `helper process exited with status <code>`.

**Logs.** `log`

| Field | Type | |
|---|---|---|
| `logger` | string | the name today's code uses, such as `sqlery.core.worker` |
| `level` | int | Python's number: 10, 20, 30, 40, 50 |
| `message` | string | formatted |
| `time` | number | seconds since the epoch, when it happened |
| `exc` | string or null | a traceback text to print below the message; default null |

The host makes a `LogRecord` with that logger, level, time and the parent's PID, and hands it to the logger if it is enabled for the level. A handler that raises is `logging`'s business and never ends the host. Records that cannot be delivered (no host) go to the parent's stderr, warnings and above. The parent may skip records below the level `config.log_levels` gives for the logger. The stderr markers (LOOP-6) are not log records; the parent writes them itself.

**Closing.** The parent stops its children first (section 5), then closes the socket. The host then runs the project's exit handlers and exits; its status does not matter. The parent stays alive and waits for it, up to 2 s, then SIGKILL. (The host tells a clean stop from the parent's death by the parent still being there.)

## 4. Child channel

`job`

| Field | Type | |
|---|---|---|
| `row` | object | the claimed job, below |
| `attempt` | object | `id` (int), `token` (string), `claimed_at` (time), `worker_id` (string or null), `worker_pid` (int or null) |

Before sending it, the parent has committed the child's PID to the attempt (POOL-5).

**Rows.** Every column of `sqlery_queued_job`, under the column's name:

| Columns | JSON |
|---|---|
| integers | int or null |
| `allow_parallel` | bool |
| `retry_backoff`, `duration_seconds` | number (shortest text that reads back as the same double) or null |
| `created_at`, `scheduled_at`, `started_at`, `finished_at` | *time*: `YYYY-MM-DDTHH:MM:SS.ffffff+00:00`, always UTC, always six digits, or null |
| `worker_id` | lower-case UUID with hyphens, or null |
| `kwargs`, `meta`, `tags`, `dependencies`, `runs`, `retry_intervals`, `webhook_events` | a **string** holding the JSON text exactly as the database returned it, or null for SQL NULL. The parent never parses and re-writes it |
| all others | string or null |

The five webhook columns exist in Django mode only. In `job`, `row` shows the job as running: `status` `"running"`, `started_at`, `worker_id` and `worker_pid` from the attempt, `child_pid` the receiving child. The stored row then has status `queued` and null in the other four; if it does not, `stored_row` (object, default null) gives the stored values of those five columns.

`outcome`: the body has ended. The parent stores it and answers `stored`.

| Field | Type | |
|---|---|---|
| `ok` | bool | |
| `output` | string | when `ok`; encoded as today, `""` for `None` |
| `error`, `traceback` | string | when not `ok` |
| `will_retry` | bool | when not `ok`: budget and exception policy allow a retry. Store the failure with reason `retry_pending` (RETRY-2) |
| `delay` | number or null | with `will_retry`: seconds until the retry, backoff, caps, jitter and `Retry(countdown=)` applied. Used only when the parent creates the retry itself (`callbacks: false`) |
| `seconds` | number | time the body took; informative |
| `connection_lost` | bool, default false | the child's own database connection is gone, for a success a new one too (it is tried once, #107), so today's child could not have stored this. The parent stores it and answers `callbacks: false` |

`stored`: the answer to `outcome`, and to `retry`.

| Field | Type | |
|---|---|---|
| `result` | `stored`, `fenced`, `rejected` | |
| `row` | object or null | answer to `outcome`, when stored: the job's row as it now reads; null when the job was deleted meanwhile |
| `callbacks` | bool, default true | false: the child had lost its connection, or the parent could not open a new one at once, or lost that one too before the outcome was stored (DONE-8). The child runs no callback, webhook or signal and goes to `done`. The parent has the webhook sent (`call`), as today, and for a failure with `will_retry` creates the retry, both after this answer |
| `retry_id` | int | answer to `retry`, when stored |
| `created_at` | time | with `retry_id`: the retry's |
| `existed` | bool, default false | with `retry_id`: somebody had created it before. The child then sends no `task_retry`, as today |
| `staged` | bool, default false | with `retry_id`: it waits in `sqlery_scheduled_job` |
| `error` | string | when fenced or rejected: the exception's text |
| `error_type` | string | when rejected: class name as a traceback prints it, such as `psycopg.DataError` |
| `cause` | object or null | when rejected: `{"type", "text"}` of the exception it was raised from. Django wraps the driver's |
| `code` | string | when rejected: the SQLSTATE, or SQLite's result code; empty when there is none |
| `statement` | object or null | when rejected in standalone mode: the refused catalogue query, `{"query", "params": [[name, value], ...], "rows": [[[name, value], ...], ...]}`; an element of a list parameter is a pair of its own. Null when a COMMIT was refused. The child builds SQLAlchemy's text from it |

- `stored` for an `outcome` is sent after the commit **and** after everything today's `mark_job_success` / `mark_job_failed` does: worker row idle, dependents released or failed, ancestors marked (DONE). Not the webhook. It is flushed to the pipe at once, before a beat, a lease renewal, the webhook or anything else that may wait: a child that finds the pipe closed instead of an answer looks whether its outcome was stored, and then sends the webhook itself.
- `fenced`: another attempt owns the job. The child runs no callback and goes to `done` (DONE-3, DONE-4).
- `rejected`: the database refused the *data* and nothing was written. After a success the child sends a second `outcome` with `ok: false`. After a failure it gives up and goes to `done` with exit 1.
- After `stored` the child may send another `outcome` with `ok: false`: the hard limit struck during the webhook or a callback, and today's code then tries to record the failure. Store it like any other; the attempt is closed, so the answer is `fenced`.
- Connection lost: the parent does not answer until it has stored the outcome (DBCON-4). It answers `callbacks: false` if the child reported `connection_lost`, if the first new connection could not be opened, or if that one was lost too before the outcome was stored. A connection of the parent that died and was replaced at once changes nothing: today's child stores through its own.

`retry`: create the retry now. Sent after `on_failure`, only when `will_retry` and only after `stored`. A child whose own connection has been lost since does not send it: today's child could not create the retry either. It goes to `done` with exit 1, and the sweep creates the retry.

| Field | Type | |
|---|---|---|
| `delay` | number | seconds from now |

The parent creates the retry from the job's row (RETRY-3, 4, 7), archives the original, clears the marker, and answers `stored` with `retry_id`, or `rejected` when it could not. If its own connection turns out to be dead it opens a new one and tries once more. After `rejected` the child logs it and goes to `done` with exit 1; the sweep will create the retry later.

`done`: the child is finished with this job. Nothing about the job follows.

| Field | Type | |
|---|---|---|
| `exit` | int | what a fork child exits with: 0 success (also when fenced), 1 failure |
| `recycle` | bool | the child exits by itself now (POOL-3); always true for `fork` |
| `peak_kib` | int or null | peak memory, when a limit is set |

A child may send `done` **without any accepted outcome** (storing the failure was impossible). That is a child that ended with status `exit` as far as the job is concerned: go to section 8, "ended without an outcome".

## 5. One job

```
success:  job -> body -> outcome -> [commit] -> stored -> webhook -> on_success -> done
failure:  job -> body -> outcome -> [failed, retry_pending] -> stored -> webhook -> on_failure
              -> retry -> [retry row, original archived] -> stored(retry_id) -> task_retry -> done
rejected: job -> body -> outcome(ok) -> stored(rejected) -> outcome(not ok) -> stored -> as failure
```

- The next `job` may be sent only after `done` without `recycle`. A `fork` child's job ends with `exited`, not with `done`.
- Between `job` and the end of the job the parent keeps beating, renewing leases, polling for a revoke and holding the safety net (timeout + 60 s), also while callbacks run. Killing after `stored` does not change the job.
- The child disarms the hard limit while it waits for `stored` and arms the rest of it again for the callbacks. Today an armed limit can turn a success into a failure while it is being stored; here it cannot, because the parent may already have committed.
- **Stopping a child**: close the pipe it reads from. An idle child exits 0 at end-of-file. Not gone after 2 s: `kill` (POOL-6). At shutdown the parent asks for SIGTERM to the group of a running child, as today.
- **Exit of a child that got no job**: the frame may not have been read. If writing `job` fails with `EPIPE`, or the child exited before any frame of this job arrived and was idle before it, start another child, record its PID and send the job again, once. Only `EPIPE` on the write proves that the child cannot have started the job; an exit after the whole frame was written is "ended without an outcome".

## 6. The `config` frame

| Field | Type | |
|---|---|---|
| `mode` | `django` or `standalone` | |
| `node_id` | string | `NODE_ID` or the host name |
| `hostname` | string | the host name whatever `NODE_ID` says (B7) |
| `database` | object | below |
| `times` | object | below |
| `log_levels` | object | logger name to effective level, for every logger the parent uses |
| `settings` | object | below: every key present, already read, converted and defaulted |

It holds the database password. It exists only on the socket: never in arguments, environment, logs or files, and neither side prints a `config` frame, not even in an error.

`database`

| Field | Type | |
|---|---|---|
| `engine` | `postgresql`, `sqlite`, `libsql` | |
| `conninfo` | string or null | PostgreSQL: for `PQconnectdb`, as `psycopg.conninfo.make_conninfo` writes it |
| `listen_conninfo` | string or null | PostgreSQL with `SQLERY_PG_NOTIFY`: for the LISTEN connection. In Django mode with the parameters of the ORM connection, `OPTIONS` included (#84). Never build it from `conninfo` |
| `path` | string or null | SQLite, libSQL: absolute path, or a `file:` URI when `uri` |
| `uri` | bool | open `path` as a URI |
| `busy_ms` | int | busy timeout before `setup` runs |
| `setup` | list of string | statements each new connection starts with, in order |
| `transaction_mode` | string or null | Django on SQLite: `DEFERRED`, `IMMEDIATE`, `EXCLUSIVE` |
| `session_zone` | string or null | Django on PostgreSQL: the zone Django gives the session. Set it when the server reports another |

`times`

| Field | Type | |
|---|---|---|
| `kind` | `utc`, `aware`, `naive` | standalone; Django with `USE_TZ=True`; with `USE_TZ=False`. `naive` is about what the database holds: SQLite and libSQL have the local time of `zone` as text, PostgreSQL the instant. In the protocol every *time* is an instant in UTC whatever the kind, and the child gives the job aware datetimes (#88) |
| `zone` | string | for `aware` `DATABASES[..]["TIME_ZONE"]` or `UTC`; for `naive` `settings.TIME_ZONE` |
| `tzpath` | list of string | `zoneinfo.TZPATH` |
| `tzdata` | string or null | the `zoneinfo` directory of the `tzdata` package |

`settings`. The value is what **today's reader** of the key gets: `C` = `get_config` (Django: `DJANGO_SQL_JOBS` or the default here, never `DEFAULTS`), `S` = `get_setting` (Django: `DJANGO_SQL_JOBS`, else `DEFAULTS`; `None` counts as unset), `E` = the environment first. Values a reader would replace by its default are replaced. Values it would crash on make the launcher refuse.

| Key | Type | Reader | Default (Django / standalone) |
|---|---|---|---|
| `QUEUES` | list of string | E `SQLERY_WORKER_QUEUES`, C `WORKER_QUEUES` | `["default"]` |
| `WORKER_POLL_INTERVAL` | number | C | 5 |
| `WORKER_HEARTBEAT_INTERVAL` | number | C | 5 |
| `WORKER_ALIVE_TIMEOUT` | number | C | 30 |
| `WORKER_ALIVE_TIMEOUT_SWEEP` | number | S / C: the dead-worker and zombie sweeps | 30 |
| `WORKER_POOL` | `prefork`, `fork` | E, C | `prefork` |
| `WORKER_MAX_TASKS_PER_CHILD` | int or null | E, C | null |
| `WORKER_MAX_MEMORY_PER_CHILD` | int or null, KiB | E, C | null |
| `WORKER_DB_REUSE_MAX` | int or null (never) | E, C | tasks per child, else 100 |
| `DEFAULT_TIMEOUT_SECONDS` | number or null (none) | C | 600 |
| `DEFAULT_TIMEOUT_SECONDS_LOCK` | number or null | S / C: the queue lock's view of a running job without a timeout (QLOCK-3) | 600 |
| `REVOKE_POLL_INTERVAL` | number, 0 off | C | 2.0 |
| `RETRY_BACKOFF_MAX` | number or null | C | null |
| `RETRY_JITTER` | bool | C | false |
| `RETRY_RECOVERY_INTERVAL` | number, 0 off | C | 30.0 |
| `ALLOWED_TASK_MODULES` | list of string or null | C | null. For the start-up warning (START-7); the check itself is the child's |
| `TAG_CONCURRENCY_LIMITS` | list of `[string, int]` | C | `[]`. In the order of the dict |
| `TAG_RATE_LIMITS` | list of `[string, string]` | C | `[]` |
| `ENABLE_REGISTRIES` | bool | S / unused | true / false |
| `SQLERY_PG_NOTIFY` | bool | C: LISTEN and, standalone, NOTIFY | false |
| `SQLERY_PG_NOTIFY_ENQUEUE` | bool | S / C: NOTIFY after a retry or cron job is created | false |
| `SCHEDULER_RECHECK_INTERVAL` | number | C | 10.0 |
| `SCHEDULER_JITTER_SECONDS` | number | C (standalone key `scheduler_jitter_seconds`) | 0.0 |
| `READY_QUEUE_SWEEP_INTERVAL` | number, 0 off | C | 60.0 |
| `READY_QUEUE_SWEEP_TIMEOUT` | number | C | 10.0 |
| `READY_ROTATION_ENABLED` | bool | C | false |
| `READY_ROTATION_INTERVAL` | number | C | 60.0 |
| `READY_ROTATION_DRAIN_BATCH` | int | C | 1000 |
| `HISTORY_SETTLE_GRACE_SECONDS` | number | C | 60.0 |
| `PARTITION_MAINTENANCE_ENABLED` | bool | C | true |
| `PARTITION_MAINTENANCE_INTERVAL_MINUTES` | number | C | 5 |
| `SQLERY_PARTITION_INTERVAL` | string | C | `1 day` |
| `SQLERY_PARTITION_PREMAKE` | int | C | 7 |
| `SQLERY_PARTITION_RETENTION` | string | C | `30 days` |
| `SQLERY_LIVE_PARTITION_INTERVAL` | string | C | `1 hour` |
| `SQLERY_LIVE_PARTITION_GRACE` | string | C | `1 hour` |
| `SQLERY_PARTITION_ARCHIVE_HOOK` | null or `{"$python": true}` | C | null. Use it through `call` |
| `SQLERY_SCHEDULED_JOB_THRESHOLD_DAYS` | number | S / C | 1 / 7 |
| `DB_RECONNECT_BACKOFF_BASE` | number, at least 0.001 | C | 0.5 |
| `DB_RECONNECT_BACKOFF_MAX` | number, at least 0.001 | C | 30.0 |
| `UNICODE` | int | not a setting: the major version of the interpreter's Unicode data, which decides what cron and rate parsing take for a digit | 15 on Python 3.13, 16 on 3.14 |

Settings that only Python reads (`LOG_TASK_ARGUMENTS`, `WEBHOOK_*`, `TASK_ACKS_LATE` and its two companions, which arrive through `policy`) are not sent. `PG_*_TIMEOUT_MS` and `SQLITE_*` are inside `database.setup`. `DB_RETRY_MAX_ATTEMPTS` and `DB_RETRY_BACKOFF_BASE` have no reader today: the decorator uses 3 and 0.1 whatever they say, so they are constants.

## 7. What a fresh host does at start

The forked host does only step 5: the launcher has done the others.

1. `sys.path` as the launcher had it.
2. Django: `django.setup()`. Standalone: the function of `SQLERY_WORKER_BOOTSTRAP=package.module:function`, if set, then `initialize(SQLERY_DATABASE_URL, enable_daemon=False)` when that variable is set (START-1, B8). The schema is **not** created or upgraded here: the launcher has done it in the same way as today.
3. Logging as the start point does it today (START-8), with the parent's PID in the file name.
4. The refusal list, then `config`.
5. All database connections the import left open are dropped. From here on the host has none.

## 8. When something ends

"Ended without an outcome" always means, in this order: read the job back from the database, as today. `success`: it succeeded. `failed` or `archived`: it failed and that is recorded. Otherwise (still running): if the child has **reported** the job and `code` is 0, nothing is done and the run counts as a success (the child's result was refused, the job belongs to another worker); else it is a crash, also with `code` 0, and the crash policy (CRASH-1..3) applies with `code` in the texts (#78). The read matters: a child that lost its channel stores its outcome itself.

**Reported means: a whole `done` frame for this job has arrived.** For a `prefork` child `code` is then the `exit` of that frame, for a `fork` child the one of `exited`. `outcome` alone is no report: a child that sent one, was refused (`fenced`) and then exits with 0 before `done` has crashed. That is the order of the Python child, which reports after the callbacks. Remember it per job, not per child.

| What happens | Parent | Child |
|---|---|---|
| Child ends before `outcome`, with any status | ended without an outcome, not reported: a crash unless the job turns out to be recorded | |
| Child ends after `outcome`, before `done` | the outcome counts; callbacks may be lost, as today. A retry not yet asked for is created by the sweep (RETRY-8) | |
| `outcome` or `done` cut off in the middle | the same as not sent | |
| Child sends an invalid frame | close its pipes, `kill` with SIGKILL, ended without an outcome (or the outcome counts, if there was one) | |
| Parent ends while the child is idle | | end-of-file: exit 0 |
| Parent ends during the body | | the body goes on. At `outcome` the pipe is gone (`EPIPE`, end-of-file): the child stores it through the ordinary Python backend, runs webhook and callbacks, creates the retry, exits (CRASH-5) |
| Parent ends between `outcome` and `stored` | | unknown whether it committed. The child stores it itself. If that is fenced it reads the attempt back: closed by *this* outcome (same attempt, `success` for a success, `failed` with this error text for a failure) means go on as after `stored`; anything else means fenced |
| Parent ends between `retry` and its answer | | the child creates the retry through the Python backend, which finds one that exists |
| Parent sends an invalid frame | | as if the parent had ended |
| User code closes the child's descriptors | reads end-of-file and then `exited`: ended without an outcome | as if the parent had ended. The child checks before each use that a descriptor is still its pipe, so it never writes into a file of the user's that got the same number |
| Host ends | running children go on, their pipes still work. Their exit is then known by end-of-file and by a pidfd or `kill(pid, 0)`; count its code as 1. Kill their groups directly. Start a new host for the next `spawn`, `policy` or `call`; open questions are asked again | nothing changes |
| Host sends an invalid frame | close the socket, SIGKILL the host, as "host ends" | |
| `spawned` with `error` | log, wait a poll interval, try again; the job stays claimed | |
| Host and parent end | | as "parent ends" |
| Database unreachable, no new connection | keep the outcome, reconnect, then `stored` with `callbacks: false` | waits. A revoke or the safety net may still end it |

If the forked host ends before `config`, that is a start-up failure: the parent exits 1. If a fresh host ends before `config`, wait as after a lost database (`DB_RECONNECT_BACKOFF_*`) and start another.

## Changes from BOUNDARY.md

- The host is a fork of the launcher; the parent starts one itself only to replace it. This keeps the project's import at one, as today.
- The host's standard input is the worker's, not `/dev/null`: a job reads the same input as today.
- The host's channel is one socket pair instead of two pipes: it must carry the children's descriptors.
- `hello` comes before the import and before `config`: the versions are agreed before the password is sent. `mode` moved to `config`.
- `welcome` has no `worker_id`, `node_id` or limits: the host does not use the first two, and the limits are part of the version.
- The webhook is sent **before** `on_success` / `on_failure`: that is today's order, `QueuedJob.mark_success` sends it (HOOK).
- The child settles a webhook's bookkeeping (`webhook_status`, `webhook_retries`, moving the job to history) itself: it is part of `send_webhook_with_retry` and uses the user's connection.
- `timeout` is not in `job`: the child applies the row's `timeout_seconds` or its own default as today (LIMIT-4).
- `countdown` became `delay`: the task's own cap and jitter live in Python, so the child computes the final number with today's code. For retries the parent creates alone, `policy_is` gives the same three inputs.
- Killing goes through the host while it lives. A pidfd reaches one process, and the group must get the signal.
- `call` runs in a forked helper: both calls need a database connection, and the host has none.

## Visible differences from the Python worker

They follow from the split itself. The parity harness reports only the first:

- `crash_commit_child`: a child killed while its outcome waits for the database. Today the outcome dies with the child and the job is failed or requeued. Here the parent already has it and stores it, without callbacks (section 8, "after `outcome`, before `done`").
- After a crash the task's policy is read by importing its module, today in the worker process, here in the host. Both are the process that forks the children, but a module first imported then sees the host's PID and not the worker's.
- `os.getppid()` in a job is the host's PID and not the worker's.
- After a host has died, the project is imported once more, in the fresh host. `sys.argv` there is the host's own, and its environment has `SQLERY_WORKER_QUEUES` and what the worker command was told by its arguments (`SQLERY_WORKER_POOL` and its like, `SQLERY_DATABASE_URL`).
- Functions registered with `os.register_at_fork` run once more, for the host.
- A program that the project started at import stays a child of the worker and not of the host. (`multiprocessing` children, which complain about that, make the launcher refuse.)
- `KEEP_PG_CONNECTION_ACROSS_FORK` decides whether today's Django worker opens a new PostgreSQL session after each fork. The native parent always keeps its session. A job sees no difference, since a child has its own session either way; the server's log shows fewer connections. What can be seen is a session that the project opened at import and that the setting keeps alive (an advisory lock, `SET ROLE`): the launcher refuses then. Without the setting that session ends at the first fork today and at the start of the engine here.

## Replaced code and constants

The parent contains the logic of the modules listed in `originals.py` (`REPRODUCED`) and does not call them. After the project is set up, the launcher compares every function, method, class, constant, argument default, decorator and import of those modules with the original, and keeps the Python worker, with one log line naming what differs, if the project has replaced any. `originals.json` holds the constants and defaults **the binary must have built in**, such as `sqlery.core.worker` `WorkerProcess.WAIT_TICK_MAX`; a test fails when a constant changes and the file does not. Functions of the standard library, Django, SQLAlchemy and psycopg that the reproduced code calls by name are checked too.

Not detected:

- a replacement made after the check: at run time in the host, or in a job;
- a method replaced on a class of Django, SQLAlchemy or psycopg (as Sentry does with Django's cursor) and not in sqlery;
- a function of a third-party package replaced by a class or function that claims, by its `__module__`, to belong to the package, if it is not a plain Python function;
- the variables in `originals.STATE`, which change while sqlery runs;
- a method replaced on an object instead of a class, except on the backend.
