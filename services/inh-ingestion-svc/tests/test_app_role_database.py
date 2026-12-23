"""The least-privilege role in scripts/postgres/create_app_role.sql (#335).

Runs the real script against real PostgreSQL inside one transaction that is
rolled back, so the role never outlives the test and an existing one is never
changed.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from src.services.database import DatabaseService

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "postgres" / "create_app_role.sql"


@pytest.fixture
def app_role(db_service: DatabaseService) -> Generator[Connection, None, None]:
    """A connection acting as inherent_app; db_service sessions use it too."""
    assert db_service.engine is not None
    with db_service.engine.connect() as conn:
        # The tracking table exists only where a migration runner created it.
        conn.execute(
            text("CREATE TABLE IF NOT EXISTS _migrations (id SERIAL PRIMARY KEY, filename TEXT)")
        )
        # Raw cursor, like psql: the script's '%I' is not a bind parameter.
        with conn.connection.cursor() as cursor:
            for _ in range(2):  # running it again must be safe
                cursor.execute(SCRIPT.read_text())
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
