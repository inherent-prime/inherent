"""Tests for document deletion — REST + MCP + vector/object cleanup (#87 P1).

An agent must be able to retract knowledge: deleting a document removes its
PostgreSQL row + chunks, its Weaviate objects (tenant-scoped), and best-effort
its stored S3 bytes. Tenant isolation is enforced on both surfaces: a caller
can never delete a document in a workspace they don't own.

Cleanup ordering pins the safe failure mode: vectors are deleted BEFORE the
database row, so a mid-flight failure leaves a retryable, still-visible
document rather than orphaned vectors that keep surfacing in search.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient, Response

from src.main import create_app
from src.models.api_key import APIKeyInfo
from src.services.auth import ResolvedAuth, get_api_key_info, resolve_workspace_write
from src.services.database import get_database
from src.services.deletion import delete_document_everywhere

pytestmark = pytest.mark.asyncio

WS = "test-workspace-id"


def _key(*, permissions: list[str], workspace_id: str | None = WS) -> APIKeyInfo:
    return APIKeyInfo(
        key_id="key-1",
        user_id="test-user-id",
        workspace_id=workspace_id,
        permissions=permissions,  # type: ignore[arg-type]
        rate_limit=100,
        expires_at=None,
        status="active",
    )


def _upload_fields(document_id: str = "doc-001", workspace_id: str = WS) -> dict:
    return {
        "document_id": document_id,
        "workspace_id": workspace_id,
        "user_id": "test-user-id",
        "filename": "stored.pdf",
        "original_filename": "report.pdf",
        "content_type": "application/pdf",
        "size_bytes": 2048,
        "storage_backend": "s3",
        "storage_path": f"{workspace_id}/abc/stored.pdf",
        "storage_bucket": "docs",
        "storage_url": "s3://docs/stored.pdf",
    }


def _mock_db(found: bool = True) -> AsyncMock:
    db = AsyncMock()
    if found:
        db.get_document_upload_fields = AsyncMock(return_value=_upload_fields())
        db.delete_document = AsyncMock(
            return_value={"document_id": "doc-001", "chunk_count": 10, "size_bytes": 2048}
        )
    else:
        db.get_document_upload_fields = AsyncMock(return_value=None)
        db.delete_document = AsyncMock(return_value=None)
    return db


def _mock_search(vectors_deleted: int = 10) -> AsyncMock:
    search = AsyncMock()
    search.delete_document_vectors = AsyncMock(return_value=vectors_deleted)
    return search


def _mock_storage() -> MagicMock:
    storage = MagicMock()
    storage.delete_file = AsyncMock()
    return storage


def _patch_deletion_services(search: AsyncMock, storage: MagicMock):
    """Patch the vector/object services at the deletion-module boundary."""
    from src.services import deletion

    return [
        patch.object(deletion, "get_search_service", AsyncMock(return_value=search)),
        patch.object(deletion, "get_storage_service", MagicMock(return_value=storage)),
    ]


# ---------------------------------------------------------------------------
# Orchestration: delete_document_everywhere
# ---------------------------------------------------------------------------


class TestDeleteDocumentEverywhere:
    async def test_deletes_vectors_then_row_then_storage(self):
        db = _mock_db()
        search = _mock_search()
        storage = _mock_storage()
        order: list[str] = []
        search.delete_document_vectors.side_effect = lambda *a, **k: order.append("vectors") or 10
        db.delete_document.side_effect = lambda *a, **k: order.append("db") or {
            "document_id": "doc-001",
            "chunk_count": 10,
        }
        storage.delete_file.side_effect = lambda *a, **k: order.append("storage")

        p1, p2 = _patch_deletion_services(search, storage)
        with p1, p2:
            outcome = await delete_document_everywhere(db, "doc-001", WS)

        assert outcome.found is True
        assert outcome.vectors_deleted == 10
        assert outcome.chunks_deleted == 10
        assert order == ["vectors", "db", "storage"]
        # Vector delete targets the STORED row's tenant (the uploader), and the
        # workspace collection — both derived from the document, not the caller.
        search.delete_document_vectors.assert_awaited_once_with(WS, "test-user-id", "doc-001")
        db.delete_document.assert_awaited_once_with("doc-001", WS)
        storage.delete_file.assert_awaited_once_with(f"{WS}/abc/stored.pdf")

    async def test_not_found_touches_nothing(self):
        db = _mock_db(found=False)
        search = _mock_search()
        storage = _mock_storage()
        p1, p2 = _patch_deletion_services(search, storage)
        with p1, p2:
            outcome = await delete_document_everywhere(db, "doc-x", WS)

        assert outcome.found is False
        search.delete_document_vectors.assert_not_awaited()
        db.delete_document.assert_not_awaited()
        storage.delete_file.assert_not_awaited()

    async def test_vector_failure_aborts_before_db_delete(self):
        """A Weaviate failure must propagate BEFORE the row is deleted, so the
        operation stays retryable and no orphaned vectors survive a 'deleted'
        document."""
        db = _mock_db()
        search = _mock_search()
        search.delete_document_vectors = AsyncMock(side_effect=RuntimeError("weaviate down"))
        storage = _mock_storage()
        p1, p2 = _patch_deletion_services(search, storage)
        with p1, p2:
            with pytest.raises(RuntimeError, match="weaviate down"):
                await delete_document_everywhere(db, "doc-001", WS)

        db.delete_document.assert_not_awaited()
        storage.delete_file.assert_not_awaited()

    async def test_storage_failure_is_best_effort(self):
        db = _mock_db()
        search = _mock_search()
        storage = _mock_storage()
        storage.delete_file = AsyncMock(side_effect=RuntimeError("s3 down"))
        p1, p2 = _patch_deletion_services(search, storage)
        with p1, p2:
            outcome = await delete_document_everywhere(db, "doc-001", WS)

        assert outcome.found is True
        assert outcome.storage_deleted is False

    async def test_non_s3_backend_skips_storage_delete(self):
        db = _mock_db()
        fields = _upload_fields()
        fields["storage_backend"] = "local"
        db.get_document_upload_fields = AsyncMock(return_value=fields)
        search = _mock_search()
        storage = _mock_storage()
        p1, p2 = _patch_deletion_services(search, storage)
        with p1, p2:
            outcome = await delete_document_everywhere(db, "doc-001", WS)

        assert outcome.found is True
        storage.delete_file.assert_not_awaited()


# ---------------------------------------------------------------------------
# REST: DELETE /v1/documents/{document_id}
# ---------------------------------------------------------------------------


def _app_with(key: APIKeyInfo, db: AsyncMock, *, real_auth: bool = False):
    application = create_app()
    if real_auth:
        # Only fake key extraction; the real workspace resolution + permission
        # checks run so the tests below exercise the actual auth behavior.
        application.dependency_overrides[get_api_key_info] = lambda: key
    else:
        application.dependency_overrides[resolve_workspace_write] = lambda: ResolvedAuth(
            key_info=key, workspace_id=key.workspace_id
        )
    application.dependency_overrides[get_database] = lambda: db
    return application


async def _delete(application, document_id: str = "doc-001", headers: dict | None = None):
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        return await ac.delete(
            f"/v1/documents/{document_id}",
            headers=headers or {"X-API-Key": "ink_test_key"},
        )


class TestDeleteDocumentEndpoint:
    async def test_delete_success_returns_204(self):
        db = _mock_db()
        search = _mock_search()
        storage = _mock_storage()
        app = _app_with(_key(permissions=["read", "write"]), db)
        p1, p2 = _patch_deletion_services(search, storage)
        with p1, p2:
            response = await _delete(app)

        assert response.status_code == 204
        assert response.content == b""
        db.delete_document.assert_awaited_once_with("doc-001", WS)
        app.dependency_overrides.clear()

    async def test_delete_not_found_returns_404(self):
        db = _mock_db(found=False)
        app = _app_with(_key(permissions=["read", "write"]), db)
        p1, p2 = _patch_deletion_services(_mock_search(), _mock_storage())
        with p1, p2:
            response = await _delete(app, "missing-doc")

        assert response.status_code == 404
        app.dependency_overrides.clear()

    async def test_delete_requires_write_permission(self):
        """Read-only key → 403 and no deletion side effects."""
        db = _mock_db()
        app = _app_with(_key(permissions=["read", "search"]), db, real_auth=True)
        p1, p2 = _patch_deletion_services(_mock_search(), _mock_storage())
        with p1, p2:
            response = await _delete(app)

        assert response.status_code == 403
        db.delete_document.assert_not_awaited()
        app.dependency_overrides.clear()

    async def test_workspace_scoped_key_cannot_target_other_workspace(self):
        """A workspace-scoped key with a mismatching X-Workspace-Id is rejected
        by the auth layer before any deletion logic runs.

        ``real_auth=True`` runs the REAL ``_resolve_workspace``, which (#138
        blocker-2) now calls ``get_database()`` unconditionally to validate
        the key's binding — a plain internal call inside ``src/services/
        auth.py``, not a route-level ``Depends()`` param, so
        ``application.dependency_overrides[get_database]`` (which only
        covers route-declared dependencies) does not reach it. Patch
        ``src.services.auth.get_database`` directly so that internal call
        also resolves to the mock instead of trying a real Mongo/Postgres
        connection.
        """
        db = _mock_db()
        app = _app_with(_key(permissions=["read", "write"]), db, real_auth=True)
        p1, p2 = _patch_deletion_services(_mock_search(), _mock_storage())
        with p1, p2, patch("src.services.auth.get_database", AsyncMock(return_value=db)):
            response = await _delete(
                app,
                headers={"X-API-Key": "ink_test_key", "X-Workspace-Id": "other-workspace"},
            )

        assert response.status_code == 403
        db.get_document_upload_fields.assert_not_awaited()
        db.delete_document.assert_not_awaited()
        app.dependency_overrides.clear()

    async def test_document_in_other_workspace_is_404_not_deleted(self):
        """Workspace scoping: the lookup is keyed on (document_id, workspace_id),
        so another workspace's document reads as not-found — no existence leak,
        nothing deleted."""
        db = _mock_db(found=False)  # scoped lookup misses
        app = _app_with(_key(permissions=["read", "write"]), db)
        p1, p2 = _patch_deletion_services(_mock_search(), _mock_storage())
        with p1, p2:
            response = await _delete(app, "someone-elses-doc")

        assert response.status_code == 404
        db.get_document_upload_fields.assert_awaited_once_with("someone-elses-doc", WS)
        db.delete_document.assert_not_awaited()
        app.dependency_overrides.clear()

    async def test_vector_cleanup_failure_returns_503_and_keeps_row(self):
        db = _mock_db()
        search = _mock_search()
        search.delete_document_vectors = AsyncMock(side_effect=RuntimeError("weaviate down"))
        app = _app_with(_key(permissions=["read", "write"]), db)
        p1, p2 = _patch_deletion_services(search, _mock_storage())
        with p1, p2:
            response = await _delete(app)

        assert response.status_code == 503
        db.delete_document.assert_not_awaited()
        app.dependency_overrides.clear()

    async def test_storage_failure_still_returns_204(self):
        db = _mock_db()
        storage = _mock_storage()
        storage.delete_file = AsyncMock(side_effect=RuntimeError("s3 down"))
        app = _app_with(_key(permissions=["read", "write"]), db)
        p1, p2 = _patch_deletion_services(_mock_search(), storage)
        with p1, p2:
            response = await _delete(app)

        assert response.status_code == 204
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# MCP: delete_document tool
# ---------------------------------------------------------------------------


from src.mcp_server import server as mcp_server  # noqa: E402


async def _call_tool(name: str, arguments: dict, mock_db, key_info: APIKeyInfo):
    """Drive a tool through the real call_tool dispatcher (auth + perm check)."""
    from mcp.types import CallToolRequest, CallToolRequestParams

    server = mcp_server.create_mcp_server()
    mock_db.validate_api_key = AsyncMock(return_value=key_info)
    with patch.object(mcp_server, "get_database", AsyncMock(return_value=mock_db)):
        req = CallToolRequest(
            method="tools/call",
            params=CallToolRequestParams(name=name, arguments=arguments),
        )
        handler = server.request_handlers[CallToolRequest]
        result = await handler(req)
        return result.root.content


class TestMcpDeleteDocument:
    async def test_tool_is_listed_with_write_permission(self):
        assert mcp_server._TOOL_PERMISSIONS.get("delete_document") == "write"

        from mcp.types import ListToolsRequest

        server = mcp_server.create_mcp_server()
        handler = server.request_handlers[ListToolsRequest]
        result = await handler(ListToolsRequest(method="tools/list"))
        tools = {t.name: t for t in result.root.tools}
        assert "delete_document" in tools
        assert set(tools["delete_document"].inputSchema["required"]) == {
            "api_key",
            "document_id",
        }

    async def test_denied_without_write_permission_never_deletes(self):
        db = _mock_db()
        result = await _call_tool(
            "delete_document",
            {"api_key": "k", "document_id": "doc-001"},
            db,
            _key(permissions=["read", "search"]),
        )
        assert "does not have 'write' permission" in result[0].text
        db.get_document_by_id.assert_not_called()
        db.delete_document.assert_not_awaited()

    async def test_no_access_to_document_is_rejected(self):
        """Tenant isolation on MCP: a document in a workspace the caller doesn't
        own is refused before any deletion side effect."""
        from datetime import datetime, timezone

        from src.models.document import Document

        db = _mock_db()
        db.get_document_by_id = AsyncMock(
            return_value=Document(
                id="doc-001",
                name="report.pdf",
                workspace_id="other-workspace",
                source_type="s3",
                mime_type="application/pdf",
                size_bytes=2048,
                chunk_count=10,
                status="processed",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
                metadata=None,
            )
        )
        db.get_user_workspace_ids = AsyncMock(return_value=[WS])

        p1, p2 = _patch_deletion_services(_mock_search(), _mock_storage())
        with p1, p2:
            result = await _call_tool(
                "delete_document",
                {"api_key": "k", "document_id": "doc-001"},
                db,
                _key(permissions=["read", "write"], workspace_id=None),
            )

        # Undifferentiated not-found, not a distinguishable "you don't have
        # access" (#138 blocker-1 follow-up: that distinction was a
        # cross-workspace existence oracle a caller could use to learn which
        # document ids exist in a workspace it can't read).
        assert result[0].text == "Error: Document 'doc-001' not found"
        db.delete_document.assert_not_awaited()

    async def test_delete_success_returns_structured_payload(self):
        import json
        from datetime import datetime, timezone

        from src.models.document import Document

        db = _mock_db()
        db.get_document_by_id = AsyncMock(
            return_value=Document(
                id="doc-001",
                name="report.pdf",
                workspace_id=WS,
                source_type="s3",
                mime_type="application/pdf",
                size_bytes=2048,
                chunk_count=10,
                status="processed",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
                metadata=None,
            )
        )
        db.get_user_workspace_ids = AsyncMock(return_value=[WS])

        p1, p2 = _patch_deletion_services(_mock_search(), _mock_storage())
        with p1, p2:
            result = await _call_tool(
                "delete_document",
                {"api_key": "k", "document_id": "doc-001"},
                db,
                _key(permissions=["read", "write"], workspace_id=None),
            )

        text = result[0].text
        block = text.split("```json", 1)[1].rsplit("```", 1)[0].strip()
        payload = json.loads(block)["structured"]
        assert payload["document_id"] == "doc-001"
        assert payload["workspace_id"] == WS
        assert payload["deleted"] is True
        assert payload["chunks_deleted"] == 10
        db.delete_document.assert_awaited_once_with("doc-001", WS)

    async def test_missing_document_id_is_an_error(self):
        """The SDK enforces the input schema: document_id is required, so a
        call without it never reaches the handler (defense in depth — the
        handler also checks)."""
        db = _mock_db()
        result = await _call_tool(
            "delete_document",
            {"api_key": "k"},
            db,
            _key(permissions=["read", "write"]),
        )
        assert "document_id" in result[0].text
        assert "required" in result[0].text
        db.delete_document.assert_not_awaited()


# ---------------------------------------------------------------------------
# SearchService.delete_document_vectors (Weaviate batch delete)
# ---------------------------------------------------------------------------


def _lookup(rows: list[tuple[str, str]], *, errors: list | None = None) -> Response:
    """A GraphQL Get answer: rows are (object id, document_id)."""
    from src.services.search import _get_workspace_collection_name

    if errors is not None:
        return Response(200, json={"errors": errors, "data": {}})
    objects = [{"document_id": doc, "_additional": {"id": oid}} for oid, doc in rows]
    return Response(200, json={"data": {"Get": {_get_workspace_collection_name(WS): objects}}})


def _batch(matches: int, successful: int, failed: int = 0) -> Response:
    results = {"matches": matches, "successful": successful, "failed": failed}
    return Response(200, json={"results": results})


class TestDeleteDocumentVectors:
    def _service(self, lookups: list[Response], deletes: list[Response]):
        from src.services.search import SearchService

        service = SearchService(database=AsyncMock(), weaviate_url="http://weaviate:8080")
        client = AsyncMock()
        client.post.side_effect = lookups
        client.request.side_effect = deletes
        service._client = client
        return service, client

    async def test_deletes_only_the_exact_document_by_object_id(self):
        """#223: Weaviate's word filter also returns "doc-001-b"; it must survive."""
        from src.services.search import (
            _get_user_tenant_name,
            _get_workspace_collection_name,
        )

        service, client = self._service(
            [_lookup([("a", "doc-001"), ("b", "doc-001-b"), ("c", "DOC-001"), ("d", "doc-001")])],
            [_batch(2, 2)],
        )

        assert await service.delete_document_vectors(WS, "test-user-id", "doc-001") == 2

        tenant = _get_user_tenant_name("test-user-id")
        assert f'tenant: "{tenant}"' in client.post.call_args.kwargs["json"]["query"]
        client.request.assert_awaited_once()
        call = client.request.call_args
        assert call[0] == ("DELETE", "/v1/batch/objects")
        assert call.kwargs["params"] == {"tenant": tenant}
        match = call.kwargs["json"]["match"]
        assert match["class"] == _get_workspace_collection_name(WS)
        assert match["where"] == {
            "path": ["_id"],
            "operator": "ContainsAny",
            "valueTextArray": ["a", "d"],
        }

    async def test_only_similar_documents_match_deletes_nothing(self):
        service, client = self._service([_lookup([("b", "doc-001-b")])], [])

        assert await service.delete_document_vectors(WS, "test-user-id", "doc-001") == 0
        client.request.assert_not_awaited()

    async def test_walks_past_a_page_of_similar_documents(self, monkeypatch):
        monkeypatch.setattr("src.services.search._ID_PAGE_SIZE", 2)
        service, client = self._service(
            [_lookup([("a", "doc-001-b"), ("b", "doc-001-b")]), _lookup([("c", "doc-001")])],
            [_batch(1, 1)],
        )

        assert await service.delete_document_vectors(WS, "test-user-id", "doc-001") == 1
        second = client.post.await_args_list[1].kwargs["json"]["query"]
        assert 'path: ["_id"], operator: GreaterThan, valueText: "b"' in second

    async def test_repeats_limited_batch_until_all_vectors_are_deleted(self):
        # Weaviate counts all matches but only deletes up to the batch limit (#413).
        service, client = self._service(
            [_lookup([(str(i), "doc-001") for i in range(3)])], [_batch(3, 2), _batch(1, 1)]
        )

        assert await service.delete_document_vectors(WS, "test-user-id", "doc-001") == 3
        first, second = client.request.await_args_list
        assert first == second

    @pytest.mark.parametrize(
        "results",
        [
            {"matches": 2, "successful": 0, "failed": 0},
            {"matches": 2, "successful": 1, "failed": 1},
            {"matches": 1, "successful": 2, "failed": 0},
            {"matches": 1, "successful": "invalid", "failed": 0},
            {"successful": 1, "failed": 0},
            {"matches": 1, "failed": 0},
            {"matches": 1, "successful": 1},
        ],
    )
    async def test_unconfirmed_batch_aborts_deletion(self, results):
        service, _ = self._service(
            [_lookup([("a", "doc-001"), ("b", "doc-001")])],
            [Response(200, json={"results": results})],
        )

        with pytest.raises(RuntimeError, match="Unconfirmed|no progress"):
            await service.delete_document_vectors(WS, "test-user-id", "doc-001")

    async def test_repeated_batch_with_unchanged_remainder_aborts(self):
        service, _ = self._service(
            [_lookup([(str(i), "doc-001") for i in range(3)])], [_batch(3, 2), _batch(3, 2)]
        )

        with pytest.raises(RuntimeError, match="no progress"):
            await service.delete_document_vectors(WS, "test-user-id", "doc-001")

    async def test_missing_collection_treated_as_already_clean(self):
        """A workspace whose collection was never created (nothing ingested yet)
        deletes cleanly: 0 vectors, no raise."""
        from src.services.search import _get_workspace_collection_name

        message = (
            f'Cannot query field "{_get_workspace_collection_name(WS)}" on type "GetObjectsObj".'
        )
        service, client = self._service([_lookup([], errors=[{"message": message}])], [])

        assert await service.delete_document_vectors(WS, "test-user-id", "doc-001") == 0
        client.request.assert_not_awaited()

    async def test_missing_uploader_tenant_is_already_clean(self):
        """Raising here answered 503 on every retry: the document was undeletable."""
        from src.services.search import _get_user_tenant_name

        tenant = _get_user_tenant_name("test-user-id")
        message = f'explorer: list class: search: tenant not found: "{tenant}"'
        service, client = self._service([_lookup([], errors=[{"message": message}])], [])

        assert await service.delete_document_vectors(WS, "test-user-id", "doc-001") == 0
        client.request.assert_not_awaited()

    async def test_weaviate_without_any_collection_is_already_clean(self):
        text = '{"error":[{"message":"no graphql provider present, this is most likely ..."}]}'
        service, client = self._service([Response(422, text=text)], [])

        assert await service.delete_document_vectors(WS, "test-user-id", "doc-001") == 0
        client.request.assert_not_awaited()

    @pytest.mark.parametrize(
        "lookup",
        [
            Response(500, text="internal error"),
            Response(200, json={"errors": [{"message": "shard is read-only"}]}),
            Response(200, json={"errors": [{"message": 'tenant not active: "User_X"'}]}),
            Response(200, json={"errors": [{"message": 'tenant not found: "User_OTHER"'}]}),
            Response(200, json={"data": {"Get": {}}}),
        ],
    )
    async def test_failed_lookup_raises(self, lookup):
        """An unanswered lookup must never read as "no vectors left"."""
        service, _ = self._service([lookup], [])

        with pytest.raises(RuntimeError):
            await service.delete_document_vectors(WS, "test-user-id", "doc-001")

    async def test_failed_delete_raises(self):
        service, _ = self._service(
            [_lookup([("a", "doc-001")])], [Response(500, text="internal error")]
        )

        with pytest.raises(RuntimeError):
            await service.delete_document_vectors(WS, "test-user-id", "doc-001")
