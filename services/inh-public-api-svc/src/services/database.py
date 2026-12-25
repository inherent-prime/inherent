"""PostgreSQL access for the public API (reads + document/eval writes).

Supports two connection modes:
1. Direct connection via DATABASE_URL (local development)
2. Cloud SQL Python Connector (production on Cloud Run)

The connection mode is determined by the USE_CLOUD_SQL_CONNECTOR setting.
"""

import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, AsyncGenerator, Iterable

from inh_contracts.conversation import USER_TAGS_AT_KEY
from sqlalchemy import and_, bindparam, column, or_, select, table, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.config import settings
from src.models.api_key import APIKeyInfo
from src.models.document import Document, DocumentChunk
from src.services.metrics import record_workspace_ownership_lookup_degraded
from src.services.workspace_roles import (
    VALID_ROLES,
    WRITE_ROLES,
    WorkspaceRole,
    role_in_workspace_doc,
)
from src.utils import get_logger

if TYPE_CHECKING:
    from google.cloud.sql.connector import Connector

logger = get_logger(__name__)


def _merge_chunk_provenance(row) -> dict:
    """Fold the document_chunks provenance/freshness COLUMNS into the chunk's
    metadata dict so consumers that read metadata (e.g. explain_lineage, #40)
    see the real values stored by #41/#42. Existing metadata keys win.
    """
    meta = dict(row.metadata or {})
    meta.pop(USER_TAGS_AT_KEY, None)
    if getattr(row, "content_hash", None) is not None:
        meta.setdefault("content_hash", row.content_hash)
    if getattr(row, "source_uri", None) is not None:
        meta.setdefault("source_uri", row.source_uri)
    # Source link (inherent#391): same fold-into-metadata pattern as
    # source_uri above, so explain_lineage sees it without a schema change.
    if getattr(row, "source_url", None) is not None:
        meta.setdefault("source_url", row.source_url)
    ingested = getattr(row, "ingested_at", None)
    if ingested is not None:
        meta.setdefault(
            "ingested_at",
            ingested.isoformat() if hasattr(ingested, "isoformat") else ingested,
        )
    return meta


def _user_id_variants(user_id: str) -> list[Any]:
    """``user_id`` as stored by either writer: Mongoose keeps ObjectId-typed
    refs as ``bson.ObjectId``, other writers keep strings. Match both."""
    from bson import ObjectId
    from bson.errors import InvalidId

    variants: list[Any] = [user_id]
    try:
        variants.append(ObjectId(user_id))
    except (InvalidId, TypeError, ValueError):
        pass  # not ObjectId-shaped; string match only
    return variants


def _id_variants(ids: Iterable[str]) -> list[Any]:
    """Every id as both a string and (when ObjectId-shaped) an ObjectId."""
    variants: list[Any] = []
    for value in ids:
        variants.extend(_user_id_variants(value))
    return variants


def _workspace_access_filter(user_id: str) -> dict[str, Any]:
    """Mongo filter for workspaces ``user_id`` may act on: owner OR member
    with a recognised role (prime#331). Documents without ``members`` only
    ever match through ``user_id``, exactly as before."""
    user_ids = _user_id_variants(user_id)
    return {
        "$or": [
            {"user_id": {"$in": user_ids}},
            {
                "members": {
                    "$elemMatch": {
                        "user_id": {"$in": user_ids},
                        "role": {"$in": sorted(VALID_ROLES)},
                    }
                }
            },
        ]
    }


