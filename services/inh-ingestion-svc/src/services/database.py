"""Database service for PostgreSQL with document storage and multi-tenancy support."""

import enum
import hashlib
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import structlog
from inh_contracts.conversation import USER_TAGS_AT_KEY
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    ColumnElement,
    DateTime,
    Engine,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    and_,
    case,
    create_engine,
    exists,
    func,
    literal,
    or_,
    select,
    text,
    type_coerce,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker
from temporalio.exceptions import ApplicationError

from src.config.settings import Settings
from src.models.document import DocumentChunk, DocumentUploadMessage

logger = structlog.get_logger(__name__)


class DocumentStatus(enum.StrEnum):
    """Document processing status."""

    PENDING = "pending"
    PROCESSING = "processing"
    PROCESSED = "processed"
    FAILED = "failed"
    DELETED = "deleted"


class TenantStatus(enum.StrEnum):
    """Tenant status for lifecycle management."""

    ACTIVE = "active"
    INACTIVE = "inactive"
    SUSPENDED = "suspended"


class StorageBackendType(enum.StrEnum):
    """Storage backend types."""

    LOCAL = "local"
    GCS = "gcs"
    S3 = "s3"
    AZURE = "azure"


class WorkspacePurgedError(ApplicationError):
    """A write was refused because its workspace is being, or was, purged (#450).

    Non-retryable: a purge is never undone.
    """

    def __init__(self, workspace_id: str) -> None:
        super().__init__(
            f"Workspace {workspace_id!r} is purged; the write is refused",
            type="WorkspacePurgedError",
            non_retryable=True,
        )


# Advisory-lock namespace for `DatabaseService._workspace_is_purged`.
_PURGE_LOCK = 395


def purge_coverage(counts_after: dict[str, int]) -> dict[str, list[str]]:
    """Which stores a purge counted, and which hold data it never looked at (#450).

    `verified` speaks only for `checked_stores`.
    """
    # Uploads: receipts from before #464, and backends other than S3.
    known_gaps = ("uploaded_files", "audit_logs")
    return {
        "checked_stores": sorted(counts_after),
        "not_checked": [store for store in known_gaps if store not in counts_after],
    }


# Kept inside the receipt's `counts_after` JSON, which saves a migration.
_FILES_BUCKET = "uploaded_files_bucket"


def _purge_receipt(row: Mapping[str, Any]) -> dict[str, Any]:
    """A receipt row as callers see it: `counts_after` holds only counts."""
    counts_after = dict(row["counts_after"])
    bucket = counts_after.pop(_FILES_BUCKET, None)
    return {
        **row,
        "counts_after": counts_after,
        _FILES_BUCKET: bucket,
        **purge_coverage(counts_after),
    }


@dataclass
class StoreProcessedDocumentInfo:
    """Mutable out-parameter for `store_processed_document` (#364).

    `store_processed_document` already computes, purely internally, whether
    its upsert INSERTed a brand-new `processed_documents` row or found one
    already there and went through `DO UPDATE` instead (`row_was_inserted`,
    derived from Postgres's `(xmax = 0)` idiom -- see that method's inline
    comment) -- it only ever used the signal to keep `size_bytes` idempotent
    on append. Passing an instance of this class as `result_info` lets a
    caller read that SAME signal back out after the call returns, instead of
    tracking its own "have I already created this document" flag in memory,
    which is exactly the bug #364 fixes: ConversationMemoryWorkflow's
    `self._document_created` went stale the moment `DELETE
    /v1/conversations/{external_id}` removed the row out from under a still-
    running workflow, permanently under-counting `workspace_metadata.
    document_count` from the next flush on. Deriving the signal from what
    the database actually did, in the SAME transaction as the write,
    survives that interleaving by construction.
    """

    row_was_inserted: bool = False


