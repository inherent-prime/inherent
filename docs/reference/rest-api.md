# REST API reference

Base URL: `http://localhost:18000` on the local compose stack. All
application routes live under `/v1`. Swagger UI (`/docs`) and ReDoc
(`/redoc`) are exposed in development mode only.

Runnable curl examples for every endpoint: [API examples](../examples/README.md).

## Authentication

Send an API key on every `/v1` request, either header works:

```bash
curl -H "X-API-Key: <key>" http://localhost:18000/v1/documents
curl -H "Authorization: Bearer <key>" http://localhost:18000/v1/documents
```

- Missing/invalid/expired key → `401` (`WWW-Authenticate: ApiKey`).
  The key is checked before the request body is read. If the key cannot be
  checked because the auth backend is down → `503`.
- Missing permission → `403`. Errors return RFC 7807 problem-details JSON.
- A key carries a subset of three permissions: `read`, `search`, `write`
  (default `read, search`). Membership is exact — `write` does NOT imply
  `read` or `search`.

## Workspace scoping

Select a workspace with the `X-Workspace-Id` header.

- **Workspace-scoped key**: bound to its workspace; a mismatching
  `X-Workspace-Id` → `403`.
- **User-scoped key**: `X-Workspace-Id` must name a workspace the user owns
  (else `403`). Without the header, read/search fan out across all owned
  workspaces; write endpoints require an unambiguous workspace (`400` when
  the user owns zero or several).
- Cross-workspace documents read as `404`, not `403`.

The workspace is the only access-control boundary — there is no document-level
ACL or clearance parameter. See the
[access-control model](../access-control.md).

## Endpoints

### Identity

| Method | Path | Permission | Purpose |
| --- | --- | --- | --- |
| GET | `/v1/whoami` | Any active key | Return the key id/name, owner, binding, authoritative workspace set, engine version, and reached endpoint. Never returns key material or hashes |

`workspace_id` is the key's binding (`null` for a user-scoped key).
`workspace_ids` comes from the same authorization rule used by REST and MCP.

### Local admin listings

`ADMIN_API_ENABLED=false` (default) hides both routes with `404`. Set it to
`true` only on a local single-operator stack. When enabled, any valid API key
can list the whole stack; these routes intentionally do not apply tenant
scoping and therefore must remain disabled in SaaS.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/admin/workspaces` | Page workspace id/name/owner and document count |
| GET | `/v1/admin/keys` | Page key metadata, prefix, scope, permissions, status, and timestamps; never returns a key or hash |

Both accept `page` (default 1) and `page_size` (default 20, capped at 100).

### Health & observability (no auth)

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health`, `/health/live` | Liveness — returns immediately |
| GET | `/health/ready` | Readiness — checks PostgreSQL + Weaviate; `503` when unhealthy, `degraded` stays `200` |

### Search & verification

