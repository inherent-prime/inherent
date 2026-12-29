"""The least-privilege role in scripts/postgres/create_app_role.sql (#335).

Runs the real script against real PostgreSQL inside one transaction that is
rolled back, so the role never outlives the test and an existing one is never
changed.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from psycopg2.errors import RaiseException
from sqlalchemy import Connection, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from src.services.database import DatabaseService

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "postgres" / "create_app_role.sql"


def _run_script(conn: Connection) -> None:
    # Raw cursor, like psql: the script's '%I' is not a bind parameter.
    with conn.connection.cursor() as cursor:
        cursor.execute(SCRIPT.read_text())


@pytest.fixture
def app_role(db_service: DatabaseService) -> Generator[Connection, None, None]:
    """A connection acting as inherent_app; db_service sessions use it too."""
    assert db_service.engine is not None
    with db_service.engine.connect() as conn:
        # The tracking table exists only where a migration runner created it.
        conn.execute(
            text("CREATE TABLE IF NOT EXISTS _migrations (id SERIAL PRIMARY KEY, filename TEXT)")
        )
        _run_script(conn)
        _run_script(conn)  # running it again must be safe
        # A table from a later migration, which the script has not seen.
        conn.execute(text("CREATE TABLE test_later_migration (id SERIAL PRIMARY KEY)"))
        conn.execute(
            text(
                """
                INSERT INTO api_keys (key_id, key_hash, key_prefix, user_id,
                                      workspace_id, name, status, permissions)
                VALUES ('test_role_key', 'test_role_hash', 'testrole', 'test_user',
                        'test_role_ws', 'k', 'active', '["read"]')
                """
            )
        )
        conn.execute(text("SET LOCAL ROLE inherent_app"))
        own_sessions = db_service.SessionLocal
        db_service.SessionLocal = sessionmaker(
            bind=conn, join_transaction_mode="create_savepoint", autoflush=False
        )
        yield conn
        db_service.SessionLocal = own_sessions
        conn.rollback()


def _denied(conn: Connection, sql: str) -> bool:
    savepoint = conn.begin_nested()
    try:
        conn.execute(text(sql))
    except ProgrammingError as exc:
        savepoint.rollback()
        return "permission denied" in str(exc) or "must be owner" in str(exc)
    savepoint.rollback()
    return False


@pytest.mark.asyncio
async def test_services_can_do_their_runtime_work(
    db_service: DatabaseService, app_role: Connection
) -> None:
    workspace_id = "test_role_ws"
    tenant_id = await db_service.upsert_tenant("test_role_user")
    assert tenant_id
    await db_service.set_workspace_purge_status(workspace_id, "purging")
    await db_service.delete_workspace_side_tables(workspace_id)
    # Purge revokes keys; public-api stamps last_used_at on every request.
    assert await db_service.revoke_workspace_api_keys(workspace_id) == 1
    app_role.execute(
        text("UPDATE api_keys SET last_used_at = NOW() WHERE key_hash = 'test_role_hash'")
    )


def test_revoking_a_key_is_one_way(app_role: Connection) -> None:
    update = "UPDATE api_keys SET status = '{}' WHERE key_hash = 'test_role_hash'"
    app_role.execute(text(update.format("revoked")))

    assert _denied(app_role, update.format("active"))
    assert _denied(app_role, update.format("expired"))

    # Not even with ordinary triggers switched off for the session.
    app_role.execute(text("RESET ROLE"))
    app_role.execute(text("SET LOCAL session_replication_role = 'replica'"))
    app_role.execute(text("SET LOCAL ROLE inherent_app"))
    assert _denied(app_role, update.format("active"))

    # The admin still can.
    app_role.execute(text("RESET ROLE"))
    assert app_role.execute(text(update.format("active"))).rowcount == 1


@pytest.fixture
def admin(db_service: DatabaseService) -> Generator[Connection, None, None]:
    assert db_service.engine is not None
    with db_service.engine.connect() as conn:
        if conn.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = 'inherent_app'")):
            pytest.skip("this server already has an inherent_app role")
        yield conn
        conn.rollback()


@pytest.mark.parametrize(
    "existing",
    [
        "CREATE ROLE inherent_app LOGIN SUPERUSER",
        "CREATE ROLE inherent_app LOGIN CREATEROLE",
        "CREATE ROLE inherent_app LOGIN IN ROLE pg_write_all_data",
        "CREATE ROLE inherent_app LOGIN; CREATE TABLE test_owned (id int);"
        "ALTER TABLE test_owned OWNER TO inherent_app",
    ],
)
def test_existing_role_with_other_powers_is_rejected(admin: Connection, existing: str) -> None:
    admin.execute(text(existing))

    with pytest.raises(RaiseException, match="not a plain role"):
        _run_script(admin)


def test_extra_grants_of_an_existing_role_are_removed(admin: Connection) -> None:
    database = admin.scalar(text("SELECT quote_ident(current_database())"))
    admin.execute(text("CREATE ROLE inherent_app LOGIN; GRANT ALL ON api_keys TO inherent_app"))
    admin.execute(text(f"GRANT CREATE ON DATABASE {database} TO inherent_app"))
    _run_script(admin)
    admin.execute(text("SET LOCAL ROLE inherent_app"))

    assert _denied(admin, "TRUNCATE api_keys")
    assert _denied(admin, "CREATE SCHEMA test_role_schema")


def test_database_where_every_role_can_create_tables_is_rejected(admin: Connection) -> None:
    """The default for databases first created on PostgreSQL 14 or older."""
    admin.execute(text("GRANT CREATE ON SCHEMA public TO PUBLIC"))

    with pytest.raises(RaiseException, match="can create tables"):
        _run_script(admin)


def test_database_where_every_role_can_create_schemas_is_rejected(admin: Connection) -> None:
    database = admin.scalar(text("SELECT quote_ident(current_database())"))
    admin.execute(text(f"GRANT CREATE ON DATABASE {database} TO PUBLIC"))

    with pytest.raises(RaiseException, match="can create schemas"):
        _run_script(admin)


def test_tables_from_later_migrations_are_usable(app_role: Connection) -> None:
    app_role.execute(text("INSERT INTO test_later_migration DEFAULT VALUES"))
    app_role.execute(text("DELETE FROM test_later_migration"))


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE test_role_ddl (id int)",
        "DROP TABLE document_chunks",
        "ALTER TABLE processed_documents ADD COLUMN x int",
        "TRUNCATE document_chunks",
        "SELECT * FROM _migrations",
        "INSERT INTO api_keys (key_id) VALUES ('x')",
        "DELETE FROM api_keys",
        """UPDATE api_keys SET permissions = '["admin"]'""",
        "UPDATE api_keys SET workspace_id = 'other'",
        "CREATE ROLE test_role_escalation",
    ],
)
def test_role_cannot(app_role: Connection, sql: str) -> None:
    assert _denied(app_role, sql), f"inherent_app was allowed to run: {sql}"
