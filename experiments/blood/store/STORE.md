# The store

Every database operation of the native worker, as functions of namespace `store` over one `db.Conn`. They stand in for the methods of `DatabaseBackend` and the modules named below, in both modes; the Python source is the authority on behavior. The types are in [types.blood](types.blood).

## Rules for the caller

- **Effects.** Every function that takes a `Store` is `needs { db.Native, std.sys.Clock, std.sys.Random } fails { db.Error }`, unless its row says less. Nothing else is raised: a fenced result is a value (`Stored.Fenced`), not an error.
- **Transactions.** Every function opens and ends its own and leaves none behind, also when it fails. In Django mode it becomes a savepoint when you are inside `enter`/`leave`. In standalone mode each function runs one or more short sessions, as Python does; `enter`/`leave` do nothing there.
- **After an error** ask `e.is_connection_lost()`. If so, call `reconnect` (with `reconnect_delay` between attempts), inside a shared transaction after `abort`. Otherwise the connection is usable. `e.is_transient()` means the same call may simply be made again. A `db.Error` of kind `Value`, `Other` or `Constraint` from `mark_job_success` means the database refused the *data*: answer the child `rejected`.
- **Log records** Python would have written pile up in the store: call `take_log` after each call and hand them to the host.
- **Time.** Functions read the clock themselves, once where Python does.
- One `Store` per connection, one user at a time. LISTEN needs a connection of its own: open it with `db.connect` and `listen_channel`.

## Connection: store.blood

| Function | Notes |
|---|---|
| `open(move target: db.Target, move options: db.Options, move config: Config) -> Store` | Fill `options` from `db.postgres_setup` / `db.django_sqlite_setup`; `writer` must be `.Django` in Django mode |
| `Store.close(move s)` | needs `db.Native`, never fails |
| `Store.reconnect(mut s)` | One attempt. Forgets an open transaction and its hooks |
| `Store.probe(mut s)` | `SELECT 1`, for the wait during an outage |
| `Store.enter(mut s)`, `Store.leave(mut s)`, `Store.abort(mut s)` | `idle_transaction()`: BEGIN or a savepoint. After `enter` call exactly one of the others; `abort` cannot fail. Hooks (dependency rechecks, NOTIFY) run when the outermost `leave` has committed. Write `s.enter()?` then `errdefer s.abort()` |
| `Store.take_log(mut s) -> Vec<Record>` | pure |
| `require_schema(mut s)` | START-4, before registering. Attempt table, then ready and blocked, then history. A missing one fails with kind `Other`, `message` = today's exact text and `code` = the Python class (`AttemptTableMissingError`, `ReadyTablesMissingError`, `HistoryTableMissingError`); any other error is the database's |
| `Store.take_webhooks(mut s) -> Vec<Webhook>` | pure; see below |
| `reconnect_delay(attempt: i64, base: f64, cap: f64) -> f64` | needs `std.sys.Random`; seconds |
| `listen_channel(queue: str) -> str` | pure; `sanitize_queue_name_to_channel` |

### Webhooks of jobs the store fails

`take_webhooks` returns, in the order Python sends them, the jobs with a `webhook_url` that the *store* failed: expired by ttl, failed because a dependency failed, failed as a zombie. Send the host `webhook` for each.

- Call it after `claim_job`, `mark_job_success`, `mark_job_failed`, `settle_webhook`, `recover_zombie`, `maintain_ready_queue`, and after the outermost `leave`. An entry appears only once its transaction has committed and is dropped if that rolls back. Python posts before the claim has committed; see "Webhooks" at the end.
- The job given to `mark_job_success` or `mark_job_failed` is **not** in it: its living child delivers, or else the supervisor asks the host.
- An event missing from `webhook_events` is still returned: the delivery then sends nothing, but it is what moves the job from the live table to history.
- Never in it, because Python sends none: ancestors (`cascade_ancestor_status`), `mark_job_archived`, `settle_retry_pending`, strays settled by `maintain_ready_queue`, and everything in standalone mode, which has no webhooks.

## Registration, heartbeats, pause: workers.blood

