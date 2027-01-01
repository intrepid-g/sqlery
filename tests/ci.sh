#!/bin/bash
# The test steps of CI (.github/workflows/test-cell.yml), the same on any machine.
#
#   tests/ci.sh check            is this the expected environment? (tests/preflight.py)
#   tests/ci.sh list STEP...     every test the steps will run, in order: failed last time first
#   tests/ci.sh run STEP...      run them
#
# Steps: unit native chaos claiming postgres standalone
# Each step remembers its failures in .pytest_cache/<step>: a test can fail on one database only.
set -euo pipefail
cd "$(dirname "$0")/.."

PG_SERVER=${PG_SERVER:-postgresql://postgres:postgres@localhost:5432}
SKIPS='^SKIPPED.*(SQLERY_TEST_PG_URL not set|requires SQLERY_TEST_PG_URL|needs PostgreSQL|is not PostgreSQL in this run)'
export PYTHONPATH=.

with_pg=(SQLERY_TEST_PG_URL="$PG_SERVER/postgres" DATABASE_URL="$PG_SERVER/sqlery_test")
without_pg=(-u SQLERY_TEST_PG_URL -u DATABASE_URL)

select_step() {  # sets: selected (pytest arguments), limits (arguments of a real run only), vars, pg
    pg=no vars=("${without_pg[@]}") limits=()
    case $1 in
    unit)
        selected=(tests/ --ignore=tests/chaos/ --ignore=tests/native/ -m "not postgres")
        # Coverage in the same run: a second run only for it doubled the time.
        limits=(--timeout=120 --cov=src/sqlery --cov-report=term-missing --cov-report=html
                --cov-fail-under=13) ;;
    native) selected=(tests/native/ -m "not postgres") limits=(--timeout=120) ;;
    chaos) selected=(tests/chaos/ -m "not postgres") limits=(--timeout=60) ;;
    claiming)
        pg=yes vars=("${with_pg[@]}") limits=(--timeout=30)
        selected=(tests/test_atomic_claiming.py tests/test_atomic_scheduler.py) ;;
    postgres) pg=yes vars=("${with_pg[@]}") selected=(tests/ -m postgres) limits=(--timeout=90) ;;
    standalone)
        # Only the standalone cells: the Django ones have no database under the forced mode.
        pg=yes vars=("${with_pg[@]}" SQLERY_FORCE_STANDALONE=1) limits=(--timeout=90)
        selected=(tests/test_parity_scheduler.py tests/test_core_standalone.py
                  tests/chaos/test_lease_zombie.py -m "postgres and standalone_pg") ;;
    *) echo "Unknown step: $1" >&2; exit 2 ;;
    esac
    selected+=(--ff -o "cache_dir=.pytest_cache/$1")
}

check() { env SQLERY_TEST_PG_URL="$PG_SERVER/postgres" python tests/preflight.py; }

list() {
    echo "== $1"
    # Exit code 5 (nothing collected) fails here, before anything runs.
    env "${vars[@]}" python -m pytest "${selected[@]}" --co -q
}

run() {
    local out
    out=$(mktemp)
    # A few failures are enough to see what is wrong; more only cost time.
    env "${vars[@]}" python -m pytest "${selected[@]}" "${limits[@]}" -v -rs --tb=short \
        --maxfail=5 --durations=10 | tee "$out"
    # A PostgreSQL test that skipped for a missing or wrong database is a silent hole (#37).
    if [ "$pg" = yes ] && grep -E "$SKIPS" "$out"; then
        echo "FAIL: PostgreSQL tests were skipped"
        exit 1
    fi
}

action=${1:-}
shift || true
case $action in
check) check ;;
list | run) for step in "$@"; do select_step "$step"; "$action" "$step"; done ;;
*) sed -n '2,10p' "$0"; exit 2 ;;
esac
