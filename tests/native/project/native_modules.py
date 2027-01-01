"""The modules of sqlery beside a worker: those it has loaded, and those that the reproduced
modules import anywhere, also inside their functions. Prints both lists as JSON."""

import dis
import importlib
import json
import sys
from pathlib import Path

from sqlery.core import worker_runner

worker_runner.setup_project()

from sqlery.compat import is_django_mode  # noqa: E402
from sqlery.native import child, host, originals, refusals  # noqa: E402, F401


def is_module(name: str) -> bool:
    path = Path(originals.PACKAGE).parent.joinpath(*name.split("."))
    return path.with_suffix(".py").exists() or (path / "__init__.py").exists()


def imported(name: str) -> set[str]:
    module = importlib.import_module(name)
    package = name if hasattr(module, "__path__") else name.rpartition(".")[0]
    out = set()
    for code in originals._codes(originals.definition(name).code):
        consts: list = []
        for op in dis.get_instructions(code):
            if op.opname in ("LOAD_CONST", "LOAD_SMALL_INT"):
                consts.append(op.argval)
            elif op.opname == "IMPORT_NAME":
                origin = originals._absolute(op.argval, consts[-2], package)
                if origin.partition(".")[0] == "sqlery":
                    out |= {origin, *(f"{origin}.{attribute}" for attribute in consts[-1] or ())}
    return {name for name in out if is_module(name)}


refusals.first(["default"])
loaded = [name for name in sys.modules if name.partition(".")[0] == "sqlery"]
later: set[str] = set()
for name in originals.REPRODUCED["django" if is_django_mode() else "standalone"]:
    later |= imported(name)
print("=>" + json.dumps([loaded, sorted(later)]))
