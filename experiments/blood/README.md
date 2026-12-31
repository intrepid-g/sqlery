# Blood prototype (not shipped, not wired to sqlery)

Blood 0.0.28 claims and completes standalone PostgreSQL jobs with the SQL the Python worker sends, and pipes each job to a warm Python worker.

No-op parallel jobs, PostgreSQL 16 in local Docker, 8 cores, 3 rounds, medians.

| Per job (claim + complete, 300 jobs) | Wall | Client CPU |
|---|---|---|
| Today's Python (SQLAlchemy) | 49.6 ms | 25.1 ms |
| Bare psycopg, same SQL, prepared | 10.7 ms | 3.0 ms |
| Blood | 7.7 ms | 0.5 ms |

| Jobs per second, end to end | 1 worker | 4 workers |
|---|---|---|
| Today's worker | 16.3 | 65.6 |
| Blood + warm Python worker | 130.4 | 439.9 |

The end-to-end comparison flatters Blood: it does not do heartbeats, worker rows, timeouts, retries, callbacks, session resets or signals. It refuses jobs with `allow_parallel=False` (the `enqueue()` default), tags, dependencies or a ttl, and has no TLS.

Checked: 400 jobs shared by three Blood workers and one Python worker each ran once.

The bench scripts carry paths from the machine they ran on (`drive.py`, `cmp.py`, `e2e.py`); adjust them before a rerun.
