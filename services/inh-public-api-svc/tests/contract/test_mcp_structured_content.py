"""MCP ``structuredContent`` on successful tool calls (#409).

Before #409 a successful ``search_documents`` call returned its payload
(including ``event_id``) ONLY as a JSON block embedded in the text content
(``server.py::_structured``); ``CallToolResult.structuredContent`` was unset
on every success path, so ``result.structuredContent.event_id`` was absent
even though ``report_feedback`` and the tool description promise it.

These tests drive the REAL ``call_tool`` handlers of both transports (HTTP:
``http_transport.create_http_mcp_server``; stdio:
``server.create_mcp_server``) and assert:

- the structured payload is returned as ``structuredContent`` -- including
  ``event_id`` on a single-workspace search;
- the text content is byte-for-byte what older clients already parse (the
  embedded ``structured`` JSON block is unchanged and equal to
  ``structuredContent``);
- error results keep their existing ``structuredContent.error_class`` shape.
"""

from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager
from unittest.mock import AsyncMock, patch

import mcp.types as mcp_types
import pytest

from src.mcp_server import http_transport
from src.mcp_server import server as mcp_server
from src.models.api_key import APIKeyInfo
from src.models.search import SearchResponse, SearchResult

pytestmark = [pytest.mark.contract]


def _key(permissions=("read", "search")) -> APIKeyInfo:
    return APIKeyInfo(
        key_id="key-409",
        user_id="user-409",
        workspace_id=None,
        permissions=list(permissions),  # type: ignore[arg-type]
        rate_limit=100,
        expires_at=None,
        status="active",
    )


def _search_response() -> SearchResponse:
    return SearchResponse(
        results=[
            SearchResult(
                chunk_id="chunk-1",
                document_id="doc-1",
                document_name="report.pdf",
                content="Paris is the capital of France.",
                score=0.91,
            )
        ],
        query="capital",
        total_results=1,
        processing_time_ms=3.0,
        search_mode="semantic",
    )


@contextmanager
def _search_patches(workspace_ids: list[str], response: SearchResponse | None = None):
    """One owned workspace by default -> a single-workspace search, which is
    the case that mints an ``event_id`` (capture enabled, write succeeds)."""
    db = AsyncMock()
    db.get_user_workspace_ids = AsyncMock(return_value=workspace_ids)
    search = AsyncMock()
    search.search = AsyncMock(return_value=response or _search_response())
    with ExitStack() as stack:
        stack.enter_context(patch.object(mcp_server, "get_database", AsyncMock(return_value=db)))
        stack.enter_context(
            patch.object(mcp_server, "get_search_service", AsyncMock(return_value=search))
        )
        stack.enter_context(
            patch("src.services.eval_capture.get_database", new=AsyncMock(return_value=db))
        )
        stack.enter_context(patch.object(mcp_server, "capture_enabled", return_value=True))
        yield db


