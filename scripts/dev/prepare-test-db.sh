#!/usr/bin/env bash
# prepare-test-db.sh -- (re)create the throwaway database the test suites use
# and apply every migration to it (#375).
#
# Why a separate database: the ingestion tests delete rows (test_* workspaces,
# their API keys and audit records), so they must never run against the
# `knowledge_base` that `make dev` keeps. Only a database named inherent_test is
# ever dropped or created here; any other name is refused.
#
# Why from scratch: a database left from an older checkout can miss newer
# migrations. Without PostgreSQL the ingestion suite skips hundreds of tests
# while pytest still exits 0, so this fails instead.
#
# Env: TEST_DATABASE_URL (the Makefile sets it), ending in /inherent_test
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# An exported MIGRATIONS_DIR could name an outdated or partial set.
unset MIGRATIONS_DIR

# Prints the reason on stderr; never the URL, which carries a password.
if ( cd "$REPO_ROOT/services/inh-ingestion-svc" && uv run python - <<'PY'
import logging
import os
import sys
from types import SimpleNamespace

import psycopg2
import structlog
from psycopg2.extensions import make_dsn, parse_dsn

from src.services.migrations import run_migrations

NAME = "inherent_test"

structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
url = os.environ.get("TEST_DATABASE_URL", "")
try:
    if parse_dsn(url).get("dbname") != NAME:
        sys.exit(f"refusing: TEST_DATABASE_URL must name the throwaway database {NAME}")
    conn = psycopg2.connect(make_dsn(url, dbname="postgres"), connect_timeout=5)
    conn.autocommit = True  # CREATE/DROP DATABASE cannot run in a transaction
    with conn.cursor() as cur:
        # No FORCE: if another test run is using it, fail rather than break that run.
        cur.execute(f"DROP DATABASE IF EXISTS {NAME}")
        cur.execute(f"CREATE DATABASE {NAME}")
    conn.close()
except psycopg2.Error as exc:
    sys.exit(f"cannot create the test database: {exc}")
run_migrations(SimpleNamespace(database_url=url))
PY
); then
  exit 0
fi

cat >&2 <<'MSG'

The full test run needs PostgreSQL. Start the one from Compose (used by default,
localhost:15432):
  docker compose up -d --wait postgres
or name another server: make <target> TEST_DB_SERVER=postgresql://user:pass@host:port
Tests use their own database there, inherent_test, which is recreated each time.
MSG
exit 1
