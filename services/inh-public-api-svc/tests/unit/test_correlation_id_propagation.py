"""The request's correlation id rides on every MQ event the API publishes (#411).

public-api logs already carry ``correlation_id`` (``X-Correlation-ID``, else
``X-Request-ID``, else a generated id). Before #411 the id stopped at the MQ
hop, so an upload could only be traced into ingestion by ``document_id``.
Every producer now copies it from the request context onto the event.
"""

from __future__ import annotations

import io
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from src.main import create_app
from src.middleware.request_context import (
    RequestContext,
    current_correlation_id,
    set_request_context,
)
from src.models.api_key import APIKeyInfo
from src.models.conversation import ConversationTurnIn
from src.services import conversation_intake, deletion, document_intake
from src.services.auth import (
    ResolvedAuth,
    get_api_key_info,
    get_write_permission,
    resolve_workspace_write,
)
from src.services.database import get_database

WS = "ws-1"


@pytest.fixture(autouse=True)
def _no_leaked_request_context():
    """Tests below set the context var directly; clear it so nothing leaks."""
    yield
    set_request_context(None)  # type: ignore[arg-type]  # None = no request


def _key() -> APIKeyInfo:
    return APIKeyInfo(
        key_id="k",
        user_id="u",
        workspace_id=WS,
        permissions=["read", "search", "write"],
        rate_limit=100,
        expires_at=None,
        status="active",
    )


def _mq() -> AsyncMock:
    mq = AsyncMock()
    mq.publish = AsyncMock(return_value="1-0")
    return mq


def _app(db: AsyncMock):
    key = _key()
    app = create_app()
    app.dependency_overrides[get_api_key_info] = lambda: key
    app.dependency_overrides[get_write_permission] = lambda: key
    app.dependency_overrides[resolve_workspace_write] = lambda: ResolvedAuth(
        key_info=key, workspace_id=WS
    )
    app.dependency_overrides[get_database] = lambda: db
    return app


async def _upload(headers: dict[str, str]) -> tuple[dict, dict]:
    """Upload through the real middleware stack; return (event, response headers)."""
    db = AsyncMock()
    db.get_document_id_by_content_hash = AsyncMock(return_value=None)
    db.get_document_id_by_filename = AsyncMock(return_value=None)
    db.create_or_reset_pending_document = AsyncMock(return_value=None)
    storage = MagicMock()
    storage.generate_key.return_value = f"{WS}/uuid/notes.md"
    storage.upload_file = AsyncMock()
    storage.build_storage_url.return_value = "s3://bucket/notes.md"
    storage._bucket = "bucket"
    mq = _mq()
    with (
        patch.object(document_intake, "get_storage_service", return_value=storage),
        patch.object(document_intake, "get_mq_service", new=AsyncMock(return_value=mq)),
    ):
        transport = ASGITransport(app=_app(db))
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/v1/documents",
                files={"file": ("notes.md", io.BytesIO(b"# hi"), "text/markdown")},
                headers={"X-API-Key": "x", **headers},
            )
    assert response.status_code == 201, response.text
    return mq.publish.call_args[0][1], dict(response.headers)


class TestUploadEvent:
    async def test_carries_the_callers_correlation_id(self):
        event, _ = await _upload({"X-Correlation-ID": "corr-42", "X-Request-ID": "req-1"})
        assert event["correlation_id"] == "corr-42"

    async def test_falls_back_to_the_request_id(self):
        event, _ = await _upload({"X-Request-ID": "req-77"})
        assert event["correlation_id"] == "req-77"

    async def test_generated_id_matches_the_response_header(self):
        """No header at all: the generated id the caller sees is the one sent."""
        event, headers = await _upload({})
        assert event["correlation_id"]
        assert event["correlation_id"] == headers["x-request-id"]


async def test_delete_event_carries_the_correlation_id():
    db = AsyncMock()
    db.get_document_upload_fields = AsyncMock(
        return_value={"user_id": "u", "storage_backend": "local", "external_id": None}
    )
    db.delete_document = AsyncMock(return_value={"document_id": "doc-1", "chunk_count": 1})
    search = AsyncMock()
    search.delete_document_vectors = AsyncMock(return_value=1)
    mq = _mq()
    with (
        patch.object(deletion, "get_search_service", AsyncMock(return_value=search)),
        patch.object(deletion, "get_mq_service", AsyncMock(return_value=mq)),
    ):
        transport = ASGITransport(app=_app(db))
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.delete(
                "/v1/documents/doc-1", headers={"X-API-Key": "x", "X-Correlation-ID": "del-9"}
            )

    assert response.status_code == 204
    assert mq.publish.call_args[0][1]["correlation_id"] == "del-9"


async def test_conversation_turn_event_carries_the_correlation_id():
    set_request_context(RequestContext(request_id="req-1", correlation_id="conv-corr"))
    mq = _mq()
    with (
        patch.object(conversation_intake, "get_mq_service", new=AsyncMock(return_value=mq)),
        patch.object(conversation_intake, "get_database", new=AsyncMock()),
    ):
        await conversation_intake.intake_turns(
            workspace_id=WS,
            user_id="u",
            external_id="conv-1",
            turns=[
                ConversationTurnIn(turn_id="t1", role="user", text="hi", ts="2026-12-19T00:00:00Z")
            ],
        )

    assert mq.publish.call_args[0][1]["correlation_id"] == "conv-corr"


@pytest.mark.parametrize("context", [None, RequestContext(request_id="r", correlation_id="c")])
def test_current_correlation_id_reads_the_request_context(context):
    """Outside a request (worker, script) there is no id; inside, it is the context's."""
    set_request_context(context)  # type: ignore[arg-type]  # None = no request
    assert current_correlation_id() == (context.correlation_id if context else None)


async def test_mcp_refresh_event_carries_the_correlation_id():
    from src.mcp_server import server as mcp_server

    set_request_context(RequestContext(request_id="req-1", correlation_id="mcp-refresh-1"))
    fields = {
        "document_id": "doc-1",
        "workspace_id": WS,
        "user_id": "u",
        "filename": "a.txt",
        "original_filename": "a.txt",
        "content_type": "text/plain",
        "size_bytes": 1,
        "storage_backend": "local",
        "storage_path": "p",
    }
    db = AsyncMock()
    db.get_document_upload_fields = AsyncMock(return_value=fields)
    mq = _mq()
    key = APIKeyInfo(
        key_id="k",
        user_id="u",
        workspace_id=WS,
        permissions=["read", "write"],  # type: ignore[list-item]
        rate_limit=100,
        expires_at=None,
        status="active",
    )
    document = MagicMock(workspace_id=WS)
    with (
        patch.object(
            mcp_server,
            "_resolve_document_for_user",
            AsyncMock(return_value=(document, None, None)),
        ),
        patch.object(mcp_server, "get_database", AsyncMock(return_value=db)),
        patch("src.services.mq.get_mq_service", AsyncMock(return_value=mq)),
    ):
        await mcp_server._handle_refresh_stale_source(key, {"document_id": "doc-1"})

    assert mq.publish.call_args[0][1]["correlation_id"] == "mcp-refresh-1"