def _embedded_block(result: mcp_types.CallToolResult) -> dict:
    """The legacy ``structured`` JSON block old clients parse out of text."""
    text = result.content[0].text  # type: ignore[union-attr]
    block = text.split("```json", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(block)["structured"]


async def _call_http(name: str, arguments: dict, key: APIKeyInfo) -> mcp_types.CallToolResult:
    server = http_transport.create_http_mcp_server()
    handler = server.request_handlers[mcp_types.CallToolRequest]
    token = http_transport._current_key_info.set(key)
    try:
        result = await handler(
            mcp_types.CallToolRequest(
                method="tools/call",
                params=mcp_types.CallToolRequestParams(name=name, arguments=arguments),
            )
        )
    finally:
        http_transport._current_key_info.reset(token)
    return result.root


async def _call_stdio(name: str, arguments: dict) -> mcp_types.CallToolResult:
    """stdio authenticates via the ``api_key`` argument; each test points the
    shared db mock's ``validate_api_key`` at its key."""
    server = mcp_server.create_mcp_server()
    handler = server.request_handlers[mcp_types.CallToolRequest]
    result = await handler(
        mcp_types.CallToolRequest(
            method="tools/call",
            params=mcp_types.CallToolRequestParams(
                name=name, arguments={"api_key": "ink_test", **arguments}
            ),
        )
    )
    return result.root


class TestHttpStructuredContent:
    async def test_single_workspace_search_documents_returns_event_id_structured(self):
        with _search_patches(["ws-1"]) as db:
            result = await _call_http(
                "search_documents", {"query": "capital", "workspace_id": "ws-1"}, _key()
            )

        assert result.isError is False
        assert result.structuredContent is not None
        assert result.structuredContent["event_id"]
        # The minted event really is the one written -- report_feedback can resolve it.
        assert (
            db.insert_eval_event.call_args.kwargs["event_id"]
            == result.structuredContent["event_id"]
        )
        assert result.structuredContent["workspaces_searched"] == ["ws-1"]
        assert result.structuredContent["results"][0]["chunk_id"] == "chunk-1"

    async def test_text_content_is_unchanged_and_matches_structured(self):
        """Old clients parse the embedded JSON block; it must still be there
        and say exactly what ``structuredContent`` says."""
        with _search_patches(["ws-1"]):
            result = await _call_http("search_documents", {"query": "capital"}, _key())

        assert len(result.content) == 1
        assert result.content[0].text.startswith("Found 1 results for 'capital'")
        assert _embedded_block(result) == result.structuredContent

    async def test_multi_workspace_search_has_structured_content_with_null_event_id(self):
        with _search_patches(["ws-1", "ws-2"]):
            result = await _call_http("search_documents", {"query": "capital"}, _key())

        assert result.structuredContent is not None
        assert result.structuredContent["event_id"] is None
        assert sorted(result.structuredContent["workspaces_searched"]) == ["ws-1", "ws-2"]

    async def test_search_says_when_nothing_is_relevant(self):
        """The same verdict REST returns, so an agent can answer "not found" (#407)."""
        response = _search_response()
        response.results = [
            response.results[0].model_copy(update={"score": 0.74, "vector_similarity": 0.74})
        ]
        with _search_patches(["ws-1"], response):
            result = await _call_http("search_documents", {"query": "souffle recipe"}, _key())

        verdict = result.structuredContent["quality_verdict"]
        assert verdict["verdict"] == "insufficient_evidence"
        assert verdict["reason_code"] == "no_relevant_results"
        # Flagged, not removed.
        assert len(result.structuredContent["results"]) == 1

    @pytest.mark.parametrize("name", ["search_documents", "search_memory"])
    async def test_description_says_to_check_the_verdict(self, name):
        assert "Check quality_verdict before citing" in mcp_server._TOOLS[name].description

    async def test_error_result_keeps_error_class_shape(self):
        with _search_patches(["ws-1"]):
            result = await _call_http("search_documents", {"query": ""}, _key())

        assert result.isError is True
        assert result.structuredContent == {"error_class": "validation_error"}


class TestStdioStructuredContent:
    @pytest.mark.parametrize("name", ["search_documents", "search_memory"])
    async def test_search_tools_return_event_id_structured(self, name):
        with _search_patches(["ws-1"]) as db:
            db.validate_api_key = AsyncMock(return_value=_key())
            result = await _call_stdio(name, {"query": "capital"})

        assert result.isError is False
        assert result.structuredContent is not None
        assert result.structuredContent["event_id"]
        assert _embedded_block(result) == result.structuredContent

    async def test_stdio_error_has_no_structured_content(self):
        """stdio's plain-text error convention is unchanged (#216 scope)."""
        with _search_patches(["ws-1"]) as db:
            db.validate_api_key = AsyncMock(return_value=_key())
            result = await _call_stdio("search_documents", {"query": ""})

        assert result.content[0].text == "Error: Query is required"
        assert result.structuredContent is None