| Function | Notes |
|---|---|
| `delete_worker_registration(mut s, worker_id: str) -> i64` | START-5, before the first beat |
| `update_worker_heartbeat(mut s, worker_id: str, beat: Beat)` | Registers an unknown worker. `worker_id` is `worker_<node>_<pid>` or a UUID. Retries transient errors as `retry_on_db_error` |
| `get_worker_paused_until(mut s, worker_id: str) -> Option<db.Timestamp>` | always `.None` in standalone mode |
| `get_worker_heartbeats(mut s, active_only: bool) -> Vec<WorkerRow>` | |
| `cleanup_dead_workers(mut s, started: [i64], watched_since: Option<db.Timestamp>) -> i64` | MAINT-2. `started`: PIDs of running workers this supervisor started, which are never reaped while they exist (DWR-1c). `watched_since`: when it last regained the database, `.None` before any outage (DWR-4). Probes the PIDs of this host itself |

## Claiming: claim.blood

| Function | Notes |
|---|---|
| `claim_job(mut s, queues: [str], worker_id: str) -> Option<Job>` | All rules. The job comes back as running, with `attempt`. In standalone mode send a `busy` beat next |
| `can_execute_job(mut s, job: Job) -> bool` | QLOCK-4: ask after the claim; if false call `release_job(job.id)`, beat `idle` and wait, as the worker loop does |
| `update_job_child_pid(mut s, job: Job, child_pid: i64)` | before the `job` frame (POOL-5) |
| `has_claimable_ready(mut s, queues: [str]) -> bool` | LOOP-4 |
| `next_due_delay(mut s, queues: [str]) -> Option<f64>` | WAKE-2, seconds |

## Outcomes: finish.blood

| Function | Notes |
|---|---|
| `mark_job_success(mut s, job_id: i64, output: str, fence: Fence) -> Stored` | Also releases dependents. With `parent_job_id`, call `cascade_ancestor_status(.., "success")` next |
| `mark_job_failed(mut s, job_id: i64, error: str, traceback: str, reason: str, fence: Fence) -> Stored` | `reason` = `pending_reason(..)` when a retry is owed. Never followed by a cascade: Python cascades only `"success"` |
| `cascade_ancestor_status(mut s, job_id: i64, status: str)` | DONE-5. Called with `"success"` only (core/worker.py 276, 428, 532) |
| `settle_webhook(mut s, job_id: i64) -> bool` | Django: once the delivery of a job with `webhook_url` is resolved |
| `get_job_by_id(mut s, job_id: i64) -> Option<Job>` | live, then history |
| `is_job_revoke_requested(mut s, job_id: i64) -> bool` | REVOKE-2 |
| `release_job(mut s, job_id: i64) -> bool` | CRASH-2: run a crashed job again |
| `count_abandoned_attempts(mut s, job_id: i64) -> i64` | for `crash_recovery_action` |
| `crash_recovery_action(policy: CrashPolicy, child_crash: bool, abandoned: i64) -> bool` | pure; true is requeue |

## Retries: retry.blood

| Function | Notes |
|---|---|
| `retry_budget_left(job: Job) -> bool`, `pending_reason(reason: str) -> str` | pure |
| `retry_delay(config: Config, job: Job, shape: RetryShape) -> f64` | needs `std.sys.Random`; seconds |
| `retry_job(mut s, job: Job, shape: RetryShape) -> Made` | Idempotent. Creates the retry, archives the original, clears its marker. `existed`: the retry was there already, only the original was tidied; Python then sends no `task_retry` |
| `get_jobs_pending_retry(mut s, older_than: f64, limit: i64) -> Vec<Job>` | RETRY-8: for each, `retry_job` if `retry_budget_left`, else `settle_retry_pending` |
| `mark_job_archived(mut s, job_id: i64)`, `settle_retry_pending(mut s, job_id: i64)` | |

## Leases and schedules: leases.blood, schedule.blood, cron.blood

