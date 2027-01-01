#!/bin/bash
# Run the CI test steps on this machine, in Docker, with an own PostgreSQL per part.
#
#   tests/docker.sh                          all parts, Python 3.13, Django 6.1, PostgreSQL 15
#   tests/docker.sh unit postgres            only these parts
#   PYTHON=3.14 DJANGO=6.1 POSTGRES=18 tests/docker.sh
#
# Parts: unit chaos claiming postgres standalone hidden libsql
# "hidden": the PostgreSQL tests that CI skips because they lack the postgres marker (#106).
# SHARDS=3 splits unit, postgres and hidden into three runs each. No run may take longer than
# LIMIT seconds (600). Logs: $LOGS, by default a new folder in the temporary directory.
set -uo pipefail
cd "$(dirname "$0")/.."

export PYTHON=${PYTHON:-3.13} DJANGO=${DJANGO:-6.1} POSTGRES=${POSTGRES:-15}
SHARDS=${SHARDS:-1} LIMIT=${LIMIT:-600}
LOGS=${LOGS:-$(mktemp -d -t sqlery-tests-XXXXXX)}
mkdir -p "$LOGS"
parts=("$@")
[ ${#parts[@]} -gt 0 ] || parts=(unit chaos claiming postgres standalone hidden libsql)
NO_URL='^SKIPPED.*SQLERY_TEST_PG_URL not set'
SKIPS='^SKIPPED.*(SQLERY_TEST_PG_URL not set|requires SQLERY_TEST_PG_URL|PostgreSQL-specific test|[Rr]equires a live PostgreSQL|needs PostgreSQL|is not PostgreSQL in this run)'
SERVER=postgresql://postgres:postgres@localhost:5432
failed=0 project=""

compose() { docker compose -p "$project" -f tests/compose.yml "$@"; }
stop() { [ -z "$project" ] || compose down -v --timeout 2 >/dev/null 2>&1; }
trap stop EXIT
trap 'exit 130' INT TERM

shard() {  # the test files of shard $1 of SHARDS (without chaos when $2 is given), one per line
    # engine_parity is opt-in, but pytest runs an ignored file when it is named.
    find tests -name 'test_*.py' -not -path 'tests/engine_parity/*' \
        ${2:+-not -path 'tests/chaos/*'} | LC_ALL=C sort |
        awk -v n="$SHARDS" -v i="$1" 'NR % n == i - 1'
}

run() {  # run <name> <PostgreSQL: pg (also Django's), own (the tests' own) or -> <docker run options> -- <pytest arguments>
    local name=$1 pg=$2 log="$LOGS/$1.txt" started=$SECONDS code verdict
    shift 2
    local options=()
    while [ "$1" != -- ]; do options+=("$1"); shift; done
    shift
    project="sqlery-tests-$$-$name"
    timeout --kill-after=20 "$LIMIT" docker compose -p "$project" -f tests/compose.yml \
        run --rm -T "${options[@]}" test pytest -rs --tb=short "$@" >"$log" 2>&1 </dev/null
    code=$?
    if [ $code -eq 124 ] || [ $code -eq 137 ]; then
        verdict="FAIL: over $LIMIT s"
    elif [ $code -ne 0 ]; then
        verdict="FAIL ($code)"
    elif [ "$pg" = pg ] && grep -qE "$SKIPS" "$log"; then
        verdict="FAIL: PostgreSQL tests were skipped"
    elif [ "$pg" = own ] && grep -qE "$NO_URL" "$log"; then
        verdict="FAIL: PostgreSQL tests were skipped"
    elif ! grep -qE '[0-9]+ passed' "$log"; then
        verdict="FAIL: nothing ran"
    else
        verdict="ok"
    fi
    [ "$verdict" = ok ] || failed=1
    printf '%-14s %-10s %4ss  %s\n' "$name" "$verdict" $((SECONDS - started)) \
        "$(grep -E '^=+ .*(passed|failed|error)' "$log" | tail -1 | tr -d '=')"
    grep -E '^(FAILED|ERROR) ' "$log" | cut -c1-200
    stop
    project=""
}

with_pg=(-e "SQLERY_TEST_PG_URL=$SERVER/postgres")
django_pg=("${with_pg[@]}" -e "DATABASE_URL=$SERVER/sqlery_test")

echo "Python $PYTHON, Django $DJANGO, PostgreSQL $POSTGRES. Logs: $LOGS"
project="sqlery-tests-$$-build"
compose build --quiet test || exit 1
# The right Python, Django and PostgreSQL, before any part runs for minutes.
compose run --rm -T -e EXPECT_DOCKER=1 -e "EXPECT_PYTHON=$PYTHON" -e "EXPECT_DJANGO=$DJANGO" \
    -e "EXPECT_POSTGRES=$POSTGRES" "${with_pg[@]}" test python tests/preflight.py </dev/null || exit 1
stop
project=""

for part in "${parts[@]}"; do
    case $part in
    unit)
        for i in $(seq "$SHARDS"); do
            run "unit-$i" - -- $(shard "$i" no-chaos) -m "not postgres"
        done ;;
    chaos) run chaos - -- tests/chaos/ --timeout=60 -m "not postgres" ;;
    claiming)
        run claiming pg "${django_pg[@]}" -- \
            tests/test_atomic_claiming.py tests/test_atomic_scheduler.py --timeout=30 ;;
    postgres)
        for i in $(seq "$SHARDS"); do
            run "postgres-$i" pg "${django_pg[@]}" -- $(shard "$i") -m postgres --timeout=90
        done ;;
    standalone)
        run standalone pg "${django_pg[@]}" -e SQLERY_FORCE_STANDALONE=1 -- \
            -m "postgres and standalone_pg" --timeout=90 tests/test_parity_scheduler.py \
            tests/test_core_standalone.py tests/chaos/test_lease_zombie.py ;;
    hidden)
        for i in $(seq "$SHARDS"); do
            # Chosen by what the file needs, not by test names: a name need not say "pg".
            run "hidden-$i" own "${with_pg[@]}" -- \
                $(grep -lE "SQLERY_TEST_PG_URL|postgres" $(shard "$i" no-chaos)) \
                -m "not postgres" --timeout=180
        done
        # These look at Django's own database, which has to be PostgreSQL for them. "own", because
        # their SQLite cells rightly skip with "needs PostgreSQL".
        run hidden-django own "${django_pg[@]}" -- tests/test_claim_blocked_scan.py \
            tests/test_locked_queue_scan_66.py tests/test_version_locking.py \
            tests/test_worker_conn_reuse_169.py tests/unit/test_django_backend.py --timeout=180 ;;
    libsql) run libsql - -- tests/test_libsql_backend.py --timeout=120 ;;
    *) echo "Unknown part: $part"; failed=1 ;;
    esac
done
exit $failed
