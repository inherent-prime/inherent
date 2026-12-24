"""Temporal activities for document ingestion pipeline.

Each activity represents a discrete, retriable step in the document
processing workflow.
"""

from src.temporal.activities.chunk import chunk_text
from src.temporal.activities.chunk_edit import (
    record_chunk_edit_weaviate_failure,
    update_chunk_postgresql,
    update_chunk_weaviate,
)
from src.temporal.activities.cleanup import cleanup_staging
from src.temporal.activities.completion import publish_completion
from src.temporal.activities.conversation_chunk import chunk_conversation
from src.temporal.activities.conversation_run import (
    claim_conversation_run,
    find_stored_turns,
    update_turn_tags,
)
from src.temporal.activities.dead_letter import record_dead_letter, resolve_dead_letter_jobs
from src.temporal.activities.extract import extract_text
from src.temporal.activities.fetch import fetch_document
from src.temporal.activities.purge import (
    cancel_inflight_ingestion,
    count_uploaded_files,
    mark_workspace_purged,
    mark_workspace_purging,
    publish_workspace_purged,
    purge_audit_logs,
    purge_postgres_documents,
    purge_postgres_side_tables,
    purge_uploaded_files,
    purge_weaviate_collection,
    record_purge_receipt,
    revoke_workspace_api_keys,
    verify_purge,
)
from src.temporal.activities.redact import redact_turns
from src.temporal.activities.status import create_pending_document, set_document_status
from src.temporal.activities.store import store_in_postgresql, store_in_weaviate
from src.temporal.activities.tagging import tag_chunks
from src.temporal.activities.tenant import ensure_tenant_ready, update_workspace_stats

__all__ = [
    # Core activities
    "ensure_tenant_ready",
    "fetch_document",
    "extract_text",
    "chunk_text",
    "store_in_postgresql",
    "store_in_weaviate",
    "create_pending_document",
    "set_document_status",
    "update_workspace_stats",
    "cleanup_staging",
    "record_dead_letter",
    "resolve_dead_letter_jobs",
    "publish_completion",
    # Chunk edit activities
    "update_chunk_postgresql",
    "update_chunk_weaviate",
    "record_chunk_edit_weaviate_failure",
    # Conversation ingestion activities (#306, #307)
    "redact_turns",
    "chunk_conversation",
    "claim_conversation_run",
    "find_stored_turns",
    "update_turn_tags",
    # Vertical pack tagging (inherent#390)
    "tag_chunks",
    # Workspace purge (inherent#395)
    "mark_workspace_purging",
    "mark_workspace_purged",
    "cancel_inflight_ingestion",
    "purge_postgres_documents",
    "purge_postgres_side_tables",
    "revoke_workspace_api_keys",
    "purge_weaviate_collection",
    "purge_audit_logs",
    "purge_uploaded_files",
    "count_uploaded_files",
    "verify_purge",
    "record_purge_receipt",
    "publish_workspace_purged",
]
