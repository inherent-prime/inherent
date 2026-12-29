"""Database-backed activities for ConversationMemoryWorkflow (#444, #445, #449)."""

from __future__ import annotations

import structlog
from temporalio import activity

from src.temporal.models import (
    ClaimConversationRunInput,
    FindStoredTurnsInput,
    UpdateTurnTagsInput,
)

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


@activity.defn
async def update_turn_tags(input: UpdateTurnTagsInput) -> None:
    """Replace the tags of turns that are already stored (#449).

    The tags arrive raw and are redacted here, before anything is written.
    PostgreSQL first: it is what a reindex reads, and it refuses an edit older
    than the stored one. Safe to retry: an edit PostgreSQL already has is
    accepted again, so a retry still reaches Weaviate.
    """
    from src.config.settings import get_settings
    from src.temporal.activities.redact import redact_tags
    from src.temporal.shared_services import get_db_service, get_weaviate_service

    extra_patterns = get_settings().redaction_patterns_extra
    db_service = get_db_service()
    for turn in input.turns:
        tags = redact_tags(turn.user_tags, extra_patterns) or []
        chunk_indexes = await db_service.set_turn_tags(
            document_id=input.document_id,
            workspace_id=input.workspace_id,
            turn_id=turn.turn_id,
            tags=tags,
            edited_at=turn.user_tags_at,
        )
        # No rows: deleted meanwhile, or a newer edit is already stored.
        if not chunk_indexes:
            continue
        weaviate_service = get_weaviate_service()
        if weaviate_service is None or not weaviate_service.is_connected():
            raise RuntimeError("Weaviate not connected")
        await weaviate_service.set_chunk_user_tags(
            workspace_id=input.workspace_id,
            user_id=input.user_id,
            document_id=input.document_id,
            chunk_indexes=chunk_indexes,
            tags=tags,
        )
    logger.info(
        "Replaced turn tags",
        document_id=input.document_id,
        turn_ids=[t.turn_id for t in input.turns],
    )
