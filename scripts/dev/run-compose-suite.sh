#!/usr/bin/env bash
# run-compose-suite.sh -- run a Compose-marked pytest suite and refuse to
# report success if it executed zero tests (#209, second half of the fix).
#
# scripts/dev/require-stack.sh (wired as a Makefile prerequisite ahead of
# this script) closes the common case: no stack up at all. This script is
# the defense-in-depth layer for every OTHER way a compose suite can end up
# executing nothing while still exiting 0 -- a stack that is up but missing
# one dependency doctor.sh doesn't probe, a marker expression that
# (accidentally) selects no tests for this service, a fixture that skips for
# a reason unrelated to reachability -- pytest's own exit code cannot tell
# "24 skipped" apart from "24 passed" (both are 0), so run-suite.sh
# asserts it from pytest's own JUnit report instead of trusting $?.
#
# Every caller MUST pass the FULL marker expression, including `compose`
# itself: a bare `pytest -m benchmark` (no `compose`) does not add to a
# service's `addopts` default (`-m 'not compose'`) -- a command-line `-m`
# REPLACES it -- so `-m benchmark` alone selects exactly the compose-marked
# benchmark tests the default was excluding, defeating the safety default
# instead of respecting it. Pass "compose and benchmark", not "benchmark".
#
# Usage: run-compose-suite.sh <service-dir> <marker-expression> <label>
#   service-dir        e.g. services/inh-public-api-svc
#   marker-expression  passed verbatim to `pytest -m`, e.g. "compose",
#                       "compose and benchmark", "compose and retrieval_eval"
#   label               short identifier used in the failure message and the
#                       scratch report filename (e.g. "test-integration")
set -uo pipefail

if [ "$#" -ne 3 ]; then
  echo "usage: $0 <service-dir> <marker-expression> <label>" >&2
  exit 2
fi

SERVICE_DIR=$1
MARKER_EXPR=$2
LABEL=$3

# The counting and the refusal to pass on zero executed tests live in
# run-suite.sh, shared with the offline release suites (#375).
exec bash "$(dirname "${BASH_SOURCE[0]}")/run-suite.sh" \
  "$SERVICE_DIR" "$LABEL" 1 uv run pytest -m "$MARKER_EXPR"
