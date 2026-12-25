"""Tests for the adaptive retrieval quality gate + bounded fallback (#43).

The gate (``services/quality_gate.py``) is pure/offline. The fallback wiring
(``api/v1/search.py:_apply_quality_gate_and_fallback``) is tested with a fake
retrieve callable so we can assert it fires exactly once and never loops.
"""

from __future__ import annotations

import pytest
from inh_contracts.embedding import EmbeddingIdentity

from src.api.v1.search import _apply_quality_gate_and_fallback, _build_fallback_request
from src.models.search import QualityVerdict, SearchRequest, SearchResponse, SearchResult
from src.services.quality_gate import (
    MIN_SUFFICIENT_RESULTS,
    TOP_SCORE_THRESHOLD,
    evaluate,
)


def _result(score: float, chunk_id: str = "c") -> SearchResult:
    return SearchResult(
        chunk_id=chunk_id,
        document_id="d",
        document_name="d.txt",
        content="x",
        score=score,
    )


# --- evaluate() verdict scenarios -----------------------------------------


def test_empty_results_is_insufficient_no_results():
    verdict = evaluate([], SearchRequest(query="q"))
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.reason_code == "no_results"
    assert verdict.confidence == 0.0


def test_low_top_score_is_low_confidence():
    # Several results but all weak.
    results = [_result(0.3, "a"), _result(0.2, "b"), _result(0.1, "c")]
    verdict = evaluate(results, SearchRequest(query="q"))
    assert verdict.verdict == "low_confidence"
    assert verdict.reason_code == "top_score_below_threshold"
    assert verdict.confidence == pytest.approx(0.3)


def test_low_result_count_is_insufficient():
    # Strong top score but too few results.
    assert MIN_SUFFICIENT_RESULTS >= 2
    results = [_result(0.9, "a")]
    verdict = evaluate(results, SearchRequest(query="q"))
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.reason_code == "low_result_count"


def test_strong_and_enough_is_sufficient():
    results = [_result(0.9, "a"), _result(0.8, "b"), _result(0.7, "c")]
    verdict = evaluate(results, SearchRequest(query="q"))
    assert verdict.verdict == "sufficient"
    assert verdict.reason_code == "ok"
    assert verdict.confidence == pytest.approx(0.9)


def test_threshold_boundary_is_sufficient():
    # Exactly at the threshold counts as not-below (>=).
    results = [_result(TOP_SCORE_THRESHOLD, "a"), _result(TOP_SCORE_THRESHOLD, "b")]
    verdict = evaluate(results, SearchRequest(query="q"))
    assert verdict.verdict == "sufficient"


# --- _build_fallback_request ----------------------------------------------


def test_low_confidence_builds_keyword_retry():
    req = SearchRequest(query="q", search_mode="semantic")
    verdict = QualityVerdict(
        verdict="low_confidence", reason_code="top_score_below_threshold", confidence=0.2
    )
    fb = _build_fallback_request(req, verdict)
    assert fb is not None
    assert fb.search_mode == "keyword"


def test_low_confidence_in_keyword_has_no_fallback():
    req = SearchRequest(query="q", search_mode="keyword")
    verdict = QualityVerdict(
        verdict="low_confidence", reason_code="top_score_below_threshold", confidence=0.2
    )
    assert _build_fallback_request(req, verdict) is None


def test_insufficient_evidence_broadens_query():
    req = SearchRequest(query="q", search_mode="semantic", min_score=0.4, limit=10)
    verdict = QualityVerdict(
        verdict="insufficient_evidence", reason_code="low_result_count", confidence=0.6
    )
    fb = _build_fallback_request(req, verdict)
    assert fb is not None
    assert fb.limit == 20
    # The caller asked for this floor: a retry must not return what it excludes.
    assert fb.min_score == 0.4


def test_nothing_left_to_broaden_at_the_maximum_limit():
    req = SearchRequest(query="q", min_score=0.4, limit=100)
    verdict = QualityVerdict(
        verdict="insufficient_evidence", reason_code="low_result_count", confidence=0.6
    )
    assert _build_fallback_request(req, verdict) is None


# --- _apply_quality_gate_and_fallback: fallback fires once, no loop --------


@pytest.mark.asyncio
async def test_low_confidence_triggers_exactly_one_keyword_retry():
    request = SearchRequest(query="q", search_mode="semantic")
    # Initial response is weak (low confidence).
    response = SearchResponse(
        results=[_result(0.3, "a"), _result(0.2, "b")],
        query="q",
        total_results=2,
        processing_time_ms=5.0,
        search_mode="semantic",
    )

    calls: list[SearchRequest] = []

    async def fake_retrieve(req: SearchRequest):
        calls.append(req)
        # The retry returns strong results so the FINAL verdict is sufficient.
        return [_result(0.9, "a"), _result(0.8, "b")], 7.0

    await _apply_quality_gate_and_fallback(response, request, fake_retrieve)

    # Exactly ONE fallback retrieve, and it was a keyword retry.
    assert len(calls) == 1
    assert calls[0].search_mode == "keyword"
    assert response.performed_fallback is True
    assert response.fallback_strategy == "keyword_retry"
    assert response.quality_verdict is not None
    assert response.quality_verdict.verdict == "sufficient"
    assert response.processing_time_ms == pytest.approx(12.0)


