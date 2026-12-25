"""Pytest configuration and fixtures for integration tests."""

import asyncio
import os
from collections.abc import Generator
from datetime import UTC, datetime

import pytest
import weaviate
from sqlalchemy import select, text
from weaviate.classes.init import Auth

from src.config.settings import Settings
from src.models.document import DocumentChunk
from src.services.database import DatabaseService
from src.services.weaviate import WeaviateService
from tests.compose_marker_gate import pytest_collection_modifyitems, pytest_configure

__all__ = ["pytest_collection_modifyitems", "pytest_configure"]


# Use local Docker PostgreSQL for testing
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/knowledge_base"
)
TEST_WEAVIATE_URL = os.getenv("TEST_WEAVIATE_URL", "http://localhost:8080")


@pytest.fixture(scope="session")
def event_loop():
    """Create event loop for async tests."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    """Create test settings pointing to local Docker services."""
    return Settings(
        DATABASE_URL=TEST_DATABASE_URL,
        WEAVIATE_URL=TEST_WEAVIATE_URL,
        WEAVIATE_API_KEY="",
        GCP_PROJECT_ID="test-project",
        STORAGE_BUCKET="test-bucket",
        PUBSUB_SUBSCRIPTION="projects/test-project/subscriptions/test-sub",
        STORAGE_BACKEND="local",
        INTG_SERVICE_URL="http://localhost:4000",
        MAX_CHUNK_SIZE=500,
        CHUNK_OVERLAP=50,
    )


@pytest.fixture(scope="function")
def db_service(test_settings: Settings) -> Generator[DatabaseService, None, None]:
    """Create and connect database service for each test.

    Skips the test if PostgreSQL is not available (e.g. local dev without Docker).
    """
    service = DatabaseService(test_settings)
    try:
        service.connect()
        service.ensure_schema()
    except Exception:
        pytest.skip("PostgreSQL not available")
    yield service
    service.disconnect()


@pytest.fixture
def live_weaviate(test_settings: Settings) -> Generator[WeaviateService, None, None]:
    """A WeaviateService on a real Weaviate, for ``compose``-marked tests.

    Defaults match docker-compose.yml's host ports; TEST_WEAVIATE_* points it at
    any other instance. Connects directly because the service itself always
    uses gRPC port 50051, which Compose publishes as 15051.
    """
    host = os.getenv("TEST_WEAVIATE_HOST", "127.0.0.1")
    service = WeaviateService(test_settings)
    service.client = weaviate.connect_to_custom(
        http_host=host,
        http_port=int(os.getenv("TEST_WEAVIATE_HTTP_PORT", "18080")),
        http_secure=False,
        grpc_host=host,
        grpc_port=int(os.getenv("TEST_WEAVIATE_GRPC_PORT", "15051")),
        grpc_secure=False,
        auth_credentials=Auth.api_key(os.getenv("TEST_WEAVIATE_API_KEY", "local-dev-weaviate-key")),
    )
    yield service
    service.disconnect()


@pytest.fixture
def sample_upload_message() -> dict:
    """Create a sample document upload message for plain text."""
    return {
        "event_type": "document.uploaded",
        "document_id": "test_doc_12345",
        "workspace_id": "test_workspace_001",
        "user_id": "test_user_001",
        "filename": "1234567890-abc12345-test.txt",
        "original_filename": "test_document.txt",
        "content_type": "text/plain",  # Changed to text/plain for easier testing
        "size_bytes": 1024,
        "storage_backend": "local",
        "storage_path": "workspaces/test_workspace_001/test.txt",
        "storage_bucket": None,
        "storage_url": "http://localhost:4000/api/v1/storage/documents/test.txt",
        "timestamp": datetime.now(UTC).isoformat(),
    }


@pytest.fixture
def sample_upload_message_connector_sourced() -> dict:
    """Upload message from a connector sync (inherent-systems/prime#187): source + connection/sync IDs."""
    return {
        "event_type": "document.uploaded",
        "document_id": "test_doc_connector_001",
        "workspace_id": "test_workspace_001",
        "user_id": "test_user_001",
        "filename": "1234567890-abc12345-notion-page.txt",
        "original_filename": "notion_page.txt",
        "content_type": "text/plain",
        "size_bytes": 1024,
        "storage_backend": "local",
        "storage_path": "workspaces/test_workspace_001/notion-page.txt",
        "storage_bucket": None,
        "storage_url": "http://localhost:4000/api/v1/storage/documents/notion-page.txt",
        "timestamp": datetime.now(UTC).isoformat(),
        "source": "connector:notion",
        "connection_id": "conn_123",
        "sync_id": "sync_456",
    }


@pytest.fixture
def sample_upload_message_public_api() -> dict:
    """Upload message from the public API (inherent-systems/prime#187): source only, no connector IDs."""
    return {
        "event_type": "document.uploaded",
        "document_id": "test_doc_public_api_001",
        "workspace_id": "test_workspace_001",
        "user_id": "test_user_001",
        "filename": "1234567890-abc12345-report.pdf",
        "original_filename": "report.pdf",
        "content_type": "application/pdf",
        "size_bytes": 4096,
        "storage_backend": "local",
        "storage_path": "workspaces/test_workspace_001/report.pdf",
        "storage_bucket": None,
        "storage_url": "http://localhost:4000/api/v1/storage/documents/report.pdf",
        "timestamp": datetime.now(UTC).isoformat(),
        "source": "public-api",
    }


@pytest.fixture
def sample_upload_message_avro_wrapped() -> dict:
    """Create a sample message with Avro-wrapped union types."""
    return {
        "event_type": "document.uploaded",
        "document_id": "test_doc_avro_001",
        "workspace_id": "test_workspace_avro",
        "user_id": "test_user_avro",
        "filename": "avro-test.txt",
        "original_filename": "avro_test.txt",
        "content_type": "text/plain",
        "size_bytes": 2048,
        "storage_backend": "local",
        "storage_path": "workspaces/test_workspace_avro/avro-test.txt",
        "storage_bucket": {"string": "test-bucket"},
        "storage_url": {"string": "http://localhost:4000/api/v1/storage/documents/avro-test.txt"},
        "timestamp": datetime.now(UTC).isoformat(),
    }


@pytest.fixture
def sample_chunks() -> list[DocumentChunk]:
    """Create sample document chunks."""
    return [
        DocumentChunk(
            document_id="test_doc_12345",
            content="This is the first chunk of the document.",
            chunk_index=0,
            start_char=0,
            end_char=42,
            metadata={"page": 1},
        ),
        DocumentChunk(
            document_id="test_doc_12345",
            content="This is the second chunk with more content.",
            chunk_index=1,
            start_char=42,
            end_char=87,
            metadata={"page": 1},
        ),
        DocumentChunk(
            document_id="test_doc_12345",
            content="Final chunk of the test document.",
            chunk_index=2,
            start_char=87,
            end_char=120,
            metadata={"page": 2},
        ),
    ]


# "_" is a LIKE wildcard: escape it so only the literal "test_" prefix matches.
_TEST_LIKE = "test\\_%"


def _unprefixed_document_ids(db_service: DatabaseService) -> set[str] | None:
    """Document ids the cleanup fixture would NOT scrub (no ``test_`` prefix).

    ``None`` when the query fails (no Postgres): the guard then cannot judge.
    """
    try:
        with db_service.get_session() as session:
            rows = session.execute(
                select(db_service.processed_documents.c.document_id).where(
                    ~db_service.processed_documents.c.document_id.like(_TEST_LIKE, escape="\\")
                )
            )
            return {r[0] for r in rows}
    except Exception:
        return None  # DB unavailable: unit tests without Postgres


@pytest.fixture(autouse=True)
async def cleanup_test_data(db_service: DatabaseService):
    """Clean up test data after each test.

    Cleanup only scrubs ``test_%`` ids, so a test that inserts an un-prefixed
    document id would leak into later runs (#358). Snapshot the un-prefixed ids
    first and fail the test if it adds new ones (never deleted: could be real data).
    """
    stray_before = _unprefixed_document_ids(db_service)
    # db_service skips when Postgres is unreachable, so a failed snapshot here
    # means a connected DB we cannot inspect: fail closed.
    if stray_before is None:
        pytest.fail("cannot snapshot un-prefixed document ids before the test (query failed)")
    yield
    stray_after = _unprefixed_document_ids(db_service)
    if stray_after is None:
        pytest.fail("cannot verify un-prefixed document ids after the test (query failed)")
    # Never delete un-prefixed rows: on a shared DB they may be real data.
    stray_new = stray_after - stray_before
    if stray_new:
        pytest.fail(f"test inserted document ids without the 'test_' prefix: {sorted(stray_new)}")
    # Clean up test documents created during tests
    try:
        with db_service.get_session() as session:
            # Clean up documents
            session.execute(
                db_service.processed_documents.delete().where(
                    db_service.processed_documents.c.document_id.like(_TEST_LIKE, escape="\\")
                )
            )
            # Clean up workspace metadata
            session.execute(
                db_service.workspace_metadata.delete().where(
                    db_service.workspace_metadata.c.workspace_id.like(_TEST_LIKE, escape="\\")
                )
            )
            # Clean up tenants
            session.execute(
                db_service.tenants.delete().where(
                    db_service.tenants.c.user_id.like(_TEST_LIKE, escape="\\")
                )
            )
            # Clean up idle_user from test_get_idle_tenants
            session.execute(
                db_service.tenants.delete().where(db_service.tenants.c.user_id == "idle_user")
            )
            # Clean up ingestion events
            session.execute(
                db_service.ingestion_events.delete().where(
                    db_service.ingestion_events.c.document_id.like(_TEST_LIKE, escape="\\")
                )
            )
            # Workspace purge state/receipts + the other per-workspace
            # tables the purge workflow touches (inherent#395).
            session.execute(
                db_service.workspace_purge_state.delete().where(
                    db_service.workspace_purge_state.c.workspace_id.like(_TEST_LIKE, escape="\\")
                )
            )
            session.execute(
                db_service.workspace_purge_receipts.delete().where(
                    db_service.workspace_purge_receipts.c.workspace_id.like(_TEST_LIKE, escape="\\")
                )
            )
            session.execute(
                db_service.dead_letter_jobs.delete().where(
                    db_service.dead_letter_jobs.c.workspace_id.like(_TEST_LIKE, escape="\\")
                )
            )
            session.execute(
                db_service.redaction_audit.delete().where(
                    db_service.redaction_audit.c.workspace_id.like(_TEST_LIKE, escape="\\")
                )
            )
            session.execute(
                db_service.workspace_stats_ledger.delete().where(
                    db_service.workspace_stats_ledger.c.workspace_id.like(_TEST_LIKE, escape="\\")
                )
            )
            session.execute(
                db_service.api_keys.delete().where(
                    db_service.api_keys.c.workspace_id.like(_TEST_LIKE, escape="\\")
                )
            )
            for eval_table in DatabaseService._EVAL_TABLES:
                session.execute(
                    text(
                        f"DELETE FROM {eval_table} "  # noqa: S608
                        "WHERE workspace_id LIKE :pattern ESCAPE '\\'"
                    ),
                    {"pattern": _TEST_LIKE},
                )
    except Exception:
        pass  # Ignore cleanup errors
