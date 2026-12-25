"""The user_tags search filter (#449). Real Weaviate: test_compose_user_tags_search.py."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import ValidationError

from src.mcp_server import server as mcp_server
from src.models.search import SearchRequest
from src.services.database import _merge_chunk_provenance
from src.services.search import SearchService, _get_workspace_collection_name, build_search_request

CHUNK = {
    "document_id": "d1",
    "original_filename": "conv",
    "content": "policy",
    "chunk_index": 0,
    "user_tags": ["#it", "#q3 plan"],
    "_additional": {"id": "c1", "score": "1.0"},
}


def _service(*responses: dict) -> SearchService:
    service = SearchService(database=AsyncMock(), weaviate_url="http://weaviate")
    service._client = MagicMock(is_closed=False)
    service._client.post = AsyncMock(
        side_effect=[
            httpx.Response(200, json=r, request=httpx.Request("POST", "http://weaviate"))
            for r in responses
        ]
    )
    return service


def _found(*chunks: dict) -> dict:
    return {"data": {"Get": {_get_workspace_collection_name("x"): list(chunks)}}}


async def _search(service: SearchService, tags: list[str] | None):
    request = SearchRequest(query="policy", search_mode="keyword", user_tags=tags)
    return await service._search_weaviate("x", "u", request)


def _queries(service: SearchService) -> list[str]:
    return [str(c.kwargs["json"]["query"]) for c in service._client.post.await_args_list]


def test_filter_is_normalized_like_stored_tags_and_combined_with_other_filters():
    request = build_search_request(
        {
            "query": "q",
            "search_mode": "keyword",
            "user_tags": [" Q3 Plan ", "q3 plan", "IT"],
            "document_ids": ["d1"],
        }
    )
    assert request.user_tags == ["q3 plan", "it"]

    query = _service()._build_graphql("Workspace_x", "User_x", request, None)["query"]
    assert "operator: And" in query
    assert '"#q3 plan"' in query and '"#it"' in query


@pytest.mark.parametrize("tags", [["x" * 65], [" "], [str(i) for i in range(11)]])
def test_invalid_filter_is_rejected(tags):
    with pytest.raises(ValidationError):
        SearchRequest(query="q", user_tags=tags)


OLD_COLLECTION = {
    "errors": [{"message": 'Cannot query field "user_tags" on type "Workspace_x".'}],
}


async def test_old_collection_has_no_tagged_results_but_still_searches():
    service = _service(OLD_COLLECTION)
    assert await _search(service, ["it"]) == []

    untagged = {k: v for k, v in CHUNK.items() if k != "user_tags"}
    service = _service(OLD_COLLECTION, _found(untagged))
    [result] = await _search(service, None)
    assert result.user_tags is None
    first, second = _queries(service)
    assert "user_tags" in first and "user_tags" not in second


async def test_results_show_plain_tags_and_match_whole_tags_only():
    """A property Weaviate created itself would also match single words."""
    partial = {**CHUNK, "document_id": "d2", "user_tags": ["#it budget"]}
    service = _service(_found(CHUNK, partial))
    [result] = await _search(service, ["it"])
    assert result.document_id == "d1"
    assert result.user_tags == ["it", "q3 plan"]
    assert "#" not in result.model_dump_json(), "the prefix is internal to Weaviate"


async def test_mcp_search_takes_the_filter_and_shows_the_tags(monkeypatch):
    service = _service(_found(CHUNK))
    monkeypatch.setattr(mcp_server, "get_search_service", AsyncMock(return_value=service))
    monkeypatch.setattr(mcp_server, "_get_workspace_ids", AsyncMock(return_value=(["x"], None)))
    monkeypatch.setattr(mcp_server, "capture_enabled", lambda *_: False)
    arguments = {"query": "policy", "search_mode": "keyword", "user_tags": ["IT"]}

    result = await mcp_server._handle_search(MagicMock(user_id="u"), arguments)

    assert result.structured["results"][0]["user_tags"] == ["it", "q3 plan"]
    assert '"#it"' in _queries(service)[0]


async def test_mcp_search_reports_an_invalid_filter(monkeypatch):
    monkeypatch.setattr(mcp_server, "_get_workspace_ids", AsyncMock(return_value=(["x"], None)))
    arguments = {"query": "q", "user_tags": ["secret" * 11]}
    _, _, error, _ = await mcp_server._run_search(MagicMock(), arguments)
    assert "at most 64 characters" in error
    assert "secret" not in error


def test_chunk_metadata_does_not_show_when_tags_were_set():
    row = SimpleNamespace(metadata={"turn_id": "t1", "user_tags": ["it"], "user_tags_at": 5})
    assert _merge_chunk_provenance(row) == {"turn_id": "t1", "user_tags": ["it"]}
