"""Standalone configuration of the engine parity harness.

A standalone project configures sqlery in Python (``initialize`` / ``set_config``). Most worker
settings have no environment variable, so this module is the equivalent of the user's own
start-up code: it applies the scenario's JSON config on top of sqlery's defaults.
"""

import json
import os


def configure() -> None:
    from sqlery.compat import set_config

    with open(os.environ["PARITY_CONFIG"]) as f:
        for key, value in json.load(f).items():
            set_config(key, value)
