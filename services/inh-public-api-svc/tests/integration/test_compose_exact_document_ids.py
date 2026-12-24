"""Live proof that document ids and tags match exactly (#223), against a real Weaviate.

Needs only Weaviate. Defaults match docker-compose.yml's host port; point
TEST_WEAVIATE_* at any other instance.
"""

from __future__ import annotations

import os
import uuid
from collections import Counter
from unittest.mock import AsyncMock

import httpx
import pytest

from src.models.search import SearchRequest
from src.services import search as search_module
from src.services.index_consistency import _count_vectors
from src.services.search import (
    SearchService,
    _get_user_tenant_name,
    _get_workspace_collection_name,
)

pytestmark = [pytest.mark.compose, pytest.mark.asyncio]

USER = "user-1"
DOC = "conv-ws-chat"
# Every id here contains all the words of DOC, so the word filter matches it.
SIMILAR = {"conv-ws-chat-2": 40, "CONV-ws-chat": 2, "chat-ws-conv": 2}

_TEXT = (
    "document_id original_filename content content_hash source_uri source_url "
    "content_type content_risk section_heading chunking_strategy"
).split()


@pytest.fixture
async def service():
    host = os.getenv("TEST_WEAVIATE_HOST", "127.0.0.1")
    port = os.getenv("TEST_WEAVIATE_HTTP_PORT", "18080")
    service = SearchService(database=AsyncMock(), weaviate_url=f"http://{host}:{port}")
    key = os.getenv("TEST_WEAVIATE_API_KEY", "local-dev-weaviate-key")
    service._client = httpx.AsyncClient(
        base_url=f"http://{host}:{port}", headers={"Authorization": f"Bearer {key}"}, timeout=60
    )
    yield service
    await service.close()


@pytest.fixture(params=["word", "field"], ids=["before #223", "new"])
async def workspace(request, service):
    """A workspace collection with the old (word) or new (field) id index."""
    workspace_id = f"exact-ids-{uuid.uuid4().hex[:8]}"
    name = _get_workspace_collection_name(workspace_id)
    properties = [{"name": n, "dataType": ["text"]} for n in _TEXT]
    properties[0]["tokenization"] = request.param
    properties += [
        {"name": "content_risk_reasons", "dataType": ["text[]"]},
        {"name": "tags", "dataType": ["text[]"], "tokenization": request.param},
    ]
    properties += [
        {"name": n, "dataType": ["int"]}
        for n in ("chunk_index", "start_char", "end_char", "reuse_count")
    ]
    properties.append({"name": "ingested_at", "dataType": ["date"]})
    schema = {
        "class": name,
        "vectorizer": "none",
        "properties": properties,
        "multiTenancyConfig": {"enabled": True},
    }
    (await service._client.post("/v1/schema", json=schema)).raise_for_status()
    tenant = [{"name": _get_user_tenant_name(USER)}]
    (await service._client.post(f"/v1/schema/{name}/tenants", json=tenant)).raise_for_status()
    yield workspace_id
    await service._client.delete(f"/v1/schema/{name}")


async def _store(service, workspace_id, document_id, count, content="rate limit policy", tags=()):
    objects = [
        {
            "class": _get_workspace_collection_name(workspace_id),
            "tenant": _get_user_tenant_name(USER),
            "id": str(uuid.uuid4()),
            "properties": {
                "document_id": document_id,
                "chunk_index": i,
                "content": content,
                "original_filename": "f.txt",
                "tags": list(tags),
            },
            "vector": [1.0, i / 1000, 0.0],
        }
        for i in range(count)
    ]
    response = await service._client.post("/v1/batch/objects", json={"objects": objects})
    response.raise_for_status()
    assert all(o["result"].get("status") == "SUCCESS" for o in response.json())


async def _counts(service, workspace_id) -> Counter:
    name = _get_workspace_collection_name(workspace_id)
    query = f'{{ Get {{ {name}(tenant: "{_get_user_tenant_name(USER)}", limit: 1000)'
    query += " { document_id } } }"
    data = (await service._client.post("/v1/graphql", json={"query": query})).json()
    return Counter(r["document_id"] for r in data["data"]["Get"][name])


