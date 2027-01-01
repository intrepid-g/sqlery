"""Opt-in: without SQLERY_ENGINE_PARITY=1 pytest does not even import the harness."""

import os

if os.environ.get("SQLERY_ENGINE_PARITY") != "1":
    collect_ignore_glob = ["*"]
