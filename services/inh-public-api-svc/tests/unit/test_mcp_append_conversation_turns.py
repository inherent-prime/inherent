"""The MCP ``append_conversation_turns`` tool (#436).

It is the MCP twin of ``POST /v1/conversations/{external_id}/turns``. The
viewer-role denial is covered in tests/security/test_workspace_membership.py.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch

import mcp.types as mcp_types
import pytest
from fastapi.testclient import TestClient

from src.config import settings
from src.main import create_app
from src.mcp_server import http_transport, quotas
from src.mcp_server import server as mcp_server
from src.services.auth import ResolvedAuth, resolve_workspace_write
from tests.unit.test_mcp_remember import _key, _patches

pytestmark = pytest.mark.asyncio

TURNS = [
    {"turn_id": "t1", "role": "user", "text": "Who owns billing?", "ts": "2026-12-24T10:00:00Z"},
    {
        "turn_id": "t2",
        "role": "assistant",
        "text": "Alice does.",
        "ts": "2026-12-24T10:00:05Z",
        "client": "my-agent",
    },
]


async def _append(arguments: dict, key=None):
    """Call the tool through the real HTTP dispatcher."""
    server = http_transport.create_http_mcp_server()
    token = http_transport._current_key_info.set(key or _key())
    try:
        result = await server.request_handlers[mcp_types.CallToolRequest](
            mcp_types.CallToolRequest(
                method="tools/call",
                params=mcp_types.CallToolRequestParams(
                    name="append_conversation_turns", arguments=arguments
                ),
            )
        )
    finally:
        http_transport._current_key_info.reset(token)
    return result.root


def _published(mq) -> list[dict]:
    """What was published, without the fields that differ on every request."""
    messages = []
    for call in mq.publish.call_args_list:
        topic, message = call.args
        assert topic == settings.mq_topic_conversation_turn
        messages.append(
            {k: v for k, v in message.items() if k not in ("timestamp", "correlation_id")}
        )
    return messages


async def test_publishes_exactly_what_the_rest_route_publishes():
    with _patches() as mq:
        result = await _append({"conversation_id": "conv-1", "turns": TURNS})
        via_mcp = _published(mq)

    app = create_app()
    app.dependency_overrides[resolve_workspace_write] = lambda: ResolvedAuth(
        key_info=_key(), workspace_id="ws-1"
    )
    with (
        _patches() as mq,
        patch(
            "src.middleware.authentication.get_auth_service",
            AsyncMock(return_value=AsyncMock(validate_api_key=AsyncMock(return_value=_key()))),
        ),
    ):
        response = TestClient(app).post(
            "/v1/conversations/conv-1/turns", json={"turns": TURNS}, headers={"X-API-Key": "ink_x"}
        )
        assert response.status_code == 202, response.text
        via_rest = _published(mq)

    assert via_mcp == via_rest
    assert [m["turn_id"] for m in via_mcp] == ["t1", "t2"]
    assert result.isError is False
    assert result.structuredContent == {
        "workspace_id": "ws-1",
        "conversation_id": "conv-1",
        "accepted": 2,
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {"turns": TURNS},
        {"conversation_id": "", "turns": TURNS},
        {"conversation_id": "c", "turns": []},
        {"conversation_id": "c", "turns": [{**TURNS[0], "role": "system"}]},
        {"conversation_id": "c", "turns": [TURNS[0], {"turn_id": "t2", "role": "user"}]},
    ],
)
async def test_bad_input_is_rejected_whole(arguments):
    with _patches() as mq:
        result = await _append(arguments)
        # The handler checks too; it does not rely on the SDK's schema check.
        [direct] = await mcp_server._handle_append_conversation_turns(_key(), arguments)

    assert result.isError is True
    assert http_transport._classify_handler_error(direct.text) == "validation_error"
    assert "Who owns billing?" not in direct.text
    mq.publish.assert_not_called()


async def test_several_workspaces_require_workspace_id():
    with _patches(workspaces=("ws-1", "ws-2")) as mq:
        result = await _append({"conversation_id": "c", "turns": TURNS})
        assert result.isError is True
        assert "workspace_id" in result.content[0].text
        mq.publish.assert_not_called()

        result = await _append({"conversation_id": "c", "turns": TURNS, "workspace_id": "ws-2"})
        assert result.isError is False
        assert {m["workspace_id"] for m in _published(mq)} == {"ws-2"}


async def test_foreign_workspace_is_refused():
    with _patches() as mq:
        result = await _append({"conversation_id": "c", "turns": TURNS, "workspace_id": "ws-other"})

    assert result.isError is True
    assert result.structuredContent["error_class"] == "authorization_failed"
    mq.publish.assert_not_called()


async def test_key_without_write_permission_is_refused():
    with _patches() as mq:
        result = await _append(
            {"conversation_id": "c", "turns": TURNS}, _key(permissions=("read", "search"))
        )

    assert result.structuredContent["error_class"] == "authorization_failed"
    mq.publish.assert_not_called()


async def test_exhausted_quota_is_refused_before_publishing():
    """Same quota call as REST: this tool name, as a write."""
    denial = quotas.QuotaDenial("writes_per_day", 1, 0.0, None)
    check = AsyncMock(return_value=denial)
    with _patches() as mq, patch.object(http_transport, "check_quota", check):
        result = await _append({"conversation_id": "c", "turns": TURNS})

    assert result.structuredContent["error_class"] == "quota_exceeded"
    assert check.await_args.args[1:] == ("append_conversation_turns", "write")
    mq.publish.assert_not_called()


async def test_queue_failure_asks_for_a_retry():
    with _patches(mq_error=RuntimeError("redis down")):
        result = await _append({"conversation_id": "c", "turns": TURNS})

    assert result.isError is True
    assert "retry" in result.content[0].text.lower()


async def test_each_turn_keeps_its_own_tags():
    turns = [{**TURNS[0], "tags": ["billing"]}, TURNS[1]]
    with _patches() as mq:
        await _append({"conversation_id": "conv-42", "turns": turns})

    assert [c.args[1]["user_tags"] for c in mq.publish.call_args_list] == [["billing"], None]


async def test_two_edits_of_one_turn_in_one_call_have_different_times():
    """Ingestion orders tag edits by publish time (#449)."""
    turns = [{**TURNS[0], "tags": ["old"]}, {**TURNS[0], "tags": ["new"]}]
    with _patches() as mq:
        await _append({"conversation_id": "conv-42", "turns": turns})

    first, second = (c.args[1]["timestamp"] for c in mq.publish.call_args_list)
    assert datetime.fromisoformat(first) < datetime.fromisoformat(second)