async def test_delete_touches_only_the_exact_document(service, workspace, monkeypatch):
    monkeypatch.setattr(search_module, "_ID_PAGE_SIZE", 2)  # force several pages
    for document_id, count in {DOC: 5, **SIMILAR}.items():
        await _store(service, workspace, document_id, count)

    assert await _count_vectors(service, workspace_id=workspace, user_id=USER, document_id=DOC) == 5
    assert await service.delete_document_vectors(workspace, USER, DOC) == 5
    assert await _counts(service, workspace) == Counter(SIMILAR)
    assert await _count_vectors(service, workspace_id=workspace, user_id=USER, document_id=DOC) == 0
    assert await service.delete_document_vectors(workspace, USER, DOC) == 0


async def test_delete_spans_full_sized_pages(service, workspace):
    """More objects than one real page, so the largest request body is exercised."""
    for start in range(0, 6000, 1000):
        await _store(service, workspace, DOC, 1000, content=f"part {start}")
    await _store(service, workspace, "conv-ws-chat-2", 3)

    assert await service.delete_document_vectors(workspace, USER, DOC) == 6000
    assert await _counts(service, workspace) == Counter({"conv-ws-chat-2": 3})


async def test_missing_tenant_is_already_clean_but_an_inactive_one_is_not(service, workspace):
    assert await service.delete_document_vectors(workspace, "never-uploaded", DOC) == 0
    never = {"workspace_id": workspace, "user_id": "never-uploaded", "document_id": DOC}
    assert await _count_vectors(service, **never) == 0

    await _store(service, workspace, DOC, 1)
    name = _get_workspace_collection_name(workspace)
    tenant = [{"name": _get_user_tenant_name(USER), "activityStatus": "COLD"}]
    (await service._client.put(f"/v1/schema/{name}/tenants", json=tenant)).raise_for_status()
    with pytest.raises(RuntimeError, match="not active"):
        await service.delete_document_vectors(workspace, USER, DOC)


async def test_never_ingested_workspace_is_already_clean(service, workspace):
    assert await service.delete_document_vectors("never-ingested", USER, DOC) == 0


@pytest.mark.parametrize("mode", ["keyword", "semantic", "hybrid"])
async def test_document_ids_search_finds_the_document_behind_similar_ids(service, workspace, mode):
    for document_id, count in SIMILAR.items():
        await _store(service, workspace, document_id, count)
    # Ranks last in every mode: longer text, and the vector furthest away.
    await _store(service, workspace, DOC, 1, content="policy " + "filler " * 200)
    request = SearchRequest(
        query="policy", limit=1, document_ids=[DOC], search_mode=mode, alpha=0.7
    )

    results = await service._search_weaviate(
        workspace, USER, request, None if mode == "keyword" else [1.0, 0.5, 0.0]
    )

    assert [r.document_id for r in results] == [DOC]


PRICING = "section_type=pricing"
LOOKALIKE = "pricing_note=section type"  # all the words of PRICING


@pytest.mark.parametrize("mode", ["keyword", "semantic", "hybrid"])
async def test_tag_filter_matches_whole_values(service, workspace, mode):
    # 200 better-ranked look-alikes would fill any single page.
    for i in range(4):
        await _store(service, workspace, f"look-{i}", 50, tags=[LOOKALIKE])
    far = "policy " + "filler " * 200
    await _store(service, workspace, "price-a", 2, content=far, tags=[PRICING, "product=Core"])
    await _store(service, workspace, "price-b", 2, content=far, tags=[PRICING])
    vector = None if mode == "keyword" else [1.0, 0.5, 0.0]

    async def search(**kwargs):
        request = SearchRequest(
            **{"query": "policy", "limit": 2, "search_mode": mode, "alpha": 0.7, **kwargs}
        )
        return await service._search_weaviate(workspace, USER, request, vector)

    pricing = {"section_type": "pricing"}
    # Diversification (on by default) still spreads the page over documents.
    assert {r.document_id for r in await search(filters=pricing)} == {"price-a", "price-b"}
    # Every declared filter applies, with document_ids and min_score on top.
    only_a = await search(filters=pricing | {"product": "Core"})
    assert {r.document_id for r in only_a} == {"price-a"}
    only_b = await search(filters=pricing, document_ids=["price-b", "look-0"])
    assert {r.document_id for r in only_b} == {"price-b"}
    if mode == "semantic":  # the only mode with a score known in advance
        assert len(await search(filters=pricing, min_score=0.5)) == 2
        assert await search(filters=pricing, min_score=1.0) == []
    assert await search(filters={"section_type": "legal"}) == []
