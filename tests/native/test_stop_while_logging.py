"""A stop signal counts even when it interrupts a log line (#117)."""

import subprocess
import sys

import pytest

from tests.native.rig import ctl, environment

# A stderr that gets the signal inside the first write after the process set its handlers.
STDERR = """
import io, os, signal, sys

class Interrupted(io.FileIO):
    sent = False
    def write(self, data):
        if not self.sent and callable(signal.getsignal(signal.{signal})) and (
            signal.getsignal(signal.{signal}) is not signal.default_int_handler
        ):
            self.sent = True
            os.kill(os.getpid(), signal.{signal})
        return super().write(data)

raw = Interrupted(2, "w", closefd=False)
sys.stderr = io.TextIOWrapper(io.BufferedWriter(raw), line_buffering=True)
from sqlery.core import worker_runner
from sqlery.core.log_config import configure_logging
configure_logging("stop.log", debug_stream=sys.stderr)
worker_runner.setup_project()
"""
WORKER = """
from sqlery.core.worker import WorkerProcess
WorkerProcess(queues=["default"]).run()
"""
DAEMON = """
from sqlery.core.daemon import DaemonManager
DaemonManager()._run_daemon(max_workers=0)
"""


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"])
@pytest.mark.parametrize("mode", ["django", "standalone"])
@pytest.mark.parametrize("program", [WORKER, DAEMON], ids=["worker", "daemon"])
def test_a_stop_signal_inside_a_log_line_stops_the_process(tmp_path, mode, program, name):
    env = {**environment(mode, tmp_path), "SQLERY_DEBUG": "1", "SQLERY_WORKER_ENGINE": "python"}
    ctl(env, "create")
    process = subprocess.Popen(
        [sys.executable, "-c", STDERR.format(signal=name) + program + "\nprint(raw.sent)"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        out, err = process.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        pytest.fail("still running: " + process.communicate()[1][-1500:])
    assert process.returncode == 0, err[-1500:]
    assert out.splitlines()[-1] == "True", "the signal was never sent"
