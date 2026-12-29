# inh-ingestion-svc

Document ingestion service for the Inherent knowledge base OSS core.

This service processes uploaded documents, extracts text, chunks content, generates embeddings, and stores results in PostgreSQL and Weaviate. It is also responsible for consuming document upload events and orchestrating ingestion workflows through Temporal.

## Service Modes

Configure `SERVICE_MODE` with one of these values:

| Mode | Description |
| --- | --- |
| `worker` | Recommended default. Runs the Temporal worker, MQ subscriptions, metrics server, and HTTP API when `INGESTION_API_KEY` is set. |
| `standalone` | Runs the HTTP API for manual ingestion triggers. |

Legacy mode names such as `pubsub`, `temporal_worker`, `temporal_trigger`, and `temporal_all` are mapped internally to `worker` for backward compatibility, but new documentation and local setup should use `worker`.

## Local Development

### Dependencies

- Python 3.11+
- `uv`
- PostgreSQL
- Weaviate
- Valkey
- MongoDB
- Temporal
- optional S3-compatible storage when using `STORAGE_BACKEND=s3`

The root `docker-compose.yml` starts the full local dependency stack.

### Install

```bash
uv sync --extra dev --group dev
```

Optional speech-to-text for mp3/wav/m4a:

```bash
uv sync --extra asr
# or with Compose: docker compose -f docker-compose.yml -f docker-compose.asr.yml up --build
```

Without the `asr` extra, audio uploads still succeed but extraction stores
the placeholder `[audio: <name>, transcription unavailable]`.

### Build and check the Docker images

Run from the repository root with BuildKit enabled. The builder installs
locked dependencies before copying application source. The runtime uses
`/opt/venv/bin/python` and runs as UID 1000. Keep source files read-only
and mount the model cache at `/var/cache/huggingface`.

```bash
svc=services/inh-ingestion-svc
docker buildx bake -f docker-bake.hcl --load ingestion
docker run --rm --network none -i ingestion:local python - < "$svc/scripts/test_docker_image.py"

docker buildx bake -f docker-bake.hcl --load ingestion-asr
docker run --rm --network none -i ingestion:asr python - --asr < "$svc/scripts/test_docker_image.py"
```

Bake defaults to `ingestion`. The `ingestion-asr` target sets `WITH_ASR=1`.
For direct Docker builds, any nonempty `WITH_ASR` value enables transcription.
The offline checks exercise OCR and import the ASR backend without downloading
model weights. Publish API port 8000 and metrics port 9090 explicitly as needed.

### Run in Standalone Mode

```bash
SERVICE_MODE=standalone \
DATABASE_URL=postgresql://postgres:postgres@localhost:15432/knowledge_base \
WEAVIATE_URL=http://localhost:18080 \
REDIS_URL=redis://localhost:16379 \
MONGODB_URI=mongodb://localhost:27018 \
TEMPORAL_ENABLED=true \
TEMPORAL_HOST=localhost:17233 \
INGESTION_API_KEY=dev-ingestion-key \
AWS_ACCESS_KEY_ID=S3RVER \
AWS_SECRET_ACCESS_KEY=S3RVER \
AWS_REGION=us-east-1 \
AWS_S3_ENDPOINT=http://localhost:19000 \
STORAGE_BACKEND=s3 \
STORAGE_BUCKET=inherent-documents \
EMBEDDING_SERVICE_URL=http://localhost:18088 \
uv run python -m src.main
```

### Run in Worker Mode

```bash
SERVICE_MODE=worker \
DATABASE_URL=postgresql://postgres:postgres@localhost:15432/knowledge_base \
WEAVIATE_URL=http://localhost:18080 \
REDIS_URL=redis://localhost:16379 \
MONGODB_URI=mongodb://localhost:27018 \
TEMPORAL_ENABLED=true \
TEMPORAL_HOST=localhost:17233 \
INGESTION_API_KEY=dev-ingestion-key \
AWS_ACCESS_KEY_ID=S3RVER \
AWS_SECRET_ACCESS_KEY=S3RVER \
AWS_REGION=us-east-1 \
AWS_S3_ENDPOINT=http://localhost:19000 \
STORAGE_BACKEND=s3 \
STORAGE_BUCKET=inherent-documents \
EMBEDDING_SERVICE_URL=http://localhost:18088 \
uv run python -m src.main
```

## HTTP API