| Function | Notes |
|---|---|
| `claim_queue_leases(mut s, queues: [str], holder: str, ttl: f64) -> Vec<str>` | those won |
| `renew_queue_leases(mut s, queues: [str], holder: str, ttl: f64)` | |
| `release_queue_leases(mut s, queues: [str], holder: str)` | |
| `run_due_tasks(mut s, queues: [str]) -> Vec<Made>` | SCHED; sleeps for the configured jitter, as Python does. Follow with `maintain_ready_queue` when its interval is up, then `rotation_tick` |
| `next_scheduled_run_at(mut s, queues: [str]) -> Option<db.Timestamp>` | |
| `next_cron(expression: str, base: db.Timestamp, unicode: i64) -> Result<db.Timestamp, str>` | pure; solar schedules too. `unicode` is `Config.unicode` |
| `calculate_next_run(cron: str, base: db.Timestamp, now: db.Timestamp, unicode: i64) -> db.Timestamp fails { BadCron }` | pure |

## Repair: ready.blood, sweeps.blood, rotation.blood, partitions.blood

| Function | Notes |
|---|---|
| `maintain_ready_queue(mut s, queues: [str], after_job_id: i64) -> Repair` | READY-3, READY-5. The interval is the caller's |
| `find_zombies(mut s, queues: [str]) -> Vec<Zombie>` | MAINT-1. For each ask the host for the policy, then |
| `recover_zombie(mut s, zombie: Zombie, policy: CrashPolicy) -> bool` | requeues or fails it |
| `end_zombies(mut s)` | Call it after the last `recover_zombie`, also when there was none. Fails if the sweep could not judge every job: Python has by then recovered the ones before it, and raises. When it fails, do not log "Cleaned up N zombie running jobs" |
| `rotation_tick(mut s, mut r: Rotator)` | READY-4; `Rotator.new()` once per process; never fails, `needs` as above |
| `friendly(id: std.Uuid) -> str` | pure; the name people know a worker by |
| `partition_tick(mut s, archive: bool) -> Option<Partitions>` | MAINT-3; `.None` when nothing is partitioned. In standalone mode it fails whenever a partition is missing (B17). Never inside `enter`. With `archive` true, history partitions are only detached: call the hook for each name in `archive`, then |
| `drop_partition(mut s, name: str)` | |

## INVENTORY.md, id by id

"Store" means the function above exists and does it. "Caller" is the supervisor or the host.

| Ids | Who |
|---|---|
| START-4, START-5; the row of START-3 | store |
| START-1, 2, 6 (when), 7, 8, 9; CONF-1, 2, 3 | caller; the values go into `Config` |
| CONF-4, CONF-5 | database layer, from the `Options` the caller fills |
| LOOP-2 | store (`enter`, `leave`, `abort`); the order of the pass (LOOP-1, 3, 5, 6) is the caller's |
| LOOP-4 | store answers `has_claimable_ready`; the retries are the caller's |
| CLAIM-1 to 10, QLOCK-1 to 3, TAG-1 to 4, TTL-1, DEP-1 to 4, DEP-6 | store |
| QLOCK-4 | store (`can_execute_job`, `release_job`); waiting is the caller's |
| DEP-5, BODY-*, HOOK-1 to 4, LIMIT-1, 3, 4, 5, POOL-1 to 4, 6, 7, 8 | host or supervisor |
| POOL-5 | store (`update_job_child_pid`); the order is the caller's |
| LIMIT-2 | store (`mark_job_failed`); clock and signals are the caller's |
| DONE-1 to 7 | store |
| DONE-8 | caller, with `mark_job_*` after `reconnect` |
| HOOK-5 | host sends; store says for which jobs (`take_webhooks`) and settles (`settle_webhook`) |
| RETRY-1 to 4, 7, 8, 9 | store; RETRY-5, RETRY-6 are the host's, their result comes in as `RetryShape` |
| CRASH-1 to 3, 6, 7, 8 | store (`mark_job_failed`, `release_job`, `find_zombies`); CRASH-4, 5, 9 supervisor |
| REVOKE-1 | not the worker's: Python API |
| REVOKE-2 | store reads the flag; REVOKE-3 supervisor |
| PAUSE-1 | store reads; the caller waits |
| STOP-3 | store (`update_worker_heartbeat` with `dead`, `release_queue_leases`); STOP-1, 2, 4 supervisor |
| BEAT-1, 2 | store writes; when is the caller's, as are BEAT-3, 4 and WAKE-1 |
| WAKE-2, `listen_channel` for WAKE-3 | store; the LISTEN connection and WAKE-4 are the caller's |
| LEASE-1, 2, 3 | store; when is the caller's |
| SCHED-1 to 7 | store; the recheck interval is the caller's |
| MAINT-1, 2, 3 | store; the interval is the caller's |
| READY-1 to 5 | store; the interval of READY-3 is the caller's |
| DBCON-1, 3, 4 | store has `probe`, `reconnect`, `reconnect_delay`; the loop is the caller's. DBCON-2 caller |
| DBCON-5 | store |
| DAEMON-1 to 5 | **not implemented**: the Python daemon does these. That includes promoting staged jobs (DAEMON-3) and retention cleanup (DAEMON-4), which no Python worker does either |

