"""Canonical, versioned cross-service event schemas (#17).

These Pydantic models are the SINGLE source of truth for the events exchanged
between the public API (producer) and the ingestion service (consumer). Both
services import them from here so the contract cannot drift.

``CONTRACT_VERSION`` pins the semantic version of these contracts; the per-model
``contract_version`` field defaults to it so older messages produced without the
field still validate (backward compat).
"""

from typing import Annotated, Literal, get_args

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

CONTRACT_VERSION = "1.0.0"

# Storage backend types.
StorageBackend = Literal["local", "s3", "gcs", "azure"]

# Chunking strategies a caller may force for ONE document (#198). This is the
# single definition: the public API's REST form field and MCP tool schema,
# this upload event, and ingestion's workflow input / CHUNKING_STRATEGY
# setting all import it, so a new strategy is added in exactly one place.
# Pack-driven strategies (e.g. "numbered_sections") are deliberately absent:
# they come from a workspace's vertical pack, not from an upload.
ChunkingStrategy = Literal["tokens", "sentences", "paragraphs"]

# The same values as a runtime tuple, for validation and JSON-schema enums.
CHUNKING_STRATEGIES: tuple[str, ...] = get_args(ChunkingStrategy)

# Longest correlation id an event keeps (#411). Matches the cap the public
# API already applies to a client-supplied X-Request-ID / X-Correlation-ID.
CORRELATION_ID_MAX_LENGTH = 128


def coerce_correlation_id(value: object) -> str | None:
    """Keep a usable correlation id, degrade anything else to None (#411).

    The id only exists to join log lines across services, so an odd value
    (empty, oversized, not a string) must never turn an otherwise valid event
    into a poison message. Accepts the Avro union shape ``{"string": "..."}``
    like the other optional string fields. Public so a consumer can read the
    id off a raw message that failed validation (e.g. to log a poison one).
    """
    if isinstance(value, dict):
        value = value.get("string")
    if not isinstance(value, str) or not value or len(value) > CORRELATION_ID_MAX_LENGTH:
        return None
    return value


# Optional request/trace id carried across the MQ hop (#411). The producer
# copies it from its request context; consumers bind it into their logs so one
# id finds a request's log lines in every service. Defaults to None so events
# produced before the field existed still validate. Plain `= None` defaults
# at the use sites keep it optional for mypy without the pydantic plugin.
CorrelationId = Annotated[
    str | None,
    BeforeValidator(coerce_correlation_id),
    Field(
        description="Request/trace id from the producing request (X-Correlation-ID, "
        "else X-Request-ID). Absent on older messages; invalid values become null.",
    ),
]


