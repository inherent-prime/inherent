# Configuration reference

Operator-facing environment variables, grouped by service. **Secret** marks
credentials. The release stack (`docker-compose.release.yml`) fails fast if
`POSTGRES_PASSWORD`, `INGESTION_API_KEY`, or `WEAVIATE_API_KEY` is unset,
and binds all datastore ports to `127.0.0.1`.

!!! warning "Shared names, different meanings"
    Do not set these globally in a shared `.env` — compose injects them
    per-service:

    - `SERVICE_MODE`: public-api accepts `api`/`mcp`/`both`; ingestion
      accepts `worker`/`standalone`/`migrate`. This selects the **stdio**
      MCP process only — the Streamable HTTP MCP transport (`POST /mcp`,
      #220) is mounted on the `api`/`both` REST app regardless of this
      setting; see the [MCP tools reference](mcp-tools.md#transports).
    - `API_PORT`: ingestion's standalone port (8000) vs public-api's
      override of `PORT` (8080).
    - `REDIS_URL`: ingestion's MQ backend vs public-api's distributed
      rate-limit store (public-api's MQ is `MQ_REDIS_URL`).

## inh-public-api-svc

### Core

| Variable | Default | Effect |
| --- | --- | --- |
| `SERVICE_MODE` | `both` | `api`, `mcp`, or `both`. `both`/`api` start REST **and mount the Streamable HTTP MCP transport at `POST /mcp`** on the same app/port (#220); `mcp` runs the separate **stdio** MCP process instead (self-hosters/internal dev) |
| `PORT` / `API_PORT` | `8080` / unset | HTTP port for REST **and** `/mcp` (they share one app/port) — `API_PORT` overrides `PORT` when set |
| `MCP_PORT` | `8001` | Reserved — still unused. The HTTP MCP transport is mounted on `PORT`/`API_PORT`, not a separate port (see the MCP tools reference) |
| `ENVIRONMENT` | `development` | `development`/`production`; gates HSTS and CORS behavior |
| `LOG_LEVEL` | `INFO` | Logging verbosity |

### Datastores

| Variable | Default | Effect | Secret |
| --- | --- | --- | --- |
| `DATABASE_URL` | `postgresql://postgres:postgres@localhost:5432/knowledge_base` | PostgreSQL connection (reads + document/eval writes) | yes |
| `MONGODB_URI` | `mongodb://localhost:27017` | Read-only Mongo for workspace/user ownership. Path segment is not the source of truth for the database — `MONGODB_DB_NAME` is | yes |
| `MONGODB_DB_NAME` | `main` | Mongo database name | no |
| `WEAVIATE_URL` | unset | Full Weaviate URL; overrides host/port below | no |
| `WEAVIATE_HOST` / `WEAVIATE_PORT` | `localhost` / `8080` | Weaviate address when `WEAVIATE_URL` unset | no |
| `WEAVIATE_API_KEY` | unset | Bearer key for Weaviate auth (required by the release stack) | yes |
| `AWS_S3_ENDPOINT` / `AWS_S3_BUCKET` / `AWS_S3_REGION` | `""` / `inherent-documents` / `us-east-1` | S3-compatible document storage. Bucket must match ingestion's `STORAGE_BUCKET` (#176); region must match ingestion's `AWS_REGION` (#132) — `AWS_S3_REGION` overrides it here if set, but a lone `AWS_REGION` configures this service too | no |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | `""` | S3 credentials | yes |

### MQ & rate limiting

| Variable | Default | Effect | Secret |
| --- | --- | --- | --- |
| `MQ_REDIS_URL` | `redis://localhost:6379` | Redis/Valkey URL for publishing upload events | yes |
| `MQ_UPLOAD_TOPIC` | `core.document.uploaded.v1` | Upload topic — must match the ingestion consumer | no |
| `MQ_CONVERSATION_TOPIC` | `core.conversation.turn.v1` | Conversation-turn topic (#306) — must match ingestion's `MQ_CONVERSATION_TOPIC`. One message per turn, never per batch | no |
| `MQ_DELETE_TOPIC` | `core.document.deleted.v1` | Document-deletion event topic (#406). One `document.deleted` event per successful document delete (REST, MCP, conversation delete), for downstream consumers that mirror documents. Best-effort: a failed publish is logged and counted in `document_event_publish_failed_total`, and the delete still succeeds. Empty string disables it | no |
| `MQ_DELETE_PUBLISH_TIMEOUT_SECONDS` | `2.0` | Upper bound (seconds) on connecting to Redis and publishing the `document.deleted` event. On timeout the publish is logged and counted in `document_event_publish_failed_total`; the committed delete still returns. | no |
| `REDIS_URL` | unset | Redis for distributed rate limiting; in-memory (per-process) fallback when unset | yes |
| `RATE_LIMIT_ENABLED` | `true` | Master toggle (CI/e2e sets `false`) | no |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Window length | no |
| `RATE_LIMIT_DEFAULT` | `100` | Default per-key limit per window | no |
| `RATE_LIMIT_UNAUTHENTICATED` | `30` | Per-client-IP limit for requests without a valid key | no |
| `TRUSTED_PROXIES` | empty | Proxy IPs or CIDR ranges (IPv4/IPv6, comma-separated or JSON list) whose `X-Forwarded-For`/`X-Real-IP` are trusted. An invalid entry fails startup (#336) | no |

### Search, freshness & embeddings

| Variable | Default | Effect |
| --- | --- | --- |
| `SEARCH_MAX_WORKSPACE_CONCURRENCY` | `8` | Max workspaces searched concurrently per multi-workspace request |
| `FRESHNESS_MAX_AGE_DAYS` | `90` | Evidence older than this is flagged `is_stale` (never filtered) |
| `STALE_RESULT_WEIGHT` | `1.0` (off) | Down-weights `is_stale` results within the returned page (#161): each keeps this share (`0.0`–`1.0`) of its score lead over the page's lowest score. Never removes a result. Applies to REST and MCP. See [Search ranking](search-ranking.md#down-weight-stale-results-161) |
| `EMBEDDING_PROVIDER` | `tei` | `tei` (default, non-negotiable) or `openai_compatible` — see [Embedding provider](#embedding-provider-model-identity-guard) below |
| `EMBEDDING_SERVICE_URL` | `http://text-embeddings-inference:80` | Base URL of the embedding endpoint |
| `EMBEDDING_API_KEY` | unset | `Authorization: Bearer <key>` sent to the provider. TEI works with none set; never logged (**secret**) |
| `EMBEDDING_MODEL_ID` | `BAAI/bge-small-en-v1.5` | Model identity — feeds the openai_compatible request body AND the model-identity guard. Must match what the provider actually serves |
| `EMBEDDING_DIM` | `384` | Embedding vector dimension |
| `EMBEDDING_TIMEOUT_S` | `5.0` | Per-request timeout (seconds) for the query embed. Deliberately smaller than inh-ingestion-svc's own default for the same var name (#311 PR #314 review finding 2) — see [Retry](#embedding-provider-model-identity-guard) below |
| `EMBEDDING_BATCH_MAX_RETRIES` | `2` | Retry attempts for the query embed. Smaller than inh-ingestion-svc's default for the same reason |
| `EMBEDDING_QUERY_RETRY_BUDGET_S` | `2.0` | Cumulative retry sleep budget (seconds) for the query embed |
| `ENABLE_RERANKER` / `ENABLE_GRAPHRAG_INDEX` / `ENABLE_HIERARCHY_INDEX` | `false` | EXPERIMENTAL retrieval scaffolding — off by default, not implemented |
| `ENABLE_DIVERSIFICATION` | `true` | Round-robin search results across `document_id` before truncating to page size, so one document can't crowd out every other result (#146). Set `false` to restore pre-2026-08-06 ranking. |
| `DIVERSIFICATION_OVER_FETCH_MULTIPLIER` | `5` | When `ENABLE_DIVERSIFICATION` is on, fetch up to `min(100, limit * this)` candidates to diversify across; ignored when off |
| `VERTICAL_PACKS_DIR` | unset | Vertical packs (#390): directory of mounted packs. Unset = pack discovery off; `SearchRequest.filters` is always rejected. Also read by `inh-ingestion-svc`. See [Vertical packs](vertical-packs.md) |
| `WORKSPACE_VERTICAL_PACKS` | unset | Vertical packs (#390 follow-up): hand-onboarded pilot workspace→pack binding, `ws_abc=support,ws_def=handbook`. Unset = no bindings. Malformed value fails the service to start. Also read by `inh-ingestion-svc`, identically parsed. See [Vertical packs](vertical-packs.md) |
| `WORKSPACE_HYBRID_ALPHA` | unset | Per-workspace hybrid fusion weight (#391): `ws_a=0.3,ws_b=0.5` (each value in `[0.0, 1.0]`). Unset = every workspace keeps the global default (0.7). A request's own `alpha` always overrides this. Malformed value fails the service to start. See [Retrieval evals](retrieval-evals.md#per-workspace-hybrid-alpha) |
| `WORKSPACE_REUSE_BOOST` | unset | Usage-based ranking boost weight (#394): `ws_a=0.1,ws_b=0.3` (each value in `[0.0, 1.0]`). After fusion, a result's score is multiplied by `min(1.5, 1 + weight * log1p(reuse_count))` — `reuse_count` is how many times `inh-ingestion-svc` has detected this chunk reused in a newer document (see `WORKSPACE_REUSE_DETECTION` below). Unset, or `reuse_count == 0`, leaves the score byte-for-byte unchanged. Malformed value fails the service to start. |

### Evals

| Variable | Default | Effect |
| --- | --- | --- |
| `EVAL_CAPTURE_ENABLED` | `true` | Capture search events for evals (opt-out) |
| `EVAL_RETENTION_DAYS` | `30` | Days raw events are kept before purge |
| `EVAL_CAPTURE_DISABLED_WORKSPACES` | empty | Comma-separated workspace IDs excluded from capture |
| `EVAL_MIN_SAMPLE_SIZE` | `50` | Labeled-case count below which the scorecard flags low confidence |
| `EVAL_RUN_CONCURRENCY` | `4` | Concurrent replay searches per eval run |
| `EVAL_RUN_K` | `5` | Ranking-metric cutoff (recall@k, nDCG@k) |

### Security, CORS & observability

| Variable | Default | Effect |
| --- | --- | --- |
| `API_KEY_HEADER_NAME` | `X-API-Key` | Header carrying the client API key |
| `ENABLE_HSTS` | `true` | Emit HSTS header in production |
| `SECURITY_HEADERS` | `app` | `app` = the service sets its security headers; `off` = set none (including HSTS) because a reverse proxy owns them, avoiding duplicate/conflicting values (#412) |
| `ERROR_BASE_URL` | `https://api.inherent.sh/errors` | Base URL for every served RFC 7807 problem `type` URI (dev default should be `https://dev-api.inherent.sh/errors`). One setting, not a hardcoded domain (#222) |
| `CORS_ORIGINS` | inherent.sh origins | Allowed origins (wildcard in dev if unchanged) |
| `CORS_ALLOW_CREDENTIALS` / `CORS_ALLOW_METHODS` / `CORS_ALLOW_HEADERS` | `false` / all standard / `*` | CORS details (the API uses API-key headers, not cookies, so credentials default off) (credentials forced off with wildcard origin) |
| `METRICS_ENABLED` / `METRICS_PORT` | `true` / `9090` | Prometheus `/metrics` on its own listener, never the public API port (#405). Do not publish or proxy this port. Started by the image entrypoint (`python -m src.main`); launching the ASGI app directly with another server serves no metrics |
| `DATABASE_HEALTH_CHECK_TIMEOUT_SECONDS` | `5.0` | Postgres health-check timeout, used by `GET /health/ready` (#203; replaces the dead `HEALTH_CHECK_TIMEOUT_SECONDS`) |
| `WEAVIATE_HEALTH_CHECK_TIMEOUT_SECONDS` | `5.0` | Weaviate health-check timeout, used by `GET /health/ready` (#203; replaces the dead `HEALTH_CHECK_TIMEOUT_SECONDS`) |
| `AUDIT_LOG_ENABLED` / `AUDIT_LOG_TOPIC` | `true` / `audit.log.write` | Audit logging + MQ topic |
| `OAUTH_USER_ID_CLAIM` | unset | Token claim carrying the Inherent user id; resolves an OAuth caller directly (step 1 of the identity link, see `docs/reference/mcp-tools.md`) |
| `OAUTH_SUBJECT_LOOKUP_COLLECTION` / `OAUTH_SUBJECT_LOOKUP_FIELD` | unset / unset | Mongo collection and field (e.g. `users` / `clerk_id`) matched against the token's `sub` (prime#329). Set together or not at all; simple identifiers only, validated at startup. Both unset = step skipped |
| `OAUTH_SUBJECT_LOOKUP_ID_FIELD` | `_id` | Field of the matched document holding the Inherent user id (ObjectIds are stringified) |
| `OAUTH_SUBJECT_LOOKUP_DELETED_FIELD` | `deleted_at` | Soft-delete marker: a non-null value means the user never resolves. Empty string disables the check |
| `INTG_SVC_URL` | unset | Host app integration-service base URL; used only by the `create_workspace` MCP tool (`POST /internal/workspaces`). Unset = tool answers "not available" |
| `ENGINE_SERVICE_SECRET` | unset | Shared secret sent as `X-Service-Secret` to the host app. Masked (`SecretStr`), never logged. Unset = `create_workspace` unavailable |
| `INTG_SVC_TIMEOUT_SECONDS` | `10` | Timeout for one engine -> host call |
| `OAUTH_SUBJECT_USERS` | empty | Static `sub=user_id,...` fallback mapping, consulted last |

## inh-ingestion-svc

### Core

| Variable | Default | Effect | Secret |
| --- | --- | --- | --- |
| `SERVICE_MODE` | `worker` | `worker`, `standalone`, or `migrate` (release init runs migrations) | no |
| `DATABASE_URL` | **required** | PostgreSQL (read/write; migration target). Boot fails if unset | yes |
| `WEAVIATE_URL` | **required** | Weaviate URL. Boot fails if unset | no |
| `WEAVIATE_GRPC_PORT` | `50051` | Weaviate gRPC port, on the host of `WEAVIATE_URL`. Compose publishes it to the host as `15051`; the operator scripts in `scripts/` pick that up by themselves | no |
| `WEAVIATE_API_KEY` | unset | Weaviate Bearer key | yes |
| `MONGODB_URI` / `MONGODB_DB_NAME` | `mongodb://localhost:27017` / `main` | Mongo for audit-log writes | yes / no |
| `WORKSPACE_OWNER_LOOKUP_ENABLED` | `true` | Store each document under the workspace owner's tenant, looked up from Mongo `workspaces.user_id` (prime#331). Set `false` only for a deployment that runs without Mongo; then the event's `user_id` is the tenant |
| `LOG_LEVEL` | `INFO` | Logging verbosity | no |
| `INGESTION_API_KEY` | unset | Auth secret for the standalone HTTP API (release stack requires it) | yes |
| `API_HOST` / `API_PORT` | `0.0.0.0` / `8000` | Standalone HTTP API bind | no |
| `METRICS_PORT` | `9090` | Prometheus port in worker mode | no |

### Storage

| Variable | Default | Effect | Secret |
| --- | --- | --- | --- |
| `STORAGE_BACKEND` | `s3` | `s3` / `gcs` / `local` / `azure` | no |
| `STORAGE_BUCKET` | `inherent-documents` | Bucket name; must match public-api's `AWS_S3_BUCKET` (#176) — uploads carry their own bucket in the event payload, but a workspace purge deletes files only from this one | no |
| `AWS_S3_ENDPOINT` / `AWS_REGION` | unset / `us-east-1` | S3-compatible endpoint + region. Region must match public-api's `AWS_S3_REGION` (#132) — public-api also reads this var directly | no |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | unset | S3 credentials | yes |
| `ALLOW_URL_BASED_INGESTION` | `false` | Gates `storage_backend="azure"` on `fetch_document`/`extract_text`. There is no real Azure Blob client in this codebase — `azure` means "fetch `storage_url` directly", which bypasses the #210 `storage_path`/`workspace_id` check entirely (#214). Off by default; enabling it leaves only #34's SSRF guard between a caller-supplied URL and the tenant's store | no |

### Failed-chunk retention (#454)

When a run fails after its chunks were stored in PostgreSQL, those chunks stay
in `document_chunks`. This setting deletes them after a number of days.

| Variable | Default | Effect | Secret |
| --- | --- | --- | --- |
| `FAILED_CHUNK_RETENTION_DAYS` | `0` | Days since the document last changed before its chunks are deleted. `0` = never. Suggested value when enabled: `30` | no |

**Deleting cannot be undone.** The document row and the uploaded file stay, so
`POST /v1/documents/{id}/refresh` can still rebuild the chunks while the file
exists. The worker checks every 15 minutes and deletes only when all of this is
true:

- The document is `failed` and is not a conversation.
- It was never indexed. A document that worked before a failed refresh keeps its
  chunks, even if the refresh had already replaced them. When a later run has
  replaced stored chunks, it is not certain that the earlier run failed, so those
  chunks are kept too, also after several failed retries.
- Every chunk records the run that wrote it, and none was edited or added by
  hand. Chunks from before migration 027 have no recorded run and are never
  deleted, so an existing backlog does not shrink.
- It has no `pending` or `retrying` dead-letter job. Retry or abandon those jobs
  first ([Readme](https://github.com/inherent-prime/inherent/blob/main/services/inh-ingestion-svc/Readme.md)).
- It has no open ingestion run and no vectors in Weaviate, in any tenant of the
  workspace. If Temporal or Weaviate cannot be asked, the chunks are kept until a
  later check.

### Image OCR limits (#432)

Bounds on image OCR (PNG/JPEG/WebP/TIFF/BMP, `ocr` extra). Ingestion worker
only.

| Variable | Default | Effect | Secret |
| --- | --- | --- | --- |
| `OCR_PAGE_TIMEOUT_SECONDS` | `60` | Tesseract time limit per page. A multi-page TIFF keeps its other pages and marks the slow one `[page N skipped: OCR timed out after Ns]`; a single image that times out fails the document (`ImageOcrTimeout`) | no |
| `OCR_DOCUMENT_TIMEOUT_SECONDS` | `240` | Total OCR time per document. Remaining TIFF pages are dropped with a `[truncated: OCR time budget ...]` notice. Keep it below the 5-minute `extract_text` activity timeout | no |
| `OCR_MAX_IMAGE_PIXELS` | `50000000` | Largest image or page (width × height) decoded for OCR, checked from the header before decoding. Larger single images fail (`ImageTooLarge`); larger TIFF pages are skipped and marked | no |
| `OCR_MAX_CONCURRENCY` | `2` | Images OCR'd at once per worker process. Further images wait on the Temporal task queue `<TEMPORAL_TASK_QUEUE>-ocr`; the wait does not count against any timeout (#446) | no |

A document left with no text because pages timed out or were too large is
marked `failed`, never indexed as a placeholder (#428).

### Optional ASR (#128)

Speech-to-text for `audio/mpeg` / `audio/wav` / `audio/mp4` requires the
ingestion service's optional `asr` extra. Without it, extraction returns
`[audio: <name>, transcription unavailable]`. With it installed, a model-load
or transcription failure marks the document `failed` instead (#428). **Not** baked into the default
ingestion image.

**Enable (Compose overlay):**

```bash
docker compose -f docker-compose.yml -f docker-compose.asr.yml up --build -d
```

**Enable (release images, #430):** `inherent up --asr` (recommended; it
supplies the required secrets), or
`INHERENT_ASR=1 docker compose --env-file .env -f docker-compose.release.yml up -d`
with `INHERENT_API_KEY`, `INGESTION_API_KEY`, `POSTGRES_PASSWORD` and `WEAVIATE_API_KEY` set in
that env file. Both run
the published `ingestion-svc:<version>-asr` image (built with `WITH_ASR=1`);
the release compose file already passes the variables below and mounts
`asr_hf_cache`.

**Enable (host venv):** `uv sync --extra asr` in `inh-ingestion-svc`.

Decode uses PyAV (pulled by `faster-whisper`); system `ffmpeg` is optional.
Model weights live under `HF_HOME` (Compose overlay defaults to
`/var/cache/huggingface` on volume `asr_hf_cache`). First run downloads
~148 MB for `base`; air-gap hosts must pre-seed that cache. See
[local getting started — Optional ASR](../getting-started/local.md) and
[Optional audio ASR](audio-asr.md) for flow and overlay rationale.

| Variable | Default | Effect | Secret |
| --- | --- | --- | --- |
| `ASR_MODEL_SIZE` | `base` | faster-whisper model (`tiny` / `base` / `small` / `*.en`) | no |
| `ASR_DEVICE` | `cpu` | `cpu` (default) or `cuda` when a GPU is available | no |
| `ASR_COMPUTE_TYPE` | `int8` | CTranslate2 compute type (`int8` on CPU; `float16` typical on CUDA) | no |
| `ASR_MAX_DURATION_SECONDS` | `7200` | Reject longer audio with a non-retryable extraction error (only when the `asr` extra is installed; otherwise any length gets the placeholder) | no |
| `HF_HOME` | unset (library default `~/.cache/huggingface`) | Model weight cache directory | no |

`extract_text` uses a **60-minute** Temporal activity timeout for `audio/*`
content types (5 minutes for everything else). Audio runs on its own task queue,
`<TEMPORAL_TASK_QUEUE>-asr`, polled by every worker process one file at a time
(#429): queued audio waits on the Temporal server, outside that timeout and
without holding `TEMPORAL_MAX_CONCURRENT_ACTIVITIES` slots. The activity
heartbeats with a 2-minute heartbeat timeout. See
[Optional audio ASR](audio-asr.md#task-queue-and-heartbeat-429).

### MQ

| Variable | Default | Effect | Secret |
| --- | --- | --- | --- |
| `MQ_BACKEND` | `redis` | `redis` / `pubsub` / `memory` | no |
| `REDIS_URL` | `redis://localhost:6379` | Valkey/Redis URL (when backend is `redis`) | yes |
| `MQ_UPLOAD_TOPIC` | `core.document.uploaded.v1` | Consumed upload topic — must match publisher | no |
| `MQ_COMPLETION_TOPIC` | `core.document.processed.v1` | Processed-document event topic | no |
| `MQ_WORKSPACE_PURGED_TOPIC` | `core.workspace.purged.v1` | Topic for the `workspace.purged` event sent after a workspace purge (#450). Empty disables it | no |
| `MQ_CONSUMER_GROUP` | `ingestion-workers` | Consumer group | no |
| `MQ_CONVERSATION_TOPIC` | `core.conversation.turn.v1` | Consumed conversation-turn topic (#306) — must match public-api's `MQ_CONVERSATION_TOPIC`. Delivered to `ConversationMemoryWorkflow` via `signal_with_start` | no |
| `MQ_CONVERSATION_CONSUMER_GROUP` | `ingestion-conversation-workers` | Own consumer group — kept separate from `MQ_CONSUMER_GROUP` so a conversation turn is never interleaved with (or lost to) the document-upload cursor | no |
| `MQ_MAX_CONCURRENT` | `0` (→ `MAX_WORKERS`) | Backpressure: max in-flight workflow starts | no |

### Processing, embeddings & retries

| Variable | Default | Effect |
| --- | --- | --- |
| `CHUNKING_STRATEGY` | `sentences` | `tokens` / `sentences` / `paragraphs`. **#129:** only consulted for a content type with no registry entry — every currently-registered format resolves a `chunking_hint` instead (see below), so this var no longer governs chunking in practice for any of them. To force one strategy for a document, pass `chunking_strategy` on the upload (REST form field, MCP `upload_document` argument, or ingestion `POST /ingest` body; #198). |
| `MAX_CHUNK_SIZE` / `CHUNK_OVERLAP` | `1000` / `200` | Chunk sizing |
| `VERTICAL_PACKS_DIR` | unset | Vertical packs (#390): directory of mounted packs. Unset = pack discovery off, every workspace unchanged. Also read by `inh-public-api-svc`. See [Vertical packs](vertical-packs.md) |
| `WORKSPACE_VERTICAL_PACKS` | unset | Vertical packs (#390 follow-up): hand-onboarded pilot workspace→pack binding, `ws_abc=support,ws_def=handbook`. Unset = no bindings. Malformed value fails the service to start. Also read by `inh-public-api-svc`, identically parsed. See [Vertical packs](vertical-packs.md) |
| `WORKSPACE_REUSE_DETECTION` | unset | Usage-based ranking boost (#394): comma-separated list of workspace ids that opt IN to chunk-reuse detection at ingest, `ws_a,ws_b`. Unset = no workspace runs detection (zero extra ingest cost, unchanged). For an opted-in workspace, every new chunk above `REUSE_MIN_CHUNK_CHARS` is compared against its `REUSE_TOP_K` nearest neighbours from OTHER documents in the same tenant; a match ≥ `REUSE_SIMILARITY_THRESHOLD` (confirmed by a text-similarity check ≥ `REUSE_TEXT_SIMILARITY_THRESHOLD`) bumps that older chunk's `reuse_count`. Best-effort — never fails ingestion. Feeds `inh-public-api-svc`'s `WORKSPACE_REUSE_BOOST`. Malformed value fails the service to start. |
| `REUSE_SIMILARITY_THRESHOLD` / `REUSE_TEXT_SIMILARITY_THRESHOLD` | `0.92` / `0.7` | Reuse detection (#394): cosine similarity floor for a vector candidate / secondary text-similarity confirm ratio (`0.0` disables the text check) |
| `REUSE_TOP_K` / `REUSE_MIN_CHUNK_CHARS` | `5` / `40` | Reuse detection (#394): nearest-neighbour candidates checked per chunk (cost bound) / minimum chunk length to be considered for reuse at all |
| `EMBEDDING_ENABLED` | `true` | Toggle embedding generation |
| `EMBEDDING_PROVIDER` | `tei` | `tei` (default, non-negotiable) or `openai_compatible` — see [Embedding provider](#embedding-provider-model-identity-guard) below |
| `EMBEDDING_SERVICE_URL` / `EMBEDDING_DIM` | `http://text-embeddings-inference:80` / `384` | Embedding endpoint base URL / vector dimension |
| `EMBEDDING_API_KEY` | unset | `Authorization: Bearer <key>` sent to the provider. TEI works with none set; never logged (**secret**) |
| `EMBEDDING_MODEL_ID` | `BAAI/bge-small-en-v1.5` | Model identity — feeds the openai_compatible request body AND the model-identity guard. Must match what the provider actually serves |
| `EMBEDDING_MAX_TOKENS` | `512` | Hard token budget per chunk (bge-small context window) |
| `EMBEDDING_BATCH_SIZE` / `EMBEDDING_TIMEOUT_S` | `32` / `30.0` | Texts per embedding call / per-request timeout |
| `EMBEDDING_MAX_CONCURRENCY` | `2` | In-flight batch POSTs per `embed_texts` call (#231 phase 1). The product of this and `TEMPORAL_MAX_CONCURRENT_ACTIVITIES` is the provider in-flight cap under bulk upload — raise carefully |
| `EMBEDDING_BATCH_MAX_RETRIES` | `3` | Per-batch HTTP retries with backoff+jitter before the activity fails (#229). Worst-case batch wall clock (`attempts * EMBEDDING_TIMEOUT_S + BATCH_RETRY_SLEEP_BUDGET_S` = 100s with these defaults) is included in `store_in_weaviate` StartToClose via `weaviate_store_budget.py` — see [Retry](#embedding-provider-model-identity-guard) below for why this is a DIFFERENT number from inh-public-api-svc's query path using the same var name |
| `EMBEDDING_ADOPT_UNSTAMPED_COLLECTIONS` | `false` | Ingestion-svc only. A NON-empty collection with no persisted embedding identity (created before #311) is refused by default rather than silently adopted (#311 PR #314 review finding 3) — see [Model-identity guard](#embedding-provider-model-identity-guard) below |
| `EMBEDDING_BATCH_SIZE` / `EMBEDDING_TIMEOUT_S` | `32` / `30.0` | Chunks per TEI call / per-request timeout |
| `EMBEDDING_MAX_CONCURRENCY` | `2` | In-flight TEI batch POSTs per `embed_texts` call (#231 phase 1). The product of this and `TEMPORAL_MAX_CONCURRENT_ACTIVITIES` is the TEI in-flight cap under bulk upload — raise carefully |
| `EMBEDDING_BATCH_MAX_RETRIES` | `3` | Per-batch HTTP retries with backoff+jitter before the activity fails (#229). Worst-case batch wall clock is included in both `store_in_weaviate`'s StartToClose (capped at 2h, was 15m — #298) and its `heartbeat_timeout` (~2× worst-case batch, #298) via `weaviate_store_budget.py` |
| `MAX_WORKERS` / `MAX_RETRIES` / `RETRY_DELAY_SECONDS` | `4` / `3` / `5` | Worker concurrency and retry policy |

#### Format-aware chunking (#129)

⚠️ **`CHUNKING_STRATEGY` above is the fallback, not the default.** Every
upload chunks by this precedence, resolved once per document inside the
`chunk_text` activity — and because every registered format resolves a
hint, `CHUNKING_STRATEGY` is effectively dead for normal uploads; it only
fires for a content type outside `FILE_TYPE_REGISTRY`:

1. **Per-document override** — `tokens` / `sentences` / `paragraphs`, set
   by the caller as `chunking_strategy` on `POST /v1/documents` (form field),
   the MCP `upload_document` tool, or ingestion's `POST /ingest`. It travels
   on the `document.uploaded` event to
   `DocumentIngestionInput.chunking_strategy`. Wins outright; format-aware
   dispatch below never runs (#198). The override is stored on the document row
   (`processed_documents.chunking_strategy`, migration 026; NULL = format
   default), so `POST /v1/documents/{id}/refresh` and the MCP
   `refresh_stale_source` keep it. Re-uploading identical content with a
   different override reindexes the same document so the override applies;
   the same override, or none, still returns the existing document.
2. **Registry `chunking_hint`** — looked up from the document's content type
   against [`FILE_TYPE_REGISTRY`](file-types.md) (`prose` / `tabular` /
   `structured` / `media`). Maps to one of three shape-aware strategies:
   - `tabular` (csv, xlsx) → row-based chunking. Never splits a row in half;
     every chunk carries the table's header row (and XLSX's `## Sheet: <name>`
     heading, when present).
   - `structured` (json, pptx, ipynb) → section-based chunking, split at the
     extractor's own `## ` boundaries (PPTX slides, notebook cells). Falls back to
     size-based chunking when no such markers exist (JSON has none).
   - `prose` (txt, markdown, docx, eml, epub, rtf, odt, pdf, html) →
     unchanged sentence chunking, UNLESS the text opens with a `Key: value`
     header block (an `.eml`'s From/To/Cc/Date/Subject) — that block is then
     carried into every chunk, not just the first.
   - `media` (png) → plain size-based chunking (OCR/placeholder output has no
     structure worth preserving).
3. **`CHUNKING_STRATEGY` (this table)** — used only when neither of the above
   applies (no content type resolvable to a registry entry).

Every chunk records which strategy actually produced it in
`metadata.chunking_strategy` (`rows` / `sections` / `prose_header` /
`sentences` / `paragraphs` / `tokens`) for eval attribution. See
`services/inh-ingestion-svc/src/temporal/activities/chunk.py`'s module
docstring for the full design rationale and cost tradeoffs.

### Redaction (#307)

| Variable | Default | Effect |
| --- | --- | --- |
| `REDACTION_PATTERNS_EXTRA` | `[]` (JSON array of regex strings) | Extra self-hosted patterns for the `redact_turns` Temporal activity, applied in addition to the built-in detector set (`services/inh-ingestion-svc/src/services/redaction_patterns.py`): common API-key prefixes, JWTs, PEM private-key blocks, connection strings with embedded credentials, and a high-entropy-token catch-all. Each string is compiled as its own regex; a match is replaced with `[redacted:custom]` |

`redact_turns` runs on every `ConversationMemoryWorkflow` flush
([#306](https://github.com/inherent-prime/inherent/issues/306)), before
`chunk_conversation` — unredacted turn text never reaches the embedder or
the vector store. `REDACTION_PATTERNS_EXTRA` is live from the moment a
conversation is ingested.

⚠️ **Best-effort, not a guarantee.** This is pattern matching — it will not
catch every credential shape (a secret with no recognizable prefix and low
apparent entropy can pass through unredacted). Do not represent this as a
complete guarantee to end users; see the module docstring in
`redaction_patterns.py` for the full "honest limits" statement.

### Conversation memory (#306)

| Variable | Default | Effect |
| --- | --- | --- |
| `CONVERSATION_FLUSH_CHAR_THRESHOLD` | `4000` | `ConversationMemoryWorkflow` flushes its buffer once buffered turn text reaches this many characters — the embedding-pipeline protection: one store batch per conversation per flush instead of one per turn |
| `CONVERSATION_FLUSH_IDLE_SECONDS` | `90` | ...or once this many seconds pass since the buffer started filling, whichever comes first (size-or-idle debounce) |
| `CONVERSATION_CONTINUE_AS_NEW_TURNS` | `500` | `continue_as_new` every N turns, to bound Temporal workflow history size for a long-lived conversation |
| `CONVERSATION_IDLE_FINALIZE_HOURS` | `24` | No new turns for this long finalizes the conversation: publish `core.document.processed.v1` and let the workflow run complete, instead of waiting indefinitely |

These are resolved once, outside the workflow (`conversation_trigger.py`),
and carried through `ConversationMemoryInput` rather than read inside
`@workflow.run` — a config value that could differ between the original run
and a later replay of the same history must never be read directly inside
workflow code (Temporal determinism).

⚠️ **Non-retryable.** `redact_turns` fails a turn's own redaction pass by
dropping that turn and writing an audit row (`redaction_audit` table,
migration `019_redaction_audit.sql`) rather than retrying — retrying risks
storing the raw turn on a later attempt. Whoever wires this into #306's
workflow must call it with `RetryPolicy(maximum_attempts=1)` and must read
downstream chunk text **only** from `redact_turns`'s own output, never from
the workflow's raw pre-redaction turn buffer — see the activity's module
docstring (`src/temporal/activities/redact.py`) for the full reasoning.

### Temporal & tenancy

| Variable | Default | Effect |
| --- | --- | --- |
| `TEMPORAL_ENABLED` | `false` | Enable Temporal orchestration |
| `TEMPORAL_HOST` / `TEMPORAL_NAMESPACE` / `TEMPORAL_TASK_QUEUE` | `localhost:7233` / `default` / `document-ingestion` | Temporal wiring. The worker also polls `<TEMPORAL_TASK_QUEUE>-asr` for audio transcription (#429) and `<TEMPORAL_TASK_QUEUE>-ocr` for image OCR (#446) |
| `TEMPORAL_MAX_CONCURRENT_ACTIVITIES` / `TEMPORAL_MAX_CONCURRENT_WORKFLOW_TASKS` | `10` / `10` | Concurrency caps |
| `TEMPORAL_AUDIT_NAMESPACE` / `TEMPORAL_AUDIT_TASK_QUEUE` | `audit` / `audit-writer-queue` | Audit workflow wiring |
| `TENANT_IDLE_DAYS` | `30` | Inactivity days before a Weaviate tenant is deactivatable |
| `AUTO_CREATE_TENANTS` | `true` | Auto-create tenants on first upload |
| `AUDIT_LOG_TOPIC` / `AUDIT_CONSUMER_GROUP` | `audit.log.write` / `ingestion-audit-writers` | Audit MQ wiring |

## Compose / infrastructure

Consumed by compose interpolation or upstream images, not the Python services
(`EMBEDDING_MODEL_ID` used to live here too, back when it only configured the
TEI sidecar's own `--model-id` — #311 made both Python services read it as
well, so it now lives in the per-service embedding rows above and must agree
with whatever this same var tells the sidecar to load):

| Variable | Default | Effect | Secret |
| --- | --- | --- | --- |
| `POSTGRES_USER` / `POSTGRES_DB` | `postgres` / `knowledge_base` | Postgres identity + DB | no |
| `POSTGRES_PASSWORD` | dev `postgres`; **release: required** | Postgres password (embedded into `DATABASE_URL`) | yes |
| `APP_DATABASE_URL` | unset (admin user) | Full PostgreSQL URL for the two services only, so they can run as the [least-privilege role](../deploy/production.md#use-a-least-privilege-database-role) while migrations and bootstrap keep the admin user (#335) | yes |
| `WEAVIATE_API_KEY` | dev `local-dev-weaviate-key`; **release: required** | Configures Weaviate's accepted keys AND both clients | yes |
| `INHERENT_REGISTRY` / `INHERENT_VERSION` | `ghcr.io/inherent-prime` / `latest` | Release-stack image source + tag | no |
| `INHERENT_ASR` | unset | Any non-empty value (e.g. `1`) makes the release stack run `ingestion-svc:<version>-asr`, which transcribes audio (#430). Unset it to turn ASR off; `0` still turns it on. `inherent up --asr` sets it | no |

## Embedding provider & model-identity guard

Both services build their embedding client through a shared
`EmbeddingProvider` abstraction (`services/inh-contracts/src/inh_contracts/
embedding/`, #311) — switching providers, adding auth, or changing the model
is an **env-only** change; no call site in either service's code changes.

**Provider selection.** `EMBEDDING_PROVIDER` picks the backend: `tei`
(default — non-negotiable, `make up`/docker-compose with no new env vars
behaves exactly as before #311) or `openai_compatible` (any endpoint
implementing the OpenAI `/v1/embeddings` shape). Wire formats:

- **tei**: `POST /embed` with `{"inputs": [...], "truncate": true}` → a bare
  JSON list of vectors in request order. `truncate: true` tells TEI to
  silently truncate inputs longer than the model's `max_input_length`
  instead of returning 413 and crashing the whole batch.
- **openai_compatible**: `POST /v1/embeddings` with `{"model": ..., "input":
  [...]}` → `{"data": [{"index": ..., "embedding": [...]}, ...]}`. The
  adapter sorts the response by each entry's `index` rather than assuming
  the API preserves request order.

**Auth.** `EMBEDDING_API_KEY`, when set, is sent as `Authorization: Bearer
<key>` — never logged, and a key accidentally embedded in
`EMBEDDING_SERVICE_URL` itself is stripped before that URL is logged, too.
TEI accepts the header but does not require it, so an unset key is fully
supported (zero-config local dev).

**Retry.** Both the ingestion write path (`embed_texts`/`embed_text`) and
the public-api query path (`embed_query` — previously had **zero** retry,
the exact divergence #311 closes) retry transient failures (timeouts,
connection errors, 429, 5xx) with exponential backoff + jitter; 4xx other
than 429 fails fast. The total time spent SLEEPING across every retry of one
call is capped by a retry-budget constant (`BATCH_RETRY_SLEEP_BUDGET_S`,
10s, on the ingestion batch path) — an enforced ceiling, not an estimate.

**This bounds sleep, not wall clock (#311 PR #314 review finding 2).** Each
*attempt* can still independently take up to `EMBEDDING_TIMEOUT_S` before
the retry budget is even consulted — the sleep cap alone does NOT keep
retries from blowing past a caller's real timeout. The honest worst case for
one call is:

```
attempts * EMBEDDING_TIMEOUT_S + <retry sleep budget>
```

the same formula `inh-ingestion-svc/src/temporal/weaviate_store_budget.py`
has used since #228 to size the `store_in_weaviate` Temporal StartToClose
budget (100s with the batch path's defaults: 3 attempts × 30s + 10s). That
formula is also why the query path does **not** share the batch path's
numbers: `inh-public-api-svc`'s `embed_query` sits inside a synchronous,
user-facing search request with a real caller-side deadline (the #311
issue's own incident cites a 15s consumer timeout on interactive chat
search), so it uses smaller, independently-configured defaults —
`EMBEDDING_TIMEOUT_S=5` / `EMBEDDING_BATCH_MAX_RETRIES=2` /
`EMBEDDING_QUERY_RETRY_BUDGET_S=2` — whose worst case (2×5+2 = 12s) actually
fits under that ceiling, instead of the ~91.5s worst case the batch path's
defaults produced when reused here pre-fix. `inh_contracts.embedding.retry
.max_wall_clock_s` computes this formula and is what both paths' tests pin
against.

**Model-identity guard.** Weaviate collections are created with
`Configure.Vectorizer.none()` and never declare a dimension — Weaviate just
pins vector width at first insert. Querying with model A against a
collection built with model B returns plausible-looking noise with **no
error anywhere**. To prevent that, the active provider's identity
(`EMBEDDING_MODEL_ID` + `EMBEDDING_DIM`) is persisted as the Weaviate
collection's `description` and checked on every write (`inh-ingestion-svc`,
`WeaviateService`) and every vector query (`inh-public-api-svc`,
`SearchService`):

- **Matching identity** — request proceeds normally.
- **Mismatched identity** (model_id and/or dimension differ) — **hard
  error**, always, never a warning: `EmbeddingIdentityMismatchError` raises
  and the write/search fails. On the public-api query path this now
  propagates all the way out to a failed request — including from a
  multi-workspace fan-out, where a mismatch in even one workspace fails the
  whole search instead of degrading to partial results for the others
  (#311 PR #314 review finding 1). Recovery is a deliberate migration (a
  shadow-collection backfill + cutover, tracked as a #311 follow-up, not yet
  built) — not retrying the same request.
- **Unstamped collection, EMPTY** (created before #311, or by a script that
  never wrote a description, and holding zero objects) — **adopted
  silently**: the write path stamps it with the active identity the first
  time it's touched and proceeds. There is nothing yet that could be
  wrong, so this is what keeps a fresh deployment working with zero manual
  migration.
- **Unstamped collection, NOT empty** (#311 PR #314 review finding 3) —
  **refused by default**. The vectors already in it were written by
  *something*, and adopting them as the current provider's would silently
  CERTIFY that as correct without ever checking — the exact scenario an
  operator hits by upgrading through #311 and switching embedding providers
  in the **same** deploy (this PR's own MiniLM/bge-small anecdote shows how
  easily two same-dimension models go unnoticed). The write path raises
  `EmbeddingIdentityAdoptionRequiredError` (a subclass of
  `EmbeddingIdentityMismatchError`, so every existing
  `except EmbeddingIdentityMismatchError: raise` guard already catches it)
  naming the collection, unless `EMBEDDING_ADOPT_UNSTAMPED_COLLECTIONS=true`
  is set — in which case it adopts anyway and logs a WARNING
  (`embedding_identity_adopted_unstamped_nonempty_collection`) noting that
  the existing vectors were never verified. **Operational rule:** when
  upgrading through #311 on an existing deployment, deploy on the
  **existing** embedding model first (so every collection gets stamped by a
  normal write with nothing to verify) and change
  `EMBEDDING_PROVIDER`/`EMBEDDING_MODEL_ID` in a **later**, separate deploy
  — never both at once, and never with the opt-in on as a substitute for
  that sequencing. To stamp existing collections in bulk, with a check of
  their vector dimension, use
  [the adoption command](../maintainers/embedding-identity-adoption-runbook.md)
  (#408). Ingestion logs `embedding_identity_unstamped_collections` with a
  count when it starts, so you can see whether you need it.
- **Unstamped collection, query path** — the query path never adopts or
  writes Weaviate schema (public-api has no business PATCHing schema from a
  read path), and cannot cheaply prove a multi-tenant collection empty
  across every tenant the way the write path can, so it does not apply the
  write path's empty-collection rule either. It logs a WARNING
  (`querying_unstamped_legacy_collection`) once per collection and then
  proceeds — **visible, not silent** (PR #314 review finding 3), but not a
  hard failure: query has no way to fix what it finds, and by the time a
  collection is actually being queried, the write path will *usually*
  already have stamped it — this covers the window, until the next write
  touches that workspace, where a read-mostly legacy collection would
  otherwise go unbounded time with no signal that it's unguarded.

If you see `EmbeddingIdentityMismatchError` (or its
`EmbeddingIdentityAdoptionRequiredError` subclass) in logs: either
`EMBEDDING_PROVIDER`/`EMBEDDING_MODEL_ID`/`EMBEDDING_DIM` changed without a
deliberate migration (e.g. someone changed the TEI sidecar's `--model-id`,
or repointed `EMBEDDING_SERVICE_URL` at a different model, without updating
these vars to match), or two different embedding configs are pointed at the
same Weaviate instance. Fix the config to match the vector space the target
collection was actually built with, or plan a real re-embed migration if the
model genuinely needs to change. For the adoption-required case
specifically: run
[the adoption command](../maintainers/embedding-identity-adoption-runbook.md).
It checks the vector dimension before it stamps. The
`EMBEDDING_ADOPT_UNSTAMPED_COLLECTIONS=true` flag does not verify anything,
it only removes the guard.

## Not configurable via environment

Hard-coded in `services/inh-public-api-svc/src/config/constants.py` (change
requires a code change): max upload size (50 MB), search/pagination bounds.
Per-key rate limits are set on the `ApiKey` record itself (`rate_limit`,
default 100 — see `RATE_LIMIT_DEFAULT` above), not via a plan/tier table.
Allowed MIME types are derived from the
[file-type registry](file-types.md) (`services/inh-contracts`) rather than
hard-coded in `constants.py` directly — add a format there, not here.
