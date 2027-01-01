"""A Python process that adds 1 to the shared counter: writer.py MODULE FILE NAME TIMES. Prints how often it found the file busy."""

import importlib
import sys
import time
from datetime import datetime, timezone

module, path, who, times = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
db = importlib.import_module(module)
c = db.connect(path, timeout=float(sys.argv[5]) if len(sys.argv) > 5 else 5.0, isolation_level=None)
c.execute("PRAGMA journal_mode=WAL").fetchall()
busy = 0
while times:
    try:
        c.execute("BEGIN IMMEDIATE")
        n = c.execute("SELECT n FROM counter").fetchone()[0] + 1
        c.execute("UPDATE counter SET n = ?", (n,))
        c.execute("INSERT INTO log (who, n, at) VALUES (?, ?, ?)", (who, n, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")))
        c.execute("COMMIT")
        times -= 1
        time.sleep(0.0002)  # so that the other processes get their turn
    except (ValueError, getattr(db, "OperationalError", ValueError)) as e:
        if "locked" not in str(e):
            raise
        busy += 1
        try:
            c.execute("ROLLBACK")
        except (ValueError, getattr(db, "OperationalError", ValueError)):
            pass
c.close()
print(busy)