class DocumentUploadMessage(BaseModel):
    """Schema for document upload notification from core.document.uploaded.v1 topic.

    This schema matches the DocumentUploadNotification interface from intg-svc.
    Handles Avro wrapped union types for optional fields.
    """

    event_type: Literal["document.uploaded"] = Field(..., description="Event type identifier")
    document_id: str = Field(..., description="Unique document identifier")
    workspace_id: str = Field(..., description="Workspace identifier")
    user_id: str = Field(
        ...,
        description="Data-plane user identifier: the Weaviate tenant the document is stored "
        "in. For a workspace with members this is the workspace OWNER, whichever member "
        "uploaded (ingestion resolves it from the control plane when it can).",
    )
    uploaded_by: str | None = Field(
        None,
        max_length=500,
        description="User who actually performed the upload (the caller), for attribution. "
        "Absent on messages produced before workspace members existed; consumers then "
        "treat user_id as the uploader.",
    )
    filename: str = Field(..., description="Storage filename")
    original_filename: str = Field(..., description="Original filename from upload")
    content_type: str = Field(..., description="MIME type of the document")
    size_bytes: int = Field(..., gt=0, description="File size in bytes")
    storage_backend: StorageBackend = Field(
        ..., description="Storage backend used (local, s3, gcs, azure)"
    )
    storage_path: str = Field(..., description="Path to file in storage")
    storage_bucket: str | None = Field(None, description="Storage bucket name (if applicable)")
    storage_url: str | None = Field(
        None, description="Public or signed URL to the file (if available)"
    )
    timestamp: str = Field(..., description="ISO 8601 timestamp of the upload event")
    contract_version: str = Field(
        CONTRACT_VERSION,
        description="Semantic version of the upload-event contract. Defaults so "
        "older messages produced without it still validate.",
    )

    # Ingestion source labeling (inherent-systems/prime#187). intg-svc's
    # uploadDocument() derives one of "connector:<provider>" | "public-api" |
    # "manual" for every upload. Optional + defaulted to None so in-flight/
    # legacy messages produced before this field existed still validate
    # (backward compat) — consumers treat a missing source as "unknown".
    #
    # max_length=500 (#141 adversarial pass): these are meant to be short IDs
    # (UUIDs, provider-prefixed labels) that the ingestion-svc trigger attaches
    # to a Temporal workflow memo. A pathologically oversized value here must
    # fail LOUDLY as a validation error — which trigger.py's existing poison
    # path (PydanticValidationError -> dead-letter, see #6) already handles —
    # rather than being silently truncated into a plausible-looking but wrong
    # value downstream (a truncated connection_id looks like a real one; a
    # rejected message does not).
    source: str | None = Field(
        None,
        max_length=500,
        description="Ingestion source: connector:<provider> | public-api | manual. "
        "Absent on messages produced before this field existed.",
    )
    connection_id: str | None = Field(
        None,
        max_length=500,
        description="Connector connection identifier (connector-sourced uploads only)",
    )
    sync_id: str | None = Field(
        None,
        max_length=500,
        description="Connector sync run identifier (connector-sourced uploads only)",
    )

    # Source link (inherent#391): the URL of the ORIGINAL file in whatever
    # system uploaded it (e.g. a Drive `webViewLink`), supplied by the
    # connector -- distinct from `storage_url` above, which points at this
    # engine's OWN copy. Optional/defaulted to None so messages produced
    # before this field existed, and manual/public-api uploads with nothing
    # to supply, still validate unchanged.
    source_url: str | None = Field(
        None,
        description="Link to the original file in its source system, if the "
        "connector supplied one. Sanitized: only absolute http(s) URLs are "
        "kept, everything else (a bad scheme, an oversized value, junk) "
        "degrades to None rather than failing the upload.",
    )

    # Per-document chunking override (#198). Forces one strategy for this
    # document instead of the format's registry `chunking_hint`. Optional and
    # defaulted to None so messages produced before this field existed still
    # validate; None keeps the normal resolution order. An unknown value fails
    # validation, which the consumer already dead-letters as a poison message.
    #
    # The default is a plain `= None` (description via Annotated) on purpose:
    # mypy without the pydantic plugin only sees a plain assignment as a
    # default, so services that build this model in code need not pass it.
    chunking_strategy: Annotated[
        ChunkingStrategy | None,
        Field(
            description="Optional per-document chunking override: tokens | sentences | "
            "paragraphs. Absent or null keeps the format's default strategy.",
        ),
    ] = None

    # Cross-service trace id (#411), see CorrelationId above.
    correlation_id: CorrelationId = None

    @field_validator("source_url", mode="before")
    @classmethod
    def _sanitize_source_url(cls, value: object) -> str | None:
        """Degrade an unsafe/malformed value to None instead of rejecting the
        whole upload over a cosmetic citation field (see field docstring)."""
        from inh_contracts.source_url import sanitize_source_url

        return sanitize_source_url(value) if isinstance(value, str) else None

    @field_validator(
        "storage_bucket",
        "storage_url",
        "source",
        "connection_id",
        "sync_id",
        "uploaded_by",
        mode="before",
    )
    @classmethod
    def unwrap_avro_union(cls, v: None | str | dict) -> str | None:
        """Unwrap Avro union type format.

        Avro JSON encoding wraps union values:
        - null -> null
        - string -> {"string": "value"}

        This validator handles both formats.
        """
        if v is None:
            return None
        if isinstance(v, str):
            return v
        if isinstance(v, dict) and "string" in v:
            value = v["string"]
            return str(value) if isinstance(value, str) else None
        return None

    @field_validator("chunking_strategy", mode="before")
    @classmethod
    def _unwrap_chunking_strategy(cls, v: object) -> object:
        """Unwrap an Avro ``{"string": v}`` union, accept None, and pass any
        other value through so malformed input fails validation (poison
        message) instead of silently becoming None (#198)."""
        if isinstance(v, dict) and set(v) == {"string"} and isinstance(v["string"], str):
            return v["string"]
        return v

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "event_type": "document.uploaded",
                "document_id": "507f1f77bcf86cd799439011",
                "workspace_id": "507f1f77bcf86cd799439012",
                "user_id": "507f1f77bcf86cd799439013",
                "filename": "1234567890-abc12345-document.pdf",
                "original_filename": "document.pdf",
                "content_type": "application/pdf",
                "size_bytes": 102400,
                "storage_backend": "gcs",
                "storage_path": "workspaces/507f1f77bcf86cd799439012/1234567890-abc12345-document.pdf",
                "storage_bucket": "documents",
                "storage_url": "https://storage.googleapis.com/documents/workspaces/...",
                "timestamp": "2024-01-15T10:30:00Z",
                "source": "connector:notion",
                "connection_id": "conn_123",
                "sync_id": "sync_456",
            }
        }
    )


