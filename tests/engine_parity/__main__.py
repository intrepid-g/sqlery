"""Command line of the parity harness: ``python -m tests.engine_parity --help``."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .runner import REFERENCE, SCENARIOS, Engine
from .suite import KINDS, MODES, Suite, Verdict, cells


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.engine_parity", description=__doc__)
    parser.add_argument("action", choices=("run", "list", "mutants"), nargs="?", default="run")
    parser.add_argument("--candidate", help="worker command under test (default: the reference)")
    parser.add_argument(
        "--native", action="store_true",
        help="the candidate is the native engine: expect the differences of approved.py",
    )  # fmt: skip
    parser.add_argument("--modes", default=",".join(MODES))
    parser.add_argument("--dbs", default=",".join(KINDS))
    parser.add_argument("-k", default="", help="regular expression on scenario[mode-db]")
    parser.add_argument("--slow", action="store_true", help="include scenarios of a minute or more")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("-j", type=int, default=3, help="scenarios at the same time")
    parser.add_argument("--keep", action="store_true", help="keep the working directories")
    parser.add_argument("--json", type=Path, help="write the verdicts to this file")
    parser.add_argument("--lines", type=int, default=12, help="differences shown per failure")
    parser.add_argument("--pg-url", default=os.environ.get("SQLERY_PARITY_PG_URL"))
    parser.add_argument("--pg-restart", default=os.environ.get("SQLERY_PARITY_PG_RESTART"))
    args = parser.parse_args()

    if args.action == "list":
        for spec in SCENARIOS.values():
            print(f"{spec.id:40} {' '.join(spec.covers)}")
        return 0

    root = Path(tempfile.mkdtemp(prefix="engine-parity-"))
    suite = Suite(root, args.pg_url, args.pg_restart, args.keep, args.native)
    reference = Engine("reference", REFERENCE)
    try:
        if args.action == "mutants":
            from .mutants import hunt

            return hunt(suite, reference, args)
        command = shlex.split(args.candidate) if args.candidate else REFERENCE
        return report(run(suite, reference, Engine("candidate", command), args), args)
    finally:
        suite.close()
        if not args.keep and not suite.failed:
            shutil.rmtree(root, ignore_errors=True)
        else:
            print(f"kept: {root}")


def run(suite: Suite, reference: Engine, candidate: Engine, args) -> list[Verdict]:
    chosen = [
        cell for cell in cells(args.modes.split(","), args.dbs.split(","))
        if re.search(args.k, f"{cell[0].id}[{cell[1]}-{cell[2]}]") and (args.slow or not cell[0].slow)
    ] * args.repeat  # fmt: skip
    verdicts: list[Verdict] = []

    def one(cell):
        verdict = suite.judge(*cell, reference, candidate)
        verdicts.append(verdict)
        print(f"{verdict.status.upper():5} {verdict.name} ({verdict.seconds:.1f}s)", flush=True)
        if verdict.status in ("fail", "error"):
            for side, lines in verdict.detail.items():
                print(f"      {side}:")
                for line in lines[: args.lines]:
                    print("        " + line.replace("\n", "\n        "))
                if len(lines) > args.lines:
                    print(f"        ... and {len(lines) - args.lines} more")
            sys.stdout.flush()

    with ThreadPoolExecutor(args.j) as pool:
        list(pool.map(one, [c for c in chosen if not c[0].exclusive]))
    for cell in chosen:
        if cell[0].exclusive:
            one(cell)
    return verdicts


def report(verdicts: list[Verdict], args) -> int:
    count = {s: sum(v.status == s for v in verdicts) for s in ("pass", "fail", "error", "skip")}
    if args.json:
        args.json.write_text(json.dumps([vars(v) for v in verdicts], indent=1))
    print(f"{time.strftime('%H:%M:%S')} " + ", ".join(f"{n} {s}" for s, n in count.items()))
    # a skipped cell is not parity, and neither is an empty selection
    return 0 if count["pass"] and not count["fail"] and not count["error"] else 1


if __name__ == "__main__":
    sys.exit(main())
