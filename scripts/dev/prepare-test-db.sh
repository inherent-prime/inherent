#!/usr/bin/env bash
# require-test-db.sh -- fail unless the PostgreSQL the test suites use answers
# and has the migrations applied (#375).
#
# The ingestion suite skips every database test when PostgreSQL is missing and
# pytest still exits 0, so `make release-check` used to pass with hundreds of
# tests skipped. PostgreSQL is the only datastore the offline suites need, so
# this is lighter than require-stack.sh, which wants the whole Compose stack.
#
# The migration check matters because the test fixtures create most tables
# themselves; the tables and constraints that only migrations create would
# otherwise surface as confusing failures halfway through the run.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# Prints the reason on stderr; never the URL, which carries a password.
if ( cd "$REPO_ROOT/services/inh-ingestion-svc" && uv run python - <<'PY'
import os
import sys

import psycopg2

url = os.environ.get("TEST_DATABASE_URL")
if not url:
    sys.exit("TEST_DATABASE_URL is not set")
try:
    with psycopg2.connect(url, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.eval_query_events') IS NOT NULL")
        migrated = cur.fetchone()[0]
except psycopg2.Error as exc:
    sys.exit(f"PostgreSQL is not reachable: {exc}")
if not migrated:
    sys.exit("PostgreSQL answers, but the migrations are not applied")
PY
); then
  exit 0
fi

cat >&2 <<'MSG'

release-check needs a migrated PostgreSQL. Without one, a third of the ingestion
suite skips and the gate proves nothing.

Start the one from Compose (used by default, localhost:15432):
  docker compose up -d postgres postgres-init
or point TEST_DATABASE_URL at another database with
services/inh-ingestion-svc/scripts/migrations/*.sql applied in order.
MSG
exit 1
