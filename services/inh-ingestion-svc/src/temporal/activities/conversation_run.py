"""Row-ownership activities for ConversationMemoryWorkflow (#444, #445)."""

from __future__ import annotations

import structlog
from temporalio import activity

from src.temporal.models import (
    ClaimConversationRunInput,
    ClaimConversationRunOutput,
    ConversationStoredInput,
)

logger = structlog.get_logger(__name__)


@activity.defn
async def claim_conversation_run(input: ClaimConversationRunInput) -> ClaimConversationRunOutput:
    """Make this workflow run the owner of the conversation's document row (#444).

    The store activities skip writes from any run that is not
    ``processed_documents.active_run_id``. A conversation outlives a single run
    (24h idle finalize, continue_as_new), so each new run has to take the row
    over or every turn it stores is discarded as superseded.

    With no row yet there is nothing to claim: the first store inserts it
    already owned by the storing run.
    """
    from src.temporal.shared_services import get_db_service

    metadata = await get_db_service().claim_document_run(
        document_id=input.document_id,
        workspace_id=input.workspace_id,
        workflow_run_id=input.workflow_run_id,
        workflow_start_time=input.workflow_start_time,
    )
    logger.info(
        "Conversation run claim",
        document_id=input.document_id,
        workflow_run_id=input.workflow_run_id,
        claimed=metadata is not None,
    )
    return ClaimConversationRunOutput(
        claimed=metadata is not None,
        turn_count=int((metadata or {}).get("turn_count") or 0),
    )


@activity.defn
async def conversation_is_stored(input: ConversationStoredInput) -> bool:
    """Whether the conversation's document row still exists (#445).

    False after a delete. The workflow keeps running then, so it uses this to
    tell a redelivered turn from one saved again on purpose.
    """
    from src.temporal.shared_services import get_db_service

    status = await get_db_service().get_document_status(input.document_id)
    return status is not None and status["workspace_id"] == input.workspace_id
