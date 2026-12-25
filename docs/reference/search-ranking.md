# Search ranking

## When nothing is relevant (#407)

Search always returns the closest chunks it has, even when none is about the
query. Read `quality_verdict` before citing results. REST `/v1/search` and the
MCP search tools return the same object:

```json
{"verdict": "insufficient_evidence", "reason_code": "no_relevant_results", "confidence": 0.75}
```

`no_relevant_results` means every returned chunk scored below a floor measured
for the embedding model and search mode in use. The results are still returned:
the floor changes only the verdict, never which results you get.

| Embedding model | Mode | Floor |
|---|---|---|
| `BAAI/bge-small-en-v1.5` (default) | `semantic` | `0.78` |
| any other model | any | none, no claim is made |
| any | `hybrid`, `keyword` | none, no claim is made |

`hybrid` scores are rescaled per query, so the best result scores high whether
or not it is relevant. `keyword` scores depend on the corpus.

How often each group of queries scored below the floor (semantic, 2026-12-24):

| Queries | Eval corpus (121 chunks) | This project's docs (965 chunks) |
|---|---|---|
| Answerable | 0 of 107 (lowest 0.789) | 0 of 40 (lowest 0.839) |
| Off topic | 34 of 46 | 18 of 30 |

So the verdict is a reliable "no", not a complete one: about a third of
off-topic queries still come back as `sufficient`. A question on a covered
subject whose specific fact is missing scores like an answerable one and is not
detected either.

To remove weak results as well, pass `min_score`. No result below it is
returned, also when REST retries a search that found too little. It is off by default because
it also removes relevant results (semantic, top 5, same model):

| `min_score` | Precision | recall@5 | Answerable queries left with no result |
|---|---|---|---|
| `0` (default) | 0.26 | 0.93 | 0 of 72 |
| `0.78` | 0.31 | 0.93 | 0 of 72 |
| `0.80` | 0.36 | 0.92 | 0 of 72 |
| `0.82` | 0.48 | 0.85 | 2 of 72 |
| `0.85` | 0.77 | 0.62 | 19 of 72 |

## Down-weight stale results (#161)

A short old policy often outranks the longer current one. Set
`STALE_RESULT_WEIGHT` on `inh-public-api-svc` to rank `is_stale` results lower:

```bash
STALE_RESULT_WEIGHT=0.5      # 1.0 (default) is off
FRESHNESS_MAX_AGE_DAYS=90    # when a result counts as stale
```

For each stale result, `score = lowest + weight × (score − lowest)`, where
`lowest` is the lowest score on the page. The page is then re-sorted. The same
results are returned, in a different order. It applies to REST and MCP, in every
search mode.

Measured on 2026-12-24 against a live stack, top 5, with 6 old and 6 current
policies added to the eval corpus and a random third of its other documents aged
past the window:

| Mode | Current policy first, off → `0.5` | MRR of the other 72 queries, off → `0.5` |
|---|---|---|
| semantic | 2 of 17 → 16 of 17 | 0.900 → 0.881 |
| hybrid | 2 of 17 → 16 of 17 | 0.936 → 0.932 |
| keyword | 2 of 17 → 6 of 17 | 0.873 → 0.866 |

Know the limits before turning it on:

- It costs some ranking quality, because an old document can still be the right
  answer. The more of your corpus is past the window, the higher the cost.
- It only knows when a chunk was ingested. Two versions uploaded on the same day
  are not told apart. Delete a superseded document instead.
- `0.5` was chosen on these same policy pairs. Measure on your own data.

## Usage-based reuse boost (#394)

Sections that keep reappearing in newer documents in a workspace rank somewhat higher for the same query. The boost is off by default and enabled per workspace.

### How it works

1. **Detect reuse at ingest** (`inh-ingestion-svc`, opt-in via `WORKSPACE_REUSE_DETECTION`)
   - Each new chunk ≥ `REUSE_MIN_CHUNK_CHARS` is compared with its `REUSE_TOP_K` nearest neighbours from **other** documents in the same workspace.
   - A candidate matches when cosine similarity ≥ `REUSE_SIMILARITY_THRESHOLD` (default `0.92`; sent to Weaviate as certainty `(1 + cos) / 2`) **and** text similarity ≥ `REUSE_TEXT_SIMILARITY_THRESHOLD` (default `0.7`; `0.0` disables the check).
   - A match increments the **older** chunk's `reuse_count` in Postgres (`document_chunks`) and Weaviate, and sets `last_reused_at`.
   - Idempotent: the dedupe key is (older chunk, reusing document, reusing chunk's content hash). Re-ingesting an unchanged document never double-counts.
   - A document never counts as reusing itself. Detection is best-effort and never fails ingestion.

2. **Boost at query time** (`inh-public-api-svc`, weight per workspace via `WORKSPACE_REUSE_BOOST`)
   - After fusion, for semantic, hybrid and keyword modes alike:
     `score × min(1.5, 1 + weight × log1p(reuse_count))`, then results are re-sorted.
   - `log1p` gives diminishing returns; the `1.5` cap stops reuse from burying a clearly more relevant result.
   - `weight = 0`, an unset workspace, or `reuse_count = 0` → the score is unchanged (identical ranking).
   - Each result exposes `reuse_count`.

### Enable for a workspace

```bash
# inh-ingestion-svc
WORKSPACE_REUSE_DETECTION=ws_abc
# inh-public-api-svc
WORKSPACE_REUSE_BOOST=ws_abc=0.1
```

Start with `0.1`. Measure with `inherent eval run` (see [Retrieval evals](retrieval-evals.md)) before and after changing the weight.

### Storage

- Migration `024_chunk_reuse.sql`: `document_chunks.reuse_count`, `document_chunks.last_reused_at`, and `chunk_reuse_events` (the dedupe ledger; rows cascade-delete with their chunk, so a workspace purge removes them).
- Weaviate: numeric `reuse_count` property, added to existing collections automatically.

See [Configuration](configuration.md) for every setting.
