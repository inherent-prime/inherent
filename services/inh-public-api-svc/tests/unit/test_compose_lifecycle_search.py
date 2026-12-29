"""Pin the search requests used by the Compose lifecycle probes."""

import json

import httpx
import pytest

from tests.integration.test_compose_lifecycle import _await_searchable


@pytest.mark.parametrize(
    ("scoped", "expected_filter"),
    [(False, {}), (True, {"document_ids": ["probe-document"]})],
)
def test_lifecycle_search_scope(scoped: bool, expected_filter: dict[str, list[str]]) -> None:
    """Only deletion probes should restrict the search to the uploaded document."""

    def respond(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"query": "probe", "limit": 20, **expected_filter}
        hits = [{"document_id": "probe-document", "chunk_id": str(i)} for i in range(2)]
        return httpx.Response(200, json={"results": hits})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        _await_searchable(
            client, "probe-document", "probe", "test", min_chunks=2, scope_to_document=scoped
        )
