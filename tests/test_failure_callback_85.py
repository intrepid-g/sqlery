"""#85: an ``on_failure`` callback gets the exception when the job runs in a worker's child."""

from __future__ import annotations

import json

import pytest

from sqlery.core.worker import WorkerProcess
from tests.test_attempt_fencing_138 import mode  # noqa: F401


def fails(out):
    raise ValueError("nope")


def five_arguments(job, connection, exc_type, exc_value, traceback):
    names = []
    while traceback is not None:
        names.append(traceback.tb_frame.f_code.co_name)
        traceback = traceback.tb_next
    with open(job.kwargs["out"], "w") as f:
        json.dump([getattr(exc_type, "__name__", None), str(exc_value), names[-1:]], f)


def three_arguments(job, connection, result):
    with open(job.kwargs["out"], "w") as f:
        json.dump([result], f)


@pytest.mark.parametrize("pool", ["prefork", "fork"])
@pytest.mark.parametrize(
    "callback, seen",
    [(five_arguments, ["ValueError", "nope", ["fails"]]), (three_arguments, [None])],
)
def test_the_callback_sees_the_exception(mode, tmp_path, pool, callback, seen):  # noqa: F811
    out = tmp_path / "seen.json"
    mode.new_job(
        task_path=f"{__name__}.fails",
        kwargs={"out": str(out)},
        on_failure_path=f"{__name__}.{callback.__name__}",
    )
    worker = WorkerProcess(queues=["default"], backend=mode.backend, pool=pool)
    try:
        worker._execute_claimed(mode.claim())
    finally:
        worker._stop_pool_child()

    assert json.loads(out.read_text()) == seen
