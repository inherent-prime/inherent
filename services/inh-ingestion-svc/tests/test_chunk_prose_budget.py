"""Prose chunkers never emit a chunk over max_size (#227)."""

from __future__ import annotations

import pytest

from src.temporal.activities.chunk import _chunk_by_paragraphs, _chunk_by_sentences, _chunk_by_size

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


# --- header-block prose path and guards (#227, #198) ---

from src.temporal.activities.chunk import _chunk_prose  # noqa: E402


def test_header_near_budget_does_not_explode_into_tiny_chunks():
    header = "\n".join(f"K{i}: " + "v" * 90 for i in range(8))  # ~750 chars
    text = header + "\n\n" + "b" * 5000
    chunks = _chunk_prose(text, "d", 800, 0)
    assert len(chunks) < 50  # was ~5000
    assert all(len(c.content) <= 800 for c in chunks)


def test_header_only_document_yields_chunks():
    chunks = _chunk_prose("host: example.org\nport: 443", "d", 1000, 0)
    assert chunks and "example.org" in chunks[0].content


def test_header_still_reinjected_in_every_chunk_when_it_fits():
    text = "From: a@b.c\nSubject: hi\n\n" + "Sentence number one is here. " * 60
    chunks = _chunk_prose(text, "d", 200, 0)
    assert len(chunks) > 1
    assert all(c.content.startswith("From: a@b.c") for c in chunks)


@pytest.mark.parametrize("size", [0, -5])
def test_non_positive_size_raises(size):
    with pytest.raises(ValueError):
        _chunk_by_sentences("abc def", "d", size, 0)


def test_tokens_strategy_has_no_redundant_final_chunk():
    chunks = _chunk_by_size("a" * 300, "d", 300, 200)
    assert [(c.start_char, c.end_char) for c in chunks] == [(0, 300)]


def test_size_strategy_rejects_non_positive_size():
    with pytest.raises(ValueError):
        _chunk_by_size("abc", "d", 0, 0)