| Method | Path | Permission | Purpose |
| --- | --- | --- | --- |
| POST | `/v1/search` | `search` | Semantic / hybrid / keyword search. Request: `query` (1–1000 chars), `limit` (1–100, default 10), `min_score`, `document_ids[]`, `filters` (vertical-pack tag filters), `user_tags[]` (only conversation turns with one of these [tags](#turn-tags)), `include_context`, `context_window` (0–5), `search_mode` (`semantic`/`hybrid`/`keyword`), `alpha` (0–1, omit to use the workspace's configured default — see `WORKSPACE_HYBRID_ALPHA`). Response: `results[]` (score provenance, `source_url` — the original file's link in its source system, e.g. a Drive `webViewLink`, `null` when the upload had none — `citation`, `is_stale`, `content_risk`, `user_tags`), `quality_verdict` (`reason_code: no_relevant_results` means nothing returned is about the query, see [Search ranking](search-ranking.md#when-nothing-is-relevant-407)), `performed_fallback`, `event_id` (for eval feedback) |
| POST | `/v1/verify-claim` | `read` | Offline lexical claim-vs-evidence check. Request: `claim` (1–2000 chars), `evidence[]`. Response: `support_level` (`strong`/`weak`/`none`), `score`, `reason` |

### Documents

| Method | Path | Permission | Purpose |
| --- | --- | --- | --- |
| POST | `/v1/documents` | `write` | Upload (multipart `file`) for async ingestion. `201` with `document_id`, `status: "pending"`. Workspace required. Identical content dedupes to the existing document. Optional form field `chunking_strategy` (`tokens` / `sentences` / `paragraphs`) forces one strategy for this document instead of the format's default (stored, so refresh keeps it; re-uploading identical content with a different value reindexes); any other value is `422` |
| GET | `/v1/documents` | `read` | List documents. Query: `page`, `page_size` (1–100, default 20) |
| GET | `/v1/documents/{id}` | `read` | Document metadata (`status`, `chunk_count`, `mime_type`, timestamps, and `metadata`, e.g. an email's [attachment names](file-types.md#email-attachments-191)). `404` if not found |
| DELETE | `/v1/documents/{id}` | `write` | Delete document + vectors + chunks + stored bytes. `204`; `404` if already gone; `503` if vector cleanup fails or stalls (metadata retained, retry safe even after partial cleanup). On success publishes `document.deleted` to `MQ_DELETE_TOPIC` (best-effort, never fails the delete) |
| GET | `/v1/documents/{id}/lineage` | `read` | Provenance + freshness: `source_uri` (this engine's stored copy), `source_url` (the original file's link in its source system, `null` when none), `content_hash`, `ingested_at`, `is_stale`. Optional `chunk_id` query param |
| POST | `/v1/documents/{id}/refresh` | `write` + `read` | Re-ingest an uploaded document to clear staleness. `404` if missing; `503` on DB/MQ failure. On MQ failure a retried compensation marks the document `failed`; if retries exhaust it can remain `pending` (CRITICAL log + `document_compensation_exhausted_total` metric) — check document status before retrying |

Re-uploading the same filename into the same workspace reuses the existing
`document_id` and reindexes in place, removing the superseded chunks from
retrieval — see [Keeping content current](../keeping-content-current.md).

### Conversations

A conversation is append-only and grows, which `/v1/documents` cannot serve
without either re-uploading the whole history on every turn or flooding the
embedding pipeline with one tiny document per turn. Use these endpoints for
chat/agent transcripts instead.

| Method | Path | Permission | Purpose |
| --- | --- | --- | --- |
| POST | `/v1/conversations/{external_id}/turns` | `write` | Append one or more turns. Body: `{"turns": [{"turn_id", "role": "user"\|"assistant", "text", "ts", "client", "tags"}, ...]}`. `client` and [`tags`](#turn-tags) are optional. `202` with `accepted` count. Publishes asynchronously — processing happens in the background, same as document upload. A duplicate `turn_id` (client retry, MQ redelivery) is a no-op, unless the conversation was deleted since: then the turn is stored again. New `tags` on a duplicate replace the stored ones |
| GET | `/v1/conversations/{external_id}` | `read` | Turn count, chunk count, `last_flushed_at`, `status`. `404` if not found |
| DELETE | `/v1/conversations/{external_id}` | `write` | Delete the conversation + vectors + chunks. `204`; `404` if already gone |

`external_id` is a caller-chosen identifier for the conversation (e.g. a
session or thread id from your application) — the first turn ever posted for
a given `external_id` creates the conversation; every later turn appends to
it. Turns buffer server-side and flush in size-or-idle batches (not one
store operation per turn) — the embedding-pipeline protection this exists
for — so `GET` immediately after `POST` may not yet reflect the latest
turns; `last_flushed_at` shows when they last landed. Each chunk is stamped
with `turn_index`/`role`/`ts`/`client` (stored in chunk metadata and as
Weaviate object properties) for speaker attribution — not yet surfaced in
`POST /v1/search` response fields. Turn text is redacted for common
credential shapes (API keys, JWTs, connection strings, private keys) before
it is chunked or stored — best-effort pattern matching, not a guarantee;
some credential shapes with no recognizable prefix and low apparent entropy
can pass through unredacted, so do not represent this as a complete
guarantee to end users.

#### Turn tags

A turn can carry `tags`, and a search with `user_tags` returns only turns that
have at least one of them. The MCP tools `remember` and
`append_conversation_turns` use the same `tags`. They are separate from
vertical-pack tags (`filters` / `tags` in search) and need no pack.

- **Limits:** at most 10 different tags per turn, each up to 64 characters. More,
  longer or empty tags are rejected with `422`, and nothing is saved. So are
  tags with a control character, also a tab or newline at the start or end. A
  few letters become two when case is removed (`İ`); the longer form counts.
  The same rules apply to `user_tags`.
- **Matching:** the whole tag must match: `plan` does not find `q3 plan`. Case
  and surrounding spaces are ignored, and duplicates are removed. Results show
  tags with case removed, usually lowercase.
- **Changing tags:** send the same `turn_id` again (for `remember`: the same
  text in the same conversation). The new list replaces the old one, `[]`
  removes all tags, and leaving `tags` out changes nothing. The turn itself is
  not stored twice, and its text cannot be changed this way. The newest request
  wins, also when the queue delivers an older one again.
- **Credentials:** tags go through the same redaction as the text. A tag that
  contains a detected credential is dropped, and the turn is saved without it.
  A long random id, such as a 32-character hex string, counts as one.
  As with the text, this is best-effort. The API cannot report a dropped tag,
  because redaction runs after the response.
- **Long turns:** a turn that is split into several chunks has its tags on each.

A filter on a workspace without tagged turns returns no results.

Conversation chunks are **exempt from the `is_stale` freshness rule** that
applies to documents. Each flush appends only its own new chunks and leaves
earlier ones untouched, so a live conversation's opening turns keep their
original `ingested_at` — ageing them out would flag a perfectly current
conversation as stale, and there is no re-upload or refresh path to clear it.
`is_stale` is therefore always `false` on a conversation chunk, in both
`POST /v1/search` results and `GET /v1/documents/{id}/lineage`, whatever its
age. See [Keeping content current](../keeping-content-current.md).

### Chunks

| Method | Path | Permission | Purpose |
| --- | --- | --- | --- |
| GET | `/v1/chunks/{document_id}` | `read` | All chunks (`content`, `chunk_index`, `token_count`, `metadata`) — unbounded, unlike `/context` below |
| POST | `/v1/chunks/{document_id}` | `write` | Append one chunk at `max(chunk_index)+1` (#133 Option A). Body: `{"content": "..."}` (min 1 char, max 100,000). Returns the new `DocumentChunk` (`201`) |
| GET | `/v1/chunks/{document_id}/context` | `read` | Document metadata + a bounded window of chunks + combined `full_text`. Query: `max_chars` (1–100,000, default 20,000), `offset` (chars, default 0). Response adds `truncated`, `total_chars`, `offset`, `next_offset` — see below |
| GET | `/v1/chunks/{document_id}/{chunk_id}` | `read` | Single chunk by BIGSERIAL `id`. Cross-tenant chunk reads as `404` |
| PATCH | `/v1/chunks/{document_id}/index/{chunk_index}` | `write` | Edit chunk by stable `chunk_index` — PG update + Weaviate re-embed with new vector. Body: `{"content": "..."}` (min 1 char, max 100,000). Empty content is `422` |
| DELETE | `/v1/chunks/{document_id}/index/{chunk_index}` | `write` | Hard-delete one chunk (Weaviate first, then PG). Leaves gaps; no sibling re-index. `204` |

**Ordering contract (#133 Option A):** `chunk_index` is a **stable id**, not a
dense `0..N` sequence. Create always appends at `max+1`; Delete hard-deletes
and leaves gaps. Mid-document insert is out of scope. Vector-store failure on
Create/Update/Delete returns `503` after compensation (Create rolls back the
PG row; Update restores prior content only if this request's `content_hash` is
still on the row; Delete leaves the PG row intact).

**URL identity:** `GET /v1/chunks/{document_id}/{chunk_id}` keys on the
BIGSERIAL `id`. `PATCH` / `DELETE` use `/index/{chunk_index}` so a client
cannot read one row and write a different row at the same URL.

**Offsets:** chunks created through this write path have no source span
(`start_char` / `end_char` are omitted, not `0`). Citation consumers must
treat missing offsets as "not in the source file". `chunking_strategy` is
`manual_append` (evals/quality scoring do not switch on this value).

**Two edit paths until Sprint 4:** public-API PATCH (this table) and
ingestion-svc `PATCH /chunks/{doc}/{idx}` + `ChunkEditWorkflow` both exist.
API keys never hit ingestion; Sprint 4 retires the internal path. Do not
call both for the same chunk concurrently.

`GET /v1/chunks/{document_id}/context` bounds BOTH `full_text` and `chunks`
to the same `[offset, offset + max_chars)` window over the document's
combined text (#219) — a document that used to return every chunk plus a
fully concatenated `full_text` in one call (measured at 298 KB / 117,086
chars / ~29,300 tokens for a 169-chunk PDF) is now capped by default. `chunks`
is therefore "the chunks contributing to this page", not "every chunk in the
document"; a chunk straddling a page boundary can legitimately appear on two
consecutive pages. **Behavior change**: callers that relied on one call
returning the entire document must now check `truncated` and page with
`offset=next_offset` until it is `false`. `max_chars=0` or negative, or above
100,000, is a `422`.

### Evals (traffic-mined retrieval quality)

| Method | Path | Permission | Purpose |
| --- | --- | --- | --- |
| POST | `/v1/evals/feedback` | `search` | Report a verdict (`answered`/`partial`/`not_relevant`) on a search `event_id`; positive verdicts auto-promote the query to a labeled eval case |
| GET | `/v1/evals/scorecard` | `search` | Workspace retrieval health: `answer_rate`, `verdict_distribution`, `corpus_gaps`, `eval_case_count`, `low_confidence`, `last_run` |
| GET | `/v1/evals/cases` | `search` | Page labeled cases (`limit` 1–200, `offset`) |
| PATCH | `/v1/evals/cases/{case_id}` | `write` | Enable/disable a case (`{"active": bool}`) |
| POST | `/v1/evals/runs` | `write` | Start a keyword-vs-semantic-vs-hybrid comparison run over the workspace's active cases, optionally scoped (see below). `202` with `run_id`; `409` when no active cases (after scoping); `404` when a `case_ids` entry doesn't belong to the caller's workspace |
| GET | `/v1/evals/runs/{run_id}` | `search` | Run report: per-mode recall@k / MRR / nDCG aggregates + per-case metrics |
| DELETE | `/v1/evals/events` | `write` | Purge the workspace's captured search events. `?include_cases=true` also purges labeled `eval_cases` (opt-in; default leaves cases intact) |

**`POST /v1/evals/runs` optional scoping (#250).** The JSON body is optional
and every field on it is optional; omitting the body (or sending `{}`) keeps
the original behavior — replay every active case for the workspace, the
accumulate-over-time default from [ADR 0003](../adr/0003-traffic-mined-retrieval-evals.md).
Two independent, AND-able filters narrow the replay set instead:

- `case_ids: string[]` — replay only these cases. Every id must belong to the
  caller's workspace (active or disabled); an id that's unknown or belongs to
  a different workspace rejects the **whole request** with `404` — it is
  never silently dropped (which would quietly narrow the run) or silently
  accepted across tenants (which would leak existence). This is the same
  cross-tenant-id convention the rest of the API uses (e.g. chunk/document
  reads 404 on a foreign id).
- `since: string` (ISO 8601 datetime) — replay only cases created at/after
  that instant.

```bash
# Unscoped (default): replay everything ever promoted for the workspace.
curl -X POST -H "X-API-Key: $KEY" -H "X-Workspace-Id: $WS" \
  http://localhost:18000/v1/evals/runs

# Scoped: replay only the cases just promoted from this trial session.
curl -X POST -H "X-API-Key: $KEY" -H "X-Workspace-Id: $WS" \
  -H "Content-Type: application/json" \
  -d '{"case_ids": ["case_abc123", "case_def456"]}' \
  http://localhost:18000/v1/evals/runs
```

**`DELETE /v1/evals/events?include_cases=true` (#250).** By default this
endpoint only purges `eval_query_events` (raw, ephemeral search capture) —
promoted `eval_cases` are durable by design and survive the purge, matching
ADR 0003's "raw events ephemeral, labeled cases durable" contract. Passing
`include_cases=true` additionally deletes the workspace's `eval_cases`
(there is no supported way to purge cases without also purging events).
This purges captured events and labeled cases only -- `eval_feedback`,
`eval_runs`, and `eval_run_results` (run history) are left intact, so a
scorecard can report `eval_case_count: 0` next to a completed prior run
after the purge; it is not a full reset of the workspace's evals data.
Response: `{"deleted": <events>, "cases_deleted": <cases, 0 unless include_cases=true>}`.

## Request tracing (#411)

Send `X-Correlation-ID` (or only `X-Request-ID`) to choose the trace id; without
either the API generates one and returns it as `X-Request-ID`. The id is
sanitized (`A-Z a-z 0-9 . _ -`, max 128 chars) and appears as `correlation_id`
in public-api logs. Uploads, refreshes, document deletes and conversation turns
also carry it on their MQ event, so the ingestion service logs the same
`correlation_id` while it handles the message and echoes it on
`document.processed` / `document.failed`. Search a request across services by
that one id.

## Rate limiting

Per-key limits (default 100 requests / 60 s window; key-specific overrides
supported). Unauthenticated or invalid-key traffic is limited per client IP
(`RATE_LIMIT_UNAUTHENTICATED`, default 30). See the
[configuration reference](configuration.md) for the toggles.

## Per-identity entitlement quotas (#309, #365)

`POST /v1/documents` and `POST /v1/conversations/{id}/turns` also enforce
per-identity entitlements (`calls_per_minute`, `calls_per_month`,
`writes_per_day`, `max_documents`) — the same `check_quota` MCP's `/mcp`
transport already ran, now wired into these two REST write routes as well
(previously REST was unenforced while MCP was not). A denial returns `429`
with the standard RFC 7807 body plus `limit`, `limit_name`, `remaining: 0`,
and `retry_after` (omitted for `max_documents`, which has no time window).
No self-hosted or SaaS deployment ships a configured provider today (the
default `NullEntitlementsProvider` is unlimited for every caller), so this
is inert until an operator wires one in. Full limit semantics, fail-open
behavior, and the `max_documents` check-then-act approximation are
documented once, in [the MCP tools reference](mcp-tools.md#per-identity-entitlements-and-quotas-309),
rather than duplicated here.
