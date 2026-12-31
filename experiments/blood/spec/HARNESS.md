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
- What user code saw: its events, arguments, callbacks, signals, and that it ran in the process recorded as `child_pid`.
- Exit status, processes left behind, the stderr markers.
- What a scenario notes (must be equal) or checks (must hold for each engine alone): order, overlap, waiting times.

Scenarios with several workers run three times for a candidate: candidate only, candidate first with the reference second, and the reverse.

`ERROR` means the *reference* misbehaved: the run says nothing about the candidate.

## What it deliberately does not compare

- Where the project's frames end, a traceback's engine frames are one mark.
- With several workers, which one ran which job, and how many each, where that is chance.
- Log files. Their wording is part of the contract ("same log and error meaning") and has to be reviewed by hand.
- Statements sent to the database, and speed.