class ConversationTurnMessage(BaseModel):
    """Schema for one conversation turn published to core.conversation.turn.v1 (#306).

    Mirrors ``DocumentUploadMessage`` as the pattern for a public-api ->
    ingestion-svc event contract, but at TURN granularity rather than
    document granularity: ``POST /v1/conversations/{external_id}/turns``
    publishes ONE message per turn (never one per batch) so the MQ layer
    needs no batching/debounce logic of its own -- that lives entirely in
    ``ConversationMemoryWorkflow``'s buffer (#306) -- and so ``turn_id``
    dedup on the consumer side is a simple bounded ``set[str]`` membership
    check instead of per-item dedup inside a batch payload.

    ``turn_id`` is the idempotency key: a duplicate ``turn_id`` delivered
    twice (e.g. an MQ at-least-once redelivery) must be a no-op on the
    workflow side, never a duplicated turn in the conversation.
    """

    event_type: Literal["conversation.turn"] = Field(..., description="Event type identifier")
    workspace_id: str = Field(..., description="Workspace identifier")
    user_id: str = Field(
        ..., description="Data-plane user identifier (the workspace owner's tenant)"
    )
    uploaded_by: str | None = Field(
        None,
        max_length=500,
        description="User who actually sent the turn (the caller). Absent on older messages.",
    )
    external_id: str = Field(
        ..., description="Caller-supplied conversation identifier (path segment)"
    )
    turn_id: str = Field(..., description="Idempotency key for this turn")
    role: Literal["user", "assistant"] = Field(..., description="Who produced this turn")
    text: str = Field(..., min_length=1, description="Raw (pre-redaction) turn text")
    ts: str = Field(
        ..., description="ISO 8601 timestamp the turn was produced at (client-supplied)"
    )
    client: str | None = Field(
        None, description="Caller-supplied client/application label, e.g. 'agent-cli'"
    )
    user_tags: list[str] | None = Field(
        None,
        description="Raw (pre-redaction) tags of the turn (#449). None = not given; an empty "
        "list removes the tags of a turn that is already stored.",
    )
    timestamp: str = Field(..., description="ISO 8601 timestamp of the publish event")
    contract_version: str = Field(
        CONTRACT_VERSION,
        description="Semantic version of the conversation-turn contract. Defaults so "
        "older messages produced without it still validate.",
    )
    # Cross-service trace id (#411), see CorrelationId above.
    correlation_id: CorrelationId = None

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "event_type": "conversation.turn",
                "workspace_id": "507f1f77bcf86cd799439012",
                "user_id": "507f1f77bcf86cd799439013",
                "external_id": "conv-abc123",
                "turn_id": "turn-0001",
                "role": "user",
                "text": "What's the capital of France?",
                "ts": "2026-08-31T10:30:00Z",
                "client": "agent-cli",
                "timestamp": "2026-08-31T10:30:00Z",
            }
        }
    )