class DatabaseService:
    """Database service for PostgreSQL operations with document storage and multi-tenancy.

    Schema Design:
    ==============

    tenants (user-level tenant registry)
    workspace_metadata (workspace-level metadata and stats)
    processed_documents (parent table)
    └── document_chunks (child table, FK → processed_documents.id)

    This schema:
    - Supports multi-tenancy with user-level tenants
    - Uses proper foreign key constraints with CASCADE delete
    - Uses integer primary keys for performance
    - Indexes on frequently queried columns
    """

    # Dead-letter statuses that a later SUCCESSFUL ingestion of the same
    # document supersedes (#249, widened by #287) -- equivalently, the
    # statuses from which a retry is still permitted. Those two readings
    # MUST stay the same set: `resolve_dead_letter_jobs_for_document`
    # narrows rows out of it on success precisely so the retry route's 409
    # guard (`api/app.py`) then refuses to replay a stale payload over the
    # repaired document. Public because that route reads it too.
    #
    # Deliberately excludes:
    #   'abandoned' -- an operator explicitly gave up on this failure;
    #                  resolving it would erase that decision.
    #   'resolved'  -- already terminal; re-writing it would churn
    #                  ``resolved_at`` to the wrong (later) timestamp.
    #   'superseded', 'expired' -- see reconcile_dead_letter_jobs (#370).
    DEAD_LETTER_UNRESOLVED_STATUSES = ("pending", "retrying")

    # error_type prefix of rows written by ConversationMemoryWorkflow. They hold
    # a batch of turns, not an upload event, so they cannot be replayed (#370).
    CONVERSATION_ERROR_TYPE_PREFIX = "conversation_flush_"

    # Key added to a dead-letter row's original_message when the document row
    # existed as the failure was recorded. Only with this proof does a missing
    # document row mean "deleted": the row is also missing when it was never
    # created, e.g. after a database outage at the start of the run (#370).
    DOCUMENT_EXISTED_KEY = "_document_existed"

    def __init__(self, settings: Settings):
        """Initialize database service."""
        self.settings = settings
        self.engine: Engine | None = None
        self.SessionLocal: sessionmaker | None = None
        self.metadata = MetaData()

        # Define tables with proper relationships
        self._define_tables()

    def _define_tables(self) -> None:
        """Define all database tables."""

        # Tenants table: User-level tenant registry
        self.tenants = Table(
            "tenants",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column("user_id", String(100), nullable=False, unique=True),
            Column("status", String(20), nullable=False, default="active"),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            Column(
                "updated_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            Column(
                "last_activity_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            Column("metadata", JSONB, nullable=True, default={}),
            Index("idx_tenants_status", "status"),
            Index("idx_tenants_last_activity", "last_activity_at"),
        )

        # Workspace metadata table: Workspace-level stats and config
        self.workspace_metadata = Table(
            "workspace_metadata",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column("workspace_id", String(100), nullable=False, unique=True),
            # fk_workspace_tenant (migration 012): kept in sync with the raw
            # SQL migration so ensure_schema() (test-only; production always
            # provisions via scripts/migrations/*.sql, never calls this) does
            # not silently diverge from the real, migrated schema again.
            Column(
                "user_id",
                String(100),
                ForeignKey("tenants.user_id", ondelete="CASCADE", name="fk_workspace_tenant"),
                nullable=False,
            ),
            Column("weaviate_collection", String(200), nullable=True),
            Column("document_count", Integer, nullable=False, default=0),
            Column("chunk_count", Integer, nullable=False, default=0),
            Column("total_size_bytes", BigInteger, nullable=False, default=0),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            Column(
                "updated_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            Column("metadata", JSONB, nullable=True, default={}),
            Index("idx_workspace_metadata_user_id", "user_id"),
        )

        # Idempotency ledger for workspace stat increments (#7): each workflow
        # run applies its deltas at most once. See migration 011.
        self.workspace_stats_ledger = Table(
            "workspace_stats_ledger",
            self.metadata,
            Column("workflow_run_id", String, primary_key=True),
            Column("workspace_id", String, nullable=False),
            Column(
                "applied_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
                # Match migration 011 so raw-SQL ledger inserts (which skip the
                # Python-side default) also work on metadata-created tables.
                server_default=text("NOW()"),
            ),
        )

        # Parent table: processed_documents
        self.processed_documents = Table(
            "processed_documents",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column("document_id", String(100), nullable=False, unique=True),
            Column("workspace_id", String(100), nullable=False),
            Column("user_id", String(100), nullable=False),
            # Who actually uploaded (prime#331, migration 025); user_id is the
            # workspace owner's tenant. Nullable: older rows have none.
            Column("uploaded_by", String(100), nullable=True),
            # Per-document chunking override (#198, migration 026); NULL = default.
            Column("chunking_strategy", String(20), nullable=True),
            Column("tenant_id", BigInteger, nullable=True),  # New: tenant reference
            Column("filename", String(500), nullable=False),
            Column("original_filename", String(500), nullable=False),
            Column("content_type", String(100), nullable=False),
            Column("size_bytes", BigInteger, nullable=False),
            Column("storage_backend", String(20), nullable=False, default="local"),
            Column("storage_path", String(1000), nullable=False),
            Column("storage_bucket", String(255), nullable=True),
            Column("storage_url", String(2000), nullable=True),
            # Source link (inherent#391, migration 021): the connector's link
            # back to the ORIGINAL file in its source system (e.g. a Drive
            # webViewLink). Distinct from storage_url above, which points at
            # THIS engine's own stored copy. Nullable/additive.
            Column("source_url", String(2000), nullable=True),
            Column("status", String(20), nullable=False, default="pending"),
            Column("error_message", Text, nullable=True),
            Column("chunk_count", Integer, default=0),
            Column("text_length", Integer, default=0),
            Column("processing_time_ms", Integer, default=0),
            Column("metadata", JSONB, nullable=True),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            Column(
                "updated_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            Column("processed_at", DateTime(timezone=True), nullable=True),
            # Fencing token (#110, migration 016): the Temporal run_id that
            # currently "owns" this document. Every workflow run claims the
            # row (create_pending_document) as its first action; the store
            # activities only commit when this still matches the run doing
            # the write. Stops a TERMINATE_EXISTING-superseded run's
            # already-dispatched (and therefore unstoppable -- no activity
            # heartbeat/cancellation is wired) store activity from clobbering
            # a newer run's already-committed content when it finally
            # completes. See docs/developer/learnings.md.
            Column("active_run_id", String(255), nullable=True),
            # Claim ordering (#110, migration 017): the CLAIMING run's
            # Temporal start time (workflow.info().start_time -- deterministic
            # and workflow-supplied, safe inside @workflow.run). The claim
            # UPDATE in create_pending_document is otherwise a bare
            # unconditional write with no ordering predicate, so whichever
            # transaction commits LAST would own active_run_id regardless of
            # which run actually STARTED later -- an earlier-starting,
            # terminated run's still-in-flight claim could commit AFTER a
            # newer run's and steal the claim back, fencing the legitimate
            # newest run out of its OWN store step. Guarding the claim with
            # "unclaimed OR existing claim's start time <= mine" makes the
            # claim monotonic in START order, not commit order.
            Column("active_run_claimed_at", DateTime(timezone=True), nullable=True),
            # TRUE once a run replaced chunks stored by another run (#454, migration
            # 027). Retention then never deletes this document's chunks.
            Column("chunks_replaced", Boolean, nullable=False, server_default=text("FALSE")),
            # Conversation ingestion (#306, migration 020). document_type
            # defaults to 'file' so every pre-existing row (and every write
            # from DocumentIngestionWorkflow, which never sets it) is
            # unaffected. external_id is the caller-supplied conversation
            # identifier from POST /v1/conversations/{external_id}/turns;
            # NULL for ordinary file documents. See migration 020's comment
            # for why content_type/storage_path/size_bytes are NOT relaxed
            # for conversations -- they get synthetic-but-real values instead.
            Column("document_type", String(20), nullable=False, default="file"),
            Column("external_id", String(255), nullable=True),
            Index("idx_processed_documents_workspace_id", "workspace_id"),
            Index("idx_processed_documents_user_id", "user_id"),
            Index("idx_processed_documents_tenant_id", "tenant_id"),
            Index("idx_processed_documents_status", "status"),
            Index("idx_processed_documents_content_type", "content_type"),
            Index("idx_processed_documents_created_at", "created_at"),
            Index("idx_processed_documents_workspace_status", "workspace_id", "status"),
            Index("idx_processed_documents_tenant_workspace", "tenant_id", "workspace_id"),
        )

        # Child table: document_chunks
        self.document_chunks = Table(
            "document_chunks",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column(
                "processed_document_id",
                BigInteger,
                ForeignKey("processed_documents.id", ondelete="CASCADE"),
                nullable=False,
            ),
            Column("document_id", String(100), nullable=False),
            Column("workspace_id", String(100), nullable=False),
            Column("tenant_id", BigInteger, nullable=True),  # New: tenant reference
            Column("chunk_index", Integer, nullable=False),
            Column("content", Text, nullable=False),
            Column("token_count", Integer, nullable=True),
            Column("start_char", Integer, default=0),
            Column("end_char", Integer, default=0),
            Column("metadata", JSONB, nullable=True),
            # Provenance (#41): nullable, additive. See migration 008.
            Column("content_hash", String(64), nullable=True),
            Column("source_uri", String(2000), nullable=True),
            # Source link (inherent#391, migration 021): same shape/rationale
            # as processed_documents.source_url above, denormalized onto each
            # chunk so search results can carry it without a document join.
            Column("source_url", String(2000), nullable=True),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            # Freshness (#42): when this chunk was (re)ingested. Defaulted/additive
            # (see migration 009). Promoted onto SearchResult so aged evidence can
            # be flagged is_stale (the API does not drop it).
            Column(
                "ingested_at",
                DateTime(timezone=True),
                nullable=True,
                default=lambda: datetime.now(UTC),
            ),
            # Usage-based ranking boost (inherent#394, migration 024): how many
            # times this chunk's content has been detected as reused in a
            # NEWER document in this same workspace (see
            # src/services/reuse_detection.py). Defaults to 0 -- unreused
            # until a later ingest says otherwise. Mirrored onto the Weaviate
            # object so the public API's ranking boost reads it without a DB
            # join (see weaviate.py's `reuse_count` property).
            Column("reuse_count", Integer, nullable=False, default=0),
            Column("last_reused_at", DateTime(timezone=True), nullable=True),
            # The ingestion run that wrote this chunk (#454, migration 027).
            # NULL = unknown: older chunks, and chunks added through the public API.
            Column("workflow_run_id", String(255), nullable=True),
            UniqueConstraint(
                "processed_document_id", "chunk_index", name="uq_document_chunks_doc_idx"
            ),
            Index("idx_document_chunks_document_id", "document_id"),
            Index("idx_document_chunks_workspace_id", "workspace_id"),
            Index("idx_document_chunks_tenant_id", "tenant_id"),
            Index("idx_document_chunks_processed_document_id", "processed_document_id"),
        )

        # Chunk reuse events (inherent#394, migration 024): idempotency ledger
        # for the reuse-detection step. One row per (source_chunk, reusing
        # document, reusing chunk's CURRENT content) triple -- see the
        # migration file for the full dedupe-key rationale.
        self.chunk_reuse_events = Table(
            "chunk_reuse_events",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column(
                "source_chunk_id",
                BigInteger,
                ForeignKey("document_chunks.id", ondelete="CASCADE"),
                nullable=False,
            ),
            Column("reusing_document_id", String(100), nullable=False),
            Column("reusing_chunk_content_hash", String(64), nullable=False),
            Column("workspace_id", String(100), nullable=False),
            Column("similarity", Float, nullable=False),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            UniqueConstraint(
                "source_chunk_id",
                "reusing_document_id",
                "reusing_chunk_content_hash",
                name="uq_chunk_reuse_dedupe",
            ),
            Index("idx_chunk_reuse_events_source_chunk", "source_chunk_id"),
            Index("idx_chunk_reuse_events_workspace_id", "workspace_id"),
        )

        # Ingestion events table: Data lineage / audit trail for pipeline steps
        self.ingestion_events = Table(
            "ingestion_events",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column("workflow_run_id", String(255), nullable=False),
            Column("document_id", String(255), nullable=False),
            Column("workspace_id", String(255), nullable=True),
            Column("event_type", String(50), nullable=False),
            Column("status", String(20), nullable=False),
            Column("duration_ms", Integer, nullable=True),
            Column("metadata", JSONB, nullable=True),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                server_default=func.now(),
            ),
            Index("idx_ingestion_events_workflow_run_id", "workflow_run_id"),
            Index("idx_ingestion_events_document_id", "document_id"),
            Index("idx_ingestion_events_event_type", "event_type"),
        )

        # API Keys table: For customer API access authentication
        # This table is written by intg-svc and read by mcp-svc
        self.api_keys = Table(
            "api_keys",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column("key_id", String(100), nullable=False, unique=True),  # Public identifier
            Column("key_hash", String(255), nullable=False),  # SHA-256 hash of the key
            Column("key_prefix", String(10), nullable=False),  # First 8 chars for identification
            Column("user_id", String(100), nullable=False),  # Owner's user ID
            Column(
                "workspace_id", String(100), nullable=True
            ),  # Optional: if null, key is user-scoped
            Column("name", String(255), nullable=False),  # User-friendly name
            Column("status", String(20), nullable=False, default="active"),  # active/revoked
            Column("permissions", JSONB, nullable=False, default=["read", "search"]),
            Column("rate_limit", Integer, nullable=False, default=100),  # Requests per minute
            Column("expires_at", DateTime(timezone=True), nullable=True),  # Optional expiration
            Column("last_used_at", DateTime(timezone=True), nullable=True),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            Column(
                "updated_at",
                DateTime(timezone=True),
                nullable=False,
                default=lambda: datetime.now(UTC),
            ),
            Column("metadata", JSONB, nullable=True, default={}),
            Index("idx_api_keys_user_id", "user_id"),
            Index("idx_api_keys_workspace_id", "workspace_id"),
            Index("idx_api_keys_status", "status"),
            Index("idx_api_keys_key_prefix", "key_prefix"),
        )

        # Dead-letter jobs table: Failed ingestion jobs for retry/analysis
        self.dead_letter_jobs = Table(
            "dead_letter_jobs",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column("document_id", String(255), nullable=False),
            Column("workspace_id", String(255), nullable=False),
            Column("user_id", String(255), nullable=False),
            Column("workflow_run_id", String(255), nullable=True),
            Column("original_message", JSONB, nullable=False),
            Column("error_message", Text, nullable=False),
            Column("error_type", String(100), nullable=False),
            # #363: distinguishes multiple dead-letter rows within the SAME
            # (document_id, workflow_run_id) pair -- see migration 021's
            # comment for why ConversationMemoryWorkflow needs this (one run
            # can dead-letter more than once) while DocumentIngestionWorkflow
            # (default '', at most one dead-letter per run) is unaffected.
            Column("dedup_key", String(255), nullable=False, default=""),
            Column("retry_count", Integer, nullable=False, default=0),
            Column("status", String(20), nullable=False, default="pending"),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                server_default=func.now(),
            ),
            Column(
                "updated_at",
                DateTime(timezone=True),
                nullable=False,
                server_default=func.now(),
                onupdate=func.now(),
            ),
            Column("resolved_at", DateTime(timezone=True), nullable=True),
            Index("idx_dead_letter_jobs_document_id", "document_id"),
            Index("idx_dead_letter_jobs_workspace_id", "workspace_id"),
            Index("idx_dead_letter_jobs_status", "status"),
            # Dedup record-retries per run (#24), widened by #363/migration 021
            # to include dedup_key so a workflow that can dead-letter more than
            # once per run (ConversationMemoryWorkflow) doesn't collide across
            # batches. NULL workflow_run_id rows stay distinct in Postgres, so
            # pre-workflow failures aren't deduped.
            Index(
                "ux_dead_letter_jobs_document_run_dedup",
                "document_id",
                "workflow_run_id",
                "dedup_key",
                unique=True,
            ),
        )

        # Redaction audit table (#307): records a per-turn redaction FAILURE
        # (the turn was dropped rather than stored unredacted) -- deliberately
        # narrow, see migration 019's comment. No raw turn text column exists
        # here on purpose; record_redaction_failure below is the only writer
        # and only accepts turn_id/detector/error class+message.
        self.redaction_audit = Table(
            "redaction_audit",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column("turn_id", String(255), nullable=False),
            Column("workflow_run_id", String(255), nullable=True),
            Column("workspace_id", String(255), nullable=True),
            Column("document_id", String(255), nullable=True),
            Column("detector", String(100), nullable=False),
            Column("error_type", String(255), nullable=False),
            Column("error_message", Text, nullable=True),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                server_default=func.now(),
            ),
            Index("idx_redaction_audit_turn_id", "turn_id"),
            Index("idx_redaction_audit_workflow_run_id", "workflow_run_id"),
            Index("idx_redaction_audit_document_id", "document_id"),
        )

        # Workspace purge state (inherent#395, migration 023): the gate
        # `ensure_workspace_ready` checks before letting new documents into a
        # workspace, and the marker PurgeWorkspaceWorkflow's steps use to
        # know a workspace is off-limits for new ingest while the purge is
        # in flight. Lives in its own table (not a column on
        # workspace_metadata) because the purge deletes that row outright
        # (see delete_workspace_data) -- purge state has to outlive it.
        self.workspace_purge_state = Table(
            "workspace_purge_state",
            self.metadata,
            Column("workspace_id", String(100), primary_key=True),
            Column("status", String(20), nullable=False, default="purging"),
            Column(
                "requested_at",
                DateTime(timezone=True),
                nullable=False,
                server_default=func.now(),
            ),
            Column(
                "updated_at",
                DateTime(timezone=True),
                nullable=False,
                server_default=func.now(),
                onupdate=func.now(),
            ),
        )

        # Durable purge receipts (inherent#395): per-store row COUNTS only
        # (before/after), never document content -- proof a data-deletion
        # commitment was honored. Keyed by the purge workflow id so
        # re-recording the SAME run's receipt is an idempotent upsert.
        self.workspace_purge_receipts = Table(
            "workspace_purge_receipts",
            self.metadata,
            Column("purge_workflow_id", String(255), primary_key=True),
            Column("workspace_id", String(100), nullable=False),
            Column("operator", String(255), nullable=False),
            Column("retain_audit_logs", Boolean, nullable=False, default=False),
            Column("counts_before", JSONB, nullable=False, default={}),
            Column("counts_after", JSONB, nullable=False, default={}),
            Column("verified", Boolean, nullable=False, default=False),
            Column(
                "requested_at",
                DateTime(timezone=True),
                nullable=False,
                server_default=func.now(),
            ),
            Column("completed_at", DateTime(timezone=True), nullable=True),
            Column(
                "created_at",
                DateTime(timezone=True),
                nullable=False,
                server_default=func.now(),
            ),
            Index(
                "idx_workspace_purge_receipts_workspace_id",
                "workspace_id",
                "created_at",
            ),
        )

    def connect(self) -> None:
        """Connect to PostgreSQL database via DATABASE_URL.

        Note: This no longer runs DDL (create_all). Schema is managed by
        migrations. Call ensure_schema() explicitly for first-time setup or tests.
        """
        try:
            self.engine = create_engine(
                self.settings.database_url,
                pool_pre_ping=True,
                pool_size=10,
                max_overflow=20,
            )
            logger.info("Using direct DATABASE_URL connection")

            self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

            logger.info("Connected to PostgreSQL database")
        except Exception as e:
            logger.error("Failed to connect to database", error=str(e), exc_info=True)
            raise

    def ensure_schema(self) -> None:
        """Create tables and views if they don't exist.

        Call this explicitly for first-time setup, tests, or migration-free
        environments. Not called automatically on connect() — production
        relies on migration scripts.
        """
        if not self.engine:
            return

        try:
            self.metadata.create_all(self.engine)
            logger.info("Database tables created/verified")

            # Create views if they don't exist
            self._create_views()
        except Exception as e:
            logger.error("Failed to create tables", error=str(e))
            raise

    def _create_views(self) -> None:
        """Create database views if they don't exist."""
        if not self.engine:
            return

        try:
            from sqlalchemy import text

            with self.engine.connect() as conn:
                # Create v_workspace_stats view
                conn.execute(
                    text(
                        """
                    CREATE OR REPLACE VIEW v_workspace_stats AS
                    SELECT
                        workspace_id,
                        COUNT(*) as total_documents,
                        SUM(CASE WHEN status = 'processed' THEN 1 ELSE 0 END) as processed_documents,
                        SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) as pending_documents,
                        SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed_documents,
                        SUM(COALESCE(chunk_count, 0)) as total_chunks,
                        SUM(COALESCE(size_bytes, 0)) as total_size_bytes,
                        AVG(COALESCE(processing_time_ms, 0)) as avg_processing_time_ms
                    FROM processed_documents
                    GROUP BY workspace_id;
                    """
                    )
                )
                conn.commit()
            logger.debug("Database views created/verified")
        except Exception as e:
            logger.warning("Failed to create views (may already exist)", error=str(e))
            # Don't raise - views are optional

    def disconnect(self) -> None:
        """Disconnect from database."""
        if self.engine:
            self.engine.dispose()
            self.engine = None

        logger.info("Disconnected from database")

    @contextmanager
    def get_session(self):
        """Get a database session with context manager."""
        if not self.SessionLocal:
            raise RuntimeError("Database not connected")

        session = self.SessionLocal()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _workspace_is_purged(self, session: Session, workspace_id: str | None) -> bool:
        """Whether a purge has claimed this workspace. Call before writing its data (#450).

        The shared lock is held until this transaction ends, and marking a
        workspace `purging` needs the exclusive one. So a write either commits
        before the marker, and the purge deletes it, or it sees the marker.
        The lock must be its own statement: the check needs a snapshot taken
        after any wait.
        """
        if workspace_id is None:
            return False
        session.execute(
            select(func.pg_advisory_xact_lock_shared(_PURGE_LOCK, func.hashtext(workspace_id)))
        )
        status = session.execute(
            select(self.workspace_purge_state.c.status).where(
                self.workspace_purge_state.c.workspace_id == workspace_id
            )
        ).scalar_one_or_none()
        return status in ("purging", "purged")

    # =========================================================================
    # Tenant Management Methods
    # =========================================================================

    async def upsert_tenant(self, user_id: str) -> int:
        """Upsert a tenant record and return the tenant_id.

        Creates a new tenant if one doesn't exist, or updates last_activity_at
        if one does exist.

        Args:
            user_id: The user identifier

        Returns:
            The tenant_id (primary key)
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            now = datetime.now(UTC)

            stmt = (
                pg_insert(self.tenants)
                .values(
                    user_id=user_id,
                    status=TenantStatus.ACTIVE.value,
                    created_at=now,
                    updated_at=now,
                    last_activity_at=now,
                )
                .on_conflict_do_update(
                    index_elements=["user_id"],
                    set_={
                        "last_activity_at": now,
                        "updated_at": now,
                        "status": TenantStatus.ACTIVE.value,  # Reactivate if was inactive
                    },
                )
                .returning(self.tenants.c.id)
            )

            result = session.execute(stmt)
            tenant_id: int = result.scalar_one()  # type: ignore[assignment]

            logger.debug("Upserted tenant", user_id=user_id, tenant_id=tenant_id)
            return tenant_id

    async def get_tenant(self, user_id: str) -> dict[str, Any] | None:
        """Get tenant information by user_id.

        Args:
            user_id: The user identifier

        Returns:
            Tenant record or None
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                self.tenants.select().where(self.tenants.c.user_id == user_id)
            ).fetchone()

            if result:
                return dict(result._mapping)
            return None

    async def update_tenant_status(self, user_id: str, status: str) -> bool:
        """Update tenant status.

        Args:
            user_id: The user identifier
            status: New status (active/inactive/suspended)

        Returns:
            True if updated
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                self.tenants.update()
                .where(self.tenants.c.user_id == user_id)
                .values(
                    status=status,
                    updated_at=datetime.now(UTC),
                )
            )
            return bool(result.rowcount > 0)  # type: ignore[return-value]

    async def get_idle_tenants(self, cutoff_date: datetime) -> list[dict[str, Any]]:
        """Get tenants that have been idle since before the cutoff date.

        Args:
            cutoff_date: Tenants with last_activity_at before this are considered idle

        Returns:
            List of idle tenant records
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            results = session.execute(
                self.tenants.select()
                .where(self.tenants.c.status == TenantStatus.ACTIVE.value)
                .where(self.tenants.c.last_activity_at < cutoff_date)
                .order_by(self.tenants.c.last_activity_at)
            ).fetchall()

            return [dict(row._mapping) for row in results]

    async def get_user_workspaces(self, user_id: str) -> list[dict[str, Any]]:
        """Get all workspace metadata for a user.

        Args:
            user_id: The user identifier

        Returns:
            List of workspace metadata records
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            results = session.execute(
                self.workspace_metadata.select().where(self.workspace_metadata.c.user_id == user_id)
            ).fetchall()

            return [dict(row._mapping) for row in results]

    # =========================================================================
    # Workspace Metadata Methods
    # =========================================================================

    async def upsert_workspace_metadata(
        self,
        workspace_id: str,
        user_id: str,
        weaviate_collection: str | None = None,
    ) -> int:
        """Upsert workspace metadata record.

        Args:
            workspace_id: The workspace identifier
            user_id: The owner's user identifier
            weaviate_collection: Optional Weaviate collection name

        Returns:
            The workspace metadata id
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        # Generate collection name if not provided
        if not weaviate_collection:
            from src.services.weaviate import get_workspace_collection_name

            weaviate_collection = get_workspace_collection_name(workspace_id)

        with self.get_session() as session:
            if self._workspace_is_purged(session, workspace_id):
                raise WorkspacePurgedError(workspace_id)
            now = datetime.now(UTC)

            stmt = (
                pg_insert(self.workspace_metadata)
                .values(
                    workspace_id=workspace_id,
                    user_id=user_id,
                    weaviate_collection=weaviate_collection,
                    document_count=0,
                    chunk_count=0,
                    total_size_bytes=0,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=["workspace_id"],
                    set_={
                        "updated_at": now,
                        "weaviate_collection": weaviate_collection,
                    },
                )
                .returning(self.workspace_metadata.c.id)
            )

            result = session.execute(stmt)
            metadata_id: int = result.scalar_one()  # type: ignore[assignment]

            logger.debug(
                "Upserted workspace metadata",
                workspace_id=workspace_id,
                user_id=user_id,
            )
            return metadata_id

    async def get_workspace_metadata(self, workspace_id: str) -> dict[str, Any] | None:
        """Get workspace metadata by workspace_id.

        Args:
            workspace_id: The workspace identifier

        Returns:
            Workspace metadata record or None
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                self.workspace_metadata.select().where(
                    self.workspace_metadata.c.workspace_id == workspace_id
                )
            ).fetchone()

            if result:
                return dict(result._mapping)
            return None

    async def update_workspace_stats(
        self,
        workspace_id: str,
        document_delta: int = 0,
        chunk_delta: int = 0,
        size_delta: int = 0,
        workflow_run_id: str | None = None,
    ) -> bool:
        """Update workspace statistics atomically.

        Args:
            workspace_id: The workspace identifier
            document_delta: Change in document count
            chunk_delta: Change in chunk count
            size_delta: Change in total size bytes
            workflow_run_id: When provided, the increment is applied at most once
                per run (idempotency ledger, #7) so a Temporal retry or a
                dead-letter reprocess of the same document cannot double-count.

        Returns:
            True if the increment was applied; False if it was skipped as a
            duplicate for this ``workflow_run_id``.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            if self._workspace_is_purged(session, workspace_id):
                logger.info("Workspace purged; stats not recorded", workspace_id=workspace_id)
                return False
            # Idempotency (#7): record the run in a ledger and only apply the
            # increment the first time. The ledger insert and the UPDATE share
            # one transaction, so they commit (or roll back) together.
            if workflow_run_id is not None:
                ledger = session.execute(
                    text(
                        """
                        INSERT INTO workspace_stats_ledger (workflow_run_id, workspace_id)
                        VALUES (:run_id, :workspace_id)
                        ON CONFLICT (workflow_run_id) DO NOTHING
                        """
                    ),
                    {"run_id": workflow_run_id, "workspace_id": workspace_id},
                )
                if ledger.rowcount == 0:
                    # Already applied for this run — skip to avoid double counting.
                    return False

            # Use raw SQL for atomic update with GREATEST to prevent negative values
            result = session.execute(
                text(
                    """
                    UPDATE workspace_metadata
                    SET
                        document_count = GREATEST(0, document_count + :doc_delta),
                        chunk_count = GREATEST(0, chunk_count + :chunk_delta),
                        total_size_bytes = GREATEST(0, total_size_bytes + :size_delta),
                        updated_at = NOW()
                    WHERE workspace_id = :workspace_id
                """
                ),
                {
                    "workspace_id": workspace_id,
                    "doc_delta": document_delta,
                    "chunk_delta": chunk_delta,
                    "size_delta": size_delta,
                },
            )
            return bool(result.rowcount > 0)  # type: ignore[return-value]

    async def delete_workspace_data(self, workspace_id: str) -> int:
        """Delete all data for a workspace.

        Deletes workspace metadata and all associated documents/chunks.

        Args:
            workspace_id: The workspace identifier

        Returns:
            Number of documents deleted
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            # Delete documents (chunks cascade automatically)
            doc_result = session.execute(
                self.processed_documents.delete().where(
                    self.processed_documents.c.workspace_id == workspace_id
                )
            )
            doc_count = doc_result.rowcount

            # Delete workspace metadata
            session.execute(
                self.workspace_metadata.delete().where(
                    self.workspace_metadata.c.workspace_id == workspace_id
                )
            )

            logger.info(
                "Deleted workspace data",
                workspace_id=workspace_id,
                documents_deleted=doc_count,
            )
            return int(doc_count)  # type: ignore[arg-type]

    # =========================================================================
    # Document Storage Methods (Updated for Multi-Tenancy)
    # =========================================================================

    async def store_processed_document(
        self,
        message: DocumentUploadMessage,
        chunks: list[DocumentChunk],
        text_length: int,
        processing_time_ms: int,
        workflow_run_id: str,
        tenant_id: int | None = None,
        *,
        append: bool = False,
        document_type: str = "file",
        external_id: str | None = None,
        metadata: dict | None = None,
        result_info: StoreProcessedDocumentInfo | None = None,
    ) -> int | None:
        """Store processed document and its chunks with proper FK relationship.

        Args:
            message: The original upload message
            chunks: List of document chunks
            text_length: Total extracted text length
            processing_time_ms: Processing time in milliseconds
            workflow_run_id: The Temporal run doing this write. Fenced (#110):
                if a NEWER run has since claimed this document_id (a fresher
                re-index superseded this run's workflow via
                TERMINATE_EXISTING while this store step was already in
                flight -- termination does not stop an already-dispatched
                activity), the write is skipped entirely rather than
                clobbering the newer run's content.
            tenant_id: Optional tenant_id for multi-tenancy
            append: When False (default -- DocumentIngestionWorkflow's
                behavior, byte-identical to before #306), this is a
                DESTRUCTIVE full-replace: existing chunks for this document
                are deleted and chunk_count/text_length are OVERWRITTEN with
                this call's values. When True (ConversationMemoryWorkflow's
                ~90s flush), existing chunks are left untouched and
                chunk_count/text_length/size_bytes are INCREMENTED by this
                call's values instead -- see StoreDocumentInput.append's
                docstring for why a fork here would silently destroy
                previously-flushed conversation history.
            document_type: 'file' (default) or 'conversation' (migration 020).
            external_id: Caller-supplied conversation identifier GET/DELETE
                /v1/conversations/{external_id} resolve against. None for
                ordinary file documents.
            metadata: Optional document-level metadata (JSONB), e.g.
                ConversationMemoryWorkflow's {"turn_count": ...,
                "last_flushed_at": ...} or an email's attachment names (#191).
                On update its top-level keys are merged over the stored ones,
                so keys written by anyone else survive. None (default) leaves
                the column untouched on update.
            result_info (#364): optional out-parameter. When given, this call
                sets its `row_was_inserted` to whether the upsert below
                actually INSERTed a brand-new `processed_documents` row
                (True) or found one already there and went through DO UPDATE
                instead (False) -- the same `(xmax = 0)` signal already
                computed below for the size_bytes idempotency fix, now also
                exposed to the caller. Added as an out-parameter rather than
                changing the return type so every existing caller (and the
                many tests asserting `store_processed_document(...)` returns
                a plain `int | None`) stays byte-identical; only a caller
                that explicitly wants the insert/update distinction (see
                store_in_postgresql -> StoreDocumentOutput.document_row_inserted
                -> ConversationMemoryWorkflow._flush) opts in.

        Returns:
            ID of the stored document record, or None if the write was
            skipped because a newer workflow run has since claimed the
            document (fenced out -- see workflow_run_id above).
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            if self._workspace_is_purged(session, message.workspace_id):
                raise WorkspacePurgedError(message.workspace_id)
            try:
                now = datetime.now(UTC)

                insert_values: dict = {
                    "document_id": message.document_id,
                    "workspace_id": message.workspace_id,
                    "user_id": message.user_id,
                    "uploaded_by": message.uploaded_by,
                    "tenant_id": tenant_id,
                    "filename": message.filename,
                    "original_filename": message.original_filename,
                    "content_type": message.content_type,
                    # size_bytes (retry-idempotency follow-up): unlike
                    # chunk_count/text_length below, this is NOT zeroed for
                    # append -- `chk_size_bytes CHECK (size_bytes > 0)`
                    # (migration 001) forbids it outright, and the INSERT
                    # would fail with a constraint violation before the
                    # dedicated post-insert step ever got a chance to fix it
                    # up. A brand new row's very first flush is exactly this
                    # call's contribution, so writing the true value here is
                    # already correct; see the post-insert step (and
                    # `row_was_inserted` there) for how it avoids ALSO adding
                    # it again for that same call.
                    "size_bytes": message.size_bytes,
                    "storage_backend": message.storage_backend,
                    "storage_path": message.storage_path,
                    "storage_bucket": message.storage_bucket,
                    "storage_url": message.storage_url,
                    # Source link (inherent#391): insert-only, same as
                    # storage_url above -- not re-asserted in update_set.
                    "source_url": message.source_url,
                    "status": DocumentStatus.PROCESSED.value,
                    # append (retry-idempotency follow-up): 0, not
                    # len(chunks)/text_length -- for append, the dedicated
                    # idempotent step further down (after the chunk insert,
                    # using its ACTUAL rowcount) is the only place
                    # chunk_count/text_length are ever incremented, for a
                    # brand new row exactly like an existing one. Setting
                    # these to their full values here too would double them
                    # for a document's very first flush. append=False is
                    # unaffected: the full values here are that branch's
                    # only writer of these columns, unchanged from before.
                    "chunk_count": 0 if append else len(chunks),
                    "text_length": 0 if append else text_length,
                    "processing_time_ms": processing_time_ms,
                    "active_run_id": workflow_run_id,
                    "created_at": now,
                    "updated_at": now,
                    "processed_at": now,
                    "document_type": document_type,
                    "external_id": external_id,
                }
                if metadata is not None:
                    insert_values["metadata"] = metadata

                # Upsert document record. The WHERE on the conflict branch is
                # the fencing check (#110): apply the update only if this
                # document is unclaimed (active_run_id IS NULL -- true for a
                # document that predates migration 016) or still claimed by
                # THIS run. A row claimed by a DIFFERENT, newer run means this
                # write has been superseded; the WHERE makes the UPDATE
                # affect zero rows instead of applying it, and unconditionally
                # re-asserting active_run_id in SET reinforces this run's own
                # claim for any later write in the same run (e.g. a retry).
                stmt = pg_insert(self.processed_documents).values(**insert_values)

                # append (#306): chunk_count/text_length/size_bytes are
                # deliberately NOT set here for append. It is not safe to
                # grow any of the three via "+ len(chunks)" / "+ text_length"
                # / "+ message.size_bytes" in THIS statement, because that
                # arithmetic assumes every byte/char/chunk in this call is
                # new -- untrue on a Temporal retry replaying the same
                # staged chunks, which conflict-skip in the chunk insert
                # below and contribute 0 new rows. Only the chunk insert's
                # ACTUAL rowcount (not knowable before it runs) can tell
                # whether this call contributed anything, so all three
                # columns are instead grown together in the dedicated step
                # after that insert. Omitting the keys here just leaves the
                # columns untouched by THIS UPDATE until that step corrects
                # them.
                update_set: dict = {
                    "status": DocumentStatus.PROCESSED.value,
                    "processing_time_ms": processing_time_ms,
                    "tenant_id": tenant_id,
                    "active_run_id": workflow_run_id,
                    "updated_at": now,
                    "processed_at": now,
                    "error_message": None,
                    "document_type": document_type,
                    "external_id": external_id,
                }
                if not append:
                    # append=False (DocumentIngestionWorkflow's path):
                    # unchanged from before -- an absolute overwrite is
                    # already idempotent (a retry deletes and re-inserts the
                    # same chunks either way, see the `if not append:` delete
                    # above), so these stay set directly in this statement.
                    update_set["chunk_count"] = len(chunks)
                    update_set["text_length"] = text_length
                    update_set["size_bytes"] = message.size_bytes
                if metadata is not None:
                    # Merge, do not replace: other writers' keys must survive
                    # (#191). A stored value that is not an object (SQL or JSON
                    # null) cannot be merged into, so it counts as empty.
                    stored = self.processed_documents.c.metadata
                    update_set["metadata"] = case(
                        (func.jsonb_typeof(stored) == "object", stored),
                        else_=literal({}, JSONB),
                    ).op("||")(literal(metadata, JSONB))

                stmt = stmt.on_conflict_do_update(  # type: ignore[assignment]
                    index_elements=["document_id"],
                    set_=update_set,
                    where=(
                        self.processed_documents.c.active_run_id.is_(None)
                        | (self.processed_documents.c.active_run_id == workflow_run_id)
                    ),
                ).returning(
                    self.processed_documents.c.id,
                    # (xmax = 0) is the standard Postgres idiom for telling
                    # an INSERT ... ON CONFLICT DO UPDATE's two branches
                    # apart from its RETURNING output: true only for a row
                    # that this statement itself inserted (xmax unset,
                    # nothing has superseded it yet), false for a row that
                    # already existed and went through the DO UPDATE branch
                    # instead. Needed below solely to keep `size_bytes`
                    # idempotent on append despite it being unable to use the
                    # zero-then-grow trick (see its CHECK constraint note in
                    # insert_values above).
                    text("(xmax = 0) AS row_was_inserted"),
                )

                result = session.execute(stmt)
                row = result.first()
                if row is None:
                    # Fenced out: a newer run claimed this document_id since
                    # this run started (#110). Do NOT touch document_chunks --
                    # skipping here, before the delete/insert below, is what
                    # protects the newer run's already-committed chunks.
                    logger.warning(
                        "Skipped storing document: superseded by a newer "
                        "workflow run (fencing check, #110)",
                        document_id=message.document_id,
                        workflow_run_id=workflow_run_id,
                    )
                    return None
                # Already consumed via result.first() above -- do not call
                # .scalar_one() again on the same Result (single-use cursor).
                doc_id: int = row[0]  # type: ignore[assignment]
                row_was_inserted: bool = bool(row[1])
                if result_info is not None:
                    # #364: surface the same DB-verified insert/update signal
                    # to the caller instead of it having to (wrongly) infer
                    # "did this create the document" from its own in-memory
                    # state -- see ConversationMemoryWorkflow's module
                    # docstring / this dataclass's docstring for why that
                    # inference goes stale across a delete-then-reflush.
                    result_info.row_was_inserted = row_was_inserted

                # append (#306): skip the destructive delete entirely -- a
                # previous flush's chunks must survive this one. This is the
                # crux of the fix the issue's contradiction ("reuse activities
                # unmodified" vs "the store activities are destructive
                # full-replace") resolves: extend, don't fork.
                if not append:
                    # Chunks created/edited via the public-api chunk CRUD
                    # endpoints (#133) live in this same table with no
                    # workflow/run marker, so the wholesale delete below
                    # would silently discard them. There is no cross-service
                    # lock preventing that here; at minimum make the loss
                    # loud instead of silent so it can be
                    # investigated/reconciled.
                    manual_chunks = session.execute(
                        select(func.count())
                        .select_from(self.document_chunks)
                        .where(
                            self.document_chunks.c.processed_document_id == doc_id,
                            self.document_chunks.c.metadata["chunk_source"].astext == "manual_api",
                        )
                    ).scalar_one()
                    if manual_chunks:
                        logger.critical(
                            "Reprocessing is deleting chunks created via the "
                            "public-api chunk CRUD endpoints; their content will "
                            "be lost and replaced by re-chunked source content",
                            document_id=message.document_id,
                            workflow_run_id=workflow_run_id,
                            manual_chunk_count=manual_chunks,
                        )

                    # The chunks deleted below may be the last good version, and
                    # nothing else records for certain that it existed (#454).
                    # A retry of this same run replaces its own chunks.
                    session.execute(
                        self.processed_documents.update()
                        .where(
                            self.processed_documents.c.id == doc_id,
                            exists().where(
                                self.document_chunks.c.processed_document_id == doc_id,
                                self.document_chunks.c.workflow_run_id.is_distinct_from(
                                    workflow_run_id
                                ),
                            ),
                        )
                        .values(chunks_replaced=True)
                    )

                    # Delete existing chunks for this document (for re-processing)
                    session.execute(
                        self.document_chunks.delete().where(
                            self.document_chunks.c.processed_document_id == doc_id
                        )
                    )

                # Insert new chunks with foreign key and tenant_id
                if chunks:
                    # Local import avoids a circular import (chunk activity
                    # imports modules that ultimately reference this service).
                    from src.temporal.activities.chunk import estimate_tokens

                    # Provenance (#41): source_uri points at where the chunk's
                    # source bytes live. Prefer the storage_path, fall back to a
                    # remote storage_url; NULL when neither is known.
                    source_uri = message.storage_path or message.storage_url
                    # Source link (inherent#391): no fallback -- unlike
                    # source_uri, there is no internal substitute for a
                    # connector-supplied original-file link.
                    source_url = message.source_url

                    # append (#306, retry-idempotency follow-up): `chunk.
                    # chunk_index` is used VERBATIM, never renumbered here --
                    # it is ALREADY the global, continuing index for this
                    # document, stamped once by chunk_conversation via
                    # `get_next_chunk_index` (see that activity's module
                    # docstring, "Chunk indexing (append mode)") before any
                    # chunk in this batch was produced. Recomputing it here
                    # from a live MAX(chunk_index) query used to be how this
                    # continuation happened, but that made the write
                    # NON-idempotent under Temporal's activity retry
                    # (`store_in_postgresql`'s `retry_policy=RetryPolicy(
                    # maximum_attempts=5)`): `store_in_postgresql` reads its
                    # chunks from staging keyed by `workflow_run_id` (stable
                    # across a retry), so a retry after a lost ack replays
                    # the SAME staged chunks: with a live MAX() recompute,
                    # attempt 2 sees attempt 1's already-committed rows and
                    # re-inserts the identical content again at a FRESH,
                    # non-colliding offset -- silent duplication, since the
                    # unique constraint below never had a chance to fire.
                    # Using the deterministic, input-derived index instead
                    # makes a retry's insert collide with attempt 1's rows on
                    # `uq_document_chunks_doc_idx` -- turned into a no-op by
                    # `on_conflict_do_nothing` below rather than a hard
                    # constraint-violation failure of the whole workflow.
                    #
                    # append=False (DocumentIngestionWorkflow's path) is left
                    # byte-identical to before: chunks were just deleted
                    # above, so `chunk.chunk_index` was already used verbatim
                    # (unchanged by this comment update).

                    # Built as new dicts (never `chunk.chunk_index = ...`) so
                    # the caller's own DocumentChunk objects are never mutated
                    # -- store_in_weaviate (asyncio.gather'd alongside this
                    # store activity) reads its OWN copy built from the same
                    # staged chunk dicts, not these objects, but callers are
                    # free to inspect `chunks` after this call returns and
                    # must see exactly what they passed in.
                    chunk_values = [
                        {
                            "processed_document_id": doc_id,
                            "document_id": message.document_id,
                            "workspace_id": message.workspace_id,
                            "tenant_id": tenant_id,
                            "chunk_index": chunk.chunk_index,
                            "content": chunk.content,
                            # Prefer the model-aware estimate computed by the
                            # chunk activity; fall back to the same estimate if
                            # an older chunk lacks it (no naive word-split).
                            "token_count": (
                                chunk.token_count
                                if chunk.token_count is not None
                                else estimate_tokens(chunk.content)
                            ),
                            "start_char": chunk.start_char,
                            "end_char": chunk.end_char,
                            "metadata": chunk.metadata,
                            # Provenance (#41): content_hash makes returned
                            # evidence auditable/verifiable; source_uri records
                            # where it came from. Both are nullable (migration 008).
                            "content_hash": hashlib.sha256(
                                chunk.content.encode("utf-8")
                            ).hexdigest(),
                            "source_uri": source_uri,
                            "source_url": source_url,
                            "created_at": now,
                            # Freshness (#42): stamp ingest time so the API can age
                            # returned evidence. On re-ingestion (refresh path) the
                            # old chunks are deleted above and re-inserted with a
                            # fresh ingested_at, so a refresh resets staleness.
                            "ingested_at": now,
                            "workflow_run_id": workflow_run_id,
                        }
                        for chunk in chunks
                    ]
                    # ON CONFLICT DO NOTHING (retry-idempotency follow-up):
                    # `chunk_index` is now a deterministic function of the
                    # input (see the comment above), so a Temporal retry that
                    # replays the SAME staged chunks produces the SAME
                    # `(processed_document_id, chunk_index)` pairs as the
                    # already-committed attempt. Without this, that collision
                    # would raise `uq_document_chunks_doc_idx`'s unique
                    # constraint violation and fail the whole workflow
                    # instead of silently no-op'ing the redundant rows.
                    # `.rowcount` on the result reflects only the rows that
                    # were ACTUALLY inserted (conflicts are skipped, not
                    # counted) -- exactly what the chunk_count adjustment
                    # below needs to also be idempotent under a retry.
                    insert_result = session.execute(
                        pg_insert(self.document_chunks).on_conflict_do_nothing(
                            index_elements=["processed_document_id", "chunk_index"]
                        ),
                        chunk_values,
                    )
                    inserted_chunk_count = insert_result.rowcount or 0

                    if append:
                        # append (#306): chunk_count/text_length/size_bytes
                        # must GROW by exactly how much THIS call actually
                        # contributed, not by `len(chunks)`/`text_length`/
                        # `message.size_bytes` unconditionally -- the
                        # previous `chunk_count = chunk_count + len(chunks)`
                        # (and the equivalent for text_length/size_bytes)
                        # double-counted on a retry (attempt 2 replays the
                        # same staged chunks, all of which conflict-skip
                        # above, so the correct increment is 0, not
                        # len(chunks)/text_length/size_bytes again).
                        #
                        # `inserted_chunk_count` is the gate for all three
                        # because the chunk insert's ACTUAL rowcount is the
                        # only signal, not knowable before it runs, that
                        # distinguishes a genuinely new flush from a replayed
                        # retry -- text_length and size_bytes have no
                        # row-level dedup key of their own, but on the one
                        # caller that uses append=True (ConversationMemory-
                        # Workflow), `chunks` is derived from the very same
                        # redacted-turn data that produces text_length/
                        # size_bytes for that call (see chunk_conversation.py
                        # and conversation_memory.py's flush step): the
                        # workflow already returns before calling store at
                        # all when a flush would yield zero chunks (empty
                        # redacted_turns, or chunk_output.chunk_count == 0),
                        # so `chunks` is never empty here while text_length/
                        # size_bytes are non-zero. That makes
                        # `inserted_chunk_count` a safe proxy for "this
                        # call's payload is new" for text_length/size_bytes
                        # too, not just chunk_count -- reusing it here (one
                        # UPDATE, not three separate ones) keeps that
                        # invariant explicit instead of inventing an
                        # independent, unverifiable dedup signal for the
                        # other two columns.
                        #
                        # Applied as its own statement, after the insert
                        # above, because only the insert's actual rowcount
                        # makes this idempotent; `insert_values`/`update_set`
                        # below correspondingly never set an absolute value
                        # for any of the three columns on append (see their
                        # own comments), so this is the ONLY place append's
                        # chunk_count/text_length are written -- and, for a
                        # row that already existed before this call, the
                        # ONLY place size_bytes is written too -- for both a
                        # brand new document row and one already carrying
                        # prior flushes' data.
                        if inserted_chunk_count:
                            session.execute(
                                self.processed_documents.update()
                                .where(self.processed_documents.c.id == doc_id)
                                .values(
                                    chunk_count=(
                                        self.processed_documents.c.chunk_count
                                        + inserted_chunk_count
                                    ),
                                    text_length=(
                                        self.processed_documents.c.text_length + text_length
                                    ),
                                    # size_bytes is the one column of the
                                    # three `insert_values` could NOT zero
                                    # out above (chk_size_bytes CHECK forbids
                                    # a 0 row even transiently) -- it already
                                    # wrote this call's true message.size_bytes
                                    # there when `row_was_inserted` (this call
                                    # created the row from nothing), so
                                    # growing it again here would double-count
                                    # exactly the bug being fixed, just moved
                                    # from "every retry" to "every document's
                                    # first flush". Only add it when the row
                                    # already existed (a later flush on top of
                                    # prior ones, where `update_set` above
                                    # deliberately left size_bytes untouched).
                                    size_bytes=(
                                        self.processed_documents.c.size_bytes
                                        if row_was_inserted
                                        else self.processed_documents.c.size_bytes
                                        + message.size_bytes
                                    ),
                                )
                            )

                logger.info(
                    "Stored document in PostgreSQL",
                    document_id=message.document_id,
                    doc_pk=doc_id,
                    chunk_count=len(chunks),
                    tenant_id=tenant_id,
                )

                return doc_id

            except Exception as e:
                logger.error(
                    "Failed to store document",
                    document_id=message.document_id,
                    error=str(e),
                    exc_info=True,
                )
                raise

    async def get_next_chunk_index(self, document_id: str) -> int:
        """The first free `chunk_index` for `document_id`; 0 if it has no chunks (#306).

        Used by `chunk_conversation` to number the next flush's chunks BEFORE
        any chunk is produced -- see that activity's module docstring ("Chunk
        indexing (append mode)") for why the read must happen there, once,
        rather than inside `store_in_postgresql`/`store_in_weaviate` (which
        would race under `asyncio.gather`).

        Reads the highest index, NOT the `chunk_count` column. Deleting a chunk
        lowers the count but leaves a gap, so the count can name an index that
        is taken. The insert skips taken indexes, which silently lost the turn
        (#444). `uq_document_chunks_doc_idx` makes this an index lookup.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        documents, chunks = self.processed_documents, self.document_chunks
        with self.get_session() as session:
            highest = session.execute(
                select(func.max(chunks.c.chunk_index))
                .select_from(
                    chunks.join(documents, chunks.c.processed_document_id == documents.c.id)
                )
                .where(documents.c.document_id == document_id)
            ).scalar()
            return 0 if highest is None else int(highest) + 1

    async def create_pending_document(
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
        workflow_run_id: str,
        workflow_start_time: datetime,
        storage_bucket: str | None = None,
        storage_url: str | None = None,
        uploaded_by: str | None = None,
    ) -> bool:
        """Create a minimal 'processing' processed_documents row up front (#10)
        AND claim the fencing token for this workflow run (#110).

        Without the row, no early 'processing'/'failed' status write can land
        (0 rows updated), so a document that fails during fetch/extract/chunk
        is invisible ('not found') to the status API. The INSERT is a no-op if
        the row already exists (the store step upserts the full record) --
        but the fencing CLAIM must still happen on every call, insert or not,
        so a re-index's run always records itself as the document's current
        owner. See migration 016 / store_processed_document for the other
        half: the store activities only commit when this claim still points
        at the run doing the write, which is what stops a
        TERMINATE_EXISTING-superseded run's late write from clobbering a
        newer run's already-committed content.

        workflow_start_time (#110 follow-up, migration 017): this run's
        Temporal start time (workflow.info().start_time), used to make the
        claim monotonic in START order rather than commit order -- see the
        WHERE guard below and migration 017's comment for the failure this
        closes (an earlier-starting, terminated run's late claim overwriting
        a later-starting run's, fencing the legitimate newest run out of its
        OWN store step). Only bites on a RE-INDEX: a first-ever ingest has no
        prior claim (active_run_claimed_at IS NULL), which the guard already
        permits. Note this also converts what used to be a harmless
        transient claim-write failure into a guaranteed hard failure of a
        run that would otherwise have succeeded: if THIS call's UPDATE never
        lands (both retry attempts fail) while an OLDER run's claim is still
        on the row, this run's own later store commit will find active_run_id
        pointing at that older run and be fenced out. Accepted for the same
        reason as before (see the workflow's best-effort comment) -- a DB
        outage severe enough to fail two lightweight single-row writes in a
        row is very likely to also fail this run's later store step on its
        own merits.

        Returns True if a row was created, False if one already existed
        (claim semantics are identical either way).
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            if self._workspace_is_purged(session, workspace_id):
                raise WorkspacePurgedError(workspace_id)
            now = datetime.now(UTC)
            stmt = (
                pg_insert(self.processed_documents)
                .values(
                    document_id=document_id,
                    workspace_id=workspace_id,
                    user_id=user_id,
                    uploaded_by=uploaded_by,
                    filename=filename,
                    original_filename=original_filename,
                    content_type=content_type,
                    size_bytes=size_bytes,
                    storage_backend=storage_backend,
                    storage_path=storage_path,
                    storage_bucket=storage_bucket,
                    storage_url=storage_url,
                    status=DocumentStatus.PROCESSING.value,
                    chunk_count=0,
                    active_run_id=workflow_run_id,
                    active_run_claimed_at=workflow_start_time,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["document_id"])
            )
            result = session.execute(stmt)
            created = bool(result.rowcount and result.rowcount > 0)

            # Claim regardless of insert-vs-existing (#110): this is the step
            # that lets a fresh re-index's run supersede a stale one's later
            # write. A plain UPDATE (not part of the upsert above) so the
            # "created" return value keeps its original, simple meaning
            # (rowcount from the INSERT statement only) and every existing
            # caller/test of that meaning is unaffected.
            #
            # Monotonic guard (#110 follow-up): apply only when unclaimed, or
            # when the CURRENTLY recorded claim started at or before THIS
            # run. Without this, a bare unconditional UPDATE lets whichever
            # transaction commits LAST win regardless of which run actually
            # started later -- see migration 017's comment for the concrete
            # failure this allowed (a terminated run's still-in-flight claim
            # write landing after, and overwriting, the newer run's claim).
            session.execute(
                self.processed_documents.update()
                .where(
                    self.processed_documents.c.document_id == document_id,
                    self.processed_documents.c.active_run_claimed_at.is_(None)
                    | (self.processed_documents.c.active_run_claimed_at <= workflow_start_time),
                )
                .values(
                    active_run_id=workflow_run_id,
                    active_run_claimed_at=workflow_start_time,
                    updated_at=now,
                )
            )

            return created

    async def claim_document_run(
        self,
        document_id: str,
        workspace_id: str,
        workflow_run_id: str,
        workflow_start_time: datetime,
    ) -> bool:
        """Move an EXISTING document row's fencing token to this run (#444).

        Same start-time ordering as the claim in ``create_pending_document``,
        but never inserts: a conversation's row must be created by its first
        store, which is how workspace stats learn that a document was added
        (#364).

        Returns:
            True if this run now owns the row; False if there is no such row
            or a later-started run owns it.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        table = self.processed_documents
        with self.get_session() as session:
            result = session.execute(
                table.update()
                .where(
                    table.c.document_id == document_id,
                    table.c.workspace_id == workspace_id,
                    table.c.active_run_claimed_at.is_(None)
                    | (table.c.active_run_claimed_at <= workflow_start_time),
                )
                .values(
                    active_run_id=workflow_run_id,
                    active_run_claimed_at=workflow_start_time,
                )
            )
            return bool(result.rowcount > 0)  # type: ignore[attr-defined]

    async def get_stored_turns(
        self, document_id: str, workspace_id: str, turn_ids: list[str]
    ) -> tuple[int, set[str]]:
        """What a conversation has stored right now (#444, #445).

        A workflow run can't know this by itself: an earlier run may have
        stored turns, and a delete removes them without telling the workflow.

        Returns:
            The conversation's turn count, and which of ``turn_ids`` have
            chunks. ``(0, set())`` if it isn't stored.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        documents, chunks = self.processed_documents, self.document_chunks
        with self.get_session() as session:
            row = session.execute(
                select(documents.c.id, documents.c.metadata).where(
                    documents.c.document_id == document_id,
                    documents.c.workspace_id == workspace_id,
                )
            ).first()
            if row is None:
                return 0, set()
            turn_id = chunks.c.metadata["turn_id"].astext
            stored = session.execute(
                select(turn_id)
                .distinct()
                .where(chunks.c.processed_document_id == row[0], turn_id.in_(turn_ids))
            ).scalars()
            return int((row[1] or {}).get("turn_count") or 0), set(stored)

    async def set_turn_tags(
        self, document_id: str, workspace_id: str, turn_id: str, tags: list[str], edited_at: int
    ) -> list[int]:
        """Replace the user tags of one stored turn, unless it has newer ones (#449).

        Returns:
            The indexes of the turn's chunks if they now hold this edit, also
            when they already did; empty if the turn isn't stored or has newer tags.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        chunks, documents = self.document_chunks, self.processed_documents
        stored_at = func.coalesce(chunks.c.metadata[USER_TAGS_AT_KEY].astext.cast(BigInteger), -1)
        edit = {"user_tags": tags, USER_TAGS_AT_KEY: edited_at}
        already_stored = and_(
            stored_at == edited_at, chunks.c.metadata["user_tags"] == type_coerce(tags, JSONB)
        )
        # `||` replaces the keys and keeps the rest of the metadata.
        with self.get_session() as session:
            return list(
                session.execute(
                    chunks.update()
                    .where(
                        chunks.c.processed_document_id.in_(
                            select(documents.c.id).where(
                                documents.c.document_id == document_id,
                                documents.c.workspace_id == workspace_id,
                            )
                        ),
                        chunks.c.metadata["turn_id"].astext == turn_id,
                        or_(stored_at < edited_at, already_stored),
                    )
                    .values(metadata=chunks.c.metadata.concat(edit))
                    .returning(chunks.c.chunk_index)
                ).scalars()
            )

    async def get_conversation_document_id(self, workspace_id: str, external_id: str) -> str | None:
        """The document id a workspace's conversation is stored under (#443).

        Looked up by owner, never derived, so a conversation created under the
        ambiguous pre-#443 id is only ever returned to its own workspace.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        table = self.processed_documents
        with self.get_session() as session:
            row = session.execute(
                table.select()
                .with_only_columns(table.c.document_id)
                .where(
                    table.c.workspace_id == workspace_id,
                    table.c.external_id == external_id,
                    table.c.document_type == "conversation",
                )
            ).first()
        return str(row[0]) if row is not None else None

    async def is_active_run(self, document_id: str, workflow_run_id: str) -> bool:
        """Check the fencing token before a non-transactional write (#110).

        PostgreSQL writes fence themselves atomically via the conditional
        UPSERT in store_processed_document (the WHERE clause and the check
        happen in the same statement, so there is no race). Weaviate has no
        equivalent transactional primitive, so store_in_weaviate
        (activities/store.py) calls this immediately before its destructive
        delete+write as a best-effort guard -- it narrows, but does not
        close, the window a superseded run's write can land in: check ->
        delete is one DB round trip, tight; but delete -> write is NOT
        immediate (store_chunks_with_tenant embeds the chunk batch, a
        tens-of-seconds blocking call, AFTER the delete and before the actual
        write -- see store_in_weaviate's own comment for the detail). A
        document that predates migration 016, or was never claimed for some
        other reason, has active_run_id IS NULL, which is treated as
        unclaimed (permitted) -- consistent with the Postgres-side fencing
        check.

        Returns:
            True if unclaimed or claimed by workflow_run_id (write permitted);
            False if claimed by a DIFFERENT run (write should be skipped).
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            row = session.execute(
                self.processed_documents.select()
                .with_only_columns(self.processed_documents.c.active_run_id)
                .where(self.processed_documents.c.document_id == document_id)
            ).first()

        if row is None:
            # No document row at all yet -- nothing to conflict with.
            return True
        active_run_id = row[0]
        return active_run_id is None or active_run_id == workflow_run_id

    async def update_document_status(
        self,
        document_id: str,
        status: DocumentStatus,
        error_message: str | None = None,
        workflow_run_id: str | None = None,
    ) -> bool:
        """Update document processing status.

        Args:
            document_id: Document ID
            status: New status
            error_message: Error message if failed
            workflow_run_id: Fences this write (#110 follow-up) the same way
                store_processed_document is fenced -- when provided, the
                UPDATE only applies if the document is unclaimed or still
                claimed by this run. Without this, a terminated (superseded)
                run's in-flight 'processing'/'failed' status write could land
                AFTER a newer run finished, leaving status='processing' with
                processed_at=NULL forever on a document whose actual content
                is correct -- a status API that lies with no self-heal, even
                though the content-level fencing (active_run_id on the store
                activities) already protects the content itself. None skips
                the fence entirely (unconditional write, pre-#110 behavior)
                for any caller without a run context.

        Returns:
            True if updated
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            now = datetime.now(UTC)
            conditions = [self.processed_documents.c.document_id == document_id]
            if workflow_run_id is not None:
                conditions.append(
                    self.processed_documents.c.active_run_id.is_(None)
                    | (self.processed_documents.c.active_run_id == workflow_run_id)
                )
            result = session.execute(
                self.processed_documents.update()
                .where(*conditions)
                .values(
                    status=status.value,
                    error_message=error_message,
                    updated_at=now,
                    processed_at=now if status == DocumentStatus.PROCESSED else None,
                )
            )
            return bool(result.rowcount > 0)  # type: ignore[return-value]

    async def get_document_status(self, document_id: str) -> dict[str, Any] | None:
        """Get the processing status of a document."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                self.processed_documents.select().where(
                    self.processed_documents.c.document_id == document_id
                )
            ).fetchone()

            if result:
                return dict(result._mapping)
            return None

    async def get_documents_by_workspace(
        self,
        workspace_id: str,
        status: DocumentStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Get documents for a workspace."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            query = self.processed_documents.select().where(
                self.processed_documents.c.workspace_id == workspace_id
            )

            if status:
                query = query.where(self.processed_documents.c.status == status.value)

            results = session.execute(
                query.order_by(self.processed_documents.c.created_at.desc())
                .limit(limit)
                .offset(offset)
            ).fetchall()

            return [dict(row._mapping) for row in results]

    async def get_documents_by_tenant(
        self,
        tenant_id: int,
        workspace_id: str | None = None,
        status: DocumentStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Get documents for a tenant, optionally narrowed to one workspace.

        Args:
            tenant_id: The tenant identifier. Every row returned is scoped
                to this tenant regardless of ``workspace_id`` below -- this
                is the actual tenant boundary for this method.
            workspace_id: Optional workspace filter that narrows *within*
                ``tenant_id``'s already-applied scope (#212, follow-up to
                #175/#177). ``None`` is a deliberate, safe opt-out of the
                extra narrowing -- e.g. "every document this tenant owns,
                across all of its workspaces" -- and is checked with
                ``is not None`` (not truthiness) so it is never confused
                with ``""``. ``""`` is never a legitimate "all workspaces"
                spelling (that's what omitting the argument/``None`` is
                for); passing it raises rather than being silently treated
                the same as ``None``, which is what a bare
                ``if workspace_id:`` guard used to do -- indistinguishable
                from "not provided" and a cross-workspace-within-tenant
                widening bug in waiting.
            status: Optional status filter
            limit: Max documents to return
            offset: Offset for pagination

        Returns:
            List of document records, all belonging to tenant_id.

        Raises:
            ValueError: if ``workspace_id`` is provided but blank or
                whitespace-only.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        if workspace_id is not None and not workspace_id.strip():
            raise ValueError(
                "get_documents_by_tenant's workspace_id, when provided, must "
                "be non-blank -- pass None to omit the workspace filter "
                "entirely, not an empty string (#212)."
            )

        with self.get_session() as session:
            query = self.processed_documents.select().where(
                self.processed_documents.c.tenant_id == tenant_id
            )

            if workspace_id is not None:
                query = query.where(self.processed_documents.c.workspace_id == workspace_id)

            if status:
                query = query.where(self.processed_documents.c.status == status.value)

            results = session.execute(
                query.order_by(self.processed_documents.c.created_at.desc())
                .limit(limit)
                .offset(offset)
            ).fetchall()

            return [dict(row._mapping) for row in results]

    async def chunk_index_exists(self, document_id: str, chunk_index: int) -> bool:
        """Check whether a chunk row exists at ``chunk_index`` (#133 follow-up).

        Chunks created via the public-api chunk CRUD endpoints can leave
        gaps (hard-delete, no sibling re-index) or push ``chunk_count``
        below ``max(chunk_index)``, so ``chunk_index < chunk_count`` is no
        longer a reliable existence proxy in either direction. This is the
        real check.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            row = session.execute(
                select(self.document_chunks.c.id)
                .where(
                    self.document_chunks.c.document_id == document_id,
                    self.document_chunks.c.chunk_index == chunk_index,
                )
                .limit(1)
            ).first()
            return row is not None

    async def get_chunk_for_reuse(
        self, document_id: str, chunk_index: int
    ) -> dict[str, Any] | None:
        """Look up a chunk's identity for reuse bookkeeping (inherent#394).

        Called with the (document_id, chunk_index) of a candidate SOURCE
        chunk a reuse-detection near-object query just matched, to resolve
        it to the Postgres row ``record_chunk_reuse`` needs to update.
        Returns ``None`` when no such row exists (e.g. the matched Weaviate
        object is stale relative to Postgres -- best-effort, the caller
        simply skips it).
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            row = session.execute(
                select(
                    self.document_chunks.c.id,
                    self.document_chunks.c.reuse_count,
                ).where(
                    self.document_chunks.c.document_id == document_id,
                    self.document_chunks.c.chunk_index == chunk_index,
                )
            ).first()
            if row is None:
                return None
            return {"id": row[0], "reuse_count": row[1]}

    async def record_chunk_reuse(
        self,
        *,
        source_chunk_id: int,
        reusing_document_id: str,
        reusing_chunk_content_hash: str,
        workspace_id: str,
        similarity: float,
    ) -> int | None:
        """Idempotently record one reuse event and bump reuse_count (inherent#394).

        Dedupe key: ``(source_chunk_id, reusing_document_id,
        reusing_chunk_content_hash)`` -- see migration 024's docstring. A
        second call with the SAME triple (e.g. re-ingesting an unchanged
        document) hits ``ON CONFLICT DO NOTHING``: no new event row, no
        double increment, and this returns ``None`` so the caller knows to
        skip re-patching Weaviate too. A genuinely NEW triple (first time
        this source chunk is reused by this document at this content, or a
        previously-reused chunk edited to a new content_hash) inserts a row
        and atomically increments ``document_chunks.reuse_count`` in the
        same call, returning the chunk's new count.

        The increment (``reuse_count = reuse_count + 1``) happens in SQL, on
        the SAME row the just-inserted event references, so two concurrent
        reuse detections for two different reusing documents both land
        correctly instead of racing a read-modify-write in Python.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            insert_result = session.execute(
                pg_insert(self.chunk_reuse_events)
                .values(
                    source_chunk_id=source_chunk_id,
                    reusing_document_id=reusing_document_id,
                    reusing_chunk_content_hash=reusing_chunk_content_hash,
                    workspace_id=workspace_id,
                    similarity=similarity,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        "source_chunk_id",
                        "reusing_document_id",
                        "reusing_chunk_content_hash",
                    ]
                )
            )
            if (insert_result.rowcount or 0) == 0:
                # Already recorded for this exact (source, reusing document,
                # content) triple -- idempotent no-op, matching #394's
                # "re-ingesting the same unchanged document must not
                # double-count" requirement.
                return None

            now = datetime.now(UTC)
            update_result = session.execute(
                self.document_chunks.update()
                .where(self.document_chunks.c.id == source_chunk_id)
                .values(
                    reuse_count=self.document_chunks.c.reuse_count + 1,
                    last_reused_at=now,
                )
                .returning(self.document_chunks.c.reuse_count)
            )
            row = update_result.first()
            new_count = int(row[0]) if row is not None else None
            logger.info(
                "Recorded chunk reuse",
                source_chunk_id=source_chunk_id,
                reusing_document_id=reusing_document_id,
                workspace_id=workspace_id,
                new_reuse_count=new_count,
            )
            return new_count

    async def get_document_chunks(
        self,
        document_id: str,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Get chunks for a document."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            results = session.execute(
                self.document_chunks.select()
                .where(self.document_chunks.c.document_id == document_id)
                .order_by(self.document_chunks.c.chunk_index)
                .limit(limit)
                .offset(offset)
            ).fetchall()

            return [dict(row._mapping) for row in results]

    async def get_chunks_by_workspace(
        self,
        workspace_id: str,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Get all chunks for a workspace."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            results = session.execute(
                self.document_chunks.select()
                .where(self.document_chunks.c.workspace_id == workspace_id)
                .order_by(self.document_chunks.c.document_id, self.document_chunks.c.chunk_index)
                .limit(limit)
                .offset(offset)
            ).fetchall()

            return [dict(row._mapping) for row in results]

    async def search_chunks(
        self,
        workspace_id: str,
        query: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search chunks by content using PostgreSQL full-text search.

        Args:
            workspace_id: The workspace to search in
            query: Search query string
            limit: Maximum results

        Returns:
            List of matching chunks with relevance score
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            # Use PostgreSQL full-text search
            results = session.execute(
                text(
                    """
                    SELECT
                        dc.*,
                        ts_rank(to_tsvector('english', dc.content), plainto_tsquery('english', :query)) as score
                    FROM document_chunks dc
                    WHERE dc.workspace_id = :workspace_id
                    AND to_tsvector('english', dc.content) @@ plainto_tsquery('english', :query)
                    ORDER BY score DESC
                    LIMIT :limit
                """
                ),
                {"workspace_id": workspace_id, "query": query, "limit": limit},
            ).fetchall()

            return [dict(row._mapping) for row in results]

    async def delete_document(self, document_id: str, workspace_id: str) -> bool:
        """Delete a document and its chunks (CASCADE), always scoped to a workspace.

        Args:
            document_id: The document to delete.
            workspace_id: REQUIRED workspace scope (#175, hardened post-#177
                review). Callers that have already resolved ownership via
                ``src.api.ownership.resolve_owned_document`` must pass the
                *resolved* workspace_id here -- it scopes the DELETE's own
                WHERE clause so a TOCTOU race between the ownership check
                and this call (e.g. the document somehow changing workspace
                in between) can never delete a document out from under a
                workspace that no longer owns it. This was originally
                optional ("existing internal callers with no workspace
                context") but an adversarial review of the #177 fix found
                that shape -- "absent means unscoped" -- is exactly what
                produced the ``GET /dead-letter`` empty-string bypass one
                call away; ``grep -rn "delete_document(" src/`` shows
                exactly one caller (``src/api/app.py``), and it always has
                a resolved workspace_id available. Mandatory now, with no
                unscoped fallback to reintroduce.
        """
        if not workspace_id or not workspace_id.strip():
            raise ValueError("delete_document requires a non-blank workspace_id")

        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                self.processed_documents.delete().where(
                    self.processed_documents.c.document_id == document_id,
                    self.processed_documents.c.workspace_id == workspace_id,
                )
            )

            deleted = bool(result.rowcount > 0)  # type: ignore[return-value]
            if deleted:
                logger.info(
                    "Deleted document (cascade)",
                    document_id=document_id,
                    workspace_id=workspace_id,
                )

            return deleted

    async def delete_workspace_documents(self, workspace_id: str) -> int:
        """Delete all documents in a workspace."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                self.processed_documents.delete().where(
                    self.processed_documents.c.workspace_id == workspace_id
                )
            )

            count = result.rowcount
            if count > 0:
                logger.info(
                    "Deleted workspace documents (cascade)",
                    workspace_id=workspace_id,
                    count=count,
                )

            return int(count)  # type: ignore[arg-type]

    # =========================================================================
    # Workspace Purge (inherent#395)
    #
    # Everything below supports the operator-triggered PurgeWorkspaceWorkflow:
    # the purge-state gate, deletes for the per-workspace tables that
    # `delete_workspace_data`/`delete_workspace_documents` above do NOT
    # touch (they only ever covered processed_documents + its cascaded
    # document_chunks), a residue count for the verification report, and the
    # durable receipt. Every delete is a plain `WHERE workspace_id = ...`
    # statement, so re-running it after it already deleted everything just
    # deletes zero rows -- idempotent by construction, no extra bookkeeping
    # needed.
    # =========================================================================

    async def set_workspace_purge_status(self, workspace_id: str, status: str) -> None:
        """Upsert this workspace's purge marker (idempotent: same status twice is a no-op write).

        Args:
            workspace_id: The workspace being purged.
            status: 'purging' (blocks new ingest, purge in progress) or
                'purged' (terminal -- purge completed and verified).
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        if status not in ("purging", "purged"):
            raise ValueError(f"Invalid purge status: {status!r}")

        with self.get_session() as session:
            # Wait for writes already in progress, so the deletes that follow
            # see them (see _workspace_is_purged).
            session.execute(
                select(func.pg_advisory_xact_lock(_PURGE_LOCK, func.hashtext(workspace_id)))
            )
            stmt = pg_insert(self.workspace_purge_state).values(
                workspace_id=workspace_id,
                status=status,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["workspace_id"],
                set_={"status": status, "updated_at": func.now()},
            )
            session.execute(stmt)

        logger.info("Set workspace purge status", workspace_id=workspace_id, status=status)

    async def get_workspace_purge_status(self, workspace_id: str) -> str | None:
        """Return this workspace's purge status, or None if it has never been purged."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            row = session.execute(
                select(self.workspace_purge_state.c.status).where(
                    self.workspace_purge_state.c.workspace_id == workspace_id
                )
            ).first()
            return row[0] if row else None

    async def get_in_flight_document_ids(self, workspace_id: str) -> list[str]:
        """Document ids in this workspace still mid-ingestion (pending/processing).

        Used by the purge workflow to cancel the corresponding Temporal
        ingestion workflows (workflow id ``f"ingest-{document_id}"``) before
        deleting any data, so a slow in-flight run can't write a document
        back in after the purge has already counted it as gone.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            rows = session.execute(
                select(self.processed_documents.c.document_id).where(
                    self.processed_documents.c.workspace_id == workspace_id,
                    self.processed_documents.c.status.in_(
                        [DocumentStatus.PENDING.value, DocumentStatus.PROCESSING.value]
                    ),
                )
            ).all()
            return [r[0] for r in rows]

    async def count_uploads_outside_bucket(self, workspace_id: str, bucket: str) -> int:
        """Documents that public-api uploaded to another bucket than this one (#464)."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        from src.services.uploaded_files import UPLOAD_KEY_REST

        documents = self.processed_documents.c
        with self.get_session() as session:
            count: int = session.execute(
                select(func.count())
                .select_from(self.processed_documents)
                .where(
                    documents.workspace_id == workspace_id,
                    documents.storage_backend == StorageBackendType.S3.value,
                    documents.storage_bucket != bucket,
                    func.split_part(documents.storage_path, "/", 1) == workspace_id,
                    documents.storage_path.regexp_match(f"^[^/]*/{UPLOAD_KEY_REST}$"),
                )
            ).scalar_one()
            return count

    async def delete_workspace_side_tables(self, workspace_id: str) -> dict[str, int]:
        """Delete the per-workspace Postgres rows outside processed_documents/chunks.

        These tables have no FK cascade from processed_documents (unlike
        document_chunks), so `delete_workspace_data` never touched them:
        dead_letter_jobs, ingestion_events, redaction_audit, and the
        workspace_stats_ledger idempotency ledger. Returns the count deleted
        per table.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        deleted: dict[str, int] = {}
        with self.get_session() as session:
            for table in (
                self.dead_letter_jobs,
                self.ingestion_events,
                self.redaction_audit,
                self.workspace_stats_ledger,
            ):
                result = session.execute(table.delete().where(table.c.workspace_id == workspace_id))
                deleted[table.name] = int(result.rowcount)  # type: ignore[arg-type]

        logger.info("Deleted workspace side tables", workspace_id=workspace_id, **deleted)
        return deleted

    # eval_query_events/eval_feedback/eval_cases/eval_runs (eval_run_results
    # cascades from eval_runs) are owned/written by inh-public-api-svc's
    # eval_capture.py, but they live in this SAME Postgres database (see
    # migration 015's own comment: "Workspace deletion must delete eval rows
    # by workspace_id, app-level, like the other per-workspace tables").
    # There is no SQLAlchemy Table object for them here (nothing in
    # inh-ingestion-svc reads/writes eval rows outside this purge), so these
    # are plain `text()` deletes by table name rather than duplicating
    # public-api's ORM models into this service.
    _EVAL_TABLES = ("eval_query_events", "eval_feedback", "eval_cases", "eval_runs")

    async def delete_workspace_eval_data(self, workspace_id: str) -> dict[str, int]:
        """Delete this workspace's rows from the (public-api-owned) eval tables."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        deleted: dict[str, int] = {}
        with self.get_session() as session:
            for table_name in self._EVAL_TABLES:
                result = session.execute(
                    # table_name comes only from the _EVAL_TABLES allowlist and
                    # workspace_id is bound, so nothing untrusted is interpolated.
                    text(
                        f"DELETE FROM {table_name} WHERE workspace_id = :workspace_id"  # nosec B608
                    ),  # noqa: S608
                    {"workspace_id": workspace_id},
                )
                deleted[table_name] = int(result.rowcount)  # type: ignore[arg-type]

        logger.info("Deleted workspace eval data", workspace_id=workspace_id, **deleted)
        return deleted

    async def revoke_workspace_api_keys(self, workspace_id: str) -> int:
        """Revoke (not delete) every active API key scoped to this workspace.

        Purge REVOKES rather than deletes keys: a revoked key still lets an
        operator see who had access to a now-purged workspace and when it
        was cut off (audit value), and `verify_api_key`/key lookups already
        treat status != 'active' as unusable, so revoking is sufficient to
        stop all further use. Returns the number of keys revoked.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                self.api_keys.update()
                .where(
                    self.api_keys.c.workspace_id == workspace_id,
                    self.api_keys.c.status == "active",
                )
                .values(status="revoked", updated_at=func.now())
            )
            count = int(result.rowcount)  # type: ignore[arg-type]

        logger.info("Revoked workspace API keys", workspace_id=workspace_id, count=count)
        return count

    async def count_workspace_residue(self, workspace_id: str) -> dict[str, int]:
        """Count remaining rows per Postgres store for this workspace.

        Zero everywhere means Postgres holds nothing left for this
        workspace. Used both BEFORE a purge (the receipt's `counts_before`)
        and AFTER (`counts_after` / the verification report).
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        counts: dict[str, int] = {}
        with self.get_session() as session:
            for table in (
                self.workspace_metadata,
                self.processed_documents,
                self.document_chunks,
                self.dead_letter_jobs,
                self.ingestion_events,
                self.redaction_audit,
                self.workspace_stats_ledger,
            ):
                counts[table.name] = int(
                    session.execute(
                        select(func.count())
                        .select_from(table)
                        .where(table.c.workspace_id == workspace_id)
                    ).scalar_one()
                )

            counts["api_keys_active"] = int(
                session.execute(
                    select(func.count())
                    .select_from(self.api_keys)
                    .where(
                        self.api_keys.c.workspace_id == workspace_id,
                        self.api_keys.c.status == "active",
                    )
                ).scalar_one()
            )

            for table_name in self._EVAL_TABLES:
                counts[table_name] = int(
                    session.execute(
                        # Allowlisted table_name, bound workspace_id (see above).
                        text(
                            f"SELECT COUNT(*) FROM {table_name} WHERE workspace_id = :workspace_id"  # nosec B608
                        ),  # noqa: S608
                        {"workspace_id": workspace_id},
                    ).scalar_one()
                )

        return counts

    async def record_purge_receipt(
        self,
        purge_workflow_id: str,
        workspace_id: str,
        operator: str,
        retain_audit_logs: bool,
        counts_before: dict[str, int],
        counts_after: dict[str, int],
        verified: bool,
        uploaded_files_bucket: str | None = None,
    ) -> None:
        """Upsert the durable purge receipt for one purge run (idempotent by purge_workflow_id).

        Content-free by construction: every value here is either an
        identifier/flag or a per-store integer count, never document text.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        stored_after: dict[str, Any] = dict(counts_after)
        if uploaded_files_bucket is not None:
            stored_after[_FILES_BUCKET] = uploaded_files_bucket

        with self.get_session() as session:
            stmt = pg_insert(self.workspace_purge_receipts).values(
                purge_workflow_id=purge_workflow_id,
                workspace_id=workspace_id,
                operator=operator,
                retain_audit_logs=retain_audit_logs,
                counts_before=counts_before,
                counts_after=stored_after,
                verified=verified,
                completed_at=func.now(),
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["purge_workflow_id"],
                # A rerun shares the workflow id, so the receipt must describe
                # the rerun completely, including who ran it and with what.
                set_={
                    "operator": operator,
                    "retain_audit_logs": retain_audit_logs,
                    "counts_before": counts_before,
                    "counts_after": stored_after,
                    "verified": verified,
                    "requested_at": func.now(),
                    "completed_at": func.now(),
                },
            )
            session.execute(stmt)

        logger.info(
            "Recorded workspace purge receipt",
            purge_workflow_id=purge_workflow_id,
            workspace_id=workspace_id,
            verified=verified,
            uploaded_files_bucket=uploaded_files_bucket,
        )

    async def get_purge_receipt(self, workspace_id: str) -> dict[str, Any] | None:
        """Return the most recent purge receipt for a workspace, or None."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            row = (
                session.execute(
                    select(self.workspace_purge_receipts)
                    .where(self.workspace_purge_receipts.c.workspace_id == workspace_id)
                    .order_by(self.workspace_purge_receipts.c.created_at.desc())
                    .limit(1)
                )
                .mappings()
                .first()
            )
            return _purge_receipt(row) if row else None

    async def get_purge_receipt_by_workflow_id(
        self, purge_workflow_id: str
    ) -> dict[str, Any] | None:
        """Return the purge receipt for a specific purge workflow run, or None."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            row = (
                session.execute(
                    select(self.workspace_purge_receipts).where(
                        self.workspace_purge_receipts.c.purge_workflow_id == purge_workflow_id
                    )
                )
                .mappings()
                .first()
            )
            return _purge_receipt(row) if row else None

    async def get_processing_stats(self, workspace_id: str) -> dict[str, Any]:
        """Get processing statistics, always scoped to a workspace.

        Args:
            workspace_id: REQUIRED workspace scope (#212, follow-up to
                #175/#177). Unlike ``get_documents_by_tenant``, this query
                has no other scoping column (no ``tenant_id`` filter is
                ever applied here) -- so a falsy value wouldn't just widen
                the result, it would return GLOBAL aggregate counts across
                every tenant and workspace in one call. These are
                aggregates, not raw rows, but "every customer's document
                counts in one response" is still cross-tenant data this
                method has no legitimate caller for today (``grep -rn
                "get_processing_stats(" src/`` finds none -- only tests,
                all of which already pass a workspace_id). It is now
                mandatory and a falsy value RAISES rather than silently
                falling back to the unfiltered/global query, matching the
                ``if workspace_id:`` fail-open shape #177 already fixed on
                ``get_dead_letter_jobs``. A future "global admin stats"
                endpoint should add its own explicitly-named method (or an
                explicit ``workspace_id: Literal[None]`` opt-in) rather
                than reintroduce "falsy means unscoped" here.

        Returns:
            Aggregate stats dict, scoped to workspace_id.

        Raises:
            ValueError: if ``workspace_id`` is falsy (``""`` or
                whitespace-only).
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        if not workspace_id or not workspace_id.strip():
            raise ValueError(
                "get_processing_stats requires a non-blank workspace_id -- "
                "returning global processing stats across every workspace "
                "is not a supported operation of this method (#212)."
            )

        with self.get_session() as session:
            # `where_clause` is a single in-code string literal -- never a
            # caller value -- and the workspace_id itself is a bound parameter,
            # so the f-string below interpolates no untrusted input.
            where_clause = "WHERE workspace_id = :workspace_id"
            params = {"workspace_id": workspace_id}

            stats_query = text(
                f"""
                SELECT
                    COUNT(*) as total_documents,
                    SUM(CASE WHEN status = 'processed' THEN 1 ELSE 0 END) as processed_documents,
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) as pending_documents,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed_documents,
                    SUM(chunk_count) as total_chunks,
                    SUM(text_length) as total_text_length,
                    AVG(processing_time_ms) as avg_processing_time_ms,
                    SUM(size_bytes) as total_size_bytes
                FROM processed_documents
                {where_clause}
            """  # nosec B608 -- where_clause is a literal; see comment above
            )

            result = session.execute(stats_query, params).fetchone()

            if result:
                return {
                    "total_documents": result[0] or 0,
                    "processed_documents": result[1] or 0,
                    "pending_documents": result[2] or 0,
                    "failed_documents": result[3] or 0,
                    "total_chunks": result[4] or 0,
                    "total_text_length": result[5] or 0,
                    "avg_processing_time_ms": float(result[6]) if result[6] else 0,
                    "total_size_bytes": result[7] or 0,
                }

            return {}

    async def get_tenant_stats(self, tenant_id: int) -> dict[str, Any]:
        """Get statistics for a specific tenant.

        Args:
            tenant_id: The tenant identifier

        Returns:
            Statistics dict
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                text(
                    """
                    SELECT
                        COUNT(*) as total_documents,
                        SUM(CASE WHEN status = 'processed' THEN 1 ELSE 0 END) as processed_documents,
                        SUM(chunk_count) as total_chunks,
                        SUM(size_bytes) as total_size_bytes,
                        COUNT(DISTINCT workspace_id) as workspace_count
                    FROM processed_documents
                    WHERE tenant_id = :tenant_id
                """
                ),
                {"tenant_id": tenant_id},
            ).fetchone()

            if result:
                return {
                    "tenant_id": tenant_id,
                    "total_documents": result[0] or 0,
                    "processed_documents": result[1] or 0,
                    "total_chunks": result[2] or 0,
                    "total_size_bytes": result[3] or 0,
                    "workspace_count": result[4] or 0,
                }

            return {"tenant_id": tenant_id}

    # =========================================================================
    # Dead-Letter Job Methods
    # =========================================================================

    async def add_dead_letter_job(
        self,
        document_id: str,
        workspace_id: str,
        user_id: str,
        workflow_run_id: str | None,
        original_message: dict,
        error_message: str,
        error_type: str,
        dedup_key: str = "",
        failed_at: datetime | None = None,
    ) -> int:
        """Insert a failed ingestion job into the dead-letter table.

        Args:
            document_id: The document identifier
            workspace_id: The workspace identifier
            user_id: The user identifier
            workflow_run_id: The Temporal workflow run ID (if available)
            original_message: The full original MQ message dict
            error_message: The final error message
            error_type: Classification of the error (e.g. 'extraction_failed')
            dedup_key: Disambiguates multiple dead-letter rows within the
                same (document_id, workflow_run_id) pair (#363) -- callers
                with at most one dead-letter per run (the historical case,
                e.g. DocumentIngestionWorkflow) leave this at the default
                '' and get identical dedup behavior to before this
                parameter existed; ConversationMemoryWorkflow passes a
                per-batch value (stable across retries of the SAME failed
                flush, distinct across different flushes) since one run can
                dead-letter more than once. See migration 021.
            failed_at: When the run failed, stored as created_at. Rows of one
                document are ordered by it, because a delayed insert can land
                after the row of a newer run (#370). Default: now.

        Returns:
            The dead-letter job id
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        # A failed retry is a new run, so it gets a new row. Carry the count over,
        # or a document that fails every retry always reads retry_count=0 (#370).
        retry_count: Any = 0
        payload: Any = original_message
        if not error_type.startswith(self.CONVERSATION_ERROR_TYPE_PREFIX):
            previous = self.dead_letter_jobs.alias("previous")
            retry_count = (
                select(func.coalesce(func.max(previous.c.retry_count), 0))
                .where(
                    previous.c.document_id == document_id,
                    previous.c.workspace_id == workspace_id,
                    previous.c.status == "retrying",
                )
                .scalar_subquery()
            )
            # Checked inside the INSERT, so the row and the proof are written together.
            document_existed = exists().where(
                self.processed_documents.c.document_id == document_id,
                self.processed_documents.c.workspace_id == workspace_id,
            )
            payload = sql_cast(original_message, JSONB).op("||")(
                case(
                    (document_existed, sql_cast({self.DOCUMENT_EXISTED_KEY: True}, JSONB)),
                    else_=sql_cast({}, JSONB),
                )
            )

        with self.get_session() as session:
            if self._workspace_is_purged(session, workspace_id):
                logger.info(
                    "Workspace purged; dead-letter job not recorded",
                    workspace_id=workspace_id,
                )
                return 0
            now = datetime.now(UTC)
            # Upsert-do-nothing on (document_id, workflow_run_id, dedup_key):
            # a record-retry (insert commits then loses its ack) must not
            # create a duplicate dead-letter row, which the retry API could
            # otherwise re-ingest twice (#24). NULL workflow_run_id rows are
            # distinct in Postgres, so pre-workflow failures aren't deduped
            # (correct — no run to key on). dedup_key (#363) is what lets a
            # long-lived run dead-letter MULTIPLE distinct batches instead of
            # every batch after the first silently colliding with it.
            result = session.execute(
                pg_insert(self.dead_letter_jobs)
                .values(
                    document_id=document_id,
                    workspace_id=workspace_id,
                    user_id=user_id,
                    workflow_run_id=workflow_run_id,
                    original_message=payload,
                    error_message=error_message,
                    error_type=error_type,
                    dedup_key=dedup_key,
                    retry_count=retry_count,
                    status="pending",
                    created_at=failed_at or now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=["document_id", "workflow_run_id", "dedup_key"]
                )
                .returning(self.dead_letter_jobs.c.id)
            )
            job_id = result.scalar_one_or_none()
            if job_id is None:
                # Row already existed for this run — return its id (idempotent).
                job_id = session.execute(
                    self.dead_letter_jobs.select()
                    .with_only_columns(self.dead_letter_jobs.c.id)
                    .where(
                        self.dead_letter_jobs.c.document_id == document_id,
                        self.dead_letter_jobs.c.workflow_run_id == workflow_run_id,
                        self.dead_letter_jobs.c.dedup_key == dedup_key,
                    )
                    .limit(1)
                ).scalar_one_or_none()

            logger.info(
                "Added dead-letter job",
                job_id=job_id,
                document_id=document_id,
                error_type=error_type,
            )
            return cast(int, job_id)

    async def get_dead_letter_jobs(
        self,
        workspace_id: str,
        status: str | None = "pending",
        limit: int = 50,
        before_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get dead-letter jobs, newest first, always scoped to a workspace.

        Args:
            workspace_id: REQUIRED workspace scope. This method's only
                caller is the multi-tenant ``GET /dead-letter`` HTTP route
                (#177), and a post-fix adversarial review found that an
                earlier version of this method treated a falsy
                ``workspace_id`` (``None`` or ``""``) as "no filter" via a
                bare ``if workspace_id:`` guard -- i.e. it FAILED OPEN,
                widening the query to every tenant instead of raising. A
                security-scoping parameter that can be disabled by passing
                an empty string is not a filter. It is now mandatory and a
                falsy value RAISES rather than silently broadening scope --
                this is a deliberately redundant second layer: the route
                itself already boundary-validates via
                ``src.api.ownership.require_workspace_id`` before calling
                this method, but that guard living only in the route would
                mean the NEXT caller of this method (a script, a future
                route) could reintroduce the exact same fail-open bug by
                simply not calling it. The DB layer is where that can't
                happen twice.
            status: Optional status filter (``None`` = no status filter --
                e.g. an operator wanting every dead-letter job in their
                workspace regardless of status). Unlike ``workspace_id``,
                "no filter" here is safe: it never crosses a tenant
                boundary, it only widens which STATUSES are shown WITHIN
                the workspace the caller already proved it owns. Default
                ``'pending'``.
            limit: Maximum results to return.
            before_id: Only jobs with a smaller id (page cursor, #370).

        Returns:
            List of dead-letter job records, all belonging to workspace_id.

        Raises:
            ValueError: if ``workspace_id`` is falsy (``None``, ``""``, or
                whitespace-only).
        """
        if not workspace_id or not workspace_id.strip():
            raise ValueError(
                "get_dead_letter_jobs requires a non-blank workspace_id -- "
                "listing dead-letter jobs across every workspace is not a "
                "supported operation of this method (#177)."
            )

        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            query = self.dead_letter_jobs.select().where(
                self.dead_letter_jobs.c.workspace_id == workspace_id
            )

            if status:
                query = query.where(self.dead_letter_jobs.c.status == status)
            if before_id is not None:
                query = query.where(self.dead_letter_jobs.c.id < before_id)

            # By id, not created_at: before_id must match the sort order.
            results = session.execute(
                query.order_by(self.dead_letter_jobs.c.id.desc()).limit(limit)
            ).fetchall()

            return [dict(row._mapping) for row in results]

    async def get_dead_letter_job(self, job_id: int) -> dict[str, Any] | None:
        """Get a single dead-letter job by ID.

        Args:
            job_id: The dead-letter job identifier

        Returns:
            Dead-letter job record or None
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                self.dead_letter_jobs.select().where(self.dead_letter_jobs.c.id == job_id)
            ).fetchone()

            if result:
                return dict(result._mapping)
            return None

    async def update_dead_letter_status(
        self,
        job_id: int,
        status: str,
        resolved_at: datetime | None = None,
        expected_status: str | None = None,
    ) -> bool:
        """Update the status of a dead-letter job.

        Args:
            job_id: The dead-letter job identifier
            status: New status ('pending', 'retrying', 'resolved', 'abandoned')
            resolved_at: Optional resolution timestamp
            expected_status: When set, update only a row still in this status

        Returns:
            True if updated
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            values: dict[str, Any] = {
                "status": status,
                "updated_at": datetime.now(UTC),
            }
            if resolved_at is not None:
                values["resolved_at"] = resolved_at

            conditions = [self.dead_letter_jobs.c.id == job_id]
            if expected_status is not None:
                conditions.append(self.dead_letter_jobs.c.status == expected_status)
            result = session.execute(
                self.dead_letter_jobs.update().where(*conditions).values(**values)
            )
            return bool(result.rowcount > 0)  # type: ignore[return-value]

    async def resolve_dead_letter_jobs_for_document(self, document_id: str) -> int:
        """Mark a document's outstanding dead-letter rows resolved (#249, #287).

        Before this method existed, NOTHING ever wrote status='resolved':
        ``update_dead_letter_status`` had exactly two call sites (the retry
        route resetting to 'pending' on a re-trigger failure, and the abandon
        route), so a job whose retry fully succeeded sat at status='retrying'
        forever -- indistinguishable from a retry still in flight or one that
        silently failed.

        Keyed on ``document_id`` (not the dead-letter job id): a successful
        ingestion of document X genuinely resolves X's outstanding
        dead-letter rows, and this avoids threading a job id through the
        re-published message payload (the retry route re-publishes the
        original upload-event message, which has no room for it).

        Covers BOTH unresolved statuses (see
        ``DEAD_LETTER_UNRESOLVED_STATUSES``):

        * ``'retrying'`` -- the #249 case: a retry that has now succeeded.
        * ``'pending'`` -- the #287 case: a failure nobody ever pressed Retry
          on, superseded by a later successful run of the same document.
          #249 scoped this out on the theory that a 'pending' row means
          "never retried, so still outstanding", but that reasoning does not
          survive the document actually reaching 'processed'. Two things
          made the omission bite. First, ``GET /dead-letter`` defaults to
          ``status='pending'``, so the rows the DEFAULT listing shows were
          exactly the ones nothing ever resolved -- a document repaired by
          re-upload still read as broken forever. Second, ``document_id`` is
          STABLE across a corrective re-upload: ``document_intake`` reuses
          the existing id on a (workspace, filename) match even when the
          bytes changed (the #60 reindex-on-edit path), so the repaired run
          lands on the same id as the failed one. Pressing Retry on the
          stale row then re-published the OLD payload over the now-healthy
          document; ``supersede_running=False`` does not help, because by
          then nothing is in flight. Resolving the row makes the retry
          route's own 409 guard (which admits only 'pending'/'retrying')
          reject that replay.

        A plain "set every row for this document_id to resolved" would go
        too far in the other direction -- it would also flip 'abandoned'
        rows. The WHERE clause is the whole point of this method existing as
        scoped SQL rather than a bare ``update_dead_letter_status`` call.

        Args:
            document_id: The document identifier whose dead-letter rows to
                resolve.

        Returns:
            Number of dead-letter rows updated (0 if none were outstanding).
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            now = datetime.now(UTC)
            result = session.execute(
                self.dead_letter_jobs.update()
                .where(
                    self.dead_letter_jobs.c.document_id == document_id,
                    self.dead_letter_jobs.c.status.in_(self.DEAD_LETTER_UNRESOLVED_STATUSES),
                )
                .values(status="resolved", resolved_at=now, updated_at=now)
            )
            return int(result.rowcount)  # type: ignore[return-value]

    async def reconcile_dead_letter_jobs(self, document_id: str | None = None) -> dict[str, int]:
        """Close unresolved rows that no longer describe an open failure (#370).

        * ``resolved``: a later run of the document succeeded, but its
          best-effort resolve did not land. Proof is the stats ledger, written
          only after both stores succeeded; ``status='processed'`` is not
          enough, because it is set before the vectors are written.
        * ``expired``: the document row existed when the failure was recorded
          (``DOCUMENT_EXISTED_KEY``) and is gone now, so the document was deleted.
          Without that proof the row stays open and retriable: the document row
          may never have been created. Rows from older versions have no proof.
        * ``superseded``: a newer unresolved row exists for the same document.
          That one carries the current failure and payload.

        Conversation rows are never closed here: a conversation whose first
        flush failed has no document row either, and each row holds different
        turns. Rows are kept in the table, only their status changes.

        Args:
            document_id: Limit to one document; None covers every workspace
                (maintenance only: it returns counts, never rows).

        Returns:
            Number of rows moved to each status.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            rows = session.execute(
                text(
                    """
                    WITH candidates AS (
                        SELECT d.id,
                            CASE
                                WHEN p.id IS NULL
                                    AND d.original_message->:existed_key IS NOT NULL
                                    THEN 'expired'
                                WHEN p.status = 'processed'
                                    AND p.workspace_id = d.workspace_id
                                    AND p.active_run_id IS DISTINCT FROM d.workflow_run_id
                                    AND EXISTS (
                                        SELECT 1 FROM workspace_stats_ledger l
                                        WHERE l.workflow_run_id = p.active_run_id
                                          AND l.applied_at > d.created_at
                                    ) THEN 'resolved'
                                WHEN d.workflow_run_id IS NOT NULL
                                    AND EXISTS (
                                        SELECT 1 FROM dead_letter_jobs n
                                        WHERE n.document_id = d.document_id
                                          AND n.workspace_id = d.workspace_id
                                          AND (n.created_at, n.id) > (d.created_at, d.id)
                                          AND n.workflow_run_id IS NOT NULL
                                          AND n.status IN ('pending', 'retrying')
                                          AND NOT starts_with(n.error_type, :conversation)
                                    ) THEN 'superseded'
                            END AS new_status
                        FROM dead_letter_jobs d
                        LEFT JOIN processed_documents p ON p.document_id = d.document_id
                        WHERE d.status IN ('pending', 'retrying')
                          AND NOT starts_with(d.error_type, :conversation)
                          AND (CAST(:document_id AS TEXT) IS NULL
                               OR d.document_id = :document_id)
                        FOR UPDATE OF d SKIP LOCKED
                    )
                    UPDATE dead_letter_jobs j
                    SET status = c.new_status, resolved_at = NOW(), updated_at = NOW()
                    FROM candidates c
                    WHERE j.id = c.id AND c.new_status IS NOT NULL
                    RETURNING j.id, j.document_id, j.status
                    """
                ),
                {
                    "document_id": document_id,
                    "conversation": self.CONVERSATION_ERROR_TYPE_PREFIX,
                    "existed_key": self.DOCUMENT_EXISTED_KEY,
                },
            ).fetchall()

        counts: dict[str, int] = {}
        for row in rows:
            counts[row.status] = counts.get(row.status, 0) + 1
            logger.info(
                "Closed outdated dead-letter job",
                job_id=row.id,
                document_id=row.document_id,
                status=row.status,
            )
        return counts

    def _failed_chunks_expired(self, retention_days: int) -> ColumnElement[bool]:
        """Condition on processed_documents: its chunks may be deleted (#454).

        Deleting cannot be undone, so every part must hold and any doubt keeps
        the chunks:

        * a file document that is 'failed' and was not changed for that long;
        * it was never indexed: no run is known to have succeeded, and its chunks
          never replaced those of another run, which may have been a good version.
          After a failed refresh the stored chunks are the only text left of a
          document that used to work, so they stay;
        * every chunk has a known run and was not edited (an edit moves
          ingested_at away from created_at). Chunks added by hand have no run;
        * no dead-letter job is waiting: someone may still repair the document.

        Conversations are excluded: they have no source file to rebuild from.
        """
        docs, chunks = self.processed_documents.c, self.document_chunks.c
        events, jobs = self.ingestion_events.c, self.dead_letter_jobs.c
        ledger = self.workspace_stats_ledger.c
        return and_(
            docs.status == DocumentStatus.FAILED.value,
            docs.document_type == "file",
            docs.chunks_replaced.is_(False),
            docs.updated_at < func.now() - timedelta(days=retention_days),
            exists().where(chunks.processed_document_id == docs.id),
            ~exists().where(
                chunks.processed_document_id == docs.id,
                or_(
                    chunks.workflow_run_id.is_(None),
                    chunks.ingested_at.is_distinct_from(chunks.created_at),
                    exists().where(ledger.workflow_run_id == chunks.workflow_run_id),
                ),
            ),
            ~exists().where(
                events.document_id == docs.document_id,
                events.event_type == "stored_weaviate",
                events.status == "succeeded",
            ),
            ~exists().where(
                jobs.document_id == docs.document_id,
                jobs.status.in_(self.DEAD_LETTER_UNRESOLVED_STATUSES),
            ),
        )

    async def list_expired_failed_chunk_documents(self, retention_days: int) -> list[dict]:
        """Documents whose failed chunks are old enough to delete (#454)."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        docs = self.processed_documents.c
        with self.get_session() as session:
            rows = session.execute(
                select(docs.document_id, docs.workspace_id)
                .where(self._failed_chunks_expired(retention_days))
                .order_by(docs.id)
            ).fetchall()
        return [dict(row._mapping) for row in rows]

    async def delete_expired_failed_chunks(self, document_id: str, retention_days: int) -> int:
        """Delete one document's failed chunks if that is still allowed (#454).

        Locks the document and its chunks, then checks the condition again: a
        refresh, edit or reindex may have started since the document was listed.
        NOWAIT, so this never blocks or deadlocks a user's write; if a row is in
        use it raises and nothing is deleted.

        Returns:
            Number of chunks deleted.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        docs, chunks = self.processed_documents, self.document_chunks
        with self.get_session() as session:
            doc_pk = session.execute(
                select(docs.c.id)
                .where(docs.c.document_id == document_id)
                .with_for_update(nowait=True)
            ).scalar_one_or_none()
            if doc_pk is None:
                return 0
            session.execute(
                select(chunks.c.id)
                .where(chunks.c.processed_document_id == doc_pk)
                .with_for_update(nowait=True)
            ).fetchall()
            allowed = session.execute(
                select(docs.c.id).where(
                    docs.c.id == doc_pk, self._failed_chunks_expired(retention_days)
                )
            ).first()
            if allowed is None:
                return 0

            result = session.execute(
                chunks.delete().where(chunks.c.processed_document_id == doc_pk)
            )
            # The workspace counters never included a failed run, so only the
            # document's own count changes.
            session.execute(docs.update().where(docs.c.id == doc_pk).values(chunk_count=0))
            deleted = int(result.rowcount or 0)  # type: ignore[attr-defined]
        logger.info("Deleted chunks of a failed run", document_id=document_id, chunks=deleted)
        return deleted

    async def touch_document(self, document_id: str) -> None:
        """Mark a document as recently used, so retention keeps its chunks (#454)."""
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            session.execute(
                self.processed_documents.update()
                .where(self.processed_documents.c.document_id == document_id)
                .values(updated_at=datetime.now(UTC))
            )

    async def count_unresolved_dead_letter_jobs(self) -> dict[tuple[str, str], int]:
        """Count unresolved rows over all workspaces, keyed by (status, kind).

        For the /metrics gauge (#370): numbers only, never rows. Combinations
        without rows are returned as 0, so a drained backlog reads 0.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        counts = {
            (status, kind): 0
            for status in self.DEAD_LETTER_UNRESOLVED_STATUSES
            for kind in ("document", "conversation")
        }
        jobs = self.dead_letter_jobs
        is_conversation = jobs.c.error_type.startswith(
            self.CONVERSATION_ERROR_TYPE_PREFIX, autoescape=True
        ).label("is_conversation")
        with self.get_session() as session:
            for row in session.execute(
                select(jobs.c.status, is_conversation, func.count().label("total"))
                .where(jobs.c.status.in_(self.DEAD_LETTER_UNRESOLVED_STATUSES))
                .group_by(jobs.c.status, is_conversation)
            ):
                kind = "conversation" if row.is_conversation else "document"
                counts[(row.status, kind)] = int(row.total)
        return counts

    async def get_dead_letter_replay_blocker(self, job_id: int) -> str | None:
        """Say why replaying this job could damage newer or foreign data (#370).

        The payload is outdated once a run that started after this failure has
        stored the document. 'processed' is enough here, unlike in
        ``reconcile_dead_letter_jobs``: refusing a replay loses nothing, while
        the stats ledger row that proves success can be missing.

        Reads the facts itself instead of relying on ``reconcile_dead_letter_jobs``:
        that skips rows locked by another session, which leaves the job looking open.

        Returns:
            The reason, or None if the job may be replayed.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            row = session.execute(
                text(
                    """
                    SELECT p.id IS NULL
                               AND d.original_message->:existed_key IS NOT NULL AS deleted,
                           p.workspace_id <> d.workspace_id AS foreign_document,
                           EXISTS (
                               SELECT 1 FROM dead_letter_jobs n
                               WHERE n.document_id = d.document_id
                                 AND n.workspace_id = d.workspace_id
                                 AND (n.created_at, n.id) > (d.created_at, d.id)
                                 AND n.workflow_run_id IS NOT NULL
                                 AND NOT starts_with(n.error_type, :conversation)
                           ) AS failed_again,
                           p.active_run_claimed_at > d.created_at
                               AND p.active_run_id IS DISTINCT FROM d.workflow_run_id
                               AND (p.status = 'processed' OR EXISTS (
                                   SELECT 1 FROM workspace_stats_ledger l
                                   WHERE l.workflow_run_id = p.active_run_id
                               )) AS outdated
                    FROM dead_letter_jobs d
                    LEFT JOIN processed_documents p ON p.document_id = d.document_id
                    WHERE d.id = :job_id
                    """
                ),
                {
                    "job_id": job_id,
                    "conversation": self.CONVERSATION_ERROR_TYPE_PREFIX,
                    "existed_key": self.DOCUMENT_EXISTED_KEY,
                },
            ).first()
        if row is None:
            return None
        if row.deleted:
            return "the document was deleted"
        if row.foreign_document:
            return "the document id now belongs to another workspace"
        if row.outdated:
            return "a newer run already stored this document; refresh or re-upload it instead"
        if row.failed_again:
            return "a newer run of this document failed; retry that job instead"
        return None

    async def has_user_written_chunks(self, document_id: str) -> bool:
        """Whether a user added or edited chunks of this document (#133).

        Re-processing the source file replaces them.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        chunks = self.document_chunks.c
        with self.get_session() as session:
            return bool(
                session.execute(
                    select(
                        exists().where(
                            chunks.document_id == document_id,
                            (chunks.metadata["chunk_source"].astext == "manual_api")
                            # An edit moves ingested_at past created_at.
                            | (chunks.ingested_at > chunks.created_at),
                        )
                    )
                ).scalar_one()
            )

    async def increment_dead_letter_retry(
        self, job_id: int, *, expected_status: str, expected_retry_count: int
    ) -> bool:
        """Claim a job for retry: count the attempt and set it to 'retrying'.

        Args:
            job_id: The dead-letter job identifier
            expected_status: The status the caller read. If the row has changed
                since, nothing is written, so a resolved row is never reopened.
            expected_retry_count: The count the caller read. Without it, two
                retries that both read 'retrying' would both claim the row.

        Returns:
            True if claimed
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            result = session.execute(
                text(
                    """
                    UPDATE dead_letter_jobs
                    SET retry_count = retry_count + 1,
                        status = 'retrying',
                        updated_at = NOW()
                    WHERE id = :job_id AND status = :expected_status
                      AND retry_count = :expected_retry_count
                """
                ),
                {
                    "job_id": job_id,
                    "expected_status": expected_status,
                    "expected_retry_count": expected_retry_count,
                },
            )
            return bool(result.rowcount > 0)  # type: ignore[return-value]

    # =========================================================================
    # Ingestion Event (Data Lineage) Methods
    # =========================================================================

    async def record_ingestion_event(
        self,
        workflow_run_id: str,
        document_id: str,
        workspace_id: str | None,
        event_type: str,
        status: str,
        duration_ms: int | None = None,
        metadata: dict | None = None,
    ) -> int:
        """Record an ingestion pipeline event for data lineage tracking.

        Args:
            workflow_run_id: The Temporal workflow run ID
            document_id: The document identifier
            workspace_id: The workspace identifier
            event_type: Pipeline step name (e.g. 'tenant_ready', 'document_fetched')
            status: Event outcome ('started', 'succeeded', 'failed')
            duration_ms: Step duration in milliseconds
            metadata: Optional extra context (error messages, counts, etc.)

        Returns:
            The ingestion event id
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            if self._workspace_is_purged(session, workspace_id):
                logger.info(
                    "Workspace purged; ingestion event not recorded",
                    workspace_id=workspace_id,
                )
                return 0
            result = session.execute(
                self.ingestion_events.insert()
                .values(
                    workflow_run_id=workflow_run_id,
                    document_id=document_id,
                    workspace_id=workspace_id,
                    event_type=event_type,
                    status=status,
                    duration_ms=duration_ms,
                    metadata=metadata,
                )
                .returning(self.ingestion_events.c.id)
            )
            event_id: int = result.scalar_one()  # type: ignore[assignment]

            logger.debug(
                "Recorded ingestion event",
                event_id=event_id,
                workflow_run_id=workflow_run_id,
                document_id=document_id,
                event_type=event_type,
                status=status,
            )
            return event_id

    async def get_ingestion_events(self, document_id: str) -> list[dict[str, Any]]:
        """Get all ingestion events for a document, ordered by created_at.

        Args:
            document_id: The document identifier

        Returns:
            List of ingestion event records
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            results = session.execute(
                self.ingestion_events.select()
                .where(self.ingestion_events.c.document_id == document_id)
                .order_by(self.ingestion_events.c.created_at)
            ).fetchall()

            return [dict(row._mapping) for row in results]

    async def get_ingestion_events_by_workflow(self, workflow_run_id: str) -> list[dict[str, Any]]:
        """Get all ingestion events for a workflow run, ordered by created_at.

        Args:
            workflow_run_id: The Temporal workflow run ID

        Returns:
            List of ingestion event records
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            results = session.execute(
                self.ingestion_events.select()
                .where(self.ingestion_events.c.workflow_run_id == workflow_run_id)
                .order_by(self.ingestion_events.c.created_at)
            ).fetchall()

            return [dict(row._mapping) for row in results]

    async def record_redaction_failure(
        self,
        turn_id: str,
        detector: str,
        error_type: str,
        error_message: str | None,
        workflow_run_id: str | None = None,
        workspace_id: str | None = None,
        document_id: str | None = None,
    ) -> int:
        """Insert a redaction_audit row for a turn dropped by redact_turns (#307).

        Called from src/temporal/activities/redact.py exactly once per
        dropped turn -- never on success, only when that turn's own
        redaction pass raised. Deliberately accepts no raw text parameter at
        all: there is no argument this method could pass through into
        ``error_message`` other than the caller-supplied exception's own
        message, so a caller cannot accidentally widen this into a second
        place a leaked credential ends up (see redact.py's module docstring
        and migration 019's comment on the table itself).

        Best-effort like ``record_ingestion_event``/``add_dead_letter_job``:
        raises RuntimeError only when the database isn't connected at all
        (a genuine setup bug); a normal insert failure propagates to the
        caller, which -- per #307's "non-retryable" contract -- must not
        turn that into a reason to retry the whole redact_turns activity.

        Args:
            turn_id: the dropped turn's identifier (never its text).
            detector: which named detector raised (e.g. 'jwt', 'custom').
            error_type: the exception's class name (e.g. 'ValueError').
            error_message: str(exception) -- expected to describe the
                failure, not quote the input; callers must not construct
                exception messages that embed raw turn text.
            workflow_run_id / workspace_id / document_id: optional batch
                context for later lookups, same shape as ingestion_events.

        Returns:
            The redaction_audit row id.
        """
        if not self.engine:
            raise RuntimeError("Database not connected")

        with self.get_session() as session:
            if self._workspace_is_purged(session, workspace_id):
                logger.info(
                    "Workspace purged; redaction failure not recorded",
                    workspace_id=workspace_id,
                )
                return 0
            result = session.execute(
                self.redaction_audit.insert()
                .values(
                    turn_id=turn_id,
                    workflow_run_id=workflow_run_id,
                    workspace_id=workspace_id,
                    document_id=document_id,
                    detector=detector,
                    error_type=error_type,
                    error_message=error_message,
                )
                .returning(self.redaction_audit.c.id)
            )
            audit_id: int = result.scalar_one()  # type: ignore[assignment]

            logger.warning(
                "Recorded redaction failure -- turn dropped",
                audit_id=audit_id,
                turn_id=turn_id,
                detector=detector,
                error_type=error_type,
                # Deliberately no error_message/text in the structured log
                # fields here -- see redact.py's module docstring: logging is
                # the leak vector unit tests forget.
            )
            return audit_id
