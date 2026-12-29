"""The MCP ``remember`` tool (#308).

``remember(text, conversation_id?, workspace_id?)`` writes a memory through
the EXISTING conversation ingestion path -- ``conversation_intake.intake_turns``,
the same service ``POST /v1/conversations/{external_id}/turns`` calls -- so
the memory goes through the same redaction, chunking and storage as any
conversation turn and becomes searchable once the workflow flushes.

Covered here:
- one turn is published to the conversation-turn topic, in the resolved
  workspace, attributed to the caller;
- idempotent on retry: identical arguments produce the identical
  ``external_id`` + ``turn_id`` (the consumer drops a repeated ``turn_id``);
- ``conversation_id`` given -> the memory appends to that conversation;
- workspace auth + role: a viewer / unauthorized / ambiguous workspace is
  rejected before anything is published;
- validation and MQ-failure errors come back as ``Error: ...`` text.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from unittest.mock import AsyncMock, patch

import mcp.types as mcp_types
import pytest

from src.config import settings
from src.mcp_server import http_transport
from src.mcp_server import server as mcp_server
from src.models.api_key import APIKeyInfo

pytestmark = pytest.mark.asyncio


def _key(*, workspace_id: str | None = None, permissions=("read", "search", "write")):
    return APIKeyInfo(
        key_id="key-remember",
        user_id="user-1",
        workspace_id=workspace_id,
        permissions=list(permissions),  # type: ignore[arg-type]
        rate_limit=100,
        expires_at=None,
        status="active",
    )


@contextmanager
def _patches(
    *,
    workspaces=("ws-1",),
    read_only=(),
    role: str = "member",
    mq_error: Exception | None = None,
):
    """Patch the db used for workspace auth (server.py) and by the shared
    conversation intake service, plus its MQ."""
    db = AsyncMock()
    db.get_user_workspace_ids = AsyncMock(return_value=list(workspaces))
    db.get_read_only_workspace_ids_in_mongo = AsyncMock(return_value=list(read_only))
    db.get_workspace_owners_in_mongo = AsyncMock(return_value={})
    db.get_workspace_role_in_mongo = AsyncMock(return_value=role)
    mq = AsyncMock()
    mq.publish = AsyncMock(side_effect=mq_error)
    with ExitStack() as stack:
        stack.enter_context(patch.object(mcp_server, "get_database", AsyncMock(return_value=db)))
        stack.enter_context(
            patch("src.services.conversation_intake.get_database", AsyncMock(return_value=db))
        )
        stack.enter_context(
            patch("src.services.conversation_intake.get_mq_service", AsyncMock(return_value=mq))
        )
        yield mq


async def _remember(arguments: dict, key: APIKeyInfo | None = None) -> mcp_types.CallToolResult:
    """Call ``remember`` through the real HTTP dispatcher."""
    server = http_transport.create_http_mcp_server()
    handler = server.request_handlers[mcp_types.CallToolRequest]
    token = http_transport._current_key_info.set(key or _key())
    try:
        result = await handler(
            mcp_types.CallToolRequest(
                method="tools/call",
                params=mcp_types.CallToolRequestParams(name="remember", arguments=arguments),
            )
        )
    finally:
        http_transport._current_key_info.reset(token)
    return result.root


async def test_standalone_memory_publishes_one_turn_through_conversation_intake():
    with _patches() as mq:
        result = await _remember({"text": "The Q3 pricing decision was deferred."})

    assert result.isError is False
    mq.publish.assert_awaited_once()
    topic, message = mq.publish.call_args.args
    assert topic == settings.mq_topic_conversation_turn
    assert message["workspace_id"] == "ws-1"
    assert message["uploaded_by"] == "user-1"
    assert message["text"] == "The Q3 pricing decision was deferred."
    assert message["client"] == "mcp:remember"
    assert message["external_id"].startswith("memory-")

    structured = result.structuredContent
    assert structured["workspace_id"] == "ws-1"
    assert structured["conversation_id"] == message["external_id"]
    assert structured["turn_id"] == message["turn_id"]
    assert structured["accepted"] == 1


async def test_retry_with_same_arguments_reuses_external_and_turn_id():
    """Idempotent on retry: the consumer treats a repeated turn_id as a no-op."""
    with _patches() as mq:
        await _remember({"text": "Alice owns billing."})
        await _remember({"text": "Alice owns billing."})
        await _remember({"text": "Bob owns search."})

    first, second, third = (c.args[1] for c in mq.publish.call_args_list)
    assert (first["external_id"], first["turn_id"]) == (second["external_id"], second["turn_id"])
    assert first["turn_id"] != third["turn_id"]
    assert first["external_id"] != third["external_id"]


async def test_tags_are_published_and_do_not_change_the_turn_id():
    """The same id is what lets a repeated save replace the tags (#449)."""
    with _patches() as mq:
        for extra in ({"tags": [" Billing ", "billing", "Q3 plan"]}, {"tags": []}, {}):
            await _remember({"text": "Alice owns billing.", **extra})

    messages = [c.args[1] for c in mq.publish.call_args_list]
    # Case is kept for redaction; ingestion lowercases what it stores.
    assert [m["user_tags"] for m in messages] == [["Billing", "Q3 plan"], [], None]
    assert len({m["turn_id"] for m in messages}) == 1


@pytest.mark.parametrize(
    "tags", [[f"secret{i}" for i in range(11)], ["secret" * 11], ["secret", " "]]
)
async def test_invalid_tags_are_refused_without_repeating_them(tags):
    with _patches() as mq:
        result = await _remember({"text": "Alice owns billing.", "tags": tags})

    mq.publish.assert_not_awaited()
    assert result.isError is True
    assert "tags" in result.content[0].text
    assert "secret" not in result.content[0].text


async def test_conversation_id_appends_to_that_conversation():
    with _patches() as mq:
        result = await _remember({"text": "Decision: ship Friday.", "conversation_id": "conv-42"})
        await _remember({"text": "Decision: ship Friday.", "conversation_id": "conv-42"})

    first, second = (c.args[1] for c in mq.publish.call_args_list)
    assert first["external_id"] == "conv-42"
    assert first["turn_id"] == second["turn_id"]
    assert result.structuredContent["conversation_id"] == "conv-42"


async def test_explicit_workspace_must_be_writable_by_the_caller():
    """Viewer role -> write denied, nothing published (prime#331)."""
    with _patches(workspaces=("ws-1", "ws-2"), read_only=("ws-2",), role="viewer") as mq:
        result = await _remember({"text": "x", "workspace_id": "ws-2"})

    assert result.isError is True
    assert "'viewer'" in result.content[0].text
    mq.publish.assert_not_called()


async def test_multiple_workspaces_require_workspace_id():
    with _patches(workspaces=("ws-1", "ws-2")) as mq:
        result = await _remember({"text": "x"})

    assert result.isError is True
    assert "workspace_id" in result.content[0].text
    mq.publish.assert_not_called()


async def test_scoped_key_cannot_write_to_another_workspace():
    key = _key(workspace_id="ws-1")
    with _patches() as mq:
        with patch.object(
            mcp_server,
            "get_authorized_workspace_ids",
            AsyncMock(return_value=["ws-1"]),
        ):
            result = await _remember({"text": "x", "workspace_id": "ws-other"}, key)

    assert result.isError is True
    assert result.structuredContent["error_class"] == "authorization_failed"
    mq.publish.assert_not_called()


async def test_key_without_write_permission_is_rejected_before_dispatch():
    with _patches() as mq:
        result = await _remember({"text": "x"}, _key(permissions=("read", "search")))

    assert result.isError is True
    assert result.structuredContent["error_class"] == "authorization_failed"
    mq.publish.assert_not_called()


async def test_empty_text_is_rejected_by_the_schema():
    """``minLength: 1`` -- the SDK's input validation rejects it before dispatch."""
    with _patches() as mq:
        result = await _remember({"text": ""})

    assert result.isError is True
    mq.publish.assert_not_called()


async def test_whitespace_only_text_is_a_validation_error():
    with _patches() as mq:
        result = await _remember({"text": "   \n"})

    assert result.isError is True
    assert result.structuredContent["error_class"] == "validation_error"
    mq.publish.assert_not_called()


async def test_mq_failure_is_a_retryable_tool_error():
    with _patches(mq_error=RuntimeError("redis down")):
        result = await _remember({"text": "x"})

    assert result.isError is True
    assert result.structuredContent["error_class"] != "internal_error"
    assert "retry" in result.content[0].text.lower()


async def test_overlong_conversation_id_is_rejected_before_publish():
    """`conv-<ws>-<id>` must fit processed_documents.document_id VARCHAR(100) (#308)."""
    with _patches() as mq:
        result = await _remember({"text": "x", "conversation_id": "c" * 120})

    assert result.isError is True
    assert "too long" in result.content[0].text
    mq.publish.assert_not_called()


async def test_conversation_id_at_the_limit_is_accepted():
    ext = "c" * (100 - len("conv-ws-1-"))
    with _patches() as mq:
        result = await _remember({"text": "x", "conversation_id": ext})

    assert result.isError is False
    mq.publish.assert_awaited_once()


async def test_remember_counts_toward_max_documents_only_for_new_conversations():
    from src.mcp_server.http_transport import _creates_new_document

    db = AsyncMock()
    db.get_user_workspace_ids = AsyncMock(return_value=["ws-1"])
    db.get_read_only_workspace_ids_in_mongo = AsyncMock(return_value=[])
    db.get_workspace_owners_in_mongo = AsyncMock(return_value={})
    db.get_conversation = AsyncMock(side_effect=[None, {"turn_count": 2}, None])
    with (
        patch("src.mcp_server.http_transport.get_database", AsyncMock(return_value=db)),
        patch("src.mcp_server.server.get_database", AsyncMock(return_value=db)),
    ):
        assert await _creates_new_document(_key(), {"text": "x"}) is True
        assert await _creates_new_document(_key(), {"conversation_id": "c1"}) is False
        assert await _creates_new_document(_key(), {"conversation_id": "c2"}) is True


async def test_unauthorized_workspace_never_probes_conversation_existence():
    """Same answer whether or not the conversation exists; no lookup (#308)."""
    from src.mcp_server.http_transport import _creates_new_document

    results = []
    for existing in ({"turn_count": 1}, None):
        db = AsyncMock()
        db.get_user_workspace_ids = AsyncMock(return_value=["ws-1"])
        db.get_read_only_workspace_ids_in_mongo = AsyncMock(return_value=[])
        db.get_workspace_owners_in_mongo = AsyncMock(return_value={})
        db.get_conversation = AsyncMock(return_value=existing)
        with (
            patch("src.mcp_server.http_transport.get_database", AsyncMock(return_value=db)),
            patch("src.mcp_server.server.get_database", AsyncMock(return_value=db)),
        ):
            results.append(
                await _creates_new_document(
                    _key(), {"conversation_id": "c1", "workspace_id": "ws-other"}
                )
            )
        db.get_conversation.assert_not_called()
    assert results == [True, True]


async def test_standalone_remember_retry_of_existing_memory_is_not_new():
    """Same text -> same `memory-<hash>` id; once it exists a retry creates nothing (#308)."""
    from src.mcp_server.http_transport import _creates_new_document
    from src.mcp_server.server import standalone_memory_conversation_id

    db = AsyncMock()
    db.get_user_workspace_ids = AsyncMock(return_value=["ws-1"])
    db.get_read_only_workspace_ids_in_mongo = AsyncMock(return_value=[])
    db.get_workspace_owners_in_mongo = AsyncMock(return_value={})
    db.get_conversation = AsyncMock(side_effect=[None, {"turn_count": 1}])
    with (
        patch("src.mcp_server.http_transport.get_database", AsyncMock(return_value=db)),
        patch("src.mcp_server.server.get_database", AsyncMock(return_value=db)),
    ):
        assert await _creates_new_document(_key(), {"text": "fresh"}) is True
        assert await _creates_new_document(_key(), {"text": "fresh"}) is False
    expected = standalone_memory_conversation_id("fresh")
    assert db.get_conversation.await_args.args == ("ws-1", expected)
