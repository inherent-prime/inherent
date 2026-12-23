"""Multi-workspace search must be deterministic (#28).

Results were sorted by score only, over a workspace list derived from a set
(nondeterministic order), so equal-scored results at the top-k cutoff could
order differently between identical requests. REST and MCP now merge through
the same ``merge_page`` with a (-score, chunk_id, document_id) order.
"""

from __future__ import annotations

from src.config import settings
from src.models.search import SearchResult
from src.services.search import merge_page


def _pair(ws, score, chunk_id, unweighted=None, stale=False):
    result = SearchResult(
        chunk_id=chunk_id,
        document_id="d",
        document_name="d.txt",
        content="x",
        score=score,
        unweighted_score=unweighted,
        is_stale=stale,
    )
    return (ws, result)


def _merge(pairs, limit=10):
    return [p[1].chunk_id for p in merge_page(pairs, limit)]


def test_orders_by_score_descending():
    assert _merge([_pair("w", 0.1, "c0"), _pair("w", 0.9, "c1")]) == ["c1", "c0"]


def test_ties_broken_deterministically_by_chunk_id():
    a = _pair("ws-a", 0.5, "c2")
    b = _pair("ws-b", 0.5, "c1")
    assert _merge([a, b]) == ["c1", "c2"]
    # Independent of input order.
    assert _merge([b, a]) == ["c1", "c2"]


def test_stale_down_weight_never_pushes_a_result_off_the_page(monkeypatch):
    """The page is cut on relevance; only the order inside it uses age (#161)."""
    monkeypatch.setattr(settings, "stale_result_weight", 0.0)
    stale = _pair("ws-a", 0.6, "stale", unweighted=0.9, stale=True)
    pairs = [stale, _pair("ws-b", 0.8, "fresh"), _pair("ws-b", 0.7, "weaker")]
    assert _merge(pairs, limit=2) == ["fresh", "stale"]


def test_stale_down_weight_uses_the_lowest_score_of_the_returned_page(monkeypatch):
    """A result cut by the merge must not lower the stale result's score (#161)."""
    monkeypatch.setattr(settings, "stale_result_weight", 0.5)
    pairs = [
        # As workspace A returned them: 0.60 + 0.5 * (0.92 - 0.60) = 0.76.
        _pair("ws-a", 0.76, "stale", unweighted=0.92, stale=True),
        _pair("ws-a", 0.60, "cut"),
        _pair("ws-b", 0.87, "b1"),
        _pair("ws-b", 0.84, "b2"),
    ]
    page = merge_page(pairs, 3)
    # 0.84 + 0.5 * (0.92 - 0.84) = 0.88
    assert [(ws, r.chunk_id, r.score) for ws, r in page] == [
        ("ws-a", "stale", 0.88),
        ("ws-b", "b1", 0.87),
        ("ws-b", "b2", 0.84),
    ]