## `Config.unicode`

`int()`, `\d` and `isnumeric()` know the digits of every script, and which ones there are depends on the interpreter: CPython 3.13 has Unicode 15.1, 3.14 has 16.0. The host should send `int(unicodedata.unidata_version.split(".")[0])`. The default is 16. The two differ in seven scripts and one set of symbols.

## Where it differs from Python

What a user or another worker can observe:

- **Webhooks of a claim that rolls back.** Django mode posts the webhook of a job that expired, or whose dependency failed, before the claim's transaction commits. If the claim then fails, the job is still queued although its receiver was told that it failed, and the next claim posts again. Blood posts once, after the commit. This is a defect of Python and is not copied. How often: one wrong post for each claim that fails after such a job, so never while claims succeed. It needs an error later in the same claim: a lost connection, a killed worker, a timeout, or a job that cannot be judged (a dependency id that is no number), and with that one at every poll until it is removed. The price of posting after the commit: if the worker dies between the two, the webhook is not sent and stays `pending` for `retry_failed_webhooks`, as with every job that fails while it runs.
- libSQL: B16 (a write conflict kills the worker) is not copied.
- The advisory lock of partition maintenance is released also after an error. Python keeps it until the connection closes, and no other worker maintains partitions until then.
- Several *texts* among the missing dependencies of one job are named in an order that is random in Python too: it salts the hash of a string in every process.

What is done differently with the same outcome:

- Standalone mode sends no pre-ping. If a session's BEGIN, or a read outside a transaction, finds the connection lost, it reconnects once. `test_an_idle_connection_died`.
- Standalone tag limits are read on the claim's connection, in a savepoint, where Python takes a second connection. Both see what is committed at that moment, and an error leaves the static limits (`test_tag_limits_change_during_a_claim`, `test_unreadable_tag_limits`). The claim holds its read lock on `sqlery_tag_lock` until it ends; only DDL on that table waits for it.
- Standalone `pg_notify` goes out on the connection that has just committed, where Python takes another from its pool. If it died in between, a new one is made (`test_notify`, `test_notify_after_the_connection_died`).
- Standalone: the `worker_id` of a deleted worker is cleared by one UPDATE instead of one per job.
- Standalone: a ready entry just inserted for a new job is not updated to the same values again.
- After an INSERT, rows are not read back where nothing uses them.

Bugs of today's Python that are copied and are not in BUGS.md:

- Django mode: a dependent can stay blocked after its dependency has finished, until the leader's next `maintain_ready_queue`: any write by another connection between the read and the write of its release makes SQLite refuse the write at once.
- Standalone mode: `TAG_CONCURRENCY_LIMITS` is counted without a lock, so concurrent workers can exceed it. Both races are on SQLite only.
- Django with `USE_TZ=False`: serial jobs of a queue with a holder, the zombie sweep and the dead-worker sweep fail with a `TypeError`; on SQLite retries, tag rate limits, cron and interval tasks fail too, and on partitioned PostgreSQL retries. All of it is in `meets_naive` in rows.blood.
- Django mode on PostgreSQL: one drained live partition that somebody has locked fails the whole partition pass instead of being skipped, because Django wraps the psycopg exceptions that `core/partitioning.py` catches.
