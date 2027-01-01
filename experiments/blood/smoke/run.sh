#!/bin/bash
# Installs the wheel in /dist and runs 21 jobs on the Blood engine: 20 succeed, one fails on purpose.
set -euo pipefail
pip install -q --root-user-action=ignore "$(ls /dist/*.whl)[standalone]"
cp /t/tasks.py /tmp/ && cd /tmp
export SQLERY_DATABASE_URL=sqlite:////tmp/q.db SQLERY_WORKER_ENGINE=native PYTHONPATH=/tmp
python - <<'P'
import os
from sqlery.compat import initialize
initialize(database_url=os.environ["SQLERY_DATABASE_URL"])
from tasks import add, bad
for i in range(20):
    add.enqueue(i, 1)
bad.enqueue()
P
# --strict: no fallback to the Python engine.
timeout -s TERM 20 python -m sqlery.native --strict || true
python - <<'P'
import sqlite3
found = dict(sqlite3.connect("/tmp/q.db").execute("select status, count(*) from sqlery_job_history group by 1"))
print(found)
assert found == {"success": 20, "failed": 1}
P
