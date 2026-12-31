"""Differences of the native engine from today's worker that the owner has approved.

Used only with ``--native``. Each entry is the exact and complete list of differences of one
scenario: a line that is missing, new or different makes the cell fail as before. What the
reference must do never changes. A difference that is not here is a gap to report.
"""

from __future__ import annotations

from .runner import Scenario

_ERROR = "Child process exited with status 1"
_HISTORY = "db/sqlery_job_history[0]"

#: "The outcome was handed over": the child is killed after it has given its outcome to the
#: worker and before that is stored. Today the outcome dies with the child and the job fails;
#: the native worker has it already and stores it. The job succeeds, without its callbacks.
OUTCOME_HANDED_OVER = {
    "db/sqlery_job_attempt[0]/outcome: reference='failed' candidate='success'",
    f"{_HISTORY}/error: reference={_ERROR!r} candidate=''",
    f"{_HISTORY}/output: reference='' candidate='passed'",
    f"{_HISTORY}/runs[0]/error: reference={_ERROR!r} candidate=''",
    f"{_HISTORY}/runs[0]/output: reference='' candidate='passed'",
    f"{_HISTORY}/runs[0]/status: reference='failed' candidate='success'",
    f"{_HISTORY}/status: reference='failed' candidate='success'",
    f"{_HISTORY}/traceback: reference='Child PID <child pid> exited abnormally' candidate=''",
    "seen/stderr/w1[1]: reference='FAILED hit' candidate='SUCCESS hit'",
}

_POST = "['webhook', {'job': 'expires', 'about': 'failure', 'error': 'Job expired after 1s in queue'}, 'any']"

#: "Told after the commit": a job expires in a claim that then fails and rolls back. Today its
#: webhook is posted inside that claim, and once more by the claim that succeeds; the native
#: engine posts once, after the commit.
TOLD_AFTER_COMMIT = {
    "seen/posts of the failed claim: reference=1 candidate=0",
    "seen/events/expires: 2 rows/items vs 1",
    f"seen/events/expires[1]: only in reference: {_POST}",
}

APPROVED: dict[str, set[str]] = {
    "crash_commit_child": OUTCOME_HANDED_OVER,
    "expired_webhook_of_failed_claim": TOLD_AFTER_COMMIT,
}


def unapproved(spec: Scenario, found: list[str]) -> list[str]:
    """``found`` without an approved difference; everything, if it is not exactly that one."""
    expected = APPROVED.get(spec.id)
    if expected is None or (len(found) == len(expected) and set(found) == expected):
        return [] if expected else found
    absent = [f"approved difference did not show: {line}" for line in sorted(expected - set(found))]
    return [line for line in found if line not in expected] + absent
