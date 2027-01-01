"""Database side of the host tests: a command, its options as JSON on stdin,
and a JSON answer on stdout."""

import json
import os
import sys


JOB = {
    "kwargs": {},
    "queue_name": "default",
    "priority": 0,
    "scheduled_at": None,
    "max_retries": 0,
    "retry_backoff": 1.0,
    "allow_parallel": True,
    "timeout_seconds": None,
}


def main(command: str, options: dict):
    from sqlery.core import worker_runner

    worker_runner.setup_project()
    from sqlery.compat import get_backend, is_django_mode

    if command == "create":
        if is_django_mode():
            from django.core.management import call_command

            call_command("migrate", verbosity=0)
        return None

    from sqlery.core.attempts import attempt_of
    from tests.native import stand_in

    config = {
        "mode": "django" if is_django_mode() else "standalone",
        "database": {"engine": "sqlite"},
        "times": {"kind": "aware", "zone": "UTC"},
    }
    if zone := os.environ.get("NATIVE_LOCAL_TIME"):
        config["times"] = {"kind": "naive", "zone": zone}
    backend = get_backend()
    if command == "enqueue":
        return backend.create_job(**{**JOB, **options["job"]}).id
    if command == "enqueue_many":
        for n in range(*options["range"]):
            job = {"task_path": "native_tasks.slow_mark", "kwargs": {"n": n}}
            backend.create_job(**{**JOB, **job})
        return None
    if command == "schedule":
        from datetime import datetime

        at = datetime.fromisoformat(options["at"])
        return backend.create_job(**{**JOB, **options["job"], "scheduled_at": at}).id
    if command == "claim":
        backend.update_worker_heartbeat(worker_id=options["worker_id"], status="idle")
        backend.create_job(**{**JOB, **options["job"]})
        job = backend.claim_job(["default"], options["worker_id"])
        attempt = attempt_of(job)
        claimed_at = stand_in._time(attempt.claimed_at, config["times"])
        row = stand_in.read_row(job.id, config)
        worker_id = str(attempt.worker_id) if attempt.worker_id else None
        row |= {"status": "running", "started_at": claimed_at, "worker_id": worker_id}
        token = {"id": attempt.id, "token": str(attempt.token), "claimed_at": claimed_at}
        return {
            "row": {**row, "worker_pid": 1, "child_pid": 1},
            "attempt": {**token, "worker_id": worker_id, "worker_pid": 1},
        }
    if command == "store":  # what the parent does with an outcome
        from sqlery.core.attempts import AttemptHandle

        body, attempt = options["outcome"], options["job"]["attempt"]
        handle = AttemptHandle(
            attempt["id"], attempt["token"], options["job"]["row"]["id"], None, None, None
        )
        call = {"job_id": options["job"]["row"]["id"], "attempt": handle}
        if body["ok"]:
            backend.mark_job_success(output=body["output"], **call)
        else:
            reason = "retry_pending" if body["will_retry"] else ""
            failed = backend.mark_job_failed(
                error=body["error"], traceback="", termination_reason=reason, **call
            )
            if options.get("retry"):
                from sqlery.core.worker import JobExecutor

                JobExecutor(backend)._retry_job(failed, countdown=0)
        return stand_in.read_row(call["job_id"], config)
    raise SystemExit(f"unknown command {command}")


if __name__ == "__main__":
    answer = main(sys.argv[1], json.load(sys.stdin))
    print("\n=>" + json.dumps(answer))
