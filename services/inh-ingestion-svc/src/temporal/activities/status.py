"""Activity for writing document processing status during the workflow.

Used to mark a document as 'processing' early in the workflow and as
'failed' on error, so callers can observe progress and failures via the
document status (not just on success). Status writes are best-effort: a
failure here must never fail the overall workflow.
"""

import structlog
from temporalio import activity

from src.temporal.models import CreatePendingDocumentInput, SetDocumentStatusInput

logger = structlog.get_logger(__name__)


@activity.defn
async def create_pending_document(input: CreatePendingDocumentInput) -> bool:
    """Create a minimal 'processing' processed_documents row at workflow start
    AND claim the document's fencing token for this workflow run (#110).

    Makes the document observable in the status API before the store step, so a
    failure during fetch/extract/chunk is visible instead of 'not found' (#10).
    The row-create is idempotent (no-op if it already exists); the fencing
    claim (active_run_id) happens on every call regardless -- see
    DatabaseService.create_pending_document for why.
    """
    from src.temporal.shared_services import get_db_service

    db_service = get_db_service()
    created = await db_service.create_pending_document(
        document_id=input.document_id,
        workspace_id=input.workspace_id,
        user_id=input.user_id,
        filename=input.filename,
        original_filename=input.original_filename,
        content_type=input.content_type,
        size_bytes=input.size_bytes,
        storage_backend=input.storage_backend,
        storage_path=input.storage_path,
        workflow_run_id=input.workflow_run_id,
        workflow_start_time=input.workflow_start_time,
        storage_bucket=input.storage_bucket,
        storage_url=input.storage_url,
        uploaded_by=input.uploaded_by,
    )
    logger.info(
        "Created pending document row and claimed fencing token",
        document_id=input.document_id,
        workflow_run_id=input.workflow_run_id,
        created=created,
    )
    return bool(created)


@activity.defn
async def set_document_status(input: SetDocumentStatusInput) -> bool:
    """Update a document's processing status in PostgreSQL.

    Delegates to ``DatabaseService.update_document_status``, which performs
    an UPDATE on the processed_documents row. If the row does not exist yet
    (UPDATE affects 0 rows), this is a safe no-op.

    Args:
        input: document_id, workspace_id, status string, optional
            error_message, optional workflow_run_id (fences the write, #110
            follow-up -- see DatabaseService.update_document_status)

    Returns:
        True if a row was updated, False otherwise (e.g. row not yet present,
        or (#110) fenced out because a newer run has since claimed the doc).
    """
    from src.services.database import DocumentStatus
    from src.temporal.shared_services import get_db_service

    db_service = get_db_service()

    updated = await db_service.update_document_status(
        document_id=input.document_id,
        status=DocumentStatus(input.status),
        error_message=input.error_message,
        workflow_run_id=input.workflow_run_id,
    )

    logger.info(
        "Set document status",
        document_id=input.document_id,
        workspace_id=input.workspace_id,
        status=input.status,
        updated=updated,
    )

    return bool(updated)
