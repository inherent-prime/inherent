"""chunking_strategy is selected/surfaced (#196); total_tokens is estimated (#410)."""

from __future__ import annotations

import pytest

from src.api.v1.search import _compute_total_tokens
from src.models.search import SearchResult
from tests.unit.test_search_section_heading import (  # noqa: F401  (reuse helper + autouse stub)
    _run_search,
    stub_embed_query,
)


@pytest.mark.asyncio
async def test_chunking_strategy_selected_and_in_metadata():
    results, gql = await _run_search(
        {
            "document_id": "d1",
            "content": "x",
            "chunking_strategy": "sections",
            "_additional": {"id": "c1", "score": "0.9"},
        }
    )
    assert "chunking_strategy" in gql
    assert results[0].metadata["chunking_strategy"] == "sections"


@pytest.mark.asyncio
async def test_chunking_strategy_missing_on_legacy_chunk_is_null_safe():
    results, _ = await _run_search(
        {"document_id": "d1", "content": "x", "_additional": {"id": "c1", "score": "0.9"}}
    )
    assert results[0].metadata.get("chunking_strategy") is None


def test_total_tokens_estimated_when_metadata_lacks_token_count():
    r = SearchResult(
        chunk_id="c1", document_id="d1", document_name="a", content="hello world " * 10, score=0.5
    )
    assert _compute_total_tokens([r]) > 0
    assert _compute_total_tokens([]) == 0
