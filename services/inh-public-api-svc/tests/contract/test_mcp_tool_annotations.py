"""MCP tool behaviour annotations (#308).

Every tool declares ``ToolAnnotations`` on its ``_TOOLS`` registry entry
(``ToolDef.annotations``) and both transports advertise them on
``tools/list``. Agents read these hints to decide what needs a confirmation;
MCP clients read them to decide what to show users.

The table below is the GOLDEN spec. A new tool fails
``test_every_registered_tool_is_in_the_golden_table`` until it is added here
with a deliberate annotation, and ``ToolDef`` itself has no default for
``annotations``, so an entry without one does not even construct.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import mcp.types as mcp_types
import pytest

from src.mcp_server import http_transport, tool_profiles
from src.mcp_server import server as mcp_server
from src.models.api_key import APIKeyInfo
from tests.contract.test_mcp_http_transport import (
    HTTP_EXCLUDED_TOOLS,
    _list_http_tools,
    handbook_vertical,
)

pytestmark = [pytest.mark.contract]

# (readOnlyHint, destructiveHint, idempotentHint). destructive/idempotent are
# None for read-only tools: the MCP spec says they are meaningful only when
# readOnlyHint is false, so read-only tools leave them unset.
READ_ONLY = (True, None, None)
WRITE_IDEMPOTENT = (False, False, True)  # additive; a retry changes nothing
WRITE_ADDITIVE = (False, False, False)  # additive; a retry adds another row
DESTRUCTIVE = (False, True, True)  # removes or overwrites data; a retry changes nothing
DESTRUCTIVE_RETRY_REWRITES = (False, True, False)  # overwrites; each retry redoes it

EXPECTED_ANNOTATIONS: dict[str, tuple[bool, bool | None, bool | None]] = {
    # read-only (issue #308's table, plus whoami and the stdio-only readers)
    "whoami": READ_ONLY,
    "search_documents": READ_ONLY,
    "search_memory": READ_ONLY,
    "get_citations": READ_ONLY,
    "get_document_context": READ_ONLY,
    "list_documents": READ_ONLY,
    "verify_claim": READ_ONLY,
    "explain_lineage": READ_ONLY,
    "get_retrieval_health": READ_ONLY,
    "get_document": READ_ONLY,
    "list_chunks": READ_ONLY,
    "list_workspaces": READ_ONLY,
    # write, idempotent, non-destructive (#308's table)
    "remember": WRITE_IDEMPOTENT,
    "append_conversation_turns": WRITE_IDEMPOTENT,
    # upload dedups by filename and replaces the existing document's content
    "upload_document": DESTRUCTIVE,
    # refresh replaces chunks, discarding manual edits
    "refresh_stale_source": DESTRUCTIVE_RETRY_REWRITES,
    # report_feedback upserts the caller's verdict on one event (last write wins)
    "report_feedback": WRITE_IDEMPOTENT,
    # write, not idempotent: each call adds a new chunk / workspace
    "create_chunk": WRITE_ADDITIVE,
    "create_workspace": WRITE_ADDITIVE,
    # destructive: delete_document per #308; delete_chunk and edit_chunk joined
    # the HTTP surface after #308 was filed (#133) and remove or overwrite
    # stored content, so marking them non-destructive would be wrong.
    "delete_document": DESTRUCTIVE,
    "delete_chunk": DESTRUCTIVE,
    "edit_chunk": DESTRUCTIVE,
}


def _hints(annotations: mcp_types.ToolAnnotations | None) -> tuple:
    assert annotations is not None
    return (annotations.readOnlyHint, annotations.destructiveHint, annotations.idempotentHint)


async def _list_stdio_tools() -> dict[str, mcp_types.Tool]:
    server = mcp_server.create_mcp_server()
    handler = server.request_handlers[mcp_types.ListToolsRequest]
    result = await handler(mcp_types.ListToolsRequest(method="tools/list"))
    return {tool.name: tool for tool in result.root.tools}


class TestRegistryAnnotations:
    def test_every_registered_tool_is_in_the_golden_table(self):
        """Fails when a tool is added without a deliberate annotation here."""
        assert set(mcp_server._TOOLS) == set(EXPECTED_ANNOTATIONS)

    @pytest.mark.parametrize("name", sorted(mcp_server._TOOLS))
    def test_tool_declares_readonly_hint_and_closed_world(self, name):
        annotations = mcp_server._TOOLS[name].annotations
        assert annotations is not None
        assert annotations.readOnlyHint is not None
        # Every tool acts only on this Inherent deployment's own data.
        assert annotations.openWorldHint is False
        if annotations.readOnlyHint is False:
            assert annotations.destructiveHint is not None
            assert annotations.idempotentHint is not None

    @pytest.mark.parametrize("name", sorted(EXPECTED_ANNOTATIONS))
    def test_registry_annotation_matches_golden_table(self, name):
        assert _hints(mcp_server._TOOLS[name].annotations) == EXPECTED_ANNOTATIONS[name]

    def test_write_permission_tools_are_never_read_only(self):
        """A tool needing 'write' permission must not tell clients it is safe."""
        for name, tool in mcp_server._TOOLS.items():
            if tool.permission == "write":
                assert tool.annotations.readOnlyHint is False, name


class TestAdvertisedAnnotations:
    @pytest.mark.parametrize("name", sorted(EXPECTED_ANNOTATIONS))
    async def test_stdio_tools_list_carries_annotations(self, name):
        tools = await _list_stdio_tools()
        assert _hints(tools[name].annotations) == EXPECTED_ANNOTATIONS[name]

    async def test_http_tools_list_carries_annotations_for_every_tool(self):
        tools = await _list_http_tools()
        for name, tool in tools.items():
            assert _hints(tool.annotations) == EXPECTED_ANNOTATIONS[name], name

    async def test_only_deleting_or_overwriting_tools_are_destructive_on_http(self):
        tools = await _list_http_tools()
        destructive = {n for n, t in tools.items() if t.annotations.destructiveHint}
        assert destructive == {
            "delete_document",
            "delete_chunk",
            "edit_chunk",
            "upload_document",
            "refresh_stale_source",
        }

    async def test_remember_is_on_http_and_excluded_tools_stay_absent(self):
        tools = await _list_http_tools()
        assert "remember" in tools
        assert not (set(tools) & HTTP_EXCLUDED_TOOLS)
        assert {"verify_claim", "search_memory", "get_citations"} <= HTTP_EXCLUDED_TOOLS

    async def test_vertical_pack_profile_tools_are_read_only(self):
        key = APIKeyInfo(
            key_id="k",
            user_id="u",
            workspace_id="ws-handbook",
            permissions=["read", "search"],  # type: ignore[arg-type]
            rate_limit=100,
            expires_at=None,
            status="active",
        )
        profile_tools = tool_profiles.build_profile_tools(
            handbook_vertical(), "ws-handbook", existing_names=set(mcp_server._TOOLS)
        )
        assert profile_tools, "fixture pack should declare at least one profile tool"
        with patch.object(
            http_transport,
            "_resolve_profile_tools_safe",
            AsyncMock(return_value=profile_tools),
        ):
            tools = await _list_http_tools(key)
        for name in profile_tools:
            assert _hints(tools[name].annotations) == READ_ONLY, name
