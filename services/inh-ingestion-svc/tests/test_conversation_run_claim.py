"""Real-SQL tests for the conversation row claim and lookup (#443-#445)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.models.document import DocumentChunk, DocumentUploadMessage
from src.services.database import DatabaseService
from src.temporal.conversation_identity import legacy_conversation_id

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 24, tzinfo=UTC)


@pytest.fixture
def doc() -> str:
    """A document id no other test has stored under."""
    return f"test_doc_claim_{uuid4().hex}"


async def _store(
    db: DatabaseService,
    document_id: str,
    run_id: str,
    *,
    index: int = 0,
    workspace_id: str = "test_ws_claim",
    external_id: str | None = None,
) -> int | None:
    external_id = external_id or document_id  # unique per workspace
    return await db.store_processed_document(
        message=DocumentUploadMessage(
            event_type="document.uploaded",
            document_id=document_id,
            workspace_id=workspace_id,
            user_id="user",
            filename=document_id,
            original_filename=external_id,
            content_type="application/x-conversation",
            size_bytes=5,
            storage_backend="local",
            storage_path=f"conversation://{workspace_id}/{external_id}",
            timestamp=NOW.isoformat(),
        ),
        chunks=[
            DocumentChunk(
                document_id=document_id,
                content="hello",
                chunk_index=index,
                start_char=0,
                end_char=5,
                metadata={"turn_id": f"t{index}"},
            )
        ],
        text_length=5,
        processing_time_ms=1,
        workflow_run_id=run_id,
        append=True,
        document_type="conversation",
        external_id=external_id,
        metadata={"turn_count": index + 1},
    )


async def _claim(
    db: DatabaseService, document_id: str, run_id: str, start: datetime, workspace="test_ws_claim"
):
    return await db.claim_document_run(
        document_id=document_id,
        workspace_id=workspace,
        workflow_run_id=run_id,
        workflow_start_time=start,
    )


async def test_new_run_can_append_only_after_claiming(db_service: DatabaseService, doc: str):
    assert await _store(db_service, doc, "run-1") is not None
    assert await _store(db_service, doc, "run-2", index=1) is None, "the #444 failure"

    assert await _claim(db_service, doc, "run-2", NOW)
    assert await _store(db_service, doc, "run-2", index=1) is not None
    assert await db_service.get_next_chunk_index(doc) == 2


async def test_earlier_run_cannot_take_the_row_back(db_service: DatabaseService, doc: str):
    await _store(db_service, doc, "run-1")
    assert await _claim(db_service, doc, "run-2", NOW)
    assert not await _claim(db_service, doc, "run-1", NOW - timedelta(hours=1))
    assert await _store(db_service, doc, "run-1", index=1) is None


async def test_claim_never_creates_a_row_or_crosses_workspaces(
    db_service: DatabaseService, doc: str
):
    assert not await _claim(db_service, doc, "run-1", NOW)
    assert await db_service.get_document_status(doc) is None

    await _store(db_service, doc, "run-1")
    assert not await _claim(db_service, doc, "run-2", NOW, workspace="test_ws_other")


async def test_lookup_returns_a_conversation_only_to_its_owner(
    db_service: DatabaseService, doc: str
):
    """Two owners whose legacy ids are the same string (#443)."""
    suffix = uuid4().hex
    owner, other = (f"test_ws{suffix}-a", "notes"), (f"test_ws{suffix}", "a-notes")
    assert legacy_conversation_id(*owner) == legacy_conversation_id(*other)
    await _store(db_service, doc, "run-1", workspace_id=owner[0], external_id=owner[1])

    assert await db_service.get_conversation_document_id(*owner) == doc
    assert await db_service.get_conversation_document_id(*other) is None


async def test_stored_turns_reflect_the_database_across_runs_and_deletes(
    db_service: DatabaseService, doc: str
):
    ws, asked = "test_ws_claim", ["t0", "t1", "missing"]
    assert await db_service.get_stored_turns(doc, ws, asked) == (0, set())

    await _store(db_service, doc, "run-1")
    await _claim(db_service, doc, "run-2", NOW)
    await _store(db_service, doc, "run-2", index=1)

    assert await db_service.get_stored_turns(doc, ws, asked) == (2, {"t0", "t1"})
    assert await db_service.get_stored_turns(doc, "test_ws_other", asked) == (0, set())


async def test_chunking_leaves_out_turns_an_earlier_run_stored(
    db_service: DatabaseService, doc: str, monkeypatch
):
    from unittest.mock import MagicMock

    from src.temporal import shared_services
    from src.temporal.activities.conversation_chunk import _chunk_conversation_inner
    from src.temporal.models import ChunkConversationInput, RedactedTurn

    await _store(db_service, doc, "run-1")
    staging = MagicMock()
    settings = MagicMock(max_chunk_size=1000, chunk_overlap=0)
    monkeypatch.setattr("src.config.settings.get_settings", lambda: settings)
    monkeypatch.setattr(shared_services, "get_db_service", lambda: db_service)
    monkeypatch.setattr(shared_services, "get_staging_service", lambda: staging)

    out = await _chunk_conversation_inner(
        ChunkConversationInput(
            workflow_run_id="run-2",
            document_id=doc,
            workspace_id="test_ws_claim",
            redacted_turns=[
                RedactedTurn(turn_id=t, text="hi", role="user", original_index=i)
                for i, t in enumerate(("t0", "t1", "t1"))
            ],
        )
    )

    assert (out.chunk_count, out.already_stored_turn_ids, out.turn_count) == (1, ["t0"], 2)
    (staged,) = staging.write_chunks.call_args.args[1]
    assert (staged["turn_id"], staged["chunk_index"]) == ("t1", 1)


async def test_next_chunk_index_skips_the_gap_a_deleted_chunk_leaves(
    db_service: DatabaseService, doc: str
):
    """chunk_count drops to 2 here, but index 2 is taken: a turn stored there vanished."""
    from sqlalchemy import text

    for index in range(3):
        await _store(db_service, doc, "run-1", index=index)
    with db_service.get_session() as session:
        session.execute(
            text("DELETE FROM document_chunks WHERE document_id = :d AND chunk_index = 0"),
            {"d": doc},
        )
        session.execute(
            text("UPDATE processed_documents SET chunk_count = 2 WHERE document_id = :d"),
            {"d": doc},
        )

    assert await db_service.get_next_chunk_index(doc) == 3


@pytest.fixture
def tag(db_service: DatabaseService, doc: str):
    async def set_tags(
        turn_id: str, tags: list[str], edited_at: int, workspace_id: str = "test_ws_claim"
    ) -> list[int]:
        return await db_service.set_turn_tags(doc, workspace_id, turn_id, tags, edited_at)

    return set_tags


def _metadata(db: DatabaseService, doc: str) -> list[dict]:
    chunks, documents = db.document_chunks, db.processed_documents
    with db.get_session() as session:
        return list(
            session.execute(
                select(chunks.c.metadata)
                .join(documents, documents.c.id == chunks.c.processed_document_id)
                .where(documents.c.document_id == doc)
                .order_by(chunks.c.chunk_index)
            ).scalars()
        )


async def test_set_turn_tags_changes_only_the_tags_of_that_turn(db_service, doc, tag):
    for index in (0, 1):
        await _store(db_service, doc, "run-1", index=index)

    assert await tag("t1", ["new"], 5) == [1]
    assert await tag("t1", ["foreign"], 6, workspace_id="test_ws_other") == []
    assert await tag("missing", ["x"], 6) == []

    assert _metadata(db_service, doc) == [
        {"turn_id": "t0"},
        {"turn_id": "t1", "user_tags": ["new"], "user_tags_at": 5},
    ]


async def test_set_turn_tags_refuses_older_edits_but_accepts_a_retry(db_service, doc, tag):
    """[] = refused, so Weaviate isn't touched; a retry must still reach it."""
    await _store(db_service, doc, "run-1")

    assert await tag("t0", ["billing"], 0) == [0], "an unknown time is newer than no tags"
    assert await tag("t0", ["billing"], 9) == [0]
    assert await tag("t0", [], 10) == [0]
    assert await tag("t0", ["billing"], 9) == [], "a redelivery must not restore removed tags"
    assert await tag("t0", [], 10) == [0], "the retry of the stored edit"
    assert await tag("t0", ["other"], 10) == [], "same time, but a different edit"
    assert await tag("t0", ["late"], 11) == [0]
    assert _metadata(db_service, doc)[0]["user_tags"] == ["late"]
