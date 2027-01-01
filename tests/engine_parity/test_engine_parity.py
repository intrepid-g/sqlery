"""pytest front end of the harness (``SQLERY_ENGINE_PARITY=1 pytest tests/engine_parity``).

SQLERY_PARITY_CANDIDATE is the candidate worker command (default: today's worker against itself).
"""

import os
import shlex
import tempfile
from pathlib import Path

import pytest

from .runner import REFERENCE, Engine
from .suite import Suite, cells

CELLS = [
    pytest.param(spec, mode, kind, id=f"{spec.id}-{mode}-{kind}")
    for spec, mode, kind in cells(["django", "standalone"], ["pg", "sqlite", "libsql"])
    if not spec.slow or os.environ.get("SQLERY_PARITY_SLOW") == "1"
]


@pytest.fixture(scope="session")
def suite():
    made = Suite(
        Path(tempfile.mkdtemp(prefix="engine-parity-")), os.environ.get("SQLERY_PARITY_PG_URL")
    )
    yield made
    made.close()


@pytest.mark.timeout(600)
@pytest.mark.parametrize("spec,mode,kind", CELLS)
def test_parity(suite, spec, mode, kind):
    command = os.environ.get("SQLERY_PARITY_CANDIDATE")
    candidate = Engine("candidate", shlex.split(command) if command else REFERENCE)
    verdict = suite.judge(spec, mode, kind, Engine("reference", REFERENCE), candidate)
    if verdict.status == "skip":
        pytest.skip(str(verdict.detail))
    lines = [f"{side}: {x}" for side, found in verdict.detail.items() for x in found]
    assert verdict.status == "pass", "\n".join(lines[:60])
