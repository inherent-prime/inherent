"""Per-document ``chunking_strategy`` override on both upload surfaces (#198).

REST ``POST /v1/documents`` (multipart form field) and the MCP
``upload_document`` tool (tool argument) must accept the same values, reject
the same values, and put the same thing on the ``document.uploaded`` event.
The allowed values come from ``inh_contracts.events.CHUNKING_STRATEGIES``, so
these tests also pin that neither surface keeps its own copy of the list.
"""

from __future__ import annotations

import io
from unittest.mock import AsyncMock, MagicMock, patch

import mcp.types as mcp_types
import pytest
from httpx import ASGITransport, AsyncClient
from inh_contracts.events import CHUNKING_STRATEGIES
from mcp.types import TextContent

from src.main import create_app
from src.mcp_server import server as mcp_server
from src.models.api_key import APIKeyInfo
from src.services import document_intake
from src.services.auth import (
    ResolvedAuth,
    get_api_key_info,
    get_write_permission,
    resolve_workspace_write,
)
from src.services.database import get_database

pytestmark = [pytest.mark.contract]


def _key(workspace_id: str | None) -> APIKeyInfo:
    return APIKeyInfo(
        key_id="key-1",
        user_id="user-1",
        workspace_id=workspace_id,
        permissions=["read", "search", "write"],
        rate_limit=100,
        expires_at=None,
        status="active",
    )


def _db(key: APIKeyInfo) -> AsyncMock:
    """A database where every upload is a brand-new document in ws-1."""
    db = AsyncMock()
    db.validate_api_key = AsyncMock(return_value=key)
    db.get_user_workspace_ids = AsyncMock(return_value=["ws-1"])
    db.get_document_id_by_content_hash = AsyncMock(return_value=None)
    db.get_document_id_by_filename = AsyncMock(return_value=None)
    db.create_or_reset_pending_document = AsyncMock(return_value=None)
    db.get_workspace_owners_in_mongo = AsyncMock(return_value={})
    db.get_document = AsyncMock(return_value=None)
    return db


def _storage() -> MagicMock:
    storage = MagicMock()
    storage.generate_key = MagicMock(return_value="ws-1/uuid/notes.md")
    storage.upload_file = AsyncMock(return_value=None)
    storage.build_storage_url = MagicMock(return_value="s3://bucket/ws-1/uuid/notes.md")
    storage._bucket = "bucket"
    return storage


def _mq() -> AsyncMock:
    mq = AsyncMock()
    mq.publish = AsyncMock(return_value="1-0")
    return mq


async def _rest_upload(mq: AsyncMock, form: dict | None) -> int:
    """POST a small markdown file through the real REST route; return the status."""
    key = _key("ws-1")
    db = _db(key)
    app = create_app()
    app.dependency_overrides[get_api_key_info] = lambda: key
    app.dependency_overrides[get_write_permission] = lambda: key
    app.dependency_overrides[resolve_workspace_write] = lambda: ResolvedAuth(
        key_info=key, workspace_id="ws-1"
    )
    app.dependency_overrides[get_database] = lambda: db
    with (
        patch.object(document_intake, "get_storage_service", return_value=_storage()),
        patch.object(document_intake, "get_mq_service", new=AsyncMock(return_value=mq)),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/v1/documents",
                files={"file": ("notes.md", io.BytesIO(b"# hello"), "text/markdown")},
                data=form or {},
                headers={"X-API-Key": "ink_test"},
            )
    return response.status_code


async def _mcp_upload(mq: AsyncMock, extra_args: dict) -> list[TextContent]:
    """Call the real MCP upload_document tool through the server's handler."""
    key = _key(None)
    db = _db(key)
    server = mcp_server.create_mcp_server()
    handler = server.request_handlers[mcp_types.CallToolRequest]
    request = mcp_types.CallToolRequest(
        method="tools/call",
        params=mcp_types.CallToolRequestParams(
            name="upload_document",
            arguments={"api_key": "x", "filename": "notes.md", "content": "# hi", **extra_args},
        ),
    )
    with (
        patch.object(mcp_server, "get_database", AsyncMock(return_value=db)),
        patch.object(document_intake, "get_storage_service", return_value=_storage()),
        patch.object(document_intake, "get_mq_service", new=AsyncMock(return_value=mq)),
    ):
        result = await handler(request)
    return result.root.content


def _published_event(mq: AsyncMock) -> dict:
    mq.publish.assert_awaited_once()
    return mq.publish.call_args[0][1]


class TestRestChunkingStrategy:
    @pytest.mark.parametrize("strategy", CHUNKING_STRATEGIES)
    async def test_form_field_is_carried_on_the_upload_event(self, strategy: str) -> None:
        mq = _mq()
        assert await _rest_upload(mq, {"chunking_strategy": strategy}) == 201
        assert _published_event(mq)["chunking_strategy"] == strategy

    async def test_omitted_field_publishes_none(self) -> None:
        """No override keeps the pre-#198 behaviour: the format decides."""
        mq = _mq()
        assert await _rest_upload(mq, None) == 201
        assert _published_event(mq)["chunking_strategy"] is None

    async def test_unknown_value_is_rejected_before_anything_is_stored(self) -> None:
        mq = _mq()
        assert await _rest_upload(mq, {"chunking_strategy": "words"}) == 422
        mq.publish.assert_not_awaited()


class TestMcpChunkingStrategy:
    async def test_schema_advertises_the_shared_enum_without_a_default(self) -> None:
        server = mcp_server.create_mcp_server()
        handler = server.request_handlers[mcp_types.ListToolsRequest]
        result = await handler(mcp_types.ListToolsRequest(method="tools/list"))
        tools = {tool.name: tool for tool in result.root.tools}
        schema = tools["upload_document"].inputSchema
        prop = schema["properties"]["chunking_strategy"]
        assert prop["enum"] == list(CHUNKING_STRATEGIES)
        # Same reason as content_type: a client-visible default would be
        # auto-filled by many MCP clients and silently force one strategy.
        assert "default" not in prop
        assert "chunking_strategy" not in schema["required"]

    @pytest.mark.parametrize("strategy", CHUNKING_STRATEGIES)
    async def test_argument_is_carried_on_the_upload_event(self, strategy: str) -> None:
        mq = _mq()
        content = await _mcp_upload(mq, {"chunking_strategy": strategy})
        assert not content[0].text.startswith("Error"), content[0].text
        assert _published_event(mq)["chunking_strategy"] == strategy

    async def test_omitted_argument_publishes_none(self) -> None:
        mq = _mq()
        await _mcp_upload(mq, {})
        assert _published_event(mq)["chunking_strategy"] is None

    async def test_unknown_value_is_rejected_before_anything_is_stored(self) -> None:
        """The SDK's schema validation rejects it against the advertised enum."""
        mq = _mq()
        content = await _mcp_upload(mq, {"chunking_strategy": "words"})
        assert "'words'" in content[0].text
        mq.publish.assert_not_awaited()

    async def test_handler_rejects_unknown_value_without_schema_validation(self) -> None:
        """Defense in depth: the handler checks too, so a dispatcher that skips
        the SDK's schema validation still cannot publish a poison event."""
        mq = _mq()
        with patch.object(document_intake, "get_mq_service", new=AsyncMock(return_value=mq)):
            content = await mcp_server._handle_upload_document(
                _key(None),
                {"filename": "notes.md", "content": "# hi", "chunking_strategy": "words"},
            )
        assert content[0].text.startswith("Error: chunking_strategy must be one of")
        mq.publish.assert_not_awaited()
