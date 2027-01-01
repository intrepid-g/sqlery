# Blood prototype (not shipped, not wired to sqlery)

- `db/`: the database layer. One interface (`conn.blood`, `value.blood`, `error.blood`) over PostgreSQL (libpq), SQLite and libSQL (their C libraries, built by `db/native/build.sh` from pinned sources and linked statically).
- `db/zone.blood`: time zones. The program that starts the engine passes the zone, the directories of `zoneinfo.TZPATH`, the `zoneinfo` directory of the `tzdata` package if installed, and with `USE_TZ=False` its own `TZ`. Without data for the zone, `Zone.load` fails.
- `probe/`, `tests/`: a small program that exposes `db` to Python, and the tests that drive it beside psycopg, `sqlite3`, `libsql`, SQLAlchemy and Django.
- `main.blood`: the prototype, on top of `db`.

Build the compiler image from `Dockerfile` as `sqlery-blood`, then `make image`, `make check` and `make test PYTHON=<an environment with sqlery's dev dependencies and libsql 0.1.11>`. The tests start their own PostgreSQL 15 and 18 containers. `db/Dockerfile.manylinux` builds the same on manylinux_2_28.

## The prototype

Claims and completes one kind of job (parallel, no tags, dependencies or ttl; successful) on standalone PostgreSQL. It refuses every other kind. Nothing here may ship before it has 100% parity with the Python worker.

## Like for like

`bench/seq.py` reads the server log and checks that every version sends the same 34 statements per job, in the same order. `bench/fair.py` times them and checks that the stored history row matches. Both checks were repeated after the move to `db/`; the timings below are from before it, with Blood's own `pg` package, and were not repeated.

Claim + complete, 300 no-op jobs x 3 rounds, PostgreSQL 16 in local Docker, median per job:

| Version | Wall | Client CPU |
|---|---|---|
| Today's Python (SQLAlchemy, not prepared) | 51.9 ms | 26.2 ms |
| Bare psycopg, not prepared | 19.8 ms | 4.9 ms |
| Bare psycopg, prepared* | 12.6 ms | 4.7 ms |
| Blood, not prepared | 15.2 ms | 0.9 ms |
| Blood, prepared | 8.2 ms | 0.8 ms |

\* Read-only transactions end with COMMIT here: psycopg drops its prepared statements on every ROLLBACK, which is also why sqlery's are never reused today.

An earlier version of this file claimed 10.7 ms and 7.7 ms, and 130 jobs/s end to end. Those runs sent fewer statements than the real worker and are withdrawn. No end-to-end figure is claimed: the prototype has no heartbeats, timeouts, retries, callbacks, session resets or signals.

`bench/seq.py` says which PostgreSQL container it needs; `PYTHON`, `PGIP`, `PGC`, `SRC` and `IMAGE` change the defaults.
