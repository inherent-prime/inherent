"""Opt-in down-weighting of stale results (#161, STALE_RESULT_WEIGHT)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from src.config import settings
from src.config.settings import Settings
from src.models.citation import Citation
from src.models.search import SearchRequest, SearchResult
from src.services.quality_gate import evaluate
from src.services.search import SearchService


def _result(chunk_id: str, score: float, stale: bool = False) -> SearchResult:
    return SearchResult(
        chunk_id=chunk_id,
        document_id=chunk_id,
        document_name=f"{chunk_id}.txt",
        content="x",
        score=score,
        is_stale=stale,
        citation=Citation(
            chunk_id=chunk_id,
            document_id=chunk_id,
            document_name=f"{chunk_id}.txt",
            content="x",
            score=score,
        ),
    )


async def _search(results: list[SearchResult], weight: float, monkeypatch) -> list[SearchResult]:
    monkeypatch.setattr(settings, "stale_result_weight", weight)
    service = SearchService(database=AsyncMock(), weaviate_url="http://weaviate.test")
    with patch.object(service, "_search_weaviate", AsyncMock(return_value=results)):
        return (await service.search("ws1", "u1", SearchRequest(query="q"))).results


# An old short policy outranking the current one, as measured on bge-small.
PAGE = [
    ("old-policy", 0.92, True),
    ("current-policy", 0.88, False),
    ("other", 0.80, False),
]


def test_off_by_default() -> None:
    assert Settings().stale_result_weight == 1.0  # type: ignore[call-arg]


async def test_off_leaves_the_page_untouched(monkeypatch) -> None:
    page = [_result(*row) for row in PAGE]
    assert await _search(page, 1.0, monkeypatch) == page


async def test_current_document_moves_above_the_stale_one(monkeypatch) -> None:
    results = await _search([_result(*row) for row in PAGE], 0.5, monkeypatch)
    # Nothing is dropped, and the stale document still beats the unrelated one.
    assert [r.chunk_id for r in results] == ["current-policy", "old-policy", "other"]
    stale = results[1]
    assert stale.score == pytest.approx(0.86)  # 0.80 + 0.5 * (0.92 - 0.80)
    assert stale.is_stale is True
    assert stale.citation.score == stale.score
    # Fresh results keep their score.
    assert [results[0].score, results[2].score] == [0.88, 0.80]


async def test_page_with_nothing_stale_keeps_its_order(monkeypatch) -> None:
    # Diversification can return a page that is not sorted by score.
    page = [_result("a", 0.9), _result("b", 0.7), _result("a2", 0.8)]
    assert await _search(page, 0.5, monkeypatch) == page


async def test_quality_verdict_ignores_the_down_weight(monkeypatch) -> None:
    """Otherwise an old answer reads as low confidence and gets replaced."""
    results = await _search([_result("old", 0.9, True), _result("other", 0.1)], 0.3, monkeypatch)
    assert max(r.score for r in results) < 0.5
    assert evaluate(results, SearchRequest(query="q")).reason_code == "ok"


async def test_internal_score_is_not_returned_to_callers(monkeypatch) -> None:
    results = await _search([_result(*row) for row in PAGE], 0.5, monkeypatch)
    assert "unweighted_score" not in results[1].model_dump()
