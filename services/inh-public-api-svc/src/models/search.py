"""Search-related models."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Literal

from inh_contracts.conversation import clean_user_tags, user_tag_key
from pydantic import BaseModel, Field, field_validator

if TYPE_CHECKING:
    from src.models.citation import Citation

ScoreSource = Literal["bm25", "vector", "hybrid"]


class ContextChunk(BaseModel):
    """A neighbouring chunk supplied as context for a search result."""

    chunk_id: str
    chunk_index: int
    content: str
    token_count: int = 0


class SearchRequest(BaseModel):
    """Request model for semantic search."""

    query: str = Field(..., min_length=1, max_length=1000, description="Search query")
    limit: int = Field(default=10, ge=1, le=100, description="Maximum results to return")
    min_score: float = Field(default=0.0, ge=0.0, le=1.0, description="Minimum similarity score")
    document_ids: list[str] | None = Field(
        default=None, description="Filter to specific document IDs"
    )

    # Vertical pack tag filters (inherent#390 item 5): field -> one value or
    # a list of values (any-of). Combinable with document_ids (both apply,
    # ANDed). Only valid for a workspace bound to a vertical pack -- the
    # search service validates field names against that pack's tag schema
    # and returns a 400 for an unknown field or for a workspace with no pack
    # bound at all (see SearchService._resolve_tag_filters).
    filters: dict[str, str | list[str]] | None = Field(
        default=None,
        description=(
            "Vertical pack tag filters: {field: value} or {field: [values]} "
            "(any-of). Requires the workspace to be bound to a vertical pack."
        ),
    )

    # Tags callers put on conversation turns (#449). Works on any workspace,
    # unlike the pack `filters` above.
    user_tags: list[str] | None = Field(
        default=None,
        description="Only return conversation turns and memories that have at least one of "
        "these tags (whole tag, case-insensitive). An empty list means no filter",
    )

    @field_validator("user_tags")
    @classmethod
    def _clean_user_tags(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else [user_tag_key(t) for t in clean_user_tags(value)]

    # Context window (PM-S019)
    include_context: bool = Field(
        default=False,
        description="If true, each result includes surrounding chunks in context_before/after",
    )
    context_window: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Number of chunks before AND after each match (ignored when include_context=false)",
    )

    # Search mode (PM-S018)
    #
    # These are the STANDARD, production retrieval modes (semantic / hybrid /
    # keyword). Advanced retrieval methods (cross-encoder rerank, GraphRAG-style
    # graph index, hierarchical index) are NOT modes here: they are EXPERIMENTAL,
    # OFF BY DEFAULT, and gated by the enable_reranker / enable_graphrag_index /
    # enable_hierarchy_index settings flags + the eval-gate policy (#47; see
    # docs/advanced-indexes.md). Do NOT add them to this Literal until a method
    # is implemented and clears the eval gate.
    search_mode: Literal["semantic", "hybrid", "keyword"] = Field(
        default="semantic",
        description="Retrieval strategy: semantic (nearText), hybrid (BM25+vector), or keyword (BM25)",
    )
    # alpha (inherent#391 follow-up): default is None, not a fixed float, so
    # SearchService can tell "caller didn't set this" apart from "caller
    # explicitly asked for 0.7" -- only the former falls back to a per-
    # workspace configured default (WORKSPACE_HYBRID_ALPHA); an explicit
    # request value always wins. See SearchService.search's alpha
    # resolution and DEFAULT_HYBRID_ALPHA for the global fallback (0.7,
    # unchanged from before this existed).
    alpha: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Hybrid fusion weight (1.0=vector-heavy, 0.0=keyword-heavy); ignored unless "
        "search_mode=hybrid. Omit to use the workspace's configured default (falls back to 0.7).",
    )


class SearchResult(BaseModel):
    """A single search result.

    Score provenance (#45)
    ----------------------
    ``score`` is the normalised relevance value used for ranking. The optional
    provenance fields explain *where* that score came from so clients can build
    a measurable retrieval baseline:

    - ``score_source``      — which signal produced ``score``:
                              ``"bm25"`` (keyword), ``"vector"`` (semantic), or
                              ``"hybrid"`` (Weaviate fusion).
    - ``bm25_score``        — raw BM25 score when available (keyword/hybrid).
    - ``vector_similarity`` — raw vector similarity (certainty, or the
                              distance→similarity conversion) for semantic mode.
    - ``alpha``             — the hybrid fusion weight echoed back for hybrid mode.

    All provenance fields are optional and backward-compatible: existing clients
    that ignore them are unaffected.
    """

    chunk_id: str
    document_id: str
    document_name: str
    content: str
    score: float
    metadata: dict | None = None
    context_before: list[ContextChunk] | None = None
    context_after: list[ContextChunk] | None = None

    # Score provenance (#45) — optional, backward-compatible.
    score_source: ScoreSource | None = None
    bm25_score: float | None = None
    vector_similarity: float | None = None
    alpha: float | None = None

    # Chunk provenance (#41) — optional, backward-compatible. Promoted from the
    # chunk's metadata passthrough so returned evidence is auditable:
    #   content_hash — sha256 hex digest of the chunk's content
    #   source_uri   — where the chunk's source bytes live
    content_hash: str | None = None
    source_uri: str | None = None

    # Source link (inherent#391) — optional, backward-compatible. The URL of
    # the ORIGINAL file in whatever system uploaded it (e.g. a Drive
    # webViewLink), supplied by the connector at upload time. Distinct from
    # source_uri above, which is THIS engine's own stored copy. None for
    # every upload with no connector-supplied link (the vast majority).
    source_url: str | None = None

    # Freshness (#42) — optional, backward-compatible. Promoted from the chunk
    # so callers can age returned evidence:
    #   ingested_at — when the chunk was (re)ingested (None if unknown)
    #   is_stale    — True when ingested_at < now - freshness_max_age_days.
    # Stale-evidence policy: stale results are NOT dropped; they are returned
    # with is_stale=True so the caller decides how to treat aged sources (and
    # can hit POST /v1/documents/{id}/refresh to re-ingest).
    ingested_at: datetime | None = None
    is_stale: bool = False
    # ``score`` before STALE_RESULT_WEIGHT lowered it (#161), None when it did
    # not. Internal: keeps the quality gate and the multi-workspace cut judging
    # relevance instead of age.
    unweighted_score: float | None = Field(default=None, exclude=True)

    @property
    def relevance_score(self) -> float:
        """The score without the stale down-weight."""
        return self.score if self.unweighted_score is None else self.unweighted_score

    # RAG-poisoning / prompt-injection risk (#44) — optional, backward-compatible.
    # Promoted from the chunk so callers can see (and down-weight) evidence that
    # was tagged at ingest time. This is a NON-BLOCKING signal: risky chunks are
    # still returned, only flagged.
    #   content_risk         — "none" | "low" | "medium" | "high" (None if unknown)
    #   content_risk_reasons — matched heuristic reason codes (None if unknown)
    content_risk: str | None = None
    content_risk_reasons: list[str] | None = None

    # Vertical pack tags (inherent#390 item 4/5) — optional, backward-
    # compatible. Parsed from Weaviate's "field=value" TEXT_ARRAY property
    # into {field: value}; None for every chunk with no pack tags (the vast
    # majority, unchanged).
    tags: dict[str, str] | None = None

    # Tags the caller put on a conversation turn or memory (#449), in the
    # lowercase form they are stored in. None for a chunk without any.
    user_tags: list[str] | None = None

    # Usage-based ranking boost (inherent#394) — optional, backward-
    # compatible. How many times this chunk's content has been detected as
    # reused (near-duplicated) in a newer document in this same workspace
    # (see inh-ingestion-svc's reuse_detection.py). 0 for every chunk never
    # detected as reused (the vast majority, unchanged). ``score`` above is
    # ALREADY boosted by this value when the workspace has a
    # ``WORKSPACE_REUSE_BOOST`` weight configured (see
    # ``SearchService._apply_reuse_boost``) -- this field is exposed purely
    # for transparency/debugging, the same way ``bm25_score``/
    # ``vector_similarity`` expose the OTHER signals that produced ``score``.
    reuse_count: int = 0

    # Claim-level citation (#39) — optional, backward-compatible. Built from this
    # result's own fields (chunk_id + spans + score + provenance + freshness) so
    # the evidence is citable without a second lookup.
    citation: "Citation | None" = None


class QualityVerdict(BaseModel):
    """Adaptive retrieval quality gate verdict (#43).

    Computed from existing retrieval signals (result count, top score) after a
    search, so the API can decide whether the evidence is good enough or whether
    to attempt a single bounded fallback.

    - ``verdict``     — overall judgement:
        * ``"sufficient"``           — evidence looks good enough to answer.
        * ``"insufficient_evidence"`` — too little/no evidence to answer well.
        * ``"low_confidence"``       — there is evidence but it ranks weakly.
    - ``reason_code`` — machine-readable reason (e.g. ``"no_results"``,
                        ``"no_relevant_results"`` (results were returned but none
                        is about the query, #407),
                        ``"top_score_below_threshold"``, ``"low_result_count"``,
                        ``"ok"``).
    - ``confidence``  — coarse [0, 1] confidence proxy derived from the top score.
    """

    verdict: Literal["sufficient", "insufficient_evidence", "low_confidence"]
    reason_code: str
    confidence: float = Field(ge=0.0, le=1.0)


class SearchResponse(BaseModel):
    """Response model for search endpoint."""

    results: list[SearchResult]
    query: str
    total_results: int
    processing_time_ms: float
    search_mode: Literal["semantic", "hybrid", "keyword"]
    total_tokens: int = 0

    # Adaptive retrieval quality gate (#43) — optional, backward-compatible.
    #   quality_verdict   — the gate's judgement on the (possibly post-fallback)
    #                       results; None when not evaluated.
    #   performed_fallback — True when exactly one bounded fallback retry ran.
    #   fallback_strategy  — which fallback ran (e.g. "keyword_retry",
    #                        "broadened_query"); None when no fallback ran.
    quality_verdict: QualityVerdict | None = None
    performed_fallback: bool = False
    fallback_strategy: str | None = None

    # Evals v1 — optional, backward-compatible. The capture event id for this
    # search; the handle for POST /v1/evals/feedback and the join key for
    # external (answer-level) eval stacks. None when capture is disabled or
    # the search was multi-workspace.
    event_id: str | None = None


# Resolve the forward reference to Citation (#39). Imported here (not at module
# top) to avoid a circular import: citation.py imports ScoreSource from this
# module. The rebuild lets ``SearchResult.citation`` validate the real type.
from src.models.citation import Citation  # noqa: E402

SearchResult.model_rebuild()
