"""Offline retrieval-quality checks (#33/#35).

Validates the golden corpus is well-formed and that the metric harness wires up
correctly against canned rankings. No live stack required — these run in the
default ``-m 'not compose'`` suite. The full end-to-end ranking regression lives
in ``test_compose_retrieval_regression.py`` (compose-marked).
"""

from __future__ import annotations

import pytest

from src.services.ranking_metrics import mrr, ndcg_at_k, recall_at_k

pytestmark = pytest.mark.retrieval_eval

# Known query categories (Oracle-style archetypes, #37 corpus expansion).
# "abstention" is exempt from the "must have a relevant doc" rule in
# test_corpus_covers_multiple_queries below -- it deliberately has none.
# "multi_doc_crowding" (#146): a query with 2+ genuinely relevant documents
# where one has many more chunks than the other, so a naive score-sorted
# top-k can crowd the shorter document out entirely -- the scenario per-
# document diversification (enable_diversification, on by default since
# 2026-08-06) exists to fix. See rate-limiting-deep-dive.txt (5 chunks) vs
# rate-limit-quick-reference.txt (1 chunk), query q14.
KNOWN_CATEGORIES = {
    "general",
    "exact_id",
    "stale_version",
    "paraphrase",
    "abstention",
    "multi_doc_crowding",
    "tabular",
    "email",
    "slides",
}


def test_corpus_is_well_formed(golden_corpus):
    """Every judgment references a real fixture, with sane fields."""
    judgments = golden_corpus["judgments"]
    sample_dir = golden_corpus["sample_dir"]
    assert judgments, "golden corpus is empty"

    for j in judgments:
        assert j.get("query_id"), f"missing query_id: {j}"
        assert isinstance(j.get("query"), str) and j["query"].strip(), f"bad query: {j}"
        doc = j.get("document_id")
        assert doc, f"missing document_id: {j}"
        assert (sample_dir / doc).exists(), f"qrel references missing fixture: {doc}"
        assert isinstance(j.get("chunk_index"), int) and j["chunk_index"] >= 0
        assert 0 <= int(j["relevance"]) <= 3, f"relevance out of range: {j}"
        category = j.get("category", "general")
        assert category in KNOWN_CATEGORIES, f"unknown category: {j}"


def test_corpus_covers_multiple_queries(golden_corpus):
    """The corpus must exercise several distinct queries with relevant docs.

    Exempts ``abstention`` queries: they exist precisely to have zero relevant
    documents (there is nothing in the corpus that answers them), so requiring
    a positive judgment there would contradict the category's purpose.
    """
    queries = golden_corpus["queries"]
    relevant = golden_corpus["relevant"]
    category = golden_corpus["category"]
    assert len(queries) >= 4, "expected at least 4 distinct queries"
    for qid in queries:
        if category.get(qid) == "abstention":
            assert not relevant.get(qid), f"abstention query {qid} unexpectedly has relevant docs"
            continue
        assert relevant.get(qid), f"query {qid} has no relevant documents"


def test_corpus_covers_oracle_style_categories(golden_corpus):
    """The corpus exercises at least one query per production-RAG archetype (#37).

    Pins the expansion so a future edit can't silently drop a category back to
    just generic doc-lookup queries.
    """
    category = golden_corpus["category"]
    represented = set(category.values())
    required = {
        "exact_id",
        "stale_version",
        "paraphrase",
        "abstention",
        "tabular",
        "email",
        "slides",
    }
    missing = required - represented
    assert not missing, f"golden corpus is missing query categories: {missing}"


def test_format_queries_name_the_answer_text(golden_corpus):
    """Tabular/email/slides queries must say which text answers them (#199).

    Each of these documents has its own topic, so finding the right document is
    easy. Without the answer text, a chunking change that returns the wrong rows
    of the right spreadsheet would not move any gated metric.
    """
    for qid, category in golden_corpus["category"].items():
        if category in {"tabular", "email", "slides"}:
            assert golden_corpus["answer"].get(qid), f"{qid} has no answer text"
        if category == "abstention":
            assert qid not in golden_corpus["answer"], f"{qid} cannot have an answer"


def test_answer_text_is_not_in_the_query(golden_corpus):
    """Text the query already names is found in chunks that do not answer it (#199).

    "what is the status of expense EXP-2057" needs the status, not the id.
    """
    for qid, texts in golden_corpus["answer"].items():
        query = golden_corpus["queries"][qid].lower()
        for text in texts:
            assert text.lower() not in query, f"{qid} answer {text!r} only repeats the query"


def test_off_topic_queries_are_abstention_queries(golden_corpus):
    assert golden_corpus["off_topic"], "corpus has no off-topic queries"
    for qid in golden_corpus["off_topic"]:
        assert golden_corpus["category"][qid] == "abstention"


def test_metric_harness_perfect_ranking(golden_corpus):
    """A ranking that puts the relevant docs first scores perfectly."""
    relevance = golden_corpus["relevance"]
    relevant = golden_corpus["relevant"]
    qid = next(iter(golden_corpus["queries"]))

    # Ideal ranking = relevant docs ordered by descending grade.
    ideal = sorted(relevance[qid], key=lambda d: relevance[qid][d], reverse=True)
    assert recall_at_k(ideal, relevant[qid], k=5) == pytest.approx(1.0)
    assert mrr(ideal, relevant[qid]) == pytest.approx(1.0)
    assert ndcg_at_k(ideal, relevance[qid], k=5) == pytest.approx(1.0)


def test_metric_harness_empty_ranking_scores_zero(golden_corpus):
    """No results → zero recall/MRR/nDCG (and never raises)."""
    relevance = golden_corpus["relevance"]
    relevant = golden_corpus["relevant"]
    qid = next(iter(golden_corpus["queries"]))
    assert recall_at_k([], relevant[qid], k=5) == 0.0
    assert mrr([], relevant[qid]) == 0.0
    assert ndcg_at_k([], relevance[qid], k=5) == 0.0
