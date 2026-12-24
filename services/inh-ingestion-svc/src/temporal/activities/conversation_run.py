"""Database-backed activities for ConversationMemoryWorkflow (#444, #445)."""

from __future__ import annotations

import structlog
from temporalio import activity

from src.temporal.models import ClaimConversationRunInput, FindStoredTurnsInput

logger = structlog.get_logger(__name__)


@activity.defn
async def claim_conversation_run(input: ClaimConversationRunInput) -> bool:
    """Make this workflow run the owner of the conversation's document row (#444).

    The store activities skip writes from any run that is not
    ``processed_documents.active_run_id``. A conversation outlives a single run
    (24h idle finalize, continue_as_new), so each new run has to take the row
    over or every turn it stores is discarded as superseded.

    Returns:
        False if there is no row yet (the first store inserts it, already owned
        by the storing run) or a later-started run owns it.
    """
    from src.temporal.shared_services import get_db_service

    claimed: bool = await get_db_service().claim_document_run(
        document_id=input.document_id,
        workspace_id=input.workspace_id,
        workflow_run_id=input.workflow_run_id,
        workflow_start_time=input.workflow_start_time,
    )
    logger.info(
        "Conversation run claim",
        document_id=input.document_id,
        workflow_run_id=input.workflow_run_id,
        claimed=claimed,
    )
    return claimed


@activity.defn
async def find_stored_turns(input: FindStoredTurnsInput) -> list[str]:
    """Which of these turns the conversation currently has stored (#445).

    A deleted conversation keeps its workflow running, so this is how the
    workflow tells a redelivered turn from one saved again on purpose.
    """
    from src.temporal.shared_services import get_db_service

    _, stored = await get_db_service().get_stored_turns(
        document_id=input.document_id, workspace_id=input.workspace_id, turn_ids=input.turn_ids
    )
    return sorted(stored)
