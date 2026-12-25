#!/usr/bin/env bash
# run-suite.sh -- run one pytest suite and refuse to call it a pass unless it
# really executed (#209, #375).
#
# pytest exits 0 for "380 passed" and for "380 skipped" alike, so $? is not
# evidence that anything ran. This reads pytest's own JUnit report and fails
# when fewer than <min-executed> tests executed, or when more than
# SUITE_MAX_SKIP_PCT percent of the selected tests skipped.
#
# Usage: run-suite.sh <dir> <label> <min-executed> <pytest command...>
#   dir           where to run the command, e.g. services/inh-public-api-svc
#   label         short name for messages, e.g. "test-integration"
#   min-executed  floor on tests that ran (not skipped); at least 1
#   command       e.g. uv run pytest -m contract   (--junitxml is appended)
# Env: SUITE_MAX_SKIP_PCT (default 100 = only the floor applies)
set -uo pipefail

if [ "$#" -lt 4 ] || ! [[ "$3" =~ ^[1-9][0-9]*$ ]]; then
  echo "usage: $0 <dir> <label> <min-executed >= 1> <pytest command...>" >&2
  exit 2
fi

SUITE_DIR=$1
LABEL=$2
MIN_EXECUTED=$3
shift 3
MAX_SKIP_PCT="${SUITE_MAX_SKIP_PCT:-100}"
if ! [[ "$MAX_SKIP_PCT" =~ ^[0-9]+$ ]]; then
  echo "SUITE_MAX_SKIP_PCT must be a whole number, got '$MAX_SKIP_PCT'" >&2
  exit 2
fi

RED='\033[0;31m'
BOLD='\033[1m'
RESET='\033[0m'

REPORT="$(mktemp -t "${LABEL}-junit-XXXXXX.xml")"
trap 'rm -f "$REPORT"' EXIT

( cd "$SUITE_DIR" && "$@" --junitxml="$REPORT" )
pytest_exit=$?

# Sum an attribute over EVERY <testsuite> element: a report can carry more
# than one, and reading only the first under-counts. Plain text tools because
# this must run without any service's virtualenv. The trailing space in
# `<testsuite ` keeps the outer `<testsuites>` wrapper out.
sum_attr() {
  grep -o '<testsuite [^>]*' "$REPORT" | awk -F'"' -v attr="$1=" \
    '{for (i = 1; i < NF; i++) if ($i ~ "(^| )" attr "$") sum += $(i + 1)} END {print sum + 0}'
}
tests=$(sum_attr tests)
skipped=$(sum_attr skipped)
executed=$((tests - skipped))

if [ "$executed" -lt "$MIN_EXECUTED" ]; then
  printf "\n${RED}${BOLD}[%s] collected %s test(s), %s skipped, %s EXECUTED (need at least %s).${RESET}\n" \
    "$LABEL" "$tests" "$skipped" "$executed" "$MIN_EXECUTED"
  printf "This is not a pass, whatever pytest's exit code says (it was %s).\n" "$pytest_exit"
  printf "Run the suite with -rs to see why tests skipped or were not selected.\n\n"
  exit 1
fi

if [ $((skipped * 100)) -gt $((tests * MAX_SKIP_PCT)) ]; then
  printf "\n${RED}${BOLD}[%s] SKIPPED TOO MANY: %s of %s tests (limit %s%%).${RESET}\n" \
    "$LABEL" "$skipped" "$tests" "$MAX_SKIP_PCT"
  printf "Usually a missing datastore or optional extra. Run the suite with -rs for the reasons.\n\n"
  exit 1
fi

printf "[%s] %s ran, %s skipped\n" "$LABEL" "$executed" "$skipped"
exit "$pytest_exit"