class DocumentDeletedMessage(BaseModel):
    """Schema for a document deletion, published to core.document.deleted.v1 (#406).

    The public API publishes one of these after ``DELETE /v1/documents/{id}``
    (or the MCP ``delete_document`` tool) has removed the document's vectors
    and database row. It closes the gap where downstream consumers that mirror
    documents (dashboards, usage counters) saw ``document.processed`` for
    every create but nothing for a delete, so their mirrors kept "ghost"
    documents forever.

    Delivery is best-effort: a publish failure is logged and counted, but the
    delete itself has already succeeded and is not rolled back. Consumers
    should treat the event as idempotent (a redelivery deletes nothing new).
    """

    event_type: Literal["document.deleted"] = Field(..., description="Event type identifier")
    document_id: str = Field(..., description="Identifier of the deleted document")
    workspace_id: str = Field(..., description="Workspace the document belonged to")
    external_id: str | None = Field(
        default=None,
        max_length=500,
        description="Caller-supplied identifier the document was created under "
        "(conversation documents, #306). Absent for file uploads.",
    )
    deleted_at: str = Field(..., description="ISO 8601 timestamp of the delete")
    contract_version: str = Field(
        CONTRACT_VERSION,
        description="Semantic version of the deletion-event contract. Defaults so "
        "messages produced without it still validate.",
    )
    # Trace id of the delete request (#411), see CorrelationId above.
    correlation_id: CorrelationId = None

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "event_type": "document.deleted",
                "document_id": "507f1f77bcf86cd799439011",
                "workspace_id": "507f1f77bcf86cd799439012",
                "external_id": None,
                "deleted_at": "2026-12-19T10:30:00Z",
            }
        }
    )


class WorkspacePurgedMessage(BaseModel):
    """Schema for a full workspace purge, published to core.workspace.purged.v1 (#450).

    Ingestion publishes this after an operator's purge emptied PostgreSQL,
    Weaviate, the uploaded files in S3 and (unless retained) the audit logs for
    the workspace. No ``document.deleted`` is sent for the purged documents, so
    a consumer that mirrors documents, usage or conversations must drop
    EVERYTHING it holds for ``workspace_id``.

    Delivery is best-effort: the purge does not fail when publishing does. A
    retry or a rerun of the purge can deliver the event more than once, so
    treat it as idempotent.
    """

    event_type: Literal["workspace.purged"] = Field(..., description="Event type identifier")
    workspace_id: str = Field(..., description="Workspace whose data was purged")
    purged_at: str = Field(..., description="ISO 8601 timestamp the purge finished at")
    contract_version: str = Field(
        CONTRACT_VERSION,
        description="Semantic version of the purge-event contract. Defaults so "
        "messages produced without it still validate.",
    )
    # An operator purge has no request trace today; see CorrelationId above.
    correlation_id: CorrelationId = None

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "event_type": "workspace.purged",
                "workspace_id": "507f1f77bcf86cd799439012",
                "purged_at": "2026-12-19T10:30:00Z",
            }
        }
    )


class DocumentCompletionMessage(BaseModel):
    """Schema for document processing completion notification.

    Published to the completion topic after ingestion succeeds or fails,
    so that intg-svc can update MongoDB document status accordingly.
    """

    event_type: Literal["document.processed", "document.failed"] = Field(
        ..., description="Event type identifier"
    )
    document_id: str = Field(..., description="Document identifier (MongoDB ObjectId string)")
    workspace_id: str = Field(..., description="Workspace identifier")
    user_id: str = Field(..., description="User who uploaded the document")
    original_filename: str = Field(..., description="Original filename from upload")
    success: bool = Field(..., description="Whether processing succeeded")
    status: Literal["ready", "failed"] = Field(
        ..., description="Target status for intg-svc (ready=processed, failed=error)"
    )
    chunks_created: int = Field(0, description="Number of chunks created")
    processing_time_ms: int = Field(0, description="Total processing time in milliseconds")
    error: str | None = Field(None, description="Error message if processing failed")
    timestamp: str = Field(..., description="ISO 8601 timestamp of completion")

    # Storage metadata (optional for backward compatibility)
    content_type: str | None = Field(None, description="MIME type of the document")
    size_bytes: int | None = Field(None, description="File size in bytes")
    storage_backend: str | None = Field(None, description="Storage backend (s3, local, etc)")
    storage_path: str | None = Field(None, description="Path in storage")
    storage_bucket: str | None = Field(None, description="Storage bucket name")
    storage_url: str | None = Field(None, description="Full storage URL")

    contract_version: str = Field(
        CONTRACT_VERSION,
        description="Semantic version of the completion-event contract. Defaults "
        "so older messages produced without it still validate.",
    )
    # Echoed from the document.uploaded event that started the ingestion
    # (#411), so a consumer can tie the outcome back to the upload request.
    correlation_id: CorrelationId = None
