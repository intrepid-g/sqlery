"""How each column of each sqlery table is compared.

Every column has an explicit rule. A table or column without one is an error, so a schema change
or a row an engine should not have written can never be ignored silently.

Kinds:

``exact``       same value on both sides.
``json``        same JSON value; job ids inside are replaced by labels.
``text``        same text after replacing job ids, PIDs, ages, memory addresses and worker names by
                labels, and the statement SQLAlchemy appends to its errors by one mark.
``traceback``   as ``text``; frames outside the user's project collapse to ``<engine frames>``.
``runs``        the run records: each field by the matching rule below.
``job``         a job id, replaced by its label (``A``; ``A>r1`` for its retry; ``task:T#1``).
``worker``      a worker id, replaced by the label of the worker process it belongs to.
``worker_pid``  a PID, replaced by the label of that worker process.
``child_pid``   a PID, replaced by ``child`` when it is a real process other than the worker.
``pid_name``    a ``worker_<node>_<pid>`` name, replaced by the worker's label.
``time``        set or null, and inside the run's time window; order is checked by invariants.
``delay``       seconds after the row's reference time, equal within a tolerance.
``seconds``     a duration, equal within a tolerance.
``token``       a uuid4, unique in the run.
``surrogate``   a generated key nothing refers to: must be unique and not null.
``host``        this machine's host name, or the NODE_ID given to the worker (told apart).
"""

from __future__ import annotations

JOB = {
    "id": "job",
    "task_path": "exact",
    "kwargs": "json",
    "queue_name": "exact",
    "priority": "exact",
    "status": "exact",
    "retry_count": "exact",
    "max_retries": "exact",
    "retry_backoff": "exact",
    "allow_parallel": "bool",
    "timeout_seconds": "exact",
    "worker_pid": "worker_pid",
    "child_pid": "child_pid",
    "worker_id": "worker",
    "runs": "runs",
    "created_at": "time",
    "scheduled_at": "scheduled",
    "started_at": "time",
    "finished_at": "time",
    "duration_seconds": "seconds",
    "output": "text",
    "error": "text",
    "traceback": "traceback",
    "scheduled_task_id": "task",
    "termination_reason": "exact",
    "tags": "json",
    "dependencies": "json",
    "version": "exact",
    "meta": "json",
    "job_name": "exact",
    "retry_intervals": "json",
    "on_success_path": "exact",
    "on_failure_path": "exact",
    "ttl": "exact",
    "result_ttl": "exact",
    "failure_ttl": "exact",
    "parent_job_id": "job",
    # Django schema only
    "webhook_url": "exact",
    "webhook_events": "json",
    "webhook_status": "exact",
    "webhook_retries": "exact",
    "webhook_max_retries": "exact",
}

LEASE = {
    "queue_name": "exact",
    "daemon_id": "pid_name",
    "node_id": "host",
    "pid": "worker_pid",
    "acquired_at": "time",
    "expires_at": "lease_expiry",
    "version": "exact",
}

#: Who watches over the native engine writes these (#97); today's worker never does. They are tested
#: in tests/native/test_engine_watch.py. Here only one alarm matters: the engine was not in use.
WATCH = ("sqlery_engine_run", "sqlery_engine_alarm")

RULES: dict[str, dict[str, str]] = {
    "sqlery_queued_job": JOB,
    "sqlery_job_history": JOB,
    "sqlery_queued_job_legacy": JOB,
    "sqlery_job_attempt": {
        "id": "surrogate",
        "job_id": "job",
        "token": "token",
        "worker_id": "worker",
        "worker_pid": "worker_pid",
        "child_pid": "child_pid",
        "claimed_at": "time",
        "finished_at": "time",
        "outcome": "exact",
        "node_id": "host",
    },
    "sqlery_job_ready": {
        "slot": "exact",
        "job_id": "job",
        "queue_name": "exact",
        "priority": "exact",
        "created_at": "time",
        "scheduled_at": "scheduled",
    },
    "sqlery_job_blocked": {
        "job_id": "job",
        "dependency_id": "job",
        "created_at": "time",
        "blocked_at": "time",
    },
    "sqlery_worker": {
        "id": "worker",
        "node_id": "host",
        "pid": "worker_pid",
        "status": "exact",
        "queues": "json",
        "last_heartbeat": "time",
        "started_at": "time",
        "jobs_processed": "exact",
        "current_job_id": "job",
        "paused_until": "time_any",
        "total_busy_seconds": "seconds",
    },
    "sqlery_registry": {
        "id": "surrogate",
        "job_id": "job",
        "registry_type": "exact",
        "entered_at": "time",
        "exited_at": "time",
        "metadata": "registry_metadata",
    },
    "sqlery_daemon_lease": LEASE,
    "sqlery_lease": LEASE,
    "sqlery_daemon_command": {
        "id": "surrogate",
        "command": "exact",
        "payload": "json",
        "status": "exact",
        "result": "json",
        "created_at": "time",
        "processed_at": "time",
    },
    "sqlery_tag_lock": {"tag": "exact", "concurrency_limit": "exact"},
    "sqlery_result_cache": {
        "cache_key": "exact",
        "task_path": "exact",
        "output": "text",
        "created_at": "time",
        "expires_at": "cache_expiry",
    },
    "sqlery_scheduled_job": {
        "id": "job",
        "queue_name": "exact",
        "task_path": "exact",
        "payload": "json",
        "scheduled_at": "scheduled",
        "priority": "exact",
        "max_retries": "exact",
        "created_at": "time",
    },
    "sqlery_scheduled_task": {
        "id": "task",
        "name": "exact",
        "task_path": "exact",
        "cron_expression": "exact",
        "queue_name": "exact",
        "priority": "exact",
        "enabled": "bool",
        "last_run_at": "time",
        "next_run_at": "next_run",
        "created_at": "time",
        "updated_at": "time",
        "schedule_type": "exact",
        "task_kwargs": "json",
        "interval": "exact",
        "interval_unit": "exact",
        "repeat": "exact",
        "scheduled_time": "time_any",
    },
}
