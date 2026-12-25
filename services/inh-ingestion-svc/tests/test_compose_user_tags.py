"""Live proof that user tags are stored and replaced in a real Weaviate (#449).

Needs only Weaviate. Defaults match docker-compose.yml's host ports; point
TEST_WEAVIATE_* at any other instance.
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import weaviate
from weaviate.classes.config import Configure, Tokenization
from weaviate.classes.init import Auth

from src.config.settings import Settings
from src.models.document import DocumentChunk
from src.services.weaviate import (
    WeaviateService,
    get_user_tenant_name,
    get_workspace_collection_name,
)
from src.temporal.activities.conversation_run import update_turn_tags
from src.temporal.models import TurnTags, UpdateTurnTagsInput

pytestmark = [pytest.mark.compose, pytest.mark.asyncio]

USER, DOC = "user-1", "conv-1"
VECTOR = [1.0, 0.0, 0.0]


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No PostgreSQL here."""
    yield


@pytest.fixture
def user_tags_weaviate(monkeypatch):
    async def embed(texts, **_):
        return [VECTOR for _ in texts]

    monkeypatch.setattr("src.services.embedder.embed_texts_with_progress", embed)
    monkeypatch.setattr(
        "src.config.settings.get_settings", lambda: SimpleNamespace(redaction_patterns_extra=[])
    )
    host = os.getenv("TEST_WEAVIATE_HOST", "127.0.0.1")
    service = WeaviateService(Settings.model_construct())
    service.client = weaviate.connect_to_custom(
        http_host=host,
        http_port=int(os.getenv("TEST_WEAVIATE_HTTP_PORT", "18080")),
        http_secure=False,
        grpc_host=host,
        grpc_port=int(os.getenv("TEST_WEAVIATE_GRPC_PORT", "50051")),
        grpc_secure=False,
        auth_credentials=Auth.api_key(os.getenv("TEST_WEAVIATE_API_KEY", "local-dev-weaviate-key")),
    )
    service.workspace_id = f"user-tags-{uuid.uuid4().hex[:8]}"
    service.collection_name = get_workspace_collection_name(service.workspace_id)
    yield service
    service.client.collections.delete(service.collection_name)
    service.client.close()


def _create_collection_from_before_449(service) -> None:
    service.client.collections.create(
        service.collection_name,
        properties=[p for p in service._get_chunk_properties() if p.name != "user_tags"],
        vectorizer_config=Configure.Vectorizer.none(),
        multi_tenancy_config=Configure.multi_tenancy(enabled=True),
    )


async def _store(service, tags: list[str] | None) -> None:
    metadata = {"turn_id": "t1", "role": "user", "turn_index": 0, "turn_ts": "2026-12-24T10:00:00Z"}
    if tags is not None:
        metadata["user_tags"] = tags
    chunk = DocumentChunk(
        document_id=DOC,
        content="rate limit policy",
        chunk_index=0,
        start_char=0,
        end_char=17,
        metadata=metadata,
    )
    stored = await service.store_chunks_with_tenant(
        chunks=[chunk],
        document_id=DOC,
        workspace_id=service.workspace_id,
        user_id=USER,
        original_filename="conv",
        content_type="application/x-conversation",
    )
    assert stored == 1


def _read(service):
    tenant = service.client.collections.get(service.collection_name).with_tenant(
        get_user_tenant_name(USER)
    )
    return tenant.query.fetch_object_by_id(
        service.chunk_object_uuid(service.workspace_id, USER, DOC, 0), include_vector=True
    )


def _assert_exact_match_property(service) -> None:
    config = service.client.collections.get(service.collection_name).config.get()
    [prop] = [p for p in config.properties if p.name == "user_tags"]
    assert prop.tokenization == Tokenization.FIELD


async def _retag(service, monkeypatch, tags: list[str], chunk_indexes: list[int]) -> None:
    db = SimpleNamespace(set_turn_tags=AsyncMock(return_value=chunk_indexes))
    monkeypatch.setattr("src.temporal.shared_services.get_db_service", lambda: db)
    monkeypatch.setattr("src.temporal.shared_services.get_weaviate_service", lambda: service)
    await update_turn_tags(
        UpdateTurnTagsInput(
            document_id=DOC,
            workspace_id=service.workspace_id,
            user_id=USER,
            turns=[TurnTags(turn_id="t1", user_tags=tags)],
        )
    )


@pytest.mark.parametrize("old_collection", [True, False])
async def test_first_write_adds_the_property_and_stores_the_tags(
    user_tags_weaviate, old_collection
) -> None:
    service = user_tags_weaviate
    if old_collection:
        _create_collection_from_before_449(service)

    await _store(service, ["it", "q3 plan"])

    _assert_exact_match_property(service)
    assert _read(service).properties["user_tags"] == ["#it", "#q3 plan"]


async def test_retag_on_an_old_collection_keeps_text_and_vector(
    user_tags_weaviate, monkeypatch
) -> None:
    service = user_tags_weaviate
    await _store(service, None)
    # Same object in a collection that never had the property, and a worker
    # that has not written to it since the upgrade.
    before = _read(service)
    service.client.collections.delete(service.collection_name)
    service._collection_cache.clear()
    service._tenant_cache.clear()
    _create_collection_from_before_449(service)
    collection = service.client.collections.get(service.collection_name)
    collection.tenants.create([get_user_tenant_name(USER)])
    old = {k: v for k, v in before.properties.items() if v is not None and k != "user_tags"}
    collection.with_tenant(get_user_tenant_name(USER)).data.insert(
        properties=old, uuid=before.uuid, vector=before.vector["default"]
    )

    await _retag(service, monkeypatch, ["Billing", "AKIAIOSFODNN7EXAMPLE"], [0])

    _assert_exact_match_property(service)
    after = _read(service)
    assert after.properties["user_tags"] == ["#billing"]
    assert after.properties["content"] == "rate limit policy"
    assert after.vector == before.vector

    await _retag(service, monkeypatch, [], [0])
    assert not _read(service).properties["user_tags"]


async def test_retag_of_a_deleted_turn_creates_nothing(user_tags_weaviate, monkeypatch) -> None:
    await _retag(user_tags_weaviate, monkeypatch, ["billing"], [])

    assert not user_tags_weaviate.client.collections.exists(user_tags_weaviate.collection_name)
