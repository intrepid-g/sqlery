"""Runs the broken workers of ``parity_mutant`` and demands that each one is caught.

For each mutant the scenarios written for the removed behavior are run on every database and
mode asked for. A mutant that passes everywhere means the harness has a hole.
"""

from __future__ import annotations

import re
import sys
from concurrent.futures import ThreadPoolExecutor

from .approved import unapproved
from .runner import SCENARIOS, Engine
from .suite import Suite, cells

# mutant -> scenarios that must notice it (each on every cell it supports)
EXPECT: dict[str, tuple[str, ...]] = {
    "ignores_queue_lock": ("queue_lock_blocks_only_serial_jobs",),
    "leaves_attempt_open": ("results",),
    "drops_retry": ("retry_backoff",),
    "never_recovers_retries": ("lost_retry",),
    "wrong_backoff": ("retry_backoff",),
    "ignores_revoke": ("revoke_running",),
    "ignores_priority": ("claim_order",),
    "claims_by_due_time": ("claim_order_of_due_jobs",),
    "runs_early": ("delayed_jobs", "retry_policies"),
    "ignores_ttl": ("ttl",),
    "ignores_tag_limits": ("tag_limit_from_database",),
    "forgets_dependents": ("dependency_chain",),
    "skips_callbacks": ("callbacks",),
    "no_child_pid": ("results",),
    "silent_while_busy": ("heartbeats",),
    "leaves_worker_alive": ("stop_idle",),
    "keeps_lease": ("stop_idle",),
    "never_takes_over_lease": ("lease_takeover",),
    "no_zombie_sweep": ("crash_body_both",),
    "fails_jobs_just_claimed": ("sweep_after_claim",),
    "fails_zombies_always": ("acks_late_worker_loss",),
    "retries_crashes_forever": ("child_crashes",),
    "never_retries_crashes": ("crashes_retried",),
    "accepts_stale_result": ("stale_completion_is_rejected",),
    "no_alarm": ("hard_timeout",),
    "truncates_output": ("large_payloads",),
    "exits_with_error": ("stop_idle",),
    "orphans_child": ("stop_busy",),
    "forks_per_job": ("prefork_reuses_child",),
    "never_recycles": ("recycle_after_tasks",),
    "runs_job_twice": ("results",),
    "deaf_to_notify": ("notify_wakes",),
    "polls_slowly": ("poll_bound",),
    "dies_without_database": ("database_outage",),
    "slow_after_restart": ("database_restart",),
    "ignores_pause": ("pause",),
    "version_off_by_one": ("results",),
    "makes_no_partitions": ("partitions_premade",),
    "never_repairs_ready_queue": ("ready_queue_repair", "stranded_finished_job"),
    "fires_cron_twice": ("cron_fires_once",),
    "reads_policy_in_helper": ("crash_import_child", "crash_import_both"),
    "imports_before_fork": ("crash_import_child",),
    "exit_zero_is_success": ("child_exits_zero",),
    "counts_tags_once": ("tag_limit_race",),
    "shortens_database_errors": ("outcome_refused_by_server",),
    "keeps_failed_claim": ("expired_webhook_of_failed_claim",),
}


def hunt(suite: Suite, reference: Engine, args) -> int:
    """Run every mutant (``-k`` filters ``mutant/scenario[mode-db]``); 0 if all are caught."""
    work = []
    for name, wanted in EXPECT.items():
        for spec, mode, kind in cells(args.modes.split(","), args.dbs.split(",")):
            label = f"{name}/{spec.id}[{mode}-{kind}]"
            if (name, mode) == ("shortens_database_errors", "django"):
                continue  # Django quotes no statement
            if (name, kind) == ("keeps_failed_claim", "pg"):
                continue  # PostgreSQL itself commits nothing after an error
            if spec.id in wanted and re.search(args.k, label):
                work.append((label, name, SCENARIOS[spec.id], mode, kind))
    escaped, caught, unknown = [], 0, []

    def one(item):
        nonlocal caught
        label, name, spec, mode, kind = item
        broken = Engine(name, [sys.executable, "-m", "parity_mutant", name])
        reason = suite.why_not(spec, mode, kind)
        if reason:
            unknown.append(label)
            print(f"SKIP    {label}: {reason}", flush=True)
            return
        expected = suite.once(spec, mode, kind, [reference])
        if expected.error or expected.violations:
            unknown.append(label)
            print(
                f"ERROR   {label}: reference: {expected.error or expected.violations}", flush=True
            )
            return
        actual = suite.once(spec, mode, kind, [broken])
        found = expected.compare(actual)
        suite.forget(expected, actual)
        if suite.native and not unapproved(spec, found):
            found = []  # what approved.py allows the native engine must not hide a mutant
        if found:
            caught += 1
            print(f"CAUGHT  {label}: {found[0].splitlines()[0][:220]}", flush=True)
        else:
            escaped.append(label)
            print(f"ESCAPED {label}", flush=True)

    with ThreadPoolExecutor(args.j) as pool:
        list(pool.map(one, [w for w in work if not w[2].exclusive]))
    for item in work:
        if item[2].exclusive:
            one(item)
    print(f"{caught} caught, {len(escaped)} escaped, {len(unknown)} not judged")
    return 0 if caught and not escaped and not unknown else 1