@pytest.mark.asyncio
async def test_fallback_does_not_loop_even_when_retry_still_weak():
    """A still-weak retry must NOT trigger another fallback."""
    request = SearchRequest(query="q", search_mode="semantic")
    response = SearchResponse(
        results=[_result(0.3, "a"), _result(0.2, "b")],
        query="q",
        total_results=2,
        processing_time_ms=5.0,
        search_mode="semantic",
    )

    calls: list[SearchRequest] = []

    async def fake_retrieve(req: SearchRequest):
        calls.append(req)
        # Retry is ALSO weak — must not recurse.
        return [_result(0.1, "a"), _result(0.1, "b")], 3.0

    await _apply_quality_gate_and_fallback(response, request, fake_retrieve)

    assert len(calls) == 1  # single bounded retry, no loop
    assert response.performed_fallback is True
    # Final verdict reflects the still-weak retry, but no second fallback ran.
    assert response.quality_verdict is not None
    assert response.quality_verdict.verdict == "low_confidence"


@pytest.mark.asyncio
async def test_sufficient_does_not_fallback():
    request = SearchRequest(query="q", search_mode="semantic")
    response = SearchResponse(
        results=[_result(0.9, "a"), _result(0.8, "b")],
        query="q",
        total_results=2,
        processing_time_ms=5.0,
        search_mode="semantic",
    )

    async def fake_retrieve(req: SearchRequest):  # pragma: no cover - must not run
        raise AssertionError("fallback should not run for sufficient results")

    await _apply_quality_gate_and_fallback(response, request, fake_retrieve)

    assert response.performed_fallback is False
    assert response.fallback_strategy is None
    assert response.quality_verdict is not None
    assert response.quality_verdict.verdict == "sufficient"


@pytest.mark.asyncio
async def test_fallback_failure_is_swallowed():
    request = SearchRequest(query="q", search_mode="semantic")
    response = SearchResponse(
        results=[_result(0.3, "a")],
        query="q",
        total_results=1,
        processing_time_ms=5.0,
        search_mode="semantic",
    )

    async def fake_retrieve(req: SearchRequest):
        raise RuntimeError("weaviate down")

    # Must not raise; original results preserved, fallback not marked performed.
    await _apply_quality_gate_and_fallback(response, request, fake_retrieve)
    assert response.performed_fallback is False
    assert response.total_results == 1


# --- relevance floor (#407) ------------------------------------------------


def _semantic(similarity: float, chunk_id: str = "c", score: float | None = None) -> SearchResult:
    result = _result(similarity if score is None else score, chunk_id)
    return result.model_copy(update={"vector_similarity": similarity, "score_source": "vector"})


@pytest.fixture
def embedding_model(monkeypatch):
    """Pretend the service embeds with the given model."""

    def _use(model_id: str) -> None:
        monkeypatch.setattr(
            "src.services.embedder.get_active_embedding_identity",
            lambda: EmbeddingIdentity(model_id=model_id, dimension=384),
        )

    _use("BAAI/bge-small-en-v1.5")
    return _use


def test_all_results_below_the_floor_is_no_relevant_results(embedding_model):
    # What an unrelated query really scores: high in absolute terms.
    verdict = evaluate([_semantic(0.77, "a"), _semantic(0.75, "b")], SearchRequest(query="q"))
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.reason_code == "no_relevant_results"


def test_one_result_at_the_floor_is_enough(embedding_model):
    verdict = evaluate([_semantic(0.78, "a"), _semantic(0.7, "b")], SearchRequest(query="q"))
    assert verdict.reason_code == "ok"


def test_floor_uses_raw_similarity_not_the_boosted_score(embedding_model):
    results = [_semantic(0.75, "a", score=0.99), _semantic(0.74, "b", score=0.9)]
    assert evaluate(results, SearchRequest(query="q")).reason_code == "no_relevant_results"


def test_no_relevance_claim_for_an_unmeasured_model(embedding_model):
    embedding_model("some/other-model")
    verdict = evaluate([_semantic(0.6, "a"), _semantic(0.55, "b")], SearchRequest(query="q"))
    assert verdict.reason_code == "ok"


@pytest.mark.parametrize("mode", ["hybrid", "keyword"])
def test_no_relevance_claim_for_hybrid_or_keyword(embedding_model, mode):
    # Even if a raw similarity is present, the floor was not measured there.
    request = SearchRequest(query="q", search_mode=mode)
    assert evaluate([_semantic(0.7, "a"), _semantic(0.6, "b")], request).reason_code == "ok"


async def test_no_relevant_results_keeps_the_results_and_runs_no_fallback(embedding_model):
    results = [_semantic(0.77, "a"), _semantic(0.75, "b")]
    response = SearchResponse(
        results=results,
        query="q",
        total_results=2,
        processing_time_ms=1.0,
        search_mode="semantic",
    )

    calls = []

    async def retrieve(req):
        calls.append(req)  # raising here would be swallowed as a failed fallback
        return [], 0.0

    await _apply_quality_gate_and_fallback(response, SearchRequest(query="q"), retrieve)
    assert calls == []
    assert response.results == results
    assert response.performed_fallback is False
    assert response.quality_verdict.reason_code == "no_relevant_results"


@pytest.mark.asyncio
async def test_the_floor_does_not_cancel_the_retry_for_too_few_results(embedding_model):
    """Below the floor the results must be the same as without a floor (#407)."""
    response = SearchResponse(
        results=[_semantic(0.77, "a")],
        query="q",
        total_results=1,
        processing_time_ms=1.0,
        search_mode="semantic",
    )
    wider = [_semantic(0.77, "a"), _semantic(0.75, "b")]
    calls = []

    async def retrieve(req):
        calls.append(req)
        return wider, 1.0

    await _apply_quality_gate_and_fallback(response, SearchRequest(query="q", limit=1), retrieve)
    assert [c.limit for c in calls] == [2]
    assert response.results == wider
    assert response.quality_verdict.reason_code == "no_relevant_results"
