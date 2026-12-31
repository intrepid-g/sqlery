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

- Call it after `claim_job`, `mark_job_success`, `mark_job_failed`, `settle_webhook`, `recover_zombie`, `maintain_ready_queue`, and after the outermost `leave`. An entry appears only once its transaction has committed and is dropped if that rolls back. Python sends from inside the claim's transaction, so also for an expiry that is then rolled back; this is the one difference.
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
| `calculate_next_run(cron: str, base: db.Timestamp, now: db.Timestamp) -> db.Timestamp fails { BadCron }` | pure |

## Repair: ready.blood, sweeps.blood, rotation.blood, partitions.blood

| Function | Notes |
|---|---|
| `maintain_ready_queue(mut s, queues: [str], after_job_id: i64) -> Repair` | READY-3, READY-5. The interval is the caller's |
| `find_zombies(mut s, queues: [str]) -> Vec<Zombie>` | MAINT-1. For each ask the host for the policy, then |
| `recover_zombie(mut s, zombie: Zombie, policy: CrashPolicy) -> bool` | requeues or fails it |
| `rotation_tick(mut s, mut r: Rotator)` | READY-4; `Rotator.new()` once per process; never fails, `needs` as above |
| `partition_tick(mut s, archive: bool) -> Option<Partitions>` | MAINT-3; `.None` when nothing is partitioned. Never inside `enter`. With `archive` true, history partitions are only detached: call the hook for each name in `archive`, then |
| `drop_partition(mut s, name: str)` | |
