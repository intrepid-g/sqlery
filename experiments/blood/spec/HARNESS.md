# The parity harness

`tests/engine_parity/` runs a worker as a separate process, against a real database, and compares everything it leaves behind with what today's Python worker leaves behind.

## Run it

```bash
export SQLERY_PARITY_PG_URL=postgresql://postgres@127.0.0.1:5432/postgres   # may create databases
export SQLERY_PARITY_PG_RESTART='docker restart -t 5 my_pg'                 # only for database_restart

python -m tests.engine_parity run --candidate '/path/to/worker --flags'     # the candidate
python -m tests.engine_parity run                                           # today against today
python -m tests.engine_parity run -k '^crash_' --modes django --dbs pg
python -m tests.engine_parity mutants                                       # can it fail?
python -m tests.engine_parity list                                          # scenario -> inventory ids
```

`--slow` adds the scenario that takes over a minute, `--repeat N` repeats, `-j N` runs N at a time, `--keep` keeps the working directories (logs, events, configuration), `--json FILE` writes the verdicts. Without a PostgreSQL URL those cells are **skipped and reported as skipped**; a skip is not parity.

`--native` says that the candidate is the native engine. It then expects the differences that the owner has approved, listed line by line in `approved.py`; anything more, less or different still fails.

`python -m tests.engine_parity.soak --candidate '<command>' --mode django --db pg --seconds 180` works for minutes under random kills and looks for lost or repeated jobs and for leaks.

With pytest, only on request: `SQLERY_ENGINE_PARITY=1 pytest tests/engine_parity`. The variables `SQLERY_PARITY_CANDIDATE` and `SQLERY_PARITY_SLOW=1` apply. A plain `pytest` does not collect it.

## What a candidate gets

A command line and an environment, nothing else:

| Variable | Meaning |
|---|---|
| `DJANGO_SETTINGS_MODULE=parity_settings` | Django mode; `DATABASES` and `DJANGO_SQL_JOBS` come from it |
| `SQLERY_DATABASE_URL` | standalone mode |
| `SQLERY_WORKER_QUEUES` | JSON list of queues |
| `PARITY_CONFIG` | file with the settings of the scenario. In standalone mode `project/parity_standalone.py` applies them with `set_config`, as a project's own start-up code would; a candidate has to run that too |
| `NODE_ID`, `PYTHONPATH`, `PARITY_*` | node name, the user's project, files of the harness |

It must register a worker row with the PID of the started process, stop on SIGTERM and SIGINT, and write the stderr markers.

## What is compared

- **Every row of every `sqlery_` table.** `rules.py` has an explicit rule for each column; an unknown table or column is an error. Ids become labels (`A`, its retry `A>r1`), times are checked to be inside the run and in order, durations and delays have tolerances, tokens must be fresh.
- What user code saw: its events, arguments, callbacks, signals, and the role of the process it ran in: the one recorded as `child_pid`; the one that **forks the children**, which must be the worker itself or a process the worker started; the worker, if that is another one; or none of these. Today's worker forks its children itself, the native engine has a host for it, so the role is compared and not the PID.
- Exit status, processes left behind, the stderr markers.
- What a scenario notes (must be equal) or checks (must hold for each engine alone): order, overlap, waiting times.

Scenarios with several workers run three times for a candidate: candidate only, candidate first with the reference second, and the reverse.

A failing cell prints when each job was made, due, run and finished, for both engines, and keeps its directories: `rows.json` (every final row as it is), events and logs. `database_restart` compares durations without the time the server was away, and by itself, within 2 s, the time from the end of the body to the stored outcome: a wait of the engine shows there. The mutant `slow_after_restart` waits 3 s.

`ERROR` means the *reference* misbehaved: the run says nothing about the candidate.

Scenarios for what 0.37.0 fixed or what the native engine first had wrong:

| Scenario | What it holds |
|---|---|
| `claim_order_of_due_jobs` | among jobs that are due it is priority, then age, and not who was due first |
| `child_exits_zero` | a child that ends with status 0 before it reported its job has crashed (#78) |
| `tag_limit_race` | workers that claim at the same moment on SQLite keep to a tag's limit (#90) |
| `naive_times`, `naive_times_sweep` | `USE_TZ=False`: claims, delays, ttl, cron and the sweep for dead workers (#88) |
| `outcome_refused_by_server` | the server refuses an outcome: the error has the driver's whole text, with SQLAlchemy's statement and values. Only times, ids, PIDs and durations in those values are blanked |
| `callback_does_not_wait_for_the_parent` | the parent's beat and lease renewal wait for the database just after an outcome is stored: the child goes on with its callback meanwhile |
| `expired_webhook_of_failed_claim` | a job expires in a claim that then fails: every webhook post, and what the failed claim left behind |
| `sweep_after_claim` | a job just claimed, whose worker's row still names the job before, survives the worker's sweep and the daemon's (#102). The mutant `fails_jobs_just_claimed` has the old rule |

## What it deliberately does not compare

- Where the project's frames end, a traceback's engine frames are one mark.
- With several workers, which one ran which job, and how many each, where that is chance.
- The order of *texts* among the failed dependencies of a job: they come out of a Python set, whose order differs in every process.
- Log files. Their wording is part of the contract ("same log and error meaning") and has to be reviewed by hand.
- Statements sent to the database, and speed.

## What it does not cover yet

Inventory ids without a scenario:

| Id | Why |
|---|---|
| START-8 | log files are not compared; `tests/native/test_forked_host.py` and `test_host.py` check the file, its records and its level |
| CONF-5 | the pragmas are only felt indirectly, in the SQLite lock scenarios; `tests/native/test_forked_host.py` reads them in a job (Django) |
| LOOP-2, LOOP-5 | a failing step in the shared transaction, and an unexpected error in the loop, cannot be provoked one by one from outside; `file_lock_outlasts_busy_timeout` hits the first in passing |
| LOOP-3 | `max_jobs` has no command-line form |
| CLAIM-9 | the worker always registers itself first |
| CLAIM-10 | internal order of the checks; only its results are compared |
| POOL-6 | a job object that cannot be pickled does not come out of the database |
| DAEMON-1..5 | another program; needs scenarios of its own once a native daemon is planned |

Covered behavior with a hole in it:

- **Connection options.** The contract asks for every DSN libpq accepts. The harness uses one: host, port and user. Sockets, `service`, `sslmode`, several hosts, IPv6, passwords and PgBouncer are untested.
- **Standalone on libSQL** does not exist. Since B16 is fixed (#82), `crowd` runs on libSQL too, and a worker that panics is a failure like any other.
- **Kill points.** Four stages after the claim (import, body, commit, callback), one inside it, and the gap between "failed" and "retry created". On SQLite and libSQL the kill during the commit is timed, not observed.
- **Settings.** Those a scenario needs. `KEEP_PG_CONNECTION_ACROSS_FORK` (its refusal is in `tests/native/test_launch.py`), `WORKER_DB_REUSE_MAX`, `LOG_TASK_ARGUMENTS`, the retry settings of DBCON-5 and the SQLAlchemy pool sizes are never changed from their defaults.
- **Webhooks**: only refused addresses; a delivered one needs a public address. `tests/native/test_forked_host.py` delivers one with the address check patched.
- **Default partition and retention**: creating partitions is covered, dropping them is not.

## Can it fail?

`mutants` runs today's worker with one behavior broken (`project/parity_mutant.py`) and demands that the scenarios named in `mutants.py` notice. A mutant that passes is reported as `ESCAPED`.

## Results so far

Reference against reference, all 431 cells with `--slow`, `-j 8`, load average 9 to 14, about 28 minutes each:

| Run | Pass | Fail | Note |
|---|---|---|---|
| 1 | 429 | 2 | `lease_takeover`, `database_file_locked`: races of the harness, fixed |
| 2 | 431 | 0 | |
| 3 | 429 | 2 | `remote_worker_lost` (tolerance 3 s, now 6 s), `unstorable_results` (order of two independent jobs), fixed |
| 4 | 431 | 0 | the committed scenarios |

So the final scenarios have one full run behind them; a rare failure under load is still possible. Rerun a lone failure with `--repeat` before blaming a candidate.

With `--native` a mutant counts as caught only by a difference that `approved.py` does not allow. Four mutants undo one fix each: `exit_zero_is_success`, `counts_tags_once`, `shortens_database_errors` and `keeps_failed_claim`.

Two mutants import a task module in the wrong process (`reads_policy_in_helper`, `imports_before_fork`).

Broken workers, before these two were added: 36 mutants, 173 cells, all caught on the committed scenarios.