When `INGESTION_API_KEY` is set, the service exposes an HTTP API on `API_PORT` (default `8000`;
mapped to `18002` in the local Compose stack). This is the **write/admin plane** — it owns writes to
PostgreSQL and Weaviate. All protected routes authenticate with `X-API-Key: $INGESTION_API_KEY`.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/health` | none | Liveness + Temporal worker status |
| `GET` | `/metrics` | none | Prometheus metrics |
| `POST` | `/ingest` | yes | Trigger ingestion. Async: **202** + `workflow_id`; `?wait=true` → **200** result; **403** if `storage_path` isn't prefixed by this request's own `workspace_id` (#210 — consistency check, not caller entitlement, see #177); **409** if already running |
| `GET` | `/ingest/{document_id}/status?workspace_id=` | yes | Real-time workflow progress (`step`, `progress`, `chunks_created`). 404 if `document_id` isn't owned by `workspace_id` (#177) |
| `PATCH` | `/chunks/{document_id}/{chunk_index}?workspace_id=` | yes | Edit a chunk (updates PG + re-embeds in Weaviate). 404 if `document_id` isn't owned by `workspace_id` or `chunk_index` is out of range (#134); 500 if PG updated but the Weaviate re-embed didn't (recorded via `GET /lineage`) |
| `DELETE` | `/documents/{document_id}?workspace_id=&user_id=` | yes | Delete a document from PG + Weaviate (best-effort). 404 if `document_id` isn't owned by `workspace_id` (#175) |
| `GET` | `/lineage/{document_id}?workspace_id=` | yes | Ordered ingestion pipeline events for a document. 404 if `document_id` isn't owned by `workspace_id` (#177) |
| `GET` | `/dead-letter?workspace_id=` | yes | List failed-ingestion (dead-letter) jobs for `workspace_id` (**required**, #177); filters `status`, `limit` |
| `GET` | `/dead-letter/{job_id}?workspace_id=` | yes | Get a single dead-letter job. 404 if missing or not owned by `workspace_id` (#177) |
| `POST` | `/dead-letter/{job_id}/retry?workspace_id=` | yes | Re-publish a job's original message (status → `retrying`). 404 if not owned by `workspace_id` (#177); 409 if not retriable; 500 resets status back to `pending` if the re-trigger itself fails |
| `POST` | `/dead-letter/retry?workspace_id=` | yes | Retry all `pending` jobs of `workspace_id`, newest first, up to `limit` (default 50, max 200) per call; continue with `before_id=<next_before_id>`. Returns one result per job: `retried`, `skipped` or `failed` with a reason. Skips documents with chunks that a user added or edited, because a retry replaces them; the single retry does not skip them (#370) |
| `POST` | `/dead-letter/{job_id}/abandon?workspace_id=` | yes | Mark a dead-letter job permanently abandoned. 404 if not owned by `workspace_id` (#177) |

Dead-letter status lifecycle: `pending` -> `retrying` (via retry) -> `resolved` once the
re-triggered workflow run completes successfully, or back to `pending` if the retry call itself
failed, or `abandoned` via the abandon route. A retry whose run fails again gets a new `pending`
row that keeps the `retry_count`; the old row becomes `superseded`. A job whose document was
deleted becomes `expired`, but only if the document row is known to have existed when the job was
recorded (`_document_existed` in `original_message`). Without that proof, as in every job from an
older version, the job stays `pending` and can be retried: the row may never have been created,
for example after a database outage. The worker checks for such outdated jobs every 60 seconds and also
marks a job `resolved` if a later run succeeded but could not record it. It never closes
conversation jobs; use the abandon route for those. An invalid message cannot be retried either; abandon
it unless its document is later deleted or ingested, which closes it. Rows are never deleted.
`resolved` has no dedicated endpoint -- it is
written best-effort by `DocumentIngestionWorkflow`'s success path
(`resolve_dead_letter_jobs` activity -> `DatabaseService.resolve_dead_letter_jobs_for_document`),
keyed on `document_id`, and only advances rows still in `pending` or `retrying` (#249, #287).

A retry does not replace a document that a later run stored. It is refused (409, or `skipped` in the bulk retry) if that
already happened, or if the document id now belongs to another workspace. The started run checks
this again before it changes anything; if the job became outdated in between, the run ends with
`Replay stopped: ...` and the document stays as it is.

Chunks that a user adds or edits while a retry is already running are still replaced, as in every
re-ingestion; the bulk retry only checks for them before it starts a run.

The backlog is on `/metrics` as `ingestion_dead_letter_jobs{status, kind}`: `status` is `pending`
or `retrying`, `kind` is `document` or `conversation` (a retry cannot fix conversation jobs). It
covers all workspaces and refreshes every 60 seconds. Every replica reports the same number, so
aggregate with `max`, not `sum`:
`max(ingestion_dead_letter_jobs{status="pending", kind="document"}) > 0`.

Every route above that takes a `document_id` or dead-letter `job_id` now also requires and
verifies `workspace_id` against PostgreSQL (#134, #175, #177) -- `verify_api_key` alone only
proves the caller holds the one shared `INGESTION_API_KEY`, not that it's entitled to a specific
workspace's data. This is workspace<->row *consistency*, not caller<->workspace *entitlement*;
see [`src/api/ownership.py`](src/api/ownership.py) for the full picture and why this API should
never be exposed outside the internal network.

Copy-paste curl examples for every endpoint (and a Postman collection) live in
[`docs/examples/README.md`](../../docs/examples/README.md).

### Health Check

```bash
curl http://localhost:8000/health
```

### Trigger Ingestion

Returns **202 Accepted** with a `workflow_id` (async). Append `?wait=true` to block until the
workflow finishes and receive the full result as **200 OK**.

```bash
curl -X POST http://localhost:8000/ingest \
  -H "X-API-Key: dev-ingestion-key" \
  -H "Content-Type: application/json" \
  -d '{
    "document_id": "doc_001",
    "workspace_id": "ws_001",
    "user_id": "user_001",
    "filename": "report.pdf",
    "original_filename": "report.pdf",
    "content_type": "application/pdf",
    "size_bytes": 102400,
    "storage_backend": "s3",
    "storage_path": "workspaces/ws_001/report.pdf"
  }'
```

## Validation Commands

```bash
uv run ruff check src tests
uv run black --check src tests
uv run pytest
```

## Project Layout

```text
src/
  api/         FastAPI app and auth helpers
  config/      Settings and environment handling
  connectors/  File source adapters
  models/      Pydantic models
  services/    Database, storage, embedding, MQ, and processing logic
  temporal/    Worker, trigger, and workflow-related components
  utils/       Logging and helpers
```
