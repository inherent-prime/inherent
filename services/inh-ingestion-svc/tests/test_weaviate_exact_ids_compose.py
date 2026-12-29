"""Live proof of exact identifier matching (#223) against a real Weaviate.

Needs only Weaviate; see the ``live_weaviate`` fixture in conftest.py.
"""

from __future__ import annotations

import uuid
from collections import Counter

import pytest
from weaviate.classes.config import Configure
from weaviate.classes.query import Filter

from src.services import weaviate as weaviate_module
from src.services.weaviate import (
    get_user_tenant_name,
    get_workspace_collection_name,
)

pytestmark = pytest.mark.compose

USER = "user-1"
DOC = "conv-ws-chat"
# Every id here contains all the words of DOC, so the word filter matches it.
SIMILAR = {"conv-ws-chat-2": 3, "CONV-ws-chat": 2, "chat-ws-conv": 2}


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database needed: override the package-level autouse fixture."""
    yield


@pytest.fixture
def service(live_weaviate):
    return live_weaviate


@pytest.fixture(params=["before #223", "new"])
async def workspace(request, service):
    """A workspace holding DOC and look-alikes, with the old or the new schema."""
    workspace_id = f"exact-ids-{uuid.uuid4().hex[:8]}"
    name = get_workspace_collection_name(workspace_id)
    if request.param == "new":
        await service.ensure_workspace_collection(workspace_id)
    else:
        properties = service._get_chunk_properties()
        for prop in properties:
            prop.tokenization = None
        service.client.collections.create(
            name=name,
            properties=properties,
            vectorizer_config=Configure.Vectorizer.none(),
            multi_tenancy_config=Configure.multi_tenancy(enabled=True),
        )
    await service.ensure_user_tenant(workspace_id, USER)
    yield workspace_id
    service.client.collections.delete(name)


def _tenant(service, workspace_id):
    collection = service.client.collections.get(get_workspace_collection_name(workspace_id))
    return collection.with_tenant(get_user_tenant_name(USER))


def _store(service, workspace_id, document_id, count):
    tenant = _tenant(service, workspace_id)
    with tenant.batch.dynamic() as batch:
        for i in range(count):
            batch.add_object(
                {"document_id": document_id, "chunk_index": i, "content": "rate limit policy"},
                uuid=service.chunk_object_uuid(workspace_id, USER, document_id, i),
                vector=[1.0, i / 1000, 0.0],
            )
    assert not tenant.batch.failed_objects


def _counts(service, workspace_id) -> Counter:
    return Counter(o.properties["document_id"] for o in _tenant(service, workspace_id).iterator())


async def test_delete_and_lookup_touch_only_the_exact_document(
    service, workspace, monkeypatch
) -> None:
    monkeypatch.setattr(weaviate_module, "_ID_PAGE_SIZE", 2)  # force several pages
    for document_id, count in {DOC: 5, **SIMILAR}.items():
        _store(service, workspace, document_id, count)

    chunks = await service.get_all_chunks_for_document(DOC, workspace, USER)
    assert [c["chunk_index"] for c in chunks] == [0, 1, 2, 3, 4]

    assert await service.delete_document_chunks_graceful(workspace, DOC, USER) == (True, 5)
    assert _counts(service, workspace) == Counter(SIMILAR)
    assert await service.delete_document_chunks_graceful(workspace, DOC, USER) == (True, 0)


async def test_missing_tenant_has_nothing_to_delete(service, workspace) -> None:
    result = await service.delete_document_chunks_graceful(workspace, DOC, "never-uploaded")
    assert result == (True, 0)


async def test_missing_collection_has_nothing_to_delete(service) -> None:
    """The first upload into a workspace deletes before it stores."""
    workspace_id = f"never-created-{uuid.uuid4().hex[:8]}"
    assert await service.delete_document_chunks_with_tenant(DOC, workspace_id, USER) == 0


async def test_delete_removes_more_than_one_weaviate_batch(service, workspace) -> None:
    """Weaviate deletes at most 10000 objects per call; the old code stopped there."""
    _store(service, workspace, DOC, 10_500)
    _store(service, workspace, "conv-ws-chat-2", 3)

    assert await service.delete_document_chunks_with_tenant(DOC, workspace, USER) == 10_500
    assert _counts(service, workspace) == Counter({"conv-ws-chat-2": 3})


async def test_reuse_lookup_sees_a_document_with_similar_id(service, workspace) -> None:
    _store(service, workspace, DOC, 2)
    _store(service, workspace, "conv-ws-chat-2", 1)

    found = await service.find_similar_chunks(
        workspace_id=workspace,
        user_id=USER,
        chunk_uuid=service.chunk_object_uuid(workspace, USER, DOC, 0),
        exclude_document_id=DOC,
        certainty_threshold=0.9,
        top_k=5,
    )
    assert [c["document_id"] for c in found] == ["conv-ws-chat-2"]


async def test_new_schema_filters_exactly_and_still_searches_content(
    service, workspace, request
) -> None:
    for document_id, count in {DOC: 1, **SIMILAR}.items():
        _store(service, workspace, document_id, count)
    matched = _tenant(service, workspace).query.fetch_objects(
        filters=Filter.by_property("document_id").equal(DOC)
    )
    # 8 is the bug that the client-side check covers.
    expected = {"new": 1, "before #223": 8}[request.node.callspec.params["workspace"]]
    assert len(matched.objects) == expected

    assert len(await service.search_chunks_with_tenant("policy", workspace, USER)) == 8
