"""Chooses the engine assignments of a scenario, runs them, and judges the candidate."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import scenarios  # noqa: F401  (registers the scenarios)
from .approved import unapproved
from .databases import Factory
from .runner import REFERENCE, SCENARIOS, Engine, Outcome, Run, Scenario

MODES = ("django", "standalone")
KINDS = ("pg", "sqlite", "libsql")


@dataclass
class Verdict:
    scenario: str
    mode: str
    kind: str
    status: str  # pass | fail | skip | error (the reference itself misbehaved)
    detail: dict[str, list[str]] = field(default_factory=dict)
    seconds: float = 0.0

    @property
    def name(self) -> str:
        return f"{self.scenario}[{self.mode}-{self.kind}]"


def cells(modes=MODES, kinds=KINDS) -> Iterator[tuple[Scenario, str, str]]:
    """Every supported (scenario, mode, database) combination."""
    for spec in SCENARIOS.values():
        for mode in modes:
            for kind in kinds:
                if (
                    mode in spec.modes
                    and kind in spec.kinds
                    and (mode, kind) != ("standalone", "libsql")
                ):
                    yield spec, mode, kind


def sides(spec: Scenario, reference: Engine, candidate: Engine) -> dict[str, list[Engine]]:
    """Which engine each worker runs. Scenarios with several workers also run mixed."""
    if not spec.multi:
        return {"candidate": [candidate]}
    return {
        "candidate": [candidate],
        "candidate first, reference second": [candidate, reference],
        "reference first, candidate second": [reference, candidate],
    }


class Suite:
    def __init__(
        self, root: Path, pg_url: str | None, restart_command: str | None = None, keep=False,
        native=False,
    ):  # fmt: skip
        self.root, self.keep, self.restart_command = root, keep, restart_command
        self.native = native  # the candidate is the native engine: see approved.py
        self.factory = Factory(root, pg_url)
        self._count = 0
        self.panics = 0

    def why_not(self, spec: Scenario, mode: str, kind: str) -> str | None:
        if spec.exclusive and not self.restart_command:
            return "no command to restart PostgreSQL (SQLERY_PARITY_PG_RESTART)"
        return self.factory.supported(mode, kind)

    def once(self, spec: Scenario, mode: str, kind: str, engines: list[Engine]) -> Outcome:
        for _ in range(3):
            self._count += 1
            name = f"{self._count:04d}-{spec.id}-{mode}-{kind}-{engines[0].name}"
            run = Run(
                spec, mode, kind, engines, self.factory, self.root / name, self.restart_command
            )
            outcome = run.execute()
            crashed = kind == "libsql" and self._reference_panicked(run)
            if not self.keep and (crashed or not outcome.error):
                shutil.rmtree(run.workdir, ignore_errors=True)
            if not crashed:
                break
            # said aloud and counted: the reference died of its own bug, which decides nothing
            self.panics += 1
            print(f"RERUN {spec.id}[{mode}-{kind}]: today's worker panicked (bug B16)", flush=True)
        return outcome

    @staticmethod
    def _reference_panicked(run: Run) -> bool:
        return any(
            w.engine.command == REFERENCE
            and "PanicException" in w.stderr.read_text(errors="replace")
            for w in run.workers
        )

    def judge(
        self, spec: Scenario, mode: str, kind: str, reference: Engine, candidate: Engine
    ) -> Verdict:
        """Run the reference, then every side of the candidate, and compare each with it."""
        reason = self.why_not(spec, mode, kind)
        if reason:
            return Verdict(spec.id, mode, kind, "skip", {"skipped": [reason]})
        expected = self.once(spec, mode, kind, [reference])
        seconds = expected.seconds
        if expected.error or expected.violations:
            lines = ([expected.error] if expected.error else []) + expected.violations
            return Verdict(spec.id, mode, kind, "error", {"reference": lines}, seconds)
        problems = {}
        for side, engines in sides(spec, reference, candidate).items():
            actual = self.once(spec, mode, kind, engines)
            seconds += actual.seconds
            found = expected.compare(actual)
            if self.native and not actual.error and candidate in engines:
                found = unapproved(spec, found)
            if found:
                problems[side] = found
        return Verdict(spec.id, mode, kind, "fail" if problems else "pass", problems, seconds)

    def close(self) -> None:
        self.factory.close()
