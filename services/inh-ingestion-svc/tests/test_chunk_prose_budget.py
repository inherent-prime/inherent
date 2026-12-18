"""Prose chunkers never emit a chunk over max_size (#227)."""

from __future__ import annotations

import pytest

from src.temporal.activities.chunk import _chunk_by_paragraphs, _chunk_by_sentences

MAX = 100

CASES = {
    "giant_sentence": "word " * 200,  # one 1000-char "sentence", no terminator
    "no_whitespace_blob": "x" * 950,
    "bullets": "\n".join(f"- item number {i} with some text" for i in range(60)),
    "mixed": "Short one. " + "y" * 450 + ". Another short. " + "a b " * 100,
    "many_short": "Hello there. " * 80,
}


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("strategy", ["sentences", "paragraphs"])
def test_no_chunk_exceeds_max_size(name, strategy):
    text = CASES[name]
    if strategy == "sentences":
        chunks = _chunk_by_sentences(text, "d", MAX, 20)
    else:
        chunks = _chunk_by_paragraphs(text, "d", MAX)
    assert chunks
    assert all(len(c.content) <= MAX for c in chunks), [len(c.content) for c in chunks]


def test_paragraph_joiner_counts_toward_budget():
    text = "\n\n".join(["p" * 49] * 4)  # 49+2+49 = 100 fits, three do not
    assert all(len(c.content) <= MAX for c in _chunk_by_paragraphs(text, "d", MAX))


def test_blob_is_hard_split_without_losing_content():
    chunks = _chunk_by_sentences("x" * 950, "d", MAX, 0)
    assert "".join(c.content for c in chunks).count("x") == 950


def test_whitespace_split_keeps_words_whole():
    chunks = _chunk_by_sentences("alpha beta gamma " * 30, "d", MAX, 0)
    for c in chunks:
        assert all(w in {"alpha", "beta", "gamma"} for w in c.content.split())
