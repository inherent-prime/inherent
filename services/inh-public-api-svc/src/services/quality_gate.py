"""Adaptive retrieval quality gate (#43).

After a search returns, this module judges whether the retrieved evidence is
good enough to answer with, using only signals already present on the results
(result count and top relevance score). The verdict lets the API decide whether
to attempt a single, bounded fallback retry (see ``api/v1/search.py``).

This module is intentionally PURE and OFFLINE-testable: ``evaluate`` takes the
already-fetched results plus the request and returns a ``QualityVerdict`` with
no I/O (it reads which embedding model is configured, nothing else). Thresholds are module constants so they are easy to reason about and to
tune from one place.
"""

from __future__ import annotations

from src.models.search import QualityVerdict, SearchRequest, SearchResult

# --- Gate thresholds -------------------------------------------------------
#
# TOP_SCORE_THRESHOLD: scores are normalised to ~[0, 1] (see SearchService score
# provenance). A best result below this is treated as weak/low-confidence.
#
# MIN_SUFFICIENT_RESULTS: with fewer than this many results we consider the
# evidence base too thin to answer confidently (but >0, so it is "insufficient
# evidence" rather than "no results").
TOP_SCORE_THRESHOLD = 0.5
MIN_SUFFICIENT_RESULTS = 2

# Best vector similarity below which nothing in the results is about the query
# (#407). Raw similarities are only comparable within one embedding model and
# one search mode, so a floor exists only where it was measured; every other
# combination gets no relevance claim.
#
# bge-small-en-v1.5, semantic: measured on two corpora (121 and 965 chunks, see
# docs/reference/search-ranking.md). None of 147 answerable queries scored below
# 0.78 (lowest 0.789); 52 of 76 off-topic queries did. The floor is set to
# miss some off-topic queries rather than to reject a relevant result.
#
# No floor is possible for hybrid (scores are rescaled per query, so the best
# result scores high whatever it is) or keyword (BM25 depends on the corpus).
RELEVANCE_FLOORS: dict[tuple[str, str], float] = {
    ("BAAI/bge-small-en-v1.5", "semantic"): 0.78,
}


def _nothing_relevant(results: list[SearchResult], request: SearchRequest) -> bool:
    """True when a measured floor applies and every result is below it."""
    # The raw similarity, not ``score``: ranking boosts change ``score``.
    similarities = [r.vector_similarity for r in results if r.vector_similarity is not None]
    if len(similarities) < len(results):
        return False
    from src.services.embedder import get_active_embedding_identity

    floor = RELEVANCE_FLOORS.get((get_active_embedding_identity().model_id, request.search_mode))
    return floor is not None and max(similarities) < floor


def _top_score(results: list[SearchResult]) -> float:
    """Return the best (max) relevance across results, or 0.0 when empty.

    Ignores the stale down-weight (#161): old evidence is not weak evidence, and
    a "low confidence" verdict would replace the results with a keyword retry.

    Results are not assumed to be pre-sorted, so we take the max defensively.
    """
    if not results:
        return 0.0
    return max((r.relevance_score for r in results), default=0.0)


def evaluate(results: list[SearchResult], request: SearchRequest) -> QualityVerdict:
    """The verdict reported to callers (#43, #407).

    ``insufficient_evidence`` / "no_relevant_results" when every result is below
    the relevance floor measured for this embedding model and search mode,
    otherwise ``evaluate_scores``.
    """
    verdict = evaluate_scores(results)
    if results and _nothing_relevant(results, request):
        return QualityVerdict(
            verdict="insufficient_evidence",
            reason_code="no_relevant_results",
            confidence=verdict.confidence,
        )
    return verdict


def evaluate_scores(results: list[SearchResult]) -> QualityVerdict:
    """Judge result count and top score only (#43).

    The fallback retry is decided on this, so the relevance floor changes what is
    reported but never which results are returned (#407).

    Decision order (first match wins):
    1. 0 results                       → insufficient_evidence / "no_results"
    2. top score < TOP_SCORE_THRESHOLD → low_confidence / "top_score_below_threshold"
    3. fewer than MIN_SUFFICIENT_RESULTS results
                                       → insufficient_evidence / "low_result_count"
    4. otherwise                       → sufficient / "ok"

    ``confidence`` is a coarse proxy: the top score clamped to [0, 1] (0.0 when
    there are no results).

    Pure and offline: no network or DB access.
    """
    top = _top_score(results)
    confidence = max(0.0, min(1.0, top))

    if not results:
        return QualityVerdict(
            verdict="insufficient_evidence",
            reason_code="no_results",
            confidence=0.0,
        )

    if top < TOP_SCORE_THRESHOLD:
        return QualityVerdict(
            verdict="low_confidence",
            reason_code="top_score_below_threshold",
            confidence=confidence,
        )

    if len(results) < MIN_SUFFICIENT_RESULTS:
        return QualityVerdict(
            verdict="insufficient_evidence",
            reason_code="low_result_count",
            confidence=confidence,
        )

    return QualityVerdict(
        verdict="sufficient",
        reason_code="ok",
        confidence=confidence,
    )
