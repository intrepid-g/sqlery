"""The native engine as a candidate of the parity harness, never falling back to Python.

SQLERY_ENGINE_BINARY=<binary or tests/native/stand_in_engine> python tests/native/candidate.py
"""

import os
import runpy
import sys

if __name__ == "__main__":
    sys.argv = ["sqlery.native", "--strict"]
    if "DJANGO_SETTINGS_MODULE" not in os.environ:
        sys.argv += ["--bootstrap", "parity_standalone:configure"]
    runpy.run_module("sqlery.native", run_name="__main__")
