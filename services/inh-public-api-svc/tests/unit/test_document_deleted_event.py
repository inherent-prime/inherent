"""The delete path publishes ``document.deleted`` for downstream mirrors (#406).

Consumers that mirror documents learn about creates from
``core.document.processed.v1``; before #406 nothing told them about deletes.
``delete_document_everywhere`` (shared by REST, MCP and conversation deletes)
now publishes one ``DocumentDeletedMessage`` after the vectors and the
database row are gone. Publishing is best-effort: a broken MQ never fails a
delete that already happened.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from inh_contracts.events import DocumentDeletedMessage

from src.config.settings import Settings, settings
from src.main import create_app
from src.models.api_key import APIKeyInfo
from src.services import deletion, metrics
from src.services.auth import ResolvedAuth, resolve_workspace_write
from src.services.database import get_database
from src.services.deletion import delete_document_everywhere

pytestmark = pytest.mark.asyncio

WS = "ws-1"
TOPIC = "core.document.deleted.v1"


def _fields(external_id: str | None = None) -> dict:
    return {
        "document_id": "doc-1",
        "workspace_id": WS,
        "user_id": "owner-1",
        "external_id": external_id,
        "storage_backend": "s3",
        "storage_path": f"{WS}/abc/stored.pdf",
    }


def _db(*, found: bool = True, external_id: str | None = None) -> AsyncMock:
    db = AsyncMock()
    db.get_document_upload_fields = AsyncMock(return_value=_fields(external_id) if found else None)
    db.delete_document = AsyncMock(
        return_value={"document_id": "doc-1", "chunk_count": 4, "size_bytes": 10}
    )
    return db


def _mq(*, fails: bool = False) -> AsyncMock:
    mq = AsyncMock()
    mq.publish = AsyncMock(side_effect=RuntimeError("redis down") if fails else None)
    return mq


def _services(mq: AsyncMock, search: AsyncMock | None = None):
    """Patch vectors, storage and MQ at the deletion-module boundary."""
    if search is None:
        search = AsyncMock()
        search.delete_document_vectors = AsyncMock(return_value=4)
    storage = MagicMock()
    storage.delete_file = AsyncMock()
    return (
        patch.object(deletion, "get_search_service", AsyncMock(return_value=search)),
        patch.object(deletion, "get_storage_service", MagicMock(return_value=storage)),
        patch.object(deletion, "get_mq_service", AsyncMock(return_value=mq)),
    )


def _failures() -> float:
    sample = metrics.document_event_publish_failed_total.labels(event_type="document.deleted")
    return sample._value.get()


class TestDeleteDocumentEverywherePublishes:
    async def test_successful_delete_publishes_one_contract_event(self):
        mq = _mq()
        p1, p2, p3 = _services(mq)
        with p1, p2, p3:
            outcome = await delete_document_everywhere(_db(), "doc-1", WS)

        assert outcome.found is True
        assert outcome.event_published is True
        mq.publish.assert_awaited_once()
        topic, message = mq.publish.call_args[0]
        assert topic == TOPIC
        # The payload is exactly the shared contract, not a hand-rolled dict.
        event = DocumentDeletedMessage(**message)
        assert event.event_type == "document.deleted"
        assert event.document_id == "doc-1"
        assert event.workspace_id == WS
        assert event.external_id is None
        assert event.deleted_at

    async def test_conversation_document_carries_its_external_id(self):
        mq = _mq()
        p1, p2, p3 = _services(mq)
        with p1, p2, p3:
            await delete_document_everywhere(_db(external_id="conv-7"), "doc-1", WS)

        assert mq.publish.call_args[0][1]["external_id"] == "conv-7"

    async def test_publishes_only_after_the_database_row_is_gone(self):
        mq = _mq()
        db = _db()
        order: list[str] = []
        db.delete_document.side_effect = lambda *a, **k: order.append("db") or {
            "document_id": "doc-1",
            "chunk_count": 4,
        }
        mq.publish.side_effect = lambda *a, **k: order.append("publish")
        p1, p2, p3 = _services(mq)
        with p1, p2, p3:
            await delete_document_everywhere(db, "doc-1", WS)

        assert order == ["db", "publish"]

    async def test_not_found_publishes_nothing(self):
        mq = _mq()
        p1, p2, p3 = _services(mq)
        with p1, p2, p3:
            outcome = await delete_document_everywhere(_db(found=False), "doc-1", WS)

        assert outcome.found is False
        mq.publish.assert_not_awaited()

    async def test_lost_race_publishes_nothing(self):
        """A concurrent delete won: the winner publishes, not this caller."""
        mq = _mq()
        db = _db()
        db.delete_document = AsyncMock(return_value=None)
        p1, p2, p3 = _services(mq)
        with p1, p2, p3:
            outcome = await delete_document_everywhere(db, "doc-1", WS)

        assert outcome.found is False
        mq.publish.assert_not_awaited()

    async def test_vector_failure_publishes_nothing(self):
        mq = _mq()
        search = AsyncMock()
        search.delete_document_vectors = AsyncMock(side_effect=RuntimeError("weaviate down"))
        p1, p2, p3 = _services(mq, search)
        with p1, p2, p3:
            with pytest.raises(RuntimeError):
                await delete_document_everywhere(_db(), "doc-1", WS)

        mq.publish.assert_not_awaited()

    async def test_publish_failure_does_not_fail_the_delete(self):
        mq = _mq(fails=True)
        before = _failures()
        p1, p2, p3 = _services(mq)
        with p1, p2, p3:
            outcome = await delete_document_everywhere(_db(), "doc-1", WS)

        assert outcome.found is True
        assert outcome.event_published is False
        assert _failures() == before + 1

    async def test_empty_topic_disables_the_event(self, monkeypatch):
        monkeypatch.setattr(settings, "mq_topic_document_deleted", "")
        mq = _mq()
        p1, p2, p3 = _services(mq)
        with p1, p2, p3:
            outcome = await delete_document_everywhere(_db(), "doc-1", WS)

        assert outcome.found is True
        assert outcome.event_published is False
        mq.publish.assert_not_awaited()


async def test_rest_delete_publishes_and_still_204s_when_mq_is_down():
    """End to end through DELETE /v1/documents/{id}: the event is attempted and
    an MQ outage does not turn a completed delete into an error."""
    key = APIKeyInfo(
        key_id="k",
        user_id="u",
        workspace_id=WS,
        permissions=["read", "write"],
        rate_limit=100,
        expires_at=None,
        status="active",
    )
    app = create_app()
    app.dependency_overrides[resolve_workspace_write] = lambda: ResolvedAuth(
        key_info=key, workspace_id=WS
    )
    db = _db()
    app.dependency_overrides[get_database] = lambda: db
    mq = _mq(fails=True)
    p1, p2, p3 = _services(mq)
    with p1, p2, p3:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.delete("/v1/documents/doc-1", headers={"X-API-Key": "x"})

    assert response.status_code == 204
    mq.publish.assert_awaited_once()


def test_delete_topic_setting_defaults_and_env_name():
    field = Settings.model_fields["mq_topic_document_deleted"]
    assert field.default == TOPIC
    assert field.alias == "MQ_DELETE_TOPIC"


class TestPublishTimeout:
    async def test_stalled_publisher_times_out_and_counts_failure(self):
        import asyncio

        async def never(*_a, **_k):
            await asyncio.Event().wait()

        mq = AsyncMock()
        mq.publish = never
        before = _failures()
        p1, p2, p3 = _services(mq)
        with p1, p2, p3, patch.object(settings, "mq_publish_timeout_seconds", 0.05):
            outcome = await asyncio.wait_for(delete_document_everywhere(_db(), "doc-1", WS), 5)

        assert outcome.found is True
        assert outcome.event_published is False
        assert _failures() == before + 1
