"""#80: signals and the result cache see what a coroutine task did, not the coroutine object."""

from __future__ import annotations

import asyncio
import json

import pytest

from sqlery import compat
from sqlery.core.checkpoint import CHECKPOINT_META_KEY, get_checkpoint
from sqlery.core.job import job as core_job
from sqlery.core.signals import task_failure, task_postrun, task_prerun, task_success
from sqlery.core.worker import JobExecutor
from tests.test_attempt_fencing_138 import DjangoMode, mode  # noqa: F401

EVENTS: list = []


@core_job
async def answers(value):
    await asyncio.sleep(0)
    EVENTS.append(("body", value))
    return value


@core_job
async def breaks():
    await asyncio.sleep(0)
    EVENTS.append(("body", None))
    raise ValueError("the body failed")


@core_job
async def resumes():
    await asyncio.sleep(0)
    return get_checkpoint()


@pytest.fixture(autouse=True)
def _events():
    """Record every signal, in order, next to what the task body records."""
    receivers = [
        (task_prerun, lambda sender, **kw: EVENTS.append(("prerun",))),
        (task_success, lambda sender, **kw: EVENTS.append(("success", kw["result"]))),
        (task_failure, lambda sender, **kw: EVENTS.append(("failure", str(kw["exc"])))),
        (task_postrun, lambda sender, **kw: EVENTS.append(("postrun", kw["state"]))),
    ]
    EVENTS.clear()
    for signal, receiver in receivers:
        signal.connect(receiver)
    yield
    for signal, receiver in receivers:
        signal.disconnect(receiver)


def _in_process(mode, job):
    JobExecutor(backend=mode.backend).execute_job(job)


def _as_a_worker_child(mode, job):
    """What the forked and the prefork child call for each job."""
    JobExecutor(backend=mode.backend).run_job_in_child(job)


def _run_jobs_command(mode, job):
    if not isinstance(mode, DjangoMode):
        pytest.skip("run_jobs is a Django command")
    from sqlery.executor import TaskExecutor

    TaskExecutor().execute_job(job)


@pytest.fixture(params=[_in_process, _as_a_worker_child, _run_jobs_command])
def run(request, mode, monkeypatch):  # noqa: F811
    """Create, claim and run a job, and return it as stored."""
    monkeypatch.setattr(compat, "_backend", mode.backend)  # the result cache asks for it

    def create_and_run(task, meta=None, **kwargs):
        mode.new_job(task_path=task.task_path, kwargs=kwargs, meta=meta)
        job = mode.claim()
        request.param(mode, job)
        return mode.job(job.id)

    return create_and_run


def test_success_is_signalled_after_the_body_with_its_result(run):
    assert run(answers, value=5).status == "success"
    assert EVENTS == [("prerun",), ("body", 5), ("success", 5), ("postrun", "SUCCESS")]


def test_a_failing_body_is_signalled_as_a_failure(run):
    stored = run(breaks)
    assert (stored.status, stored.error) == ("failed", "the body failed")
    assert EVENTS == [
        ("prerun",), ("body", None), ("failure", "the body failed"), ("postrun", "FAILURE"),
    ]


def test_the_cache_holds_the_result_of_the_body(run):
    meta = {"_cache_key": "answer"}
    first = run(answers, meta=meta, value=7)
    second = run(answers, meta=meta, value=8)

    assert [json.loads(j.output) for j in (first, second)] == [7, 7]
    assert [e for e in EVENTS if e[0] == "body"] == [("body", 7)]  # the second was a hit


def test_a_failing_body_is_not_cached(run, mode):  # noqa: F811
    run(breaks, meta={"_cache_key": "broken"})
    assert mode.backend.get_result_cache("broken") is None


def test_the_body_finds_its_checkpoint(run):
    """The current job is set while the body runs, not only while the coroutine is created."""
    stored = run(resumes, meta={CHECKPOINT_META_KEY: {"seen": 1}})
    assert (stored.status, stored.error) == ("success", "")
    assert json.loads(stored.output) == {"seen": 1}