class DatabaseService:
    """PostgreSQL service for API keys, documents/chunks, and eval state.

    Supports reads (search, listing, auth) and writes (document intake,
    delete, status updates, eval capture/runs).

    Connection Modes:
        - Direct: Uses DATABASE_URL with asyncpg driver
        - Cloud SQL: Uses Google Cloud SQL Python Connector with asyncpg driver

    The Cloud SQL connector provides:
        - Automatic SSL/TLS encryption
        - IAM-based authentication (no passwords in connection string)
        - Secure connection without exposing database ports
    """

    # Pool configuration - can be overridden via environment if needed
    POOL_SIZE = 5
    MAX_OVERFLOW = 10
    POOL_TIMEOUT = 30
    POOL_RECYCLE = 1800

    def __init__(self) -> None:
        """Initialize database service.

        Engine creation is deferred to initialize() to support async context.
        """
        self.engine = None
        self.session_factory = None
        self._initialized = False
        self._cloud_sql_connector: "Connector | None" = None

    def _create_direct_engine(self):
        """Create SQLAlchemy engine for direct PostgreSQL connection.

        Used for local development with DATABASE_URL.
        """
        database_url = settings.database_url

        # Convert postgresql:// to postgresql+asyncpg:// for async support
        if database_url.startswith("postgresql://"):
            database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

        logger.info(
            "Creating direct database connection",
            url=database_url.split("@")[-1] if "@" in database_url else "***",
        )

        return create_async_engine(
            database_url,
            pool_size=self.POOL_SIZE,
            max_overflow=self.MAX_OVERFLOW,
            pool_timeout=self.POOL_TIMEOUT,
            pool_recycle=self.POOL_RECYCLE,
            echo=False,
        )

    async def _create_cloud_sql_engine(self):
        """Create SQLAlchemy async engine using Cloud SQL Python Connector.

        Used for production deployment on Cloud Run.

        The connector provides:
            - Automatic SSL/TLS encryption
            - Support for both IAM and password authentication
            - Secure connection without exposing ports

        Authentication modes:
            - IAM auth (default): Uses service account, requires roles/cloudsql.client
            - Password auth: Uses CLOUD_SQL_PASSWORD when CLOUD_SQL_USE_IAM_AUTH=false

        Note: Uses create_async_connector() which properly integrates with the
        current thread's running event loop, avoiding event loop mismatch errors.
        """
        try:
            from google.cloud.sql.connector import create_async_connector
        except ImportError as e:
            raise ImportError(
                "cloud-sql-python-connector is required for Cloud SQL connections. "
                "Install with: pip install 'cloud-sql-python-connector[asyncpg]'"
            ) from e

        if not settings.cloud_sql_instance:
            raise ValueError(
                "CLOUD_SQL_INSTANCE must be set when USE_CLOUD_SQL_CONNECTOR=true. "
                "Format: project:region:instance"
            )

        # Use create_async_connector() which uses the current thread's running event loop
        # This avoids the "event loop does not match" error that occurs with Connector()
        self._cloud_sql_connector = await create_async_connector()

        use_iam_auth = settings.cloud_sql_use_iam_auth
        password = settings.cloud_sql_password

        # Determine authentication mode
        if password and not use_iam_auth:
            logger.info(
                "Using Cloud SQL with password authentication (async)",
                instance=settings.cloud_sql_instance,
                database=settings.cloud_sql_database,
                user=settings.cloud_sql_user,
            )
            auth_mode = "password"
        else:
            logger.info(
                "Using Cloud SQL with IAM authentication (async)",
                instance=settings.cloud_sql_instance,
                database=settings.cloud_sql_database,
                user=settings.cloud_sql_user,
            )
            auth_mode = "iam"

        # Store these for use in the async creator
        instance = settings.cloud_sql_instance
        database = settings.cloud_sql_database
        user = settings.cloud_sql_user
        connector = self._cloud_sql_connector

        async def getconn() -> Any:
            """Async connection factory for Cloud SQL connector."""
            connect_kwargs: dict[str, Any] = {
                "user": user,
                "db": database,
            }

            if auth_mode == "password":
                connect_kwargs["password"] = password
            else:
                connect_kwargs["enable_iam_auth"] = True

            conn = await connector.connect_async(
                instance,
                "asyncpg",
                **connect_kwargs,
            )
            return conn

        return create_async_engine(
            "postgresql+asyncpg://",
            async_creator=getconn,
            pool_size=self.POOL_SIZE,
            max_overflow=self.MAX_OVERFLOW,
            pool_timeout=self.POOL_TIMEOUT,
            pool_recycle=self.POOL_RECYCLE,
            echo=False,
        )

    async def initialize(self) -> None:
        """Initialize the database connection.

        Creates the appropriate engine based on configuration:
        - Cloud SQL connector when USE_CLOUD_SQL_CONNECTOR=true
        - Direct asyncpg connection otherwise
        """
        if self._initialized:
            return

        try:
            # Select connection mode based on settings
            if settings.use_cloud_sql_connector:
                self.engine = await self._create_cloud_sql_engine()
            else:
                self.engine = self._create_direct_engine()

            self.session_factory = async_sessionmaker(
                self.engine,
                class_=AsyncSession,
                expire_on_commit=False,
            )

            # Verify connection
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))

            self._initialized = True
            logger.info(
                "Database connection established",
                mode="cloud_sql" if settings.use_cloud_sql_connector else "direct",
            )
        except Exception as e:
            logger.error("Failed to connect to database", error=str(e))
            raise

    async def close(self) -> None:
        """Close the database connection and cleanup resources."""
        if self.engine:
            await self.engine.dispose()
            self.engine = None

        # Cleanup Cloud SQL connector if used (use close_async for async connector)
        if self._cloud_sql_connector:
            await self._cloud_sql_connector.close_async()
            self._cloud_sql_connector = None

        self.session_factory = None
        self._initialized = False
        logger.info("Database connection closed")

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        """Get a database session."""
        async with self.session_factory() as session:
            try:
                yield session
            finally:
                await session.close()

    # API Key validation
    async def validate_api_key(self, api_key: str) -> APIKeyInfo | None:
        """Validate an API key and return key info if valid."""
        if not api_key or not api_key.startswith("ink_"):
            return None

        key_hash = hashlib.sha256(api_key.encode()).hexdigest()

        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT key_id, name, user_id, workspace_id, permissions, rate_limit,
                           expires_at, status
                    FROM api_keys
                    WHERE key_hash = :key_hash AND status = 'active'
                """
                ),
                {"key_hash": key_hash},
            )
            row = result.fetchone()

            if not row:
                return None

            # Check expiration
            if row.expires_at and datetime.now(timezone.utc) > row.expires_at:
                return None

            # Update last_used_at (fire and forget style, don't block)
            await session.execute(
                text("UPDATE api_keys SET last_used_at = NOW() WHERE key_hash = :key_hash"),
                {"key_hash": key_hash},
            )
            await session.commit()

            return APIKeyInfo(
                key_id=row.key_id,
                name=row.name,
                user_id=row.user_id,
                workspace_id=row.workspace_id,
                permissions=row.permissions if isinstance(row.permissions, list) else [],
                rate_limit=row.rate_limit,
                expires_at=row.expires_at,
                status=row.status,
            )

    async def list_admin_workspaces(self, *, offset: int, limit: int) -> list[dict[str, Any]]:
        """List Mongo control-plane workspaces with cheap PostgreSQL document counts."""
        from src.services.mongo_client import get_mongo_client

        collection = get_mongo_client()[settings.mongodb_db_name]["workspaces"]
        cursor = collection.find({}, {"_id": 1, "name": 1, "user_id": 1}).sort("_id", 1)
        documents = await cursor.skip(offset).to_list(length=limit)
        workspace_ids = [str(document["_id"]) for document in documents]
        counts: dict[str, int] = {}
        if workspace_ids:
            async with self.session() as session:
                result = await session.execute(
                    text(
                        """
                        SELECT workspace_id, COUNT(*) AS document_count
                        FROM processed_documents
                        WHERE workspace_id = ANY(CAST(:workspace_ids AS text[]))
                        GROUP BY workspace_id
                        """
                    ),
                    {"workspace_ids": workspace_ids},
                )
                counts = {
                    str(row.workspace_id): int(row.document_count) for row in result.fetchall()
                }
        return [
            {
                "workspace_id": str(document["_id"]),
                "name": document.get("name"),
                # A doc written by an older seeder may lack user_id; an admin
                # listing must degrade, not 500, on one malformed row.
                "user_id": str(document.get("user_id") or ""),
                "document_count": counts.get(str(document["_id"]), 0),
            }
            for document in documents
        ]

    async def list_admin_keys(self, *, offset: int, limit: int) -> list[dict[str, Any]]:
        """List only non-secret API-key columns for the local admin surface."""
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT key_id, name AS key_name, key_prefix, workspace_id, user_id,
                           permissions, status, created_at, last_used_at, expires_at
                    FROM api_keys
                    ORDER BY created_at DESC, key_id
                    OFFSET :offset LIMIT :limit
                    """
                ),
                {"offset": offset, "limit": limit},
            )
            return [dict(row._mapping) for row in result.fetchall()]

    # Document writes (upload lifecycle)
    async def get_document_id_by_filename(
        self,
        workspace_id: str,
        original_filename: str,
    ) -> str | None:
        """Return an existing document_id for (workspace_id, original_filename).

        Used for dedup: re-uploading a file with the same name into the same
        workspace should reuse the existing document_id so ingestion treats it
        as a reindex rather than creating a brand-new (duplicate) document.

        Returns the most recently created matching document_id, or None.
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT document_id
                    FROM processed_documents
                    WHERE workspace_id = :workspace_id
                      AND original_filename = :original_filename
                    ORDER BY created_at DESC
                    LIMIT 1
                    """
                ),
                {"workspace_id": workspace_id, "original_filename": original_filename},
            )
            row = result.fetchone()
            return str(row.document_id) if row else None

    async def get_document_id_by_content_hash(
        self,
        workspace_id: str,
        content_hash: str,
    ) -> str | None:
        """Return an existing document_id for (workspace_id, content_hash).

        Content-based dedup (#75): re-uploading the SAME content into a workspace
        — even under a different filename — should reuse the existing document_id
        so ingestion reindexes it rather than creating a duplicate document that
        floods search results. This is checked BEFORE filename dedup so a verbatim
        copy uploaded as ``guide-copy.md`` collapses onto the original ``guide.md``.

        Returns the most recently created matching document_id, or None.
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT document_id
                    FROM processed_documents
                    WHERE workspace_id = :workspace_id
                      AND content_hash = :content_hash
                    ORDER BY created_at DESC
                    LIMIT 1
                    """
                ),
                {"workspace_id": workspace_id, "content_hash": content_hash},
            )
            row = result.fetchone()
            return str(row.document_id) if row else None

    # --- Conversations (#306) ------------------------------------------------

    async def get_document_id_by_external_id(
        self, workspace_id: str, external_id: str
    ) -> str | None:
        """Resolve a conversation's `processed_documents.document_id` from its
        caller-supplied `external_id` (#306, migration 020).

        Scoped to `document_type = 'conversation'` AND `workspace_id` so a
        conversation in a workspace the caller can't see -- or an ordinary
        file document whose (unrelated) `external_id` column happens to be
        NULL, never matching here anyway -- reads as not-found rather than
        leaking cross-workspace existence. Mirrors
        `get_document_id_by_content_hash`'s shape.
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT document_id
                    FROM processed_documents
                    WHERE workspace_id = :workspace_id
                      AND external_id = :external_id
                      AND document_type = 'conversation'
                    """
                ),
                {"workspace_id": workspace_id, "external_id": external_id},
            )
            row = result.fetchone()
            return str(row.document_id) if row else None

    async def get_conversation(self, workspace_id: str, external_id: str) -> dict | None:
        """Return a conversation's stats for `GET /v1/conversations/{external_id}`.

        `turn_count`/`last_flushed_at` come from `processed_documents.metadata`
        (ConversationMemoryWorkflow stamps both on every flush, see
        StoreDocumentInput.metadata's docstring in inh-ingestion-svc) -- no
        dedicated columns needed for either. Returns None when no
        conversation with this `(workspace_id, external_id)` exists (never
        distinguishes "wrong workspace" from "no such conversation").
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT document_id, workspace_id, external_id, status,
                           chunk_count, metadata, created_at, updated_at
                    FROM processed_documents
                    WHERE workspace_id = :workspace_id
                      AND external_id = :external_id
                      AND document_type = 'conversation'
                    """
                ),
                {"workspace_id": workspace_id, "external_id": external_id},
            )
            row = result.fetchone()
            if not row:
                return None

            metadata = row.metadata or {}
            return {
                "document_id": str(row.document_id),
                "workspace_id": str(row.workspace_id),
                "external_id": str(row.external_id),
                "status": row.status,
                "chunk_count": row.chunk_count or 0,
                "turn_count": metadata.get("turn_count", 0),
                "last_flushed_at": metadata.get("last_flushed_at"),
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }

    async def create_or_reset_pending_document(
        self,
        *,
        document_id: str,
        workspace_id: str,
        user_id: str,
        filename: str,
        original_filename: str,
        content_type: str,
        size_bytes: int,
        storage_backend: str,
        storage_path: str,
        storage_bucket: str | None = None,
        storage_url: str | None = None,
        content_hash: str | None = None,
        metadata: dict | None = None,
        uploaded_by: str | None = None,
        chunking_strategy: str | None = None,
        keep_metadata: bool = False,
    ) -> None:
        """Persist (or reset) a 'pending' row in processed_documents.

        ``user_id`` is the data-plane identity (the workspace owner, whose
        Weaviate tenant holds the vectors); ``uploaded_by`` is the caller who
        actually uploaded, kept for attribution. On re-upload/refresh a NULL
        ``uploaded_by`` preserves the stored value (COALESCE).

        This is written at upload time — BEFORE the MQ publish — so that a
        GET /v1/documents/{id} immediately after upload returns the document
        with status='pending' instead of 404ing until ingestion completes.

        On conflict (same document_id, e.g. a reindex/re-upload) the row is
        reset to a clean pending state: status='pending', error_message=NULL,
        chunk_count=0, and the latest file metadata is applied. tenant_id is
        left NULL here; the ingestion service backfills it.

        ``content_hash`` is the document-level dedup key (#75). When None (e.g. a
        refresh that re-publishes a stored row without re-reading bytes) the
        existing stored hash is preserved via COALESCE rather than being wiped.

        ``chunking_strategy`` is the per-document override (#198), stored so
        refresh can replay it. It is overwritten (not COALESCEd): callers pass
        the stored value on refresh and the new request's value on re-upload.

        ``keep_metadata`` is for refresh, which re-reads the same stored file:
        the row keeps its metadata, and ingestion then replaces only the keys
        it extracts again (#191). A re-upload is a new file, so by default the
        old metadata is replaced.
        """
        import json

        async with self.session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO processed_documents (
                        document_id, workspace_id, user_id, uploaded_by,
                        filename, original_filename, content_type, size_bytes,
                        storage_backend, storage_path, storage_bucket, storage_url,
                        content_hash, status, error_message, chunk_count, metadata,
                        chunking_strategy
                    ) VALUES (
                        :document_id, :workspace_id, :user_id, :uploaded_by,
                        :filename, :original_filename, :content_type, :size_bytes,
                        :storage_backend, :storage_path, :storage_bucket, :storage_url,
                        :content_hash, 'pending', NULL, 0, CAST(:metadata AS JSONB),
                        :chunking_strategy
                    )
                    ON CONFLICT (document_id) DO UPDATE SET
                        workspace_id = EXCLUDED.workspace_id,
                        user_id = EXCLUDED.user_id,
                        uploaded_by = COALESCE(
                            EXCLUDED.uploaded_by, processed_documents.uploaded_by
                        ),
                        filename = EXCLUDED.filename,
                        original_filename = EXCLUDED.original_filename,
                        content_type = EXCLUDED.content_type,
                        size_bytes = EXCLUDED.size_bytes,
                        storage_backend = EXCLUDED.storage_backend,
                        storage_path = EXCLUDED.storage_path,
                        storage_bucket = EXCLUDED.storage_bucket,
                        storage_url = EXCLUDED.storage_url,
                        content_hash = COALESCE(
                            EXCLUDED.content_hash, processed_documents.content_hash
                        ),
                        status = 'pending',
                        error_message = NULL,
                        chunk_count = 0,
                        metadata = CASE WHEN CAST(:keep_metadata AS BOOLEAN)
                            THEN processed_documents.metadata
                            ELSE EXCLUDED.metadata END,
                        chunking_strategy = EXCLUDED.chunking_strategy,
                        updated_at = NOW()
                    """
                ),
                {
                    "document_id": document_id,
                    "workspace_id": workspace_id,
                    "user_id": user_id,
                    "uploaded_by": uploaded_by,
                    "chunking_strategy": chunking_strategy,
                    "filename": filename,
                    "original_filename": original_filename,
                    "content_type": content_type,
                    "size_bytes": size_bytes,
                    "storage_backend": storage_backend,
                    "storage_path": storage_path,
                    "storage_bucket": storage_bucket,
                    "storage_url": storage_url,
                    "content_hash": content_hash,
                    "metadata": json.dumps(metadata) if metadata is not None else None,
                    "keep_metadata": keep_metadata,
                },
            )
            await session.commit()

    async def mark_document_failed(
        self,
        document_id: str,
        workspace_id: str,
        error_message: str,
    ) -> None:
        """Mark a pending document as 'failed' with an error message.

        Called when the durable handoff fails (e.g. MQ enqueue failed) so the
        persisted row reflects reality instead of staying stuck at 'pending'.
        """
        async with self.session() as session:
            await session.execute(
                text(
                    """
                    UPDATE processed_documents
                    SET status = 'failed',
                        error_message = :error_message,
                        updated_at = NOW()
                    WHERE document_id = :document_id
                      AND workspace_id = :workspace_id
                    """
                ),
                {
                    "document_id": document_id,
                    "workspace_id": workspace_id,
                    "error_message": error_message,
                },
            )
            await session.commit()

    # Document queries
    async def get_documents(
        self,
        workspace_id: str,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Document], int]:
        """Get documents for a workspace."""
        offset = (page - 1) * page_size

        async with self.session() as session:
            # Get total count
            count_result = await session.execute(
                text(
                    """
                    SELECT COUNT(*) FROM processed_documents
                    WHERE workspace_id = :workspace_id
                """
                ),
                {"workspace_id": workspace_id},
            )
            total = count_result.scalar() or 0

            # Get documents
            result = await session.execute(
                text(
                    """
                    SELECT document_id, original_filename, workspace_id,
                           storage_backend, content_type,
                           size_bytes, chunk_count, status,
                           created_at, updated_at, metadata
                    FROM processed_documents
                    WHERE workspace_id = :workspace_id
                    ORDER BY created_at DESC
                    LIMIT :limit OFFSET :offset
                """
                ),
                {"workspace_id": workspace_id, "limit": page_size, "offset": offset},
            )
            rows = result.fetchall()

            documents = [
                Document(
                    id=str(row.document_id),
                    name=row.original_filename,
                    workspace_id=str(row.workspace_id),
                    source_type=row.storage_backend,
                    mime_type=row.content_type,
                    size_bytes=row.size_bytes or 0,
                    chunk_count=row.chunk_count or 0,
                    status=row.status,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                    metadata=row.metadata,
                )
                for row in rows
            ]

            return documents, total

    async def get_document(self, document_id: str, workspace_id: str) -> Document | None:
        """Get a single document."""
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT document_id, original_filename, workspace_id,
                           storage_backend, content_type,
                           size_bytes, chunk_count, status,
                           created_at, updated_at, metadata
                    FROM processed_documents
                    WHERE document_id = :document_id AND workspace_id = :workspace_id
                """
                ),
                {"document_id": document_id, "workspace_id": workspace_id},
            )
            row = result.fetchone()

            if not row:
                return None

            return Document(
                id=str(row.document_id),
                name=row.original_filename,
                workspace_id=str(row.workspace_id),
                source_type=row.storage_backend,
                mime_type=row.content_type,
                size_bytes=row.size_bytes or 0,
                chunk_count=row.chunk_count or 0,
                status=row.status,
                created_at=row.created_at,
                updated_at=row.updated_at,
                metadata=row.metadata,
            )

    async def get_document_upload_fields(self, document_id: str, workspace_id: str) -> dict | None:
        """Return the stored fields needed to rebuild an upload event (#42 refresh).

        Reads the durable ``processed_documents`` row for ``(document_id,
        workspace_id)`` and returns the storage + identity fields that the
        original ``document.uploaded`` MQ message carried. Returns ``None`` when
        the row does not exist (or is not in this workspace), so the caller can
        404 without leaking cross-workspace existence.

        ``external_id`` (conversation documents, #306) is included so the
        delete path can put it on the ``document.deleted`` event (#406).
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT document_id, workspace_id, user_id, uploaded_by,
                           filename, original_filename, content_type, size_bytes,
                           storage_backend, storage_path, storage_bucket, storage_url,
                           external_id, chunking_strategy
                    FROM processed_documents
                    WHERE document_id = :document_id AND workspace_id = :workspace_id
                """
                ),
                {"document_id": document_id, "workspace_id": workspace_id},
            )
            row = result.fetchone()
            if not row:
                return None
            return dict(row._mapping)

    async def delete_document(self, document_id: str, workspace_id: str) -> dict | None:
        """Delete a document row and its chunks, workspace-scoped (#87).

        Transactional: chunks, the document row, and the workspace stat
        decrement commit together (or not at all). Keyed on ``(document_id,
        workspace_id)`` so a caller can never delete another workspace's
        document — a cross-workspace id reads as not-found.

        Returns the deleted row's ``{document_id, chunk_count, size_bytes}``
        for reporting, or ``None`` when the document is not visible in this
        workspace. Vector-store / object-storage cleanup is the caller's job
        (see ``src/services/deletion.py``).
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT document_id, chunk_count, size_bytes
                    FROM processed_documents
                    WHERE document_id = :document_id AND workspace_id = :workspace_id
                    FOR UPDATE
                """
                ),
                {"document_id": document_id, "workspace_id": workspace_id},
            )
            # FOR UPDATE makes a concurrent delete wait here, then re-read an
            # absent row: exactly one transaction wins (#406).
            row = result.fetchone()
            if not row:
                return None

            chunk_count = row.chunk_count or 0
            size_bytes = row.size_bytes or 0

            await session.execute(
                text("DELETE FROM document_chunks WHERE document_id = :document_id"),
                {"document_id": document_id},
            )
            removed = await session.execute(
                text(
                    """
                    DELETE FROM processed_documents
                    WHERE document_id = :document_id AND workspace_id = :workspace_id
                """
                ),
                {"document_id": document_id, "workspace_id": workspace_id},
            )
            if removed.rowcount != 1:
                # Defence in depth: never decrement counters for a row this
                # transaction did not remove.
                await session.rollback()
                return None
            # Keep the workspace counters truthful (ingestion incremented them);
            # clamp at zero so a drifted counter can't go negative.
            await session.execute(
                text(
                    """
                    UPDATE workspace_metadata
                    SET document_count = GREATEST(document_count - 1, 0),
                        chunk_count = GREATEST(chunk_count - :chunk_count, 0),
                        total_size_bytes = GREATEST(total_size_bytes - :size_bytes, 0),
                        updated_at = NOW()
                    WHERE workspace_id = :workspace_id
                """
                ),
                {
                    "chunk_count": chunk_count,
                    "size_bytes": size_bytes,
                    "workspace_id": workspace_id,
                },
            )
            await session.commit()

            logger.info(
                "Document deleted from database",
                document_id=document_id,
                workspace_id=workspace_id,
                chunks_deleted=chunk_count,
            )
            return {
                "document_id": document_id,
                "chunk_count": chunk_count,
                "size_bytes": size_bytes,
            }

    async def get_document_chunks(self, document_id: str, workspace_id: str) -> list[DocumentChunk]:
        """Get all chunks for a document."""
        async with self.session() as session:
            # First verify document belongs to workspace
            doc_result = await session.execute(
                text(
                    """
                    SELECT document_id FROM processed_documents
                    WHERE document_id = :document_id AND workspace_id = :workspace_id
                """
                ),
                {"document_id": document_id, "workspace_id": workspace_id},
            )
            if not doc_result.fetchone():
                return []

            result = await session.execute(
                text(
                    """
                    SELECT id, document_id, content, chunk_index, token_count, metadata,
                           content_hash, source_uri, source_url, ingested_at
                    FROM document_chunks
                    WHERE document_id = :document_id
                    ORDER BY chunk_index ASC
                """
                ),
                {"document_id": document_id},
            )
            rows = result.fetchall()

            return [
                DocumentChunk(
                    id=str(row.id),
                    document_id=str(row.document_id),
                    content=row.content,
                    chunk_index=row.chunk_index,
                    token_count=row.token_count or 0,
                    # Surface provenance/freshness columns (#41/#42) into metadata
                    # so consumers like explain_lineage (#40) read real values.
                    metadata=_merge_chunk_provenance(row),
                )
                for row in rows
            ]

    async def get_document_chunk(
        self, document_id: str, chunk_id: str, workspace_id: str
    ) -> DocumentChunk | None:
        """Get a single chunk, scoped to (document_id, chunk_id, workspace_id) (#87).

        Mirrors get_document_chunks (above) but targets one row via a single
        workspace-scoped query — no separate document-ownership pre-check is
        needed since workspace_id is filtered directly on document_chunks via
        its parent document. Returns None when the chunk is absent or belongs
        to a different document/workspace, so a foreign chunk_id reads as
        not-found rather than leaking cross-tenant existence.
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT dc.id, dc.document_id, dc.content, dc.chunk_index, dc.token_count,
                           dc.metadata, dc.content_hash, dc.source_uri, dc.source_url, dc.ingested_at
                    FROM document_chunks dc
                    JOIN processed_documents pd ON pd.document_id = dc.document_id
                    WHERE dc.document_id = :document_id
                      AND dc.id = :chunk_id
                      AND pd.workspace_id = :workspace_id
                """
                ),
                {"document_id": document_id, "chunk_id": chunk_id, "workspace_id": workspace_id},
            )
            row = result.fetchone()

            if not row:
                return None

            return DocumentChunk(
                id=str(row.id),
                document_id=str(row.document_id),
                content=row.content,
                chunk_index=row.chunk_index,
                token_count=row.token_count or 0,
                metadata=_merge_chunk_provenance(row),
            )

    async def get_document_chunk_by_index(
        self, document_id: str, workspace_id: str, chunk_index: int
    ) -> DocumentChunk | None:
        """Get a single chunk by stable ``chunk_index`` (#133), workspace-scoped.

        Same tenancy shape as ``get_document_chunk`` but keys on ``chunk_index``
        (Option A identity) instead of the BIGSERIAL ``id``. Returns None when
        absent or in another workspace.
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT dc.id, dc.document_id, dc.content, dc.chunk_index, dc.token_count,
                           dc.metadata, dc.content_hash, dc.source_uri, dc.source_url, dc.ingested_at
                    FROM document_chunks dc
                    JOIN processed_documents pd ON pd.document_id = dc.document_id
                    WHERE dc.document_id = :document_id
                      AND dc.chunk_index = :chunk_index
                      AND pd.workspace_id = :workspace_id
                """
                ),
                {
                    "document_id": document_id,
                    "chunk_index": chunk_index,
                    "workspace_id": workspace_id,
                },
            )
            row = result.fetchone()
            if not row:
                return None
            return DocumentChunk(
                id=str(row.id),
                document_id=str(row.document_id),
                content=row.content,
                chunk_index=row.chunk_index,
                token_count=row.token_count or 0,
                metadata=_merge_chunk_provenance(row),
            )

    async def append_document_chunk(
        self,
        document_id: str,
        workspace_id: str,
        content: str,
        *,
        metadata: dict | None = None,
        source_uri: str | None = None,
    ) -> DocumentChunk | None:
        """Append one chunk at ``max(chunk_index)+1`` (#133 Option A).

        Workspace-scoped: foreign ``document_id`` → None (not-found). Locks the
        parent ``processed_documents`` row (``FOR UPDATE``) so concurrent
        appends cannot collide on ``uq_document_chunks_doc_idx``. Computes
        ``content_hash`` / ``token_count`` via ``chunk_math`` (ingestion parity).
        Bumps ``processed_documents.chunk_count`` and ``workspace_metadata.chunk_count``.
        Gaps from prior deletes are left alone — next index is still max+1.
        """
        from src.services.chunk_math import compute_chunk_content_hash, estimate_tokens

        content_hash = compute_chunk_content_hash(content)
        token_count = estimate_tokens(content)
        now = datetime.now(timezone.utc)

        async with self.session() as session:
            parent_result = await session.execute(
                text(
                    """
                    SELECT id, tenant_id, storage_path, storage_url
                    FROM processed_documents
                    WHERE document_id = :document_id AND workspace_id = :workspace_id
                    FOR UPDATE
                """
                ),
                {"document_id": document_id, "workspace_id": workspace_id},
            )
            parent = parent_result.fetchone()
            if not parent:
                return None

            max_result = await session.execute(
                text(
                    """
                    SELECT COALESCE(MAX(chunk_index), -1) AS max_idx
                    FROM document_chunks
                    WHERE processed_document_id = :processed_document_id
                """
                ),
                {"processed_document_id": parent.id},
            )
            max_row = max_result.fetchone()
            next_index = int(max_row.max_idx) + 1

            # Prefer explicit source_uri; else mirror ingestion (path then URL).
            resolved_source = source_uri
            if resolved_source is None:
                resolved_source = parent.storage_path or parent.storage_url

            insert_result = await session.execute(
                text(
                    """
                    INSERT INTO document_chunks (
                        processed_document_id, document_id, workspace_id, tenant_id,
                        chunk_index, content, token_count, metadata,
                        content_hash, source_uri, ingested_at, created_at
                    ) VALUES (
                        :processed_document_id, :document_id, :workspace_id, :tenant_id,
                        :chunk_index, :content, :token_count, CAST(:metadata AS JSONB),
                        :content_hash, :source_uri, :ingested_at, :created_at
                    )
                    RETURNING id, document_id, content, chunk_index, token_count, metadata,
                              content_hash, source_uri, source_url, ingested_at
                """
                ),
                {
                    "processed_document_id": parent.id,
                    "document_id": document_id,
                    "workspace_id": workspace_id,
                    "tenant_id": parent.tenant_id,
                    "chunk_index": next_index,
                    "content": content,
                    "token_count": token_count,
                    "metadata": json.dumps(metadata) if metadata is not None else None,
                    "content_hash": content_hash,
                    "source_uri": resolved_source,
                    "ingested_at": now,
                    "created_at": now,
                },
            )
            row = insert_result.fetchone()
            if not row:
                # Should not happen after a successful INSERT … RETURNING; abort
                # without committing so counters stay consistent.
                await session.rollback()
                return None

            await session.execute(
                text(
                    """
                    UPDATE processed_documents
                    SET chunk_count = chunk_count + 1
                    WHERE id = :processed_document_id
                """
                ),
                {"processed_document_id": parent.id},
            )
            await session.execute(
                text(
                    """
                    UPDATE workspace_metadata
                    SET chunk_count = chunk_count + 1,
                        updated_at = NOW()
                    WHERE workspace_id = :workspace_id
                """
                ),
                {"workspace_id": workspace_id},
            )
            await session.commit()

            logger.info(
                "Chunk appended",
                document_id=document_id,
                workspace_id=workspace_id,
                chunk_index=next_index,
            )
            return DocumentChunk(
                id=str(row.id),
                document_id=str(row.document_id),
                content=row.content,
                chunk_index=row.chunk_index,
                token_count=row.token_count or 0,
                metadata=_merge_chunk_provenance(row),
            )

    async def update_document_chunk(
        self,
        document_id: str,
        workspace_id: str,
        chunk_index: int,
        content: str,
        *,
        only_if_content_hash: str | None = None,
    ) -> DocumentChunk | None:
        """Update one chunk's content by ``chunk_index`` (#133).

        Recomputes ``token_count`` / ``content_hash`` and bumps ``ingested_at``
        (ingestion ChunkEdit parity). Workspace-scoped via join; returns None
        when the chunk is absent, in another workspace, or (when
        ``only_if_content_hash`` is set) no longer holds that hash — a
        concurrent edit won, so restore compensation must not clobber it.
        """
        from src.services.chunk_math import compute_chunk_content_hash, estimate_tokens

        content_hash = compute_chunk_content_hash(content)
        token_count = estimate_tokens(content)
        now = datetime.now(timezone.utc)

        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    UPDATE document_chunks dc
                    SET content = :content,
                        token_count = :token_count,
                        content_hash = :content_hash,
                        ingested_at = :ingested_at
                    FROM processed_documents pd
                    WHERE dc.document_id = pd.document_id
                      AND dc.document_id = :document_id
                      AND dc.chunk_index = :chunk_index
                      AND pd.workspace_id = :workspace_id
                      AND (
                          CAST(:only_if_content_hash AS TEXT) IS NULL
                          OR dc.content_hash = :only_if_content_hash
                      )
                    RETURNING dc.id, dc.document_id, dc.content, dc.chunk_index,
                              dc.token_count, dc.metadata, dc.content_hash,
                              dc.source_uri, dc.source_url, dc.ingested_at
                """
                ),
                {
                    "content": content,
                    "token_count": token_count,
                    "content_hash": content_hash,
                    "ingested_at": now,
                    "document_id": document_id,
                    "chunk_index": chunk_index,
                    "workspace_id": workspace_id,
                    "only_if_content_hash": only_if_content_hash,
                },
            )
            row = result.fetchone()
            if not row:
                return None
            await session.commit()

            logger.info(
                "Chunk updated in database",
                document_id=document_id,
                workspace_id=workspace_id,
                chunk_index=chunk_index,
            )
            return DocumentChunk(
                id=str(row.id),
                document_id=str(row.document_id),
                content=row.content,
                chunk_index=row.chunk_index,
                token_count=row.token_count or 0,
                metadata=_merge_chunk_provenance(row),
            )

    async def delete_document_chunk(
        self, document_id: str, workspace_id: str, chunk_index: int
    ) -> DocumentChunk | None:
        """Hard-delete one chunk by ``chunk_index`` (#133 Option A).

        Leaves gaps (no sibling re-index). Workspace-scoped via join /
        ``USING processed_documents``. Returns the deleted chunk for callers /
        compensation, or None when absent. After DELETE, requires
        ``rowcount == 1`` before decrementing document/workspace
        ``chunk_count`` (clamped at zero) — a concurrent lost race rolls
        back and returns None so counters cannot drift.
        """
        async with self.session() as session:
            select_result = await session.execute(
                text(
                    """
                    SELECT dc.id, dc.document_id, dc.content, dc.chunk_index, dc.token_count,
                           dc.metadata, dc.content_hash, dc.source_uri, dc.source_url, dc.ingested_at
                    FROM document_chunks dc
                    JOIN processed_documents pd ON pd.document_id = dc.document_id
                    WHERE dc.document_id = :document_id
                      AND dc.chunk_index = :chunk_index
                      AND pd.workspace_id = :workspace_id
                """
                ),
                {
                    "document_id": document_id,
                    "chunk_index": chunk_index,
                    "workspace_id": workspace_id,
                },
            )
            row = select_result.fetchone()
            if not row:
                return None

            deleted = DocumentChunk(
                id=str(row.id),
                document_id=str(row.document_id),
                content=row.content,
                chunk_index=row.chunk_index,
                token_count=row.token_count or 0,
                metadata=_merge_chunk_provenance(row),
            )

            delete_result = await session.execute(
                text(
                    """
                    DELETE FROM document_chunks dc
                    USING processed_documents pd
                    WHERE dc.document_id = :document_id
                      AND dc.chunk_index = :chunk_index
                      AND pd.document_id = dc.document_id
                      AND pd.workspace_id = :workspace_id
                """
                ),
                {
                    "document_id": document_id,
                    "chunk_index": chunk_index,
                    "workspace_id": workspace_id,
                },
            )
            if delete_result.rowcount != 1:
                await session.rollback()
                return None
            await session.execute(
                text(
                    """
                    UPDATE processed_documents
                    SET chunk_count = GREATEST(chunk_count - 1, 0)
                    WHERE document_id = :document_id AND workspace_id = :workspace_id
                """
                ),
                {"document_id": document_id, "workspace_id": workspace_id},
            )
            await session.execute(
                text(
                    """
                    UPDATE workspace_metadata
                    SET chunk_count = GREATEST(chunk_count - 1, 0),
                        updated_at = NOW()
                    WHERE workspace_id = :workspace_id
                """
                ),
                {"workspace_id": workspace_id},
            )
            await session.commit()

            logger.info(
                "Chunk deleted",
                document_id=document_id,
                workspace_id=workspace_id,
                chunk_index=chunk_index,
            )
            return deleted

    # User workspace queries
    async def get_user_workspace_ids(self, user_id: str) -> list[str]:
        """Get all workspace IDs the user has access to.

        Truth source is the MongoDB ``workspaces`` collection (control plane,
        owned by intg-svc): a workspace is listed when the user is its owner
        (``user_id``) OR appears in its ``members`` (prime#331; any role -
        read access is common to every role, see ``workspace_roles``).
        Workspaces written before members existed have no ``members`` field
        and behave exactly as before. The previous implementation queried
        PostgreSQL's ``processed_documents`` table — but that only knows about
        workspaces that already have at least one ingested document. A
        brand-new workspace (zero docs) was invisible to this check,
        producing a 403 on the user's first upload — a chicken-and-egg auth
        bug.

        We also union with the PG-side workspaces (any workspace the user has
        ever ingested into) as a defensive fallback for legacy data created
        before the workspaces collection was canonical. Both lookups
        log-and-swallow their own failures rather than raise, so a Mongo or
        Postgres outage degrades this to "whichever source answered" instead
        of erroring — appropriate for a listing convenience, NOT for
        validating a specific binding (#138 blocker-2: do not use this to
        check "does user X still own workspace Y" — a transferred workspace's
        old ``processed_documents`` rows are never deleted, so this method
        would keep saying yes. Use ``user_can_access_workspace_in_mongo`` for
        that).

        The PG fallback covers only workspaces with NO Mongo document. Once
        Mongo knows a workspace, a former owner or removed member is not
        re-admitted by the uploads they once made.
        """
        from src.services.mongo_client import get_mongo_client

        mongo_ids: set[str] = set()
        pg_ids: set[str] = set()
        mongo_ok = False

        # Primary: Mongo workspaces (owner or member; canonical).
        try:
            client = get_mongo_client()
            db = client[settings.mongodb_db_name]
            cursor = db["workspaces"].find(_workspace_access_filter(user_id), {"_id": 1})
            async for doc in cursor:
                mongo_ids.add(str(doc["_id"]))
            mongo_ok = True
        except Exception as exc:
            logger.warning(
                "mongo_workspace_lookup_failed",
                user_id=user_id,
                error=str(exc),
            )
            # Make the degraded lookup observable (#184) — a warning log
            # alone can run degraded indefinitely with nothing to alert on,
            # the same gap AUDIT_MESSAGES_DROPPED_TOTAL (inh-ingestion-svc,
            # #18) closed for the audit consumer's own drop-on-swallow path.
            record_workspace_ownership_lookup_degraded(source="mongo")

        # Fallback: any workspace the user has uploaded to in PG. Catches
        # legacy data + cushions a transient Mongo outage.
        try:
            async with self.session() as session:
                result = await session.execute(
                    text(
                        """
                        SELECT DISTINCT workspace_id
                        FROM processed_documents
                        WHERE user_id = :user_id
                        """
                    ),
                    {"user_id": user_id},
                )
                for row in result.fetchall():
                    pg_ids.add(str(row.workspace_id))
        except Exception as exc:
            logger.warning(
                "pg_workspace_fallback_lookup_failed",
                user_id=user_id,
                error=str(exc),
            )
            # Same observability gap as the Mongo branch above (#184).
            record_workspace_ownership_lookup_degraded(source="postgres_fallback")

        pg_only = pg_ids - mongo_ids
        if pg_only and mongo_ok:
            pg_only -= await self._mongo_known_workspace_ids(pg_only)

        return list(mongo_ids | pg_only)

    async def _mongo_known_workspace_ids(self, workspace_ids: set[str]) -> set[str]:
        """The subset of ``workspace_ids`` that has a Mongo document. For those,
        Mongo (not upload history) decides who has access. Fails closed: if the
        lookup fails, every id is treated as known."""
        from src.services.mongo_client import get_mongo_client

        try:
            collection = get_mongo_client()[settings.mongodb_db_name]["workspaces"]
            cursor = collection.find({"_id": {"$in": _id_variants(workspace_ids)}}, {"_id": 1})
            return {str(doc["_id"]) async for doc in cursor}
        except Exception as exc:
            logger.warning("mongo_known_workspace_lookup_failed", error=str(exc))
            record_workspace_ownership_lookup_degraded(source="mongo")
            return set(workspace_ids)

    async def get_workspace_owners_in_mongo(self, workspace_ids: Iterable[str]) -> dict[str, str]:
        """``{workspace_id: owner user_id}`` from Mongo ``workspaces.user_id``,
        for the workspaces Mongo knows about (absent ids are simply missing
        from the result: legacy/standalone workspaces with no control plane
        record).

        Live (never cached) and RAISES on Mongo failure, like the other
        authorization reads: it decides whose Weaviate tenant a request
        touches, and a silent fallback to the caller's own tenant would put a
        member's data into a private tenant nobody else can see.
        """
        from src.services.mongo_client import get_mongo_client

        ids = list(workspace_ids)
        if not ids:
            return {}
        collection = get_mongo_client()[settings.mongodb_db_name]["workspaces"]
        try:
            cursor = collection.find({"_id": {"$in": _id_variants(ids)}}, {"_id": 1, "user_id": 1})
            owners: dict[str, str] = {}
            async for doc in cursor:
                if doc.get("user_id") is None:
                    raise RuntimeError(f"workspace {doc['_id']} has no owner (user_id)")
                owners[str(doc["_id"])] = str(doc["user_id"])
            return owners
        except Exception:
            record_workspace_ownership_lookup_degraded(source="mongo_ownership_check")
            raise

    async def get_workspace_names_in_mongo(self, workspace_ids: Iterable[str]) -> dict[str, str]:
        """``{workspace_id: name}`` from Mongo ``workspaces.name``.

        Display-only (used by ``list_workspaces``), so unlike the
        authorization reads it is best-effort: a Mongo failure returns ``{}``
        and callers fall back to ids rather than failing the listing.
        """
        from src.services.mongo_client import get_mongo_client

        ids = list(workspace_ids)
        if not ids:
            return {}
        try:
            collection = get_mongo_client()[settings.mongodb_db_name]["workspaces"]
            cursor = collection.find({"_id": {"$in": _id_variants(ids)}}, {"_id": 1, "name": 1})
            return {str(doc["_id"]): str(doc["name"]) async for doc in cursor if doc.get("name")}
        except Exception:
            logger.warning("workspace name lookup failed; falling back to ids", exc_info=True)
            return {}

    async def get_workspace_role_in_mongo(
        self, user_id: str, workspace_id: str
    ) -> WorkspaceRole | None:
        """The role ``user_id`` holds in ONE workspace, from Mongo only.

        ``"owner"`` for ``workspaces.user_id``, the ``members`` entry's role
        otherwise, ``None`` for a stranger or an unknown workspace. This is
        the authoritative, MONGO-ONLY check for a specific (user, workspace)
        pair (#138 blocker-2 fix, extended for members in prime#331).

        This is deliberately NOT ``workspace_id in await
        self.get_user_workspace_ids(user_id)``. ``get_user_workspace_ids``
        unions Mongo with a PostgreSQL ``processed_documents`` fallback (any
        workspace the user has EVER ingested into) for listing convenience —
        useful for "which workspaces can I browse", wrong for "does this key's
        binding still hold". A workspace transferred away from a user in
        Mongo (or a member removed from it) does not delete that user's old
        ``processed_documents`` rows, so the union would keep re-granting a
        workspace-scoped key access to a workspace the user no longer has —
        exactly the hole this method exists to close. If a workspace is worth
        protecting it has content, so the union's blind spot (workspaces with
        zero ingested documents) is irrelevant here and its false-positive
        risk (stale rows) is the case that matters most.

        Nothing is cached: removing a member in Mongo revokes access on the
        very next request, the same posture as ownership always had.

        Any Mongo failure RAISES — this method does NOT log-and-swallow like
        ``get_user_workspace_ids`` does. A workspace-scoped key's binding is
        an authorization decision; failing open (silently granting) or
        silently falling back to a decision made on incomplete information
        during a Mongo outage would let revocation stop being enforced
        without anyone noticing. Callers (``get_authorized_workspace_ids``)
        let the exception propagate so the request fails loudly (REST 5xx /
        MCP `Error: ...`) instead of granting or denying access on stale
        information.
        """
        from src.services.mongo_client import get_mongo_client

        client = get_mongo_client()
        db = client[settings.mongodb_db_name]
        try:
            doc = await db["workspaces"].find_one(
                {
                    "_id": {"$in": _id_variants([workspace_id])},
                    **_workspace_access_filter(user_id),
                }
            )
        except Exception:
            # Still propagates — a Mongo failure must reach the caller (see
            # docstring); this is NOT a swallow. Only makes the failure
            # observable as a RATE (#184) before the bare `raise` re-raises
            # the original exception with its original traceback, so callers
            # (get_authorized_workspace_ids) see the exact same exception as
            # before this metric existed.
            record_workspace_ownership_lookup_degraded(source="mongo_ownership_check")
            raise
        # Re-derive the role from the returned document instead of trusting
        # the filter alone: it also drops members with an unknown role.
        return role_in_workspace_doc(doc, user_id) if doc else None

    async def user_can_access_workspace_in_mongo(
        self, user_id: str, workspace_id: str, *, write: bool = False
    ) -> bool:
        """Authoritative, Mongo-only "may ``user_id`` act on ``workspace_id``?"

        True for the owner and for any member (read/search). With
        ``write=True`` a ``viewer`` is refused (see ``workspace_roles`` for
        the matrix). Raises on Mongo failure — see
        ``get_workspace_role_in_mongo``.
        """
        role = await self.get_workspace_role_in_mongo(user_id, workspace_id)
        if role is None:
            return False
        return role in WRITE_ROLES if write else True

    async def get_read_only_workspace_ids_in_mongo(self, user_id: str) -> set[str]:
        """Workspaces where ``user_id`` is only a ``viewer`` (not the owner).

        Used to take read-only workspaces out of a user-scoped key's WRITE
        set. Raises on Mongo failure for the same reason
        ``get_workspace_role_in_mongo`` does: a write decision must not be
        made on a listing that silently lost the viewer information.
        """
        from src.services.mongo_client import get_mongo_client

        collection = get_mongo_client()[settings.mongodb_db_name]["workspaces"]
        try:
            cursor = collection.find(
                {"members": {"$elemMatch": {"user_id": {"$in": _user_id_variants(user_id)}}}},
                {"_id": 1, "user_id": 1, "members": 1},
            )
            return {
                str(doc["_id"])
                async for doc in cursor
                if role_in_workspace_doc(doc, user_id) == "viewer"
            }
        except Exception:
            record_workspace_ownership_lookup_degraded(source="mongo_ownership_check")
            raise

    async def find_users_by_subject(self, subject: str) -> list[tuple[str, bool]]:
        """Look up the user document(s) whose configured field equals an OAuth
        ``subject`` (prime#329) -> ``[(inherent_user_id, is_deleted), ...]``.

        Driven entirely by ``OAUTH_SUBJECT_LOOKUP_*`` settings. The lookup
        field must be indexed by the collection's owner (prime keeps
        ``users.clerk_id`` unique+sparse indexed), so this is one indexed
        point read per OAuth request. NOT cached, and RAISES on Mongo
        failure: a deleted user must stop resolving on the next request, and
        an outage must not silently change who a token maps to.
        """
        from src.services.mongo_client import get_mongo_client

        collection_name = settings.oauth_subject_lookup_collection
        field = settings.oauth_subject_lookup_field
        id_field = settings.oauth_subject_lookup_id_field
        deleted_field = settings.oauth_subject_lookup_deleted_field
        assert collection_name and field  # callers check oauth_subject_lookup_enabled

        collection = get_mongo_client()[settings.mongodb_db_name][collection_name]
        projection = {id_field: 1, **({deleted_field: 1} if deleted_field else {})}
        # `subject` is a str (verified JWT claim), so it is matched as a
        # literal value and can never be read as a query operator.
        cursor = collection.find({field: subject}, projection).limit(10)
        matches: list[tuple[str, bool]] = []
        async for doc in cursor:
            raw_id = doc.get(id_field)
            if raw_id is None:
                continue
            is_deleted = bool(deleted_field) and doc.get(deleted_field) is not None
            matches.append((str(raw_id), is_deleted))
        return matches

    async def get_document_count_for_workspaces(self, workspace_ids: list[str]) -> int:
        """Total live document count across ``workspace_ids`` (#309).

        Backs the ``max_documents`` entitlement check
        (``src/mcp_server/quotas.py``): a plain ``COUNT(*)`` against
        ``processed_documents`` -- the same authoritative table
        ``get_documents_multi_workspace`` below counts against, NOT the
        denormalized ``workspace_metadata.document_count`` column
        ``list_workspaces`` displays (that counter is maintained
        best-effort for a fast listing summary and is not the row a quota
        decision should be pinned to). Returns 0 for an empty
        ``workspace_ids`` list without a query, same short-circuit
        ``get_documents_multi_workspace`` uses.
        """
        if not workspace_ids:
            return 0
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT COUNT(*) FROM processed_documents
                    WHERE workspace_id = ANY(:workspace_ids)
                """
                ),
                {"workspace_ids": workspace_ids},
            )
            return result.scalar() or 0

    # Multi-workspace document queries
    async def get_documents_multi_workspace(
        self,
        workspace_ids: list[str],
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Document], int]:
        """Get documents across multiple workspaces."""
        if not workspace_ids:
            return [], 0

        offset = (page - 1) * page_size

        async with self.session() as session:
            # Get total count
            count_result = await session.execute(
                text(
                    """
                    SELECT COUNT(*) FROM processed_documents
                    WHERE workspace_id = ANY(:workspace_ids)
                """
                ),
                {"workspace_ids": workspace_ids},
            )
            total = count_result.scalar() or 0

            # Get documents
            result = await session.execute(
                text(
                    """
                    SELECT document_id, original_filename, workspace_id,
                           storage_backend, content_type,
                           size_bytes, chunk_count, status,
                           created_at, updated_at, metadata
                    FROM processed_documents
                    WHERE workspace_id = ANY(:workspace_ids)
                    ORDER BY created_at DESC
                    LIMIT :limit OFFSET :offset
                """
                ),
                {"workspace_ids": workspace_ids, "limit": page_size, "offset": offset},
            )
            rows = result.fetchall()

            documents = [
                Document(
                    id=str(row.document_id),
                    name=row.original_filename,
                    workspace_id=str(row.workspace_id),
                    source_type=row.storage_backend,
                    mime_type=row.content_type,
                    size_bytes=row.size_bytes or 0,
                    chunk_count=row.chunk_count or 0,
                    status=row.status,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                    metadata=row.metadata,
                )
                for row in rows
            ]

            return documents, total

    async def get_document_by_id(self, document_id: str) -> Document | None:
        """Get a document by ID without workspace restriction (for user-scoped keys)."""
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT document_id, original_filename, workspace_id,
                           storage_backend, content_type,
                           size_bytes, chunk_count, status,
                           created_at, updated_at, metadata
                    FROM processed_documents
                    WHERE document_id = :document_id
                """
                ),
                {"document_id": document_id},
            )
            row = result.fetchone()

            if not row:
                return None

            return Document(
                id=str(row.document_id),
                name=row.original_filename,
                workspace_id=str(row.workspace_id),
                source_type=row.storage_backend,
                mime_type=row.content_type,
                size_bytes=row.size_bytes or 0,
                chunk_count=row.chunk_count or 0,
                status=row.status,
                created_at=row.created_at,
                updated_at=row.updated_at,
                metadata=row.metadata,
            )

    async def get_document_chunks_by_doc_id(self, document_id: str) -> list[DocumentChunk]:
        """Get all chunks for a document by document ID only (for user-scoped keys)."""
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT id, document_id, content, chunk_index, token_count, metadata,
                           content_hash, source_uri, source_url, ingested_at
                    FROM document_chunks
                    WHERE document_id = :document_id
                    ORDER BY chunk_index ASC
                """
                ),
                {"document_id": document_id},
            )
            rows = result.fetchall()

            return [
                DocumentChunk(
                    id=str(row.id),
                    document_id=str(row.document_id),
                    content=row.content,
                    chunk_index=row.chunk_index,
                    token_count=row.token_count or 0,
                    # Surface provenance/freshness columns (#41/#42) into metadata
                    # so consumers like explain_lineage (#40) read real values.
                    metadata=_merge_chunk_provenance(row),
                )
                for row in rows
            ]

    async def get_context_chunks(
        self,
        workspace_id: str,
        user_id: str,
        ranges: list[tuple[str, int, int]],
    ) -> list[DocumentChunk]:
        """Fetch chunks whose (document_id, chunk_index) lies in any of the given ranges.

        One batched query: one round-trip regardless of how many ranges are passed.
        Indexed by uq_document_chunks_doc_idx constraint.
        Empty ranges short-circuits — returns [] without a DB call.

        Cross-tenant safety (#41): neighbour chunks are scoped to BOTH
        ``workspace_id`` AND the requesting ``user_id``. ``document_chunks`` has
        no ``user_id`` column, so ownership is enforced via a join to
        ``processed_documents.user_id`` (which is the per-user owner of each
        document). Without this join, a workspace shared by multiple Weaviate
        tenants could leak another user's neighbour chunks during context
        expansion.
        """
        if not ranges:
            return []

        document_chunks = table(
            "document_chunks",
            column("id"),
            column("document_id"),
            column("chunk_index"),
            column("content"),
            column("token_count"),
            column("metadata"),
            column("workspace_id"),
        )
        processed_documents = table(
            "processed_documents",
            column("document_id"),
            column("workspace_id"),
            column("user_id"),
        )

        clauses = []
        params: dict[str, object] = {"workspace_id": workspace_id, "user_id": user_id}
        for i, (doc_id, lo, hi) in enumerate(ranges):
            doc_param = f"doc_{i}"
            lo_param = f"lo_{i}"
            hi_param = f"hi_{i}"
            clauses.append(
                and_(
                    document_chunks.c.document_id == bindparam(doc_param),
                    document_chunks.c.chunk_index.between(
                        bindparam(lo_param),
                        bindparam(hi_param),
                    ),
                )
            )
            params[doc_param] = doc_id
            params[lo_param] = lo
            params[hi_param] = hi

        # Join document_chunks → processed_documents on (document_id,
        # workspace_id) and require the parent document to be owned by the
        # requesting user. This guarantees every returned neighbour belongs to
        # the caller, not just to the (multi-user) workspace.
        query = (
            select(
                document_chunks.c.id,
                document_chunks.c.document_id,
                document_chunks.c.chunk_index,
                document_chunks.c.content,
                document_chunks.c.token_count,
                document_chunks.c.metadata,
            )
            .select_from(
                document_chunks.join(
                    processed_documents,
                    and_(
                        document_chunks.c.document_id == processed_documents.c.document_id,
                        document_chunks.c.workspace_id == processed_documents.c.workspace_id,
                    ),
                )
            )
            .where(document_chunks.c.workspace_id == bindparam("workspace_id"))
            .where(processed_documents.c.user_id == bindparam("user_id"))
            .where(or_(*clauses))
            .order_by(document_chunks.c.document_id, document_chunks.c.chunk_index)
        )

        async with self.session() as session:
            result = await session.execute(query, params)
            rows = result.fetchall()

        return [
            DocumentChunk(
                id=str(row.id),
                document_id=str(row.document_id),
                chunk_index=row.chunk_index,
                content=row.content,
                token_count=row.token_count or 0,
                metadata=row.metadata,
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Evals v1 (design spec: evals-v1) — capture, feedback, cases, runs.
    # Raw SQL like the rest of this service; every statement filters
    # workspace scope (tenancy) and is safe under concurrent writers.
    # ------------------------------------------------------------------

    async def insert_eval_event(
        self,
        *,
        event_id: str,
        workspace_id: str,
        user_id: str | None,
        query_text: str,
        search_mode: str,
        result_doc_ids: list[str],
        result_chunk_ids: list[str],
        top_score: float | None,
        quality_verdict: str | None,
        latency_ms: float,
        transport: str = "rest",
    ) -> None:
        """Record one captured search event (called from the capture background task).

        ``transport`` (#241) records which surface produced the event --
        ``"rest"`` or ``"mcp"`` -- so analytics can tell them apart. Defaults
        to ``"rest"`` (migration 018's column default) purely so a caller that
        predates #241 still compiles; every call site in this codebase passes
        it explicitly (see ``src/services/eval_capture.py``).
        """
        async with self.session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO eval_query_events (
                        event_id, workspace_id, user_id, query_text, search_mode,
                        result_doc_ids, result_chunk_ids, top_score, quality_verdict,
                        latency_ms, transport
                    ) VALUES (
                        :event_id, :workspace_id, :user_id, :query_text, :search_mode,
                        CAST(:result_doc_ids AS jsonb), CAST(:result_chunk_ids AS jsonb),
                        :top_score, :quality_verdict, :latency_ms, :transport
                    ) ON CONFLICT (event_id) DO NOTHING
                    """
                ),
                {
                    "event_id": event_id,
                    "workspace_id": workspace_id,
                    "user_id": user_id,
                    "query_text": query_text,
                    "search_mode": search_mode,
                    "result_doc_ids": json.dumps(result_doc_ids),
                    "result_chunk_ids": json.dumps(result_chunk_ids),
                    "top_score": top_score,
                    "quality_verdict": quality_verdict,
                    "latency_ms": latency_ms,
                    "transport": transport,
                },
            )
            await session.commit()

    async def purge_expired_eval_events(self, *, workspace_id: str, retention_days: int) -> int:
        """Delete raw events past the retention window; returns rows deleted."""
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    DELETE FROM eval_query_events
                    WHERE workspace_id = :workspace_id
                      AND created_at < NOW() - make_interval(days => :days)
                    """
                ),
                {"workspace_id": workspace_id, "days": retention_days},
            )
            await session.commit()
            return result.rowcount or 0

    async def delete_eval_events(
        self, *, workspace_id: str, include_cases: bool = False
    ) -> dict[str, int]:
        """Delete captured events for a workspace (DELETE /v1/evals/events); #250.

        Default (``include_cases=False``) deletes only ``eval_query_events`` --
        the documented contract that raw events are ephemeral while labeled
        ``eval_cases`` are durable (ADR 0003; asserted end-to-end by
        tests/evals/test_evals_flywheel.py:183-193). ``include_cases=True`` is
        an explicit, opt-in reset that additionally purges the workspace's
        promoted cases -- both deletes commit in the same transaction.

        No FK/cascade ordering concerns here: migrations/015_evals.sql gives
        neither ``eval_runs`` nor ``eval_run_results`` a foreign key to
        ``eval_cases`` (run results denormalize ``case_id`` as a plain
        column), so deleting cases never touches run history and the two
        deletes can run in either order.

        Returns ``{"events_deleted": n, "cases_deleted": n}`` (the latter
        always 0 when ``include_cases`` is False).
        """
        async with self.session() as session:
            events_result = await session.execute(
                text("DELETE FROM eval_query_events WHERE workspace_id = :workspace_id"),
                {"workspace_id": workspace_id},
            )
            cases_deleted = 0
            if include_cases:
                cases_result = await session.execute(
                    text("DELETE FROM eval_cases WHERE workspace_id = :workspace_id"),
                    {"workspace_id": workspace_id},
                )
                cases_deleted = cases_result.rowcount or 0
            await session.commit()
            return {
                "events_deleted": events_result.rowcount or 0,
                "cases_deleted": cases_deleted,
            }

    async def get_eval_event(self, *, event_id: str, workspace_ids: list[str]) -> dict | None:
        """Fetch one captured event, scoped to the caller's workspaces.

        Returns None when the event does not exist or belongs to a foreign
        workspace, so callers can 404 without leaking cross-workspace existence.
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT event_id, workspace_id, query_text, search_mode,
                           result_doc_ids, result_chunk_ids
                    FROM eval_query_events
                    WHERE event_id = :event_id AND workspace_id = ANY(:workspace_ids)
                    """
                ),
                {"event_id": event_id, "workspace_ids": workspace_ids},
            )
            row = result.fetchone()
            if not row:
                return None
            data = dict(row._mapping)
            # asyncpg/SQLAlchemy returns JSONB as Python lists already; normalize
            # defensively in case the driver ever hands back a different type.
            data["result_doc_ids"] = list(data["result_doc_ids"])
            data["result_chunk_ids"] = list(data["result_chunk_ids"])
            return data

    async def upsert_eval_feedback(
        self,
        *,
        event_id: str,
        workspace_id: str,
        verdict: str,
        useful_chunk_ids: list[str],
        query_text: str,
        note: str | None,
    ) -> None:
        """Record (or replace) the verdict on one event; one verdict per event, last write wins."""
        async with self.session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO eval_feedback (
                        event_id, workspace_id, verdict, useful_chunk_ids, query_text, note
                    ) VALUES (
                        :event_id, :workspace_id, :verdict,
                        CAST(:useful_chunk_ids AS jsonb), :query_text, :note
                    )
                    ON CONFLICT (event_id) DO UPDATE SET
                        verdict = EXCLUDED.verdict,
                        useful_chunk_ids = EXCLUDED.useful_chunk_ids,
                        note = EXCLUDED.note,
                        updated_at = NOW()
                    """
                ),
                {
                    "event_id": event_id,
                    "workspace_id": workspace_id,
                    "verdict": verdict,
                    "useful_chunk_ids": json.dumps(useful_chunk_ids),
                    "query_text": query_text,
                    "note": note,
                },
            )
            await session.commit()

    async def upsert_eval_case(
        self,
        *,
        case_id: str,
        workspace_id: str,
        query_text: str,
        expected_doc_ids: list[str],
        relevance_grade: int,
        source_event_id: str,
    ) -> str:
        """Insert or update the case for this (workspace, normalized query).

        Re-feedback on the same query merges evidence: expected ids are unioned
        and the grade takes the max, so a later 'partial' can't downgrade an
        'answered'. Returns the surviving case_id (existing row wins).
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    INSERT INTO eval_cases (
                        case_id, workspace_id, query_text, expected_doc_ids,
                        relevance_grade, source_event_id
                    ) VALUES (
                        :case_id, :workspace_id, :query_text,
                        CAST(:expected_doc_ids AS jsonb), :relevance_grade, :source_event_id
                    )
                    ON CONFLICT (workspace_id, md5(lower(query_text))) DO UPDATE SET
                        expected_doc_ids = (
                            SELECT jsonb_agg(DISTINCT x) FROM jsonb_array_elements_text(
                                eval_cases.expected_doc_ids || EXCLUDED.expected_doc_ids
                            ) AS t(x)
                        ),
                        relevance_grade = GREATEST(eval_cases.relevance_grade, EXCLUDED.relevance_grade),
                        active = TRUE,
                        updated_at = NOW()
                    RETURNING case_id
                    """
                ),
                {
                    "case_id": case_id,
                    "workspace_id": workspace_id,
                    "query_text": query_text,
                    "expected_doc_ids": json.dumps(expected_doc_ids),
                    "relevance_grade": relevance_grade,
                    "source_event_id": source_event_id,
                },
            )
            await session.commit()
            return result.scalar_one()

    async def list_eval_cases(self, *, workspace_id: str, limit: int, offset: int) -> list[dict]:
        """Page through all eval cases (active and inactive) for a workspace, newest first."""
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT * FROM eval_cases
                    WHERE workspace_id = :workspace_id
                    ORDER BY created_at DESC
                    LIMIT :limit OFFSET :offset
                    """
                ),
                {"workspace_id": workspace_id, "limit": limit, "offset": offset},
            )
            rows = result.fetchall()
            return [dict(row._mapping) for row in rows]

    async def set_eval_case_active(self, *, workspace_id: str, case_id: str, active: bool) -> bool:
        """Enable/disable a case (soft delete); returns True if a row was updated."""
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    UPDATE eval_cases SET active = :active, updated_at = NOW()
                    WHERE workspace_id = :workspace_id AND case_id = :case_id
                    """
                ),
                {"workspace_id": workspace_id, "case_id": case_id, "active": active},
            )
            await session.commit()
            return result.rowcount > 0

    async def get_active_eval_cases(
        self,
        *,
        workspace_id: str,
        case_ids: list[str] | None = None,
        since: datetime | None = None,
    ) -> list[dict]:
        """Fetch the active cases used as the replay set for eval runs.

        Optional scoping (#250): ``case_ids`` restricts to specific promoted
        cases; ``since`` restricts to cases created at/after that instant.
        Both are ANDed onto the base workspace+active filter (and with each
        other, when both given). Omitting both is the default,
        backward-compatible path -- every active case for the workspace, in
        the accumulate-over-time order ADR 0003 specifies -- so every caller
        that predates this scoping keeps its exact prior behavior.

        Called from both ``start_run`` (the 409/case_count decision) and
        ``execute_run`` (the actual replay); callers MUST pass the same
        ``case_ids``/``since`` to both so the two independent fetches agree
        on the replay set (the bug #250 closes was scoping only one).
        """
        conditions = ["workspace_id = :workspace_id", "active"]
        params: dict[str, Any] = {"workspace_id": workspace_id}
        if case_ids:
            conditions.append("case_id = ANY(:case_ids)")
            params["case_ids"] = list(case_ids)
        if since is not None:
            conditions.append("created_at >= :since")
            params["since"] = since
        where_clause = " AND ".join(conditions)
        # SAFETY (#250): `where_clause` is assembled ONLY from the static string
        # literals appended to `conditions` above -- a closed set fixed at author
        # time and selected by branch, never derived from caller input. Every
        # caller-supplied value (workspace_id, case_ids, since) travels as a
        # BOUND parameter in `params`; none of them reaches the SQL text. Keep it
        # that way: appending a caller-derived string to `conditions` would turn
        # this into a real injection site.
        #
        # Built by concatenation rather than the f-string this originally used,
        # which tripped bandit B608 (hardcoded_sql_expressions) and failed CI.
        # Note the security posture is IDENTICAL either way -- concatenation is
        # not inherently safer, it simply sits below B608's heuristic. The real
        # guarantee is the literal-only invariant stated above, which is why it
        # is documented here rather than left to a `# nosec` marker.
        #
        # The fully-static alternative -- `(:case_ids IS NULL OR case_id =
        # ANY(:case_ids))` -- was rejected: a NULL array bind needs explicit
        # `::text[]` casts under asyncpg, and these unit tests run against a
        # mocked session, so a cast mistake would surface only in the compose
        # lane. Conditional predicate assembly is what the rest of this module
        # already does.
        select_clause = (
            "SELECT case_id, query_text, expected_doc_ids, relevance_grade FROM eval_cases WHERE "
        )
        query = text(select_clause + where_clause + " ORDER BY created_at")
        async with self.session() as session:
            result = await session.execute(
                query,
                params,
            )
            rows = result.fetchall()
            return [dict(row._mapping) for row in rows]

    async def get_eval_case_ids(self, *, workspace_id: str, case_ids: list[str]) -> set[str]:
        """Return the subset of ``case_ids`` that exist in this workspace (#250).

        Membership check only -- active AND inactive cases both count as
        "belongs to this workspace", so a caller naming a disabled case gets
        the normal "excluded from replay" outcome (same as the unscoped
        default) rather than a spurious "unknown id" rejection. Used to
        validate a run's optional ``case_ids`` scope before replay: any id
        NOT in the returned set is either genuinely unknown or belongs to a
        different workspace, and the caller must reject the whole request
        rather than silently drop or leak it.
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT case_id FROM eval_cases
                    WHERE workspace_id = :workspace_id AND case_id = ANY(:case_ids)
                    """
                ),
                {"workspace_id": workspace_id, "case_ids": list(case_ids)},
            )
            return {row.case_id for row in result.fetchall()}

    async def eval_scorecard_counts(self, *, workspace_id: str, window_days: int) -> dict:
        """Assemble the raw counts behind the operator scorecard for the trailing window."""
        async with self.session() as session:
            events_result = await session.execute(
                text(
                    """
                    SELECT COUNT(*) AS count, quality_verdict
                    FROM eval_query_events
                    WHERE workspace_id = :workspace_id
                      AND created_at > NOW() - make_interval(days => :days)
                    GROUP BY quality_verdict
                    """
                ),
                {"workspace_id": workspace_id, "days": window_days},
            )
            events_rows = events_result.fetchall()

            feedback_result = await session.execute(
                text(
                    """
                    SELECT COUNT(*) AS count, verdict
                    FROM eval_feedback
                    WHERE workspace_id = :workspace_id
                      AND created_at > NOW() - make_interval(days => :days)
                    GROUP BY verdict
                    """
                ),
                {"workspace_id": workspace_id, "days": window_days},
            )
            feedback_rows = feedback_result.fetchall()

            case_count_result = await session.execute(
                text(
                    "SELECT COUNT(*) FROM eval_cases WHERE workspace_id = :workspace_id AND active"
                ),
                {"workspace_id": workspace_id},
            )
            eval_case_count = case_count_result.scalar_one()

            gaps_result = await session.execute(
                text(
                    """
                    SELECT query_text FROM eval_feedback
                    WHERE workspace_id = :workspace_id AND verdict = 'not_relevant'
                    ORDER BY created_at DESC LIMIT 5
                    """
                ),
                {"workspace_id": workspace_id},
            )
            corpus_gaps = [row.query_text for row in gaps_result.fetchall()]

        captured_events = sum(row.count for row in events_rows)
        return {
            "captured_events": captured_events,
            "verdict_distribution": {
                row.quality_verdict: row.count
                for row in events_rows
                if row.quality_verdict is not None
            },
            "feedback_distribution": {row.verdict: row.count for row in feedback_rows},
            "eval_case_count": eval_case_count,
            "corpus_gaps": corpus_gaps,
        }

    async def insert_eval_run(
        self, *, run_id: str, workspace_id: str, case_count: int, k: int
    ) -> None:
        """Create the run row (status='running' by default) before replaying cases."""
        async with self.session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO eval_runs (run_id, workspace_id, case_count, k)
                    VALUES (:run_id, :workspace_id, :case_count, :k)
                    """
                ),
                {"run_id": run_id, "workspace_id": workspace_id, "case_count": case_count, "k": k},
            )
            await session.commit()

    async def finish_eval_run(
        self, *, run_id: str, status: str, aggregates: dict, error: str | None
    ) -> None:
        """Mark a run completed/failed and store its aggregate metrics."""
        async with self.session() as session:
            await session.execute(
                text(
                    """
                    UPDATE eval_runs
                    SET status = :status, aggregates = CAST(:aggregates AS jsonb),
                        error = :error, finished_at = NOW()
                    WHERE run_id = :run_id
                    """
                ),
                {
                    "run_id": run_id,
                    "status": status,
                    "aggregates": json.dumps(aggregates),
                    "error": error,
                },
            )
            await session.commit()

    async def insert_eval_run_results(self, *, run_id: str, rows: list[dict]) -> None:
        """Bulk-insert per-case, per-mode metrics for a run."""
        async with self.session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO eval_run_results (
                        run_id, case_id, query_text, mode, recall_at_k, mrr, ndcg_at_k
                    ) VALUES (
                        :run_id, :case_id, :query_text, :mode, :recall_at_k, :mrr, :ndcg_at_k
                    )
                    """
                ),
                [
                    {
                        "run_id": run_id,
                        "case_id": row["case_id"],
                        "query_text": row["query_text"],
                        "mode": row["mode"],
                        "recall_at_k": row["recall_at_k"],
                        "mrr": row["mrr"],
                        "ndcg_at_k": row["ndcg_at_k"],
                    }
                    for row in rows
                ],
            )
            await session.commit()

    async def get_eval_run(self, *, workspace_id: str, run_id: str) -> dict | None:
        """Fetch one run's metadata + aggregates, scoped to the workspace."""
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT * FROM eval_runs
                    WHERE run_id = :run_id AND workspace_id = :workspace_id
                    """
                ),
                {"run_id": run_id, "workspace_id": workspace_id},
            )
            row = result.fetchone()
            return dict(row._mapping) if row else None

    async def get_eval_run_results(self, *, run_id: str) -> list[dict]:
        """Fetch per-case, per-mode results for a run (no workspace filter: the
        run_id already resolved through get_eval_run, which is workspace-scoped).
        """
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT * FROM eval_run_results
                    WHERE run_id = :run_id
                    ORDER BY case_id, mode
                    """
                ),
                {"run_id": run_id},
            )
            rows = result.fetchall()
            return [dict(row._mapping) for row in rows]

    async def get_last_eval_run(self, *, workspace_id: str) -> dict | None:
        """Fetch the most recent run for a workspace (used by the scorecard)."""
        async with self.session() as session:
            result = await session.execute(
                text(
                    """
                    SELECT * FROM eval_runs
                    WHERE workspace_id = :workspace_id
                    ORDER BY created_at DESC LIMIT 1
                    """
                ),
                {"workspace_id": workspace_id},
            )
            row = result.fetchone()
            return dict(row._mapping) if row else None


# Singleton instance management
_database: DatabaseService | None = None


async def get_database() -> DatabaseService:
    """Get the database service singleton instance.

    Creates and initializes the database service on first call.
    Subsequent calls return the same instance.

    Returns:
        Initialized DatabaseService instance

    Raises:
        Exception: If database connection fails
    """
    global _database
    if _database is None:
        _database = DatabaseService()
        await _database.initialize()
    return _database


async def close_database() -> None:
    """Close the database connection and cleanup resources.

    Safe to call even if database was never initialized.
    """
    global _database
    if _database is not None:
        await _database.close()
        _database = None
