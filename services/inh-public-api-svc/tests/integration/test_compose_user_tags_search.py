"""Live proof of the user_tags search filter (#449) against a real Weaviate.

Needs only Weaviate. Defaults match docker-compose.yml's host port; point
TEST_WEAVIATE_* at any other instance.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
from inh_contracts.conversation import USER_TAG_INDEX_PREFIX

from src.models.search import SearchRequest
from src.services.search import (
    SearchService,
    _get_user_tenant_name,
    _get_workspace_collection_name,
)

pytestmark = [pytest.mark.compose, pytest.mark.asyncio]

USER = "user-1"
MODES = ["keyword", "semantic", "hybrid"]
_TEXT = (
    "document_id original_filename content content_hash source_uri source_url "
    "content_type content_risk section_heading chunking_strategy"
).split()


@pytest.fixture
async def service():
    host = os.getenv("TEST_WEAVIATE_HOST", "127.0.0.1")
    url = f"http://{host}:{os.getenv('TEST_WEAVIATE_HTTP_PORT', '18080')}"
    key = os.getenv("TEST_WEAVIATE_API_KEY", "local-dev-weaviate-key")
    service = SearchService(database=AsyncMock(), weaviate_url=url)
    service._client = httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {key}"}, timeout=60
    )
    yield service
    await service.close()


@pytest.fixture
async def create_workspace(service):
    """Factory: a workspace collection, with or without the user_tags property."""
    names = []

    async def create(*, user_tags: bool) -> str:
        workspace_id = f"user-tags-{uuid.uuid4().hex[:8]}"
        name = _get_workspace_collection_name(workspace_id)
        properties = [{"name": n, "dataType": ["text"]} for n in _TEXT]
        properties += [
            {"name": n, "dataType": [t]}
            for n, t in {
                "content_risk_reasons": "text[]",
                "tags": "text[]",
                "chunk_index": "int",
                "start_char": "int",
                "end_char": "int",
                "reuse_count": "int",
                "ingested_at": "date",
            }.items()
        ]
        if user_tags:
            properties.append(
                {"name": "user_tags", "dataType": ["text[]"], "tokenization": "field"}
            )
        schema = {
            "class": name,
            "vectorizer": "none",
            "properties": properties,
            "multiTenancyConfig": {"enabled": True},
        }
        (await service._client.post("/v1/schema", json=schema)).raise_for_status()
        names.append(name)
        return workspace_id

    yield create
    for name in names:
        await service._client.delete(f"/v1/schema/{name}")


async def _store(service, workspace_id, document_id, tags=None, user=USER) -> None:
    name, tenant = _get_workspace_collection_name(workspace_id), _get_user_tenant_name(user)
    await service._client.post(f"/v1/schema/{name}/tenants", json=[{"name": tenant}])
    properties = {
        "document_id": document_id,
        "original_filename": document_id,
        "content": "rate limit policy",
        "chunk_index": 0,
    }
    if tags is not None:
        properties["user_tags"] = [USER_TAG_INDEX_PREFIX + tag for tag in tags]
    body = {"class": name, "tenant": tenant, "properties": properties, "vector": [1.0, 0.0, 0.0]}
    (await service._client.post("/v1/objects", json=body)).raise_for_status()


async def _search(service, workspace_id, tags=None, mode="keyword", user=USER) -> dict:
    request = SearchRequest(query="policy", search_mode=mode, user_tags=tags)
    response = await service.search(workspace_id, user, request, query_vector=[1.0, 0.0, 0.0])
    assert all("user_tags" not in r.metadata for r in response.results)
    return {r.document_id: r.user_tags for r in response.results}


@pytest.mark.parametrize("mode", MODES)
async def test_filter_matches_whole_tags_only(service, create_workspace, mode) -> None:
    workspace_id = await create_workspace(user_tags=True)
    await _store(service, workspace_id, "a", ["release plan", "the"])
    await _store(service, workspace_id, "b", ["release-plan", "plan"])
    await _store(service, workspace_id, "untagged")

    assert await _search(service, workspace_id, ["Release Plan"], mode) == {
        "a": ["release plan", "the"]
    }
    # Weaviate refuses to filter by a bare stopword.
    assert set(await _search(service, workspace_id, ["the"], mode)) == {"a"}
    assert set(await _search(service, workspace_id, ["the", "plan"], mode)) == {"a", "b"}
    assert await _search(service, workspace_id, ["release"], mode) == {}
    assert await _search(service, workspace_id, None, mode) == {
        "a": ["release plan", "the"],
        "b": ["release-plan", "plan"],
        "untagged": None,
    }


@pytest.mark.parametrize("mode", MODES)
async def test_collection_without_the_property_still_searches(
    service, create_workspace, mode
) -> None:
    """An existing workspace that nothing was written to since the upgrade."""
    workspace_id = await create_workspace(user_tags=False)
    await _store(service, workspace_id, "old")

    assert await _search(service, workspace_id, None, mode) == {"old": None}
    assert await _search(service, workspace_id, ["plan"], mode) == {}


async def test_filter_stays_inside_the_tenant_and_the_workspace(service, create_workspace) -> None:
    workspace_id, other = [await create_workspace(user_tags=True) for _ in range(2)]
    await _store(service, workspace_id, "mine", ["plan"])
    await _store(service, workspace_id, "other-user", ["plan"], user="user-2")
    await _store(service, other, "other-workspace", ["plan"])

    assert set(await _search(service, workspace_id, ["plan"])) == {"mine"}


async def test_a_wrongly_tokenized_property_does_not_leak_partial_matches(
    service, create_workspace
) -> None:
    """Weaviate creates an unknown property itself, matching single words."""
    workspace_id = await create_workspace(user_tags=False)
    await _store(service, workspace_id, "a", ["release plan"])

    assert await _search(service, workspace_id, ["plan"]) == {}
    assert set(await _search(service, workspace_id, ["release plan"])) == {"a"}
