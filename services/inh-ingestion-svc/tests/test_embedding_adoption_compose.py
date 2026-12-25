"""Live proof of bulk identity adoption (#408); needs only Weaviate.

Reproduces the reported failure on a real collection from before the guard,
adopts it, and shows the upload path then accepts it.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from inh_contracts.embedding.identity import (
    EmbeddingIdentityAdoptionRequiredError,
    decode_identity,
)
from inh_contracts.embedding.provider import EmbeddingIdentity
from weaviate.classes.config import Configure, DataType, Property
from weaviate.classes.tenants import Tenant

from src.services.embedding_adoption import adopt_collection
from src.services.reindex_from_postgres import reindex_document_from_postgres
from src.services.weaviate import get_user_tenant_name, get_workspace_collection_name
from src.temporal.activities.store import store_in_weaviate
from src.temporal.models import StoreDocumentInput

pytestmark = pytest.mark.compose

CURRENT = EmbeddingIdentity(model_id="BAAI/bge-small-en-v1.5", dimension=384)


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database needed: override the package-level autouse fixture."""
    yield


@pytest.fixture
def legacy(live_weaviate, monkeypatch):
    """Factory: a pre-guard workspace with the old, smaller schema and one
    tenant per given vector dimension."""
    monkeypatch.setattr("src.services.embedder.get_active_embedding_identity", lambda: CURRENT)
    names = []

    def create(*dimensions: int) -> str:
        workspace_id = f"adopt-{uuid.uuid4().hex[:8]}"
        name = get_workspace_collection_name(workspace_id)
        names.append(name)
        collection = live_weaviate.client.collections.create(
            name=name,
            properties=[Property(name="content", data_type=DataType.TEXT)],
            vectorizer_config=Configure.Vectorizer.none(),
            multi_tenancy_config=Configure.multi_tenancy(enabled=True),
        )
        for i, dimension in enumerate(dimensions):
            collection.tenants.create([Tenant(name=f"t{i}")])
            collection.with_tenant(f"t{i}").data.insert({"content": "x"}, vector=[0.1] * dimension)
        return workspace_id

    yield create
    for name in names:
        live_weaviate.client.collections.delete(name)


def _config(service, workspace_id):
    return service.client.collections.get(get_workspace_collection_name(workspace_id)).config.get()


async def test_adoption_makes_a_blocked_workspace_accept_uploads(live_weaviate, legacy) -> None:
    # A separate workspace: the failing upload path adds the missing properties
    # itself, which would hide whether adoption does.
    with pytest.raises(EmbeddingIdentityAdoptionRequiredError):
        await live_weaviate.ensure_workspace_collection(legacy(384))

    workspace_id = legacy(384, 384)
    name = get_workspace_collection_name(workspace_id)

    assert adopt_collection(live_weaviate, name, CURRENT, apply=False).status == "adoptable"
    assert decode_identity(_config(live_weaviate, workspace_id).description) is None

    assert adopt_collection(live_weaviate, name, CURRENT, apply=True).status == "adopted"
    config = _config(live_weaviate, workspace_id)
    assert decode_identity(config.description) == CURRENT
    assert {"document_id", "section_heading"} <= {p.name for p in config.properties}

    assert adopt_collection(live_weaviate, name, CURRENT, apply=True).status == "ok"
    assert await live_weaviate.ensure_workspace_collection(workspace_id) == name


def test_one_tenant_with_another_dimension_blocks_adoption(live_weaviate, legacy) -> None:
    workspace_id = legacy(384, 768)

    result = adopt_collection(
        live_weaviate, get_workspace_collection_name(workspace_id), CURRENT, apply=True
    )

    assert result.status == "refused"
    assert "[768] in tenant t1" in result.detail
    assert decode_identity(_config(live_weaviate, workspace_id).description) is None


@pytest.fixture
def damaged(live_weaviate, legacy):
    """An unadopted workspace where document "doc" still has one vector."""
    workspace_id = legacy()
    collection = live_weaviate.client.collections.get(get_workspace_collection_name(workspace_id))
    collection.config.add_property(Property(name="document_id", data_type=DataType.TEXT))
    tenant = get_user_tenant_name("user-1")
    collection.tenants.create([Tenant(name=tenant)])
    survivors = collection.with_tenant(tenant)
    survivors.data.insert({"content": "x", "document_id": "doc"}, vector=[0.1] * 384)
    return workspace_id, survivors


async def test_refused_reindex_keeps_the_surviving_vectors(live_weaviate, damaged) -> None:
    """The upgrade note sends operators here for partly damaged documents (#223)."""
    workspace_id, survivors = damaged
    database = AsyncMock()
    database.get_workspace_purge_status.return_value = None
    database.get_document_status.return_value = {"workspace_id": workspace_id, "user_id": "user-1"}
    database.get_document_chunks.side_effect = [[{"content": "x", "chunk_index": 0}], []]

    result = await reindex_document_from_postgres(
        database=database, weaviate=live_weaviate, document_id="doc"
    )

    assert result.skipped is True
    assert "nothing removed" in result.reason
    assert len(survivors.query.fetch_objects().objects) == 1


async def test_refused_ingest_keeps_the_old_vectors(live_weaviate, damaged, monkeypatch) -> None:
    workspace_id, survivors = damaged
    staging = MagicMock()
    staging.read_chunks.return_value = []
    shared = "src.temporal.shared_services"
    monkeypatch.setattr(f"{shared}.get_staging_service", lambda: staging)
    monkeypatch.setattr(f"{shared}.get_weaviate_service", lambda: live_weaviate)
    database = AsyncMock()
    database.get_workspace_purge_status.return_value = None
    monkeypatch.setattr(f"{shared}.get_db_service", lambda: database)
    document = StoreDocumentInput(
        document_id="doc",
        workspace_id=workspace_id,
        user_id="user-1",
        workflow_run_id="run-1",
        filename="f.txt",
        original_filename="f.txt",
        content_type="text/plain",
        size_bytes=1,
        storage_backend="local",
        storage_path="f.txt",
        text_length=1,
        processing_time_ms=1,
    )

    with pytest.raises(EmbeddingIdentityAdoptionRequiredError):
        await store_in_weaviate(document)

    assert len(survivors.query.fetch_objects().objects) == 1
