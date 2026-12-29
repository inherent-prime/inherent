"""What a pending reset does to stored metadata, against a real PostgreSQL (#191).

Uses a temporary table on one connection, so it needs no migrations and leaves
nothing behind. Skipped when no database is reachable.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.config import settings
from src.services.database import DatabaseService

_ROW = {
    "document_id": "doc-1",
    "workspace_id": "ws-1",
    "user_id": "user-1",
    "filename": "a.eml",
    "original_filename": "a.eml",
    "content_type": "message/rfc822",
    "size_bytes": 1,
    "storage_backend": "s3",
    "storage_path": "a.eml",
}


@pytest.fixture
async def database():
    url = settings.database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(url, poolclass=StaticPool, connect_args={"timeout": 3})
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    CREATE TEMP TABLE processed_documents (
                        document_id TEXT PRIMARY KEY, workspace_id TEXT, user_id TEXT,
                        uploaded_by TEXT, filename TEXT, original_filename TEXT,
                        content_type TEXT, size_bytes BIGINT, storage_backend TEXT,
                        storage_path TEXT, storage_bucket TEXT, storage_url TEXT,
                        content_hash TEXT, status TEXT, error_message TEXT,
                        chunk_count INTEGER, metadata JSONB, chunking_strategy TEXT,
                        updated_at TIMESTAMPTZ
                    )
                    """
                )
            )
    except OSError as exc:
        await engine.dispose()
        pytest.skip(f"PostgreSQL not reachable: {exc}")
    service = DatabaseService()
    service.engine = engine
    service.session_factory = async_sessionmaker(engine, class_=AsyncSession)
    service._initialized = True
    yield service
    await engine.dispose()


async def _stored_metadata(database):
    async with database.session() as session:
        return (await session.execute(text("SELECT metadata FROM processed_documents"))).scalar()


async def test_refresh_keeps_metadata_and_reupload_replaces_it(database):
    stored = {"owner": "legal", "attachments": {"count": 1, "names": ["a.pdf"]}}
    await database.create_or_reset_pending_document(**_ROW, metadata=stored)

    await database.create_or_reset_pending_document(**_ROW, keep_metadata=True)
    assert await _stored_metadata(database) == stored

    await database.create_or_reset_pending_document(**_ROW, metadata={"owner": "sales"})
    assert await _stored_metadata(database) == {"owner": "sales"}

    await database.create_or_reset_pending_document(**_ROW)
    assert await _stored_metadata(database) is None
