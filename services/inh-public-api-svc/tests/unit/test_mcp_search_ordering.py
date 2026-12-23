"""Multi-workspace search must be deterministic (#28).

Results were sorted by score only, over a workspace list derived from a set
(nondeterministic order), so equal-scored results at the top-k cutoff could
order differently between identical requests. REST and MCP now merge through
the same ``merge_page`` with a (-score, chunk_id, document_id) order.
"""

from __future__ import annotations

from src.models.search import SearchResult
from src.services.search import merge_page


def _pair(ws, score, chunk_id, unweighted=None):
    result = SearchResult(
        chunk_id=chunk_id,
        document_id="d",
        document_name="d.txt",
        content="x",
        score=score,
        unweighted_score=unweighted,
    )
    return (ws, result)


def _merge(pairs, limit=10):
    return [p[1].chunk_id for p in merge_page(pairs, limit, result_of=lambda p: p[1])]


def test_orders_by_score_descending():
    assert _merge([_pair("w", 0.1, "c0"), _pair("w", 0.9, "c1")]) == ["c1", "c0"]


def test_ties_broken_deterministically_by_chunk_id():
    a = _pair("ws-a", 0.5, "c2")
    b = _pair("ws-b", 0.5, "c1")
    assert _merge([a, b]) == ["c1", "c2"]
    # Independent of input order.
    assert _merge([b, a]) == ["c1", "c2"]


def test_stale_down_weight_never_pushes_a_result_off_the_page():
    """The page is cut on relevance; only the order inside it uses age (#161)."""
    stale = _pair("ws-a", 0.6, "stale", unweighted=0.9)
    pairs = [stale, _pair("ws-b", 0.8, "fresh"), _pair("ws-b", 0.7, "weaker")]
    assert _merge(pairs, limit=2) == ["fresh", "stale"]
