# Changelog

All notable changes to Inherent are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Security

- **Critical vulnerabilities fixed in `Authlib`, `PyJWT`, `anyio` and `certifi`; `pillow` and `temporalio` in the ingestion image are still open.** Ingestion: `Authlib` 1.10.0, `anyio` 4.14.2, `certifi` 2026.11.20. Public API: `PyJWT` 2.15.1, `anyio` 4.14.2, `certifi` 2026.11.20. **Upgrade:** (1) With `OAUTH_ENABLED=true`, the JWKS URL must answer directly: redirects are now refused and every OAuth token gets `401`. Check with `curl -sI <JWKS URL>` and set `OAUTH_JWKS_URL` to the final address if it redirects. (2) `certifi` dropped about 30 old root certificates, including DigiCert Global Root CA. If your S3 or Weaviate endpoint relies on one, renew its certificate chain, or mount a bundle that contains the root and point `AWS_CA_BUNDLE` (S3) or `SSL_CERT_FILE` (public API search) at it. (#504, #500)
### Added

- Build the default and optional ASR ingestion images with Docker Bake. (#501, #499)

### Changed

- The ingestion image now ships without uv and reuses cached dependencies when only application source changes. Local builds require BuildKit. (#501, #499)
- **Critical vulnerabilities fixed in `pillow` in the ingestion image.** `pillow` 13.0.0, used for image OCR. (#500)
- **`temporalio` upgraded to 1.38.0 in the ingestion image.** It bundles newer Rust libraries, which older versions shipped with known vulnerabilities. (#500)

## [0.10.0] — 2026-12-25

Package versions: `inh-ingestion-svc`, `inh-public-api-svc` and `inh-cli` 0.10.0, `inh-contracts` 2.5.0.

### Upgrade

- Run migrations `026_chunking_strategy.sql` and `027_chunk_workflow_run.sql` before you start the new images. Compose applies them through `postgres-init`. (#465, #442)
- Entries below marked **Upgrade:** need a check or a change of your setup.

### Security

- **The API key is checked before a `/v1` request body is read.** A request with no valid key gets the same `401` without its body being taken in. If the auth backend is down, a request with a body now gets `503` instead of `500`. (#476)
- **Email attachment names are no longer searchable text.** The sender chooses them, so a crafted name could be retrieved as if the email said it. `.eml` text now holds only the attachment count; the names are in the document's `metadata.attachments` (REST `GET /v1/documents/{id}`, MCP `get_document`). **Upgrade:** refresh already indexed `.eml` documents to remove old names from the index; a search for an attachment's file name no longer finds the email. An `.eml` declared `text/plain` is read as an email on REST and refused on MCP, instead of having its raw source indexed. (#465, #191)
- **Both services can run as a least-privilege PostgreSQL role.** `scripts/postgres/create_app_role.sql` creates `inherent_app`: it reads and writes rows, but cannot change the schema, and can revoke API keys but not create or reactivate them. The new Compose variable `APP_DATABASE_URL` points only the two services at it; migrations and bootstrap keep the admin user. **Upgrade:** optional, the default connection is unchanged; see `docs/deploy/production.md`. (#465, #335)
- **Compose no longer publishes internal services on all interfaces.** Temporal and its UI (no authentication), TEI, ingestion and metrics, and in the dev stack the datastores, now bind `127.0.0.1`; only the public API (`18000`) stays reachable off-host. **Upgrade:** remote access to the others now needs an SSH tunnel.
- **EPUB and ODT uploads have a limit on expanded size.** A file whose markup expands past 20 MB or 1,000,000 tags now fails ingestion with a clear error. Runs of more than 100 ODF spaces are shortened to 100. (#477)
- **A former workspace owner is no longer re-admitted by upload history.** The PostgreSQL fallback now applies only to workspaces with no Mongo record. **Upgrade:** a workspace whose Mongo record does not name the user as owner or member is no longer accessible to them.
- **Workspace-scoped keys get `403` from `/v1/admin/*`.**
- **Viewers can no longer write eval feedback** (REST `POST /v1/evals/feedback`, MCP `report_feedback`).
- **Conversations can no longer collide across workspaces (#443).** Ids were `conv-<workspace>-<conversation>`, so workspace `team` with conversation `a-notes` could append to workspace `team-a`'s conversation `notes`. New conversations get a hashed id (`convh-<sha256>`), and a workflow rejects turns addressed to another conversation. Existing conversations keep their id; no migration is needed. **Upgrade:** replace all ingestion-svc instances together, because an old and a new instance choose different ids for a new conversation. (#465, #443)
- **Public API metrics no longer leak or grow without bound (#405).** HTTP metrics label requests by route template (`/v1/documents/{document_id}`); paths that match no route are counted as `unmatched`, so scanner probes no longer create new series. `/metrics` moved off the public API port to its own listener on `METRICS_PORT` (default `9090`); `METRICS_PATH` is removed. Request methods outside the standard set are counted as `OTHER`. **Upgrade:** in Compose, scrape `inh-public-api-svc:9090/metrics` from the compose network. In Helm, use pod discovery (the pods carry `prometheus.io/*` annotations; the Service exposes only HTTP) and list your Prometheus in `networkPolicy.metricsScrapers`, which default-deny otherwise blocks. Never publish or proxy the metrics port.
- **CORS credentials default off; app security headers can be disabled (#412).** `CORS_ALLOW_CREDENTIALS` now defaults to `false` (the API authenticates with API-key headers). **Upgrade:** set `CORS_ALLOW_CREDENTIALS=true` if you relied on credentialed CORS. New `SECURITY_HEADERS=off` stops the app setting security headers/HSTS when a proxy owns them. (#412)
- **`TRUSTED_PROXIES` accepts CIDR ranges (#336).** Entries may be IPs or CIDRs (IPv4/IPv6), comma-separated or JSON; invalid entries fail startup. Exact-IP behavior is unchanged. (#336) The client IP is now the right-most `X-Forwarded-For` entry that is not a trusted proxy, so a client cannot forge its address through an appending ingress. Entries with a port (`IP:port`, as Azure Application Gateway sends) or brackets (`[v6]`, `[v6]:port`) are normalized, and a chain where every hop is trusted yields the left-most entry.
- **Text-family uploads containing binary data are rejected (#194).** NUL bytes or many control bytes in the first 8 KiB of a signature-less text type (txt, markdown, csv, json, code, ...) now return the content-type mismatch error; BOM-marked UTF-16/32 and UTF-8/legacy text still pass. (#194)

### Added

- **Jupyter notebook support.** `.ipynb` (`application/x-ipynb+json`) uploads on REST and MCP are indexed cell by cell: markdown, code and short text output are kept; images, HTML and base64 data are dropped. A notebook sent as `application/json` is recognised by its extension. **Upgrade:** notebooks already indexed as raw JSON are re-read as notebooks when refreshed. (#465, #123)
- **Opt-in down-weighting of stale results (#161).** `STALE_RESULT_WEIGHT` (default `1.0`, off) ranks `is_stale` results lower within the returned page, on REST and MCP. `0.5` put the current version of a policy first in 16 of 17 test queries, up from 2 (semantic and hybrid), at a small cost for old documents that are still correct. No result is removed. #161 stays open. See `docs/reference/search-ranking.md`. (#465, #161)
- **Bulk adoption of collections created before the embedding-identity guard (#408).** Uploads into such a workspace fail with `EmbeddingIdentityAdoptionRequiredError`. `make adopt-embedding-identity ALL_WORKSPACES=1` (or `python -m src.services.embedding_adoption --all-workspaces` in the ingestion container) checks every tenant's vector dimension against the configured model and reports; `APPLY=1` / `--apply` stamps the matching collections and adds missing properties. Collections with another dimension or another model are refused and listed. Ingestion now logs `embedding_identity_unstamped_collections` at startup, in `worker` and `standalone` mode. **Upgrade:** if you see that warning, follow `docs/maintainers/embedding-identity-adoption-runbook.md`, then resubmit the dead-lettered documents. (#465, #408)
- **Image OCR for JPEG, WebP, TIFF, and BMP (#120).** Extends the existing
  PNG OCR path (`image_ocr` extractor, optional `ocr` extra, placeholder
  degradation) to `image/jpeg` (`.jpg`/`.jpeg`), `image/webp`, `image/tiff`
  (`.tif`/`.tiff`), and `image/bmp`. Multi-page TIFF iterates frames via
  `PIL.ImageSequence`, joins page text with `## Page N` markers, and caps
  at 50 pages. Magic-byte sniffing covers all four legal TIFF headers via
  `FileTypeSpec.magic_alternates` — both byte orders for classic TIFF
  (`II*\x00` / `MM\x00*`) and for BigTIFF (`II+\x00` / `MM\x00+`). WebP is
  validated as a RIFF container via the new `FileTypeSpec.magic_segments`
  (`RIFF` at bytes 0-3 plus `WEBP` at bytes 8-11), so prose mentioning
  `WEBP` and non-WebP RIFF files such as WAV/AVI are both rejected.
  REST-only; GIF remains out of scope. Docs regenerated from
  `FILE_TYPE_REGISTRY`. EXIF orientation is applied before OCR, MPO JPEGs
  are read, and a TIFF over the page cap says it was truncated. Live Compose E2E tests upload real
  JPEG, WebP, TIFF (including page two of a multi-page file), and BMP images
  and search for their OCR text. (#233, #120)
- **Audio upload + optional ASR.** REST accepts mp3/wav/m4a behind opt-in `asr` extra (`faster-whisper`), placeholder degradation, Compose overlay, ID3-aware mp3 sniff, WAV pinned to `RIFF`+`WAVE` so WebP still passes; MCP rejects audio. (#243, #128)
- **MCP `remember` tool.** Saves a short memory (`text`, optional `conversation_id`, `workspace_id`) through the conversation ingestion path, so agents can store a fact without building a file. Idempotent on retry; on stdio and HTTP; needs `write`. (#308) A new conversation counts toward `max_documents` (a retried standalone memory that already exists does not); a derived conversation document id over 100 characters is rejected before publishing (REST conversation intake too). (#308)
- **MCP tool behaviour annotations.** Every tool now advertises `readOnlyHint` / `destructiveHint` / `idempotentHint` (and `openWorldHint: false`) on `tools/list`. `delete_document`, `delete_chunk` and `edit_chunk` are marked destructive. (#308) `upload_document` and `refresh_stale_source` are marked destructive (they can replace stored content). (#308)
- **Search results expose `metadata.chunking_strategy`** (REST and the MCP profile search tool); null for chunks indexed before the property existed. (#196)
- **Speech-to-text from release images.** Releases publish `ingestion-svc:<version>-asr` (built with `WITH_ASR=1`; `:latest-asr` on finals). `inherent up --asr` or `INHERENT_ASR=1` with `docker-compose.release.yml` runs it, with the `ASR_*` settings and an `asr_hf_cache` model volume; the default image is unchanged. Without the flag, `inherent up` now sets `INHERENT_ASR` empty, overriding a value in the shell. (#430)
- **Per-document `chunking_strategy` on upload.** `POST /v1/documents` (form field), MCP `upload_document` and ingestion `POST /ingest` accept optional `tokens` / `sentences` / `paragraphs`, which overrides the format's default for that document; unknown values are rejected (`422` / tool error). `inh-contracts` adds the shared `ChunkingStrategy` type and an optional `chunking_strategy` on `DocumentUploadMessage` (older messages still parse). The override is stored with the document (migration `026_chunking_strategy.sql`), so refresh keeps it, and re-uploading identical content with a different override reindexes instead of being deduplicated. (#198)
- **`document.deleted` event on document delete.** After `DELETE /v1/documents/{id}`, MCP `delete_document` or a conversation delete removes a document, public-api publishes `core.document.deleted.v1` (`document_id`, `workspace_id`, optional `external_id`, `deleted_at`) so downstream mirrors drop it. Topic: `MQ_DELETE_TOPIC` (empty disables). Best-effort: a failed publish is logged and counted in `document_event_publish_failed_total`; the delete still succeeds. New `DocumentDeletedMessage` in `inh-contracts`. Workspace purge does not emit it yet. (#406) Concurrent deletes of one document produce a single event and a single stats decrement; the publish is bounded by `MQ_DELETE_PUBLISH_TIMEOUT_SECONDS` (default 2). (#406)
- **MCP tool `append_conversation_turns`.** An agent connected over MCP can save real conversation turns with their roles, as `POST /v1/conversations/{id}/turns` does: same service, `write` permission and idempotent `turn_id`. Available on stdio and HTTP; quotas are checked over HTTP only, as for every MCP tool. (#465, #436)
- **`workspace.purged` event.** A verified workspace purge now ends by publishing an event to `core.workspace.purged.v1` (`workspace_id`, `purged_at`), so systems that mirror documents can drop the whole workspace; until now a purge sent nothing. Topic: `MQ_WORKSPACE_PURGED_TOPIC` (empty disables). Best-effort: a failed publish is retried 5 times, then logged, and does not fail the purge. It can arrive twice, so handle it idempotently. **Upgrade:** consumers of `document.deleted` should also handle this event. (#465, #450)
- **Tags on memories and conversation turns, and a search filter for them.** `remember`, `append_conversation_turns` and `POST /v1/conversations/{id}/turns` accept `tags` (at most 10 per turn, 64 characters each). Search over REST and MCP accepts `user_tags` and returns only turns that have one of them; results show `user_tags`. Matching is on the whole tag and ignores case. Saving the same text or `turn_id` again with other tags replaces them; the newest request wins, also when the queue delivers an older one again. Tags are redacted like the text: one that contains a detected credential is dropped. The log line for a malformed conversation message no longer contains the message. **Upgrade:** upgrade ingestion before the public API; an older ingestion service ignores tags. Existing collections get the new property on their next write, without a reindex. (#465, #449)
- **Correlation id crosses the MQ hop.** Every event public-api publishes (upload, refresh, conversation turn, document deleted) carries the request's `correlation_id` (`X-Correlation-ID`, else `X-Request-ID`, else generated). Ingestion binds it into its logs while handling the message and echoes it on `document.processed` / `document.failed`. Optional `correlation_id` on all four `inh-contracts` events; older messages still parse and a malformed id becomes `null` instead of dead-lettering the message. (#411)
- **Bulk retry of dead-letter jobs.** `POST /dead-letter/retry?workspace_id=` on the ingestion API retries a workspace's `pending` jobs, up to `limit` per call (default 50, max 200) with a `next_before_id` cursor, and reports `retried`, `skipped` or `failed` with a reason for each job. It skips documents with chunks that a user added or edited, because a retry replaces them. New job statuses: `superseded` and `expired` (document deleted). (#465, #370)
- **Dead-letter backlog on the ingestion `/metrics`.** `ingestion_dead_letter_jobs{status, kind}` counts unresolved jobs over all workspaces, refreshed every 60 seconds. Every replica reports the same number: aggregate with `max`, not `sum`. (#465, #370)
- **Optional retention for stored chunks of failed runs.** `FAILED_CHUNK_RETENTION_DAYS` (default `0` = off, suggested `30`) deletes the PostgreSQL chunks of documents that failed that long ago and were never indexed. Deleting cannot be undone. Kept: documents that were indexed before, documents whose stored chunks a later run replaced, conversations, edited or hand-added chunks, documents with an open dead-letter job, and chunks written before this version. **Upgrade:** run migration `027_chunk_workflow_run.sql` before starting the new ingestion service (Compose does this itself). (#465, #454)

### Changed

- **System junk files are refused at upload.** `.DS_Store`, `Thumbs.db`, `desktop.ini`, `._*` and `~$*` get a `400` (REST) or a tool error (MCP) with the same reason, whatever content type is declared. (#465, #162)
- **`quality_verdict` reports when nothing returned is relevant (#407).** With the default embedding model, a semantic search whose results all score below a measured floor (`0.78`) now gets `insufficient_evidence` with the new `reason_code` `no_relevant_results`. The floor changes only the verdict, not which results are returned. Other embedding models and `hybrid`/`keyword` searches make no such claim, and about a third of off-topic queries still pass, so #407 stays open. MCP `search_documents`, `search_memory` and vertical-pack search tools now return `quality_verdict` too, and the first two tell agents to check it before citing. See `docs/reference/search-ranking.md`. (#465, #407)
- **Audio uploads have their own 50 MiB cap.** mp3, wav and m4a set `max_size_bytes` (`AUDIO_MAX_SIZE_BYTES` in `inh-contracts`) instead of inheriting the global cap, so raising the global cap no longer admits longer recordings. The effective limit is unchanged; `docs/reference/file-types.md` ("Size limits") lists what 50 MiB holds per encoding. (#431)
- **Releases are verified after publishing.** The GitHub Release goes public only after the published images were pulled, booted with `docker-compose.release.yml` and smoke-tested, and a daily check confirms that tag, changelog, Release, images and the list of new migrations agree. `make release-check` now runs in its own throwaway database (`make test-db`), never in your dev data, and fails without PostgreSQL instead of passing with hundreds of skipped tests. (#465, #375)
- `inherent up` streams Compose download and startup progress to stderr during detached startup; the readiness banner stays on stdout, and the Compose output no longer echoes the API key. (#426)

### Fixed

- **Reindexing a document during a workspace purge no longer brings its data back.**
  `make reindex-orphaned-document` now refuses a purged workspace, and undoes its write if a
  purge started meanwhile. (#465, #450)
- **A workspace purge no longer reports `verified: true` for data it could not check.** When Weaviate was down or failed to delete, the purge counted zero vectors and issued a verified receipt while the vectors stayed. Now an unreachable store fails the purge after 3 attempts: `GET .../purge/{id}` returns the new status `failed`, no `workspace.purged` event is sent, and the workspace keeps refusing writes until the purge is run again. The workspace is marked `purged` only after a verified check. **Upgrade:** run the purge again for every workspace purged while Weaviate was unavailable, or if you are not sure it was available; a deployment without MongoDB must pass `retain_audit_logs: true`. (#465, #450)
- **A purge receipt now says what it did not check.** The receipt and `GET .../purge/{id}` list `checked_stores` and `not_checked`. A store is in `not_checked` when the purge did not count it. A rerun now also updates the receipt's operator, `retain_audit_logs` and `requested_at`. (#465, #450)
- **A workspace purge now deletes the workspace's uploaded files.** Until now it left the original files in object storage, although the runbook suggested otherwise. It deletes every file in `STORAGE_BUCKET` whose key has the form that public-api writes for that workspace, old versions included, and is verified only when nothing is left under the workspace's prefix. The report and the receipt name the checked bucket as `uploaded_files_bucket`; files in a bucket used earlier are not noticed. It fails if storage cannot be reached or refuses, and before deleting anything if some uploads are in another bucket. With `STORAGE_BACKEND` other than `s3`, `uploaded_files` stays in `not_checked`. **Upgrade:** the storage credentials of ingestion need permission to list and delete (see the production guide); without it, every purge fails. To delete the files of workspaces purged before this release, check that `STORAGE_BUCKET` is the bucket public-api uses, then run the purge again; a wrong bucket gives 0 files and `verified: true`. Files in former buckets need a cleanup by hand (see the runbook). A purge that is running during the upgrade leaves the files; run it again afterwards. (#465, #464)
- **Ingestion no longer writes into a purged workspace.** A conversation stays open for a day after its last turn, and the purge did not stop it, so its next flush could write documents, chunks and vectors back. The purge now stops open conversations first, and every write to PostgreSQL or Weaviate is refused once a purge has started. Buffered turns of a purged workspace are discarded; other workspaces are not affected. **Upgrade:** run the purge again for workspaces purged before this release if conversations were in use. (#465, #450)
- **Refreshing a document no longer deletes its metadata.** REST and MCP refresh keep the stored `metadata`; ingestion replaces only what it extracts again. Uploading the file again still replaces it. Metadata already lost cannot be restored. (#465, #191)
- **`Retry-After` no longer sends clients back too early.** It was rounded down, so a rate-limited client that waited exactly as told got a second `429`, and in the last second it was told to wait `0`. `Retry-After` and `X-RateLimit-Reset` now round up. Without `REDIS_URL`, a client under steady use was told to wait `0` until its bucket was full again; it now gets the time to its next free request. With Redis, concurrent first requests can no longer push the end of the window back. (#465, #264)
- **The public API now applies `LOG_LEVEL` and writes JSON logs in production.** Loggers were fixed to their defaults at import, so both settings were ignored by almost every log line. Uvicorn's own lines, unhandled errors included, are JSON too. Console tracebacks no longer print local variables, which could include a caller's API key when the service ran with development dependencies. **Upgrade:** with `ENVIRONMENT=production`, log lines change from console text to the documented JSON; update log parsers that relied on the text. (#465, #264)
- **REST search no longer ignores `min_score` when it retries.** A search that found fewer than two results was retried with `min_score` `0` and could return the matches the caller had excluded. The retry now keeps the caller's `min_score`. **Upgrade:** such a search can now return one result or none. (#465, #407)
- **A document whose uploader has no Weaviate tenant can be deleted (#223).** `DELETE /v1/documents/{id}` answered `503` on every retry when nothing was ever indexed for that user. A tenant Weaviate reports as not found now counts as "no vectors"; any other Weaviate error still aborts the delete. (#465, #223)
- **Vertical-pack tag filters match whole values (#223).** `filters: {"section_type": "pricing"}` also returned chunks whose tags only shared those words, such as `pricing_note=section type`. Works on existing collections without a reindex. Matching is now case-sensitive: use the value as the pack declares it. (#465, #223)
- **Operator scripts now work from the host against a Compose stack (#223).** `make reindex-orphaned-document` could not connect, because the Weaviate gRPC port was fixed to `50051` while Compose publishes `15051`, and `.env` names container-only hosts. New `WEAVIATE_GRPC_PORT` (ingestion, default `50051`); the reindex, index-consistency and identity-adoption scripts switch Compose addresses to the published ports. (#465, #223)
- **Deleting or re-indexing a document no longer removes another document's vectors (#223).** Weaviate matched document ids by word, so deleting `conv-ws-chat` also deleted the vectors of `conv-ws-chat-2`. Both services now compare the full id and delete by object id, on existing collections too, with no reindex. The same fix makes `document_ids` search find a document hidden behind similar ids, stops the index-consistency check from confusing such documents, lets chunk-reuse detection see them (except, in a collection created before this release, when the document's own chunks crowd the first result page), and removes the 10,000-chunk limit of an ingestion-side delete. New collections index `document_id`, `workspace_id`, `user_id`, `content_hash` and `turn_id` as whole values, so a keyword query matches such an id only when it is the whole query. **Upgrade:** run `scripts/check_index_consistency.py --all-workspaces` once to find documents that already lost some or all of their vectors, then `scripts/reindex_orphaned_document.py` for each. (#465, #223)
- **A failed clean-up no longer leaves old chunks searchable after a re-index (#223).** When deleting a document's old vectors failed, ingestion logged it, wrote the new ones and reported success. The step now fails and is retried; if every retry fails, the document is marked `failed`. `scripts/reindex_orphaned_document.py` likewise writes nothing and reports the document as skipped. (#465, #223)
- **Re-indexing into a collection with an unknown or different embedding model no longer deletes the old vectors first (#223).** The write was refused only after the delete, so the document lost the vectors it still had. Ingestion and `scripts/reindex_orphaned_document.py` now check first and remove nothing; the script also checks that the embedding service answers. (#465, #223)
- **The index-consistency check also reports documents that lost only some vectors (#223).** It compares the number of vectors with `chunk_count` and prints both. (#465, #223)
- **MCP tool results now carry `structuredContent`.** Successful `search_documents`, `search_memory` and every other tool with a structured payload return it as `structuredContent` (stdio and HTTP), so `event_id` is readable at `structuredContent.event_id`. Text content is unchanged. (#409)
- **Failed OCR or transcription now marks the document `failed` instead of `processed` (#428).** With the `ocr`/`asr` extra installed, a corrupt or undecodable image or audio file, an OCR error, or an ASR model-load failure no longer indexes the `[image: …]`/`[audio: …]` placeholder as the document's text; the document fails with the cause in `error_message` (model-load failures retry first). The placeholder is now used only when the extra (or the `tesseract` binary) is missing, or when OCR/ASR finds no text.
- **Image OCR is bounded per document (#432).** Each page gets a Tesseract timeout (`OCR_PAGE_TIMEOUT_SECONDS`, default 60), each document an OCR time budget (`OCR_DOCUMENT_TIMEOUT_SECONDS`, default 240), images above `OCR_MAX_IMAGE_PIXELS` (default 50M) are rejected before decoding, and at most `OCR_MAX_CONCURRENCY` (default 2) pages are OCR'd at once per worker. A multi-page TIFF keeps its other pages and marks a skipped one; a document left with no text fails (`ImageOcrTimeout` / `ImageTooLarge`).
- **Audio transcription no longer starves other documents and heartbeats (#429).** Audio `extract_text` runs on a dedicated `<TEMPORAL_TASK_QUEUE>-asr` task queue, polled one file at a time by a second Temporal worker in every ingestion worker process, so queued audio holds no main-queue activity slot and its wait no longer counts against the 60-minute timeout. The activity heartbeats per segment (2-minute `heartbeat_timeout`), so a dead worker is detected in minutes; it also heartbeats while the file downloads from storage, and storage reads no longer block the worker's event loop. In-flight workflows replay with their old options. **Upgrade:** deploy the new worker before (or with) workflows that schedule audio; a custom worker that registers only the main queue must also poll `<queue>-asr`.
- **A transient storage miss right after upload no longer dead-letters the document (#415).** `fetch_document` now retries up to 6 times (2s backoff doubling to 30s, about 60s window, was about 6s), so S3-compatible read-after-write lag resolves before the failed completion and dead-letter row are produced. Later success already resolved dead-letter rows. (#415)
- **Prose chunking no longer emits chunks over the size/embedding budget (#227).** `_chunk_by_sentences` and `_chunk_by_paragraphs` now split a single oversized sentence or paragraph on whitespace (hard split only when there is none), and the joiner between units counts toward the budget, so no prose chunk exceeds `max_size` and TEI no longer silently truncates tails. Header-block prose (e.g. `.eml`) chunks the body only and re-injects the header unchanged. (#227)
- **Conversation memory counted only the first flush per run in workspace stats (#381).** `workspace_stats_ledger` was keyed on the workflow run, so every flush after the first within a `continue_as_new` segment was dropped. `ConversationMemoryWorkflow` now keys each flush's increment on `<run_id>:flush-<n>` (deterministic, so an activity retry of one flush still counts once). No migration: the key column is already `TEXT`; `DocumentIngestionWorkflow` is unchanged. (#381)
- **Redis MQ poison-message drops are now counted.** `ingestion_mq_messages_dropped_total{stream}` increments when a message exceeds the max-delivery cap (#182).
- **Ingestion business metrics now increment.** `ingestion_workflow_runs_total`, `ingestion_workflow_duration_seconds`, `ingestion_chunks_created_total` and `ingestion_documents_processed_total` are recorded by the completion activity in the worker process (#411).
- **Search `include_context` `total_tokens` is no longer always 0.** Matched chunks are estimated from content (same formula as ingestion), since `token_count` is not a Weaviate property. (#410)
- **Conversation turns are no longer dropped after a conversation's first workflow run (#444).** A conversation continues in a new run after 24 h idle and after every `CONVERSATION_CONTINUE_AS_NEW_TURNS` (default 500) turns, but the new run never took ownership of the document, so its turns were discarded while the API reported success. Each run now claims the document first, a skipped store is dead-lettered, a turn an earlier run already stored is not stored twice, turns that arrive while a run hands over or finalizes are kept, and deleting a single chunk no longer makes the next turn disappear. `turn_count` now counts stored turns only. Turns dropped before this fix are not restored. (#465, #444)
- **Saving the same memory or turn again after deleting its conversation now stores it (#445).** It was discarded as a duplicate while the conversation's workflow was still running (up to 24 h). (#465, #445)
- `/health/ready` on the public API no longer reports a stale package version: `inh-public-api-svc` is versioned in lockstep with ingestion and the CLI. The ingestion `/health` route and OpenAPI version read the installed package version instead of a hard-coded `0.6.0`. (#410)
- **A release can no longer report the wrong version.** `inh-ingestion-svc`, `inh-public-api-svc` and the CLI now carry the version of the released images, so `/health/ready`, `whoami` and the ingestion `/health` report the engine that runs. Publishing refuses a tag that does not match the package versions, their `uv.lock` files and the newest changelog release. The already published `0.9.0` images still report `0.6.0`; this release fixes that. (#465, #410)
- Document deletion now removes all matching Weaviate batches before dropping metadata, keeping incomplete deletes retryable (#437, #413)
- **Retrying a dead-letter job no longer replays outdated content or corrupts its state.** A job whose document is known to be deleted, was repaired or has a newer failure is closed instead of replayed (`409`). The started run checks this again, so an upload that finishes in between is not overwritten. A failed conversation flush or an invalid message now returns `409`; before, the retry reported success, left the job `retrying` forever and recorded a duplicate. A retry that fails again keeps its `retry_count` on the new job and closes the old one as `superseded`. A retried document keeps its uploader and source link. (#465, #370)
- **Outdated dead-letter jobs no longer stay `pending` forever.** Every 60 seconds the ingestion worker closes jobs whose document was later ingested successfully (`resolved`), failed again (`superseded`) or was deleted (`expired`). A job is only `expired` if the document is known to have existed when the job was recorded. Jobs are kept, only their status changes. **Upgrade:** the pending count can drop after the first start. Jobs from older versions whose document was deleted stay `pending`; close them with `POST /dead-letter/{job_id}/abandon`. (#465, #370)
- **Long ingestions no longer lose their intermediate data after 1 hour.** The cleanup of old staging rows also deleted rows of runs that were still open, so a later retry failed with `No chunks found in staging` and the document was marked `failed`. The cleanup now asks Temporal whether a run is over and never touches open runs. (#465, #370)
- **Images waiting for an OCR slot no longer time out (#446).** Image `extract_text` runs on its own task queue, `<TEMPORAL_TASK_QUEUE>-ocr`, which every ingestion worker polls for up to `OCR_MAX_CONCURRENCY` images at once. Waiting images stay on the Temporal server and no longer hold extraction threads that PDFs and other documents need. (#465, #446)
- **Ingestion metrics are recorded when the completion event can't be published (#447).** With Redis down for every attempt, finished documents were missing from `ingestion_workflow_runs_total` and the related metrics. A new counter, `ingestion_completion_publish_exhausted_total`, counts the events that were given up on. (#465, #447)
- **Long email header lines are fully searchable (#448).** Header text past 200 characters per line, such as a long Subject or recipient list, was not indexed. It now gets its own chunks ahead of the body. Re-ingest existing documents to benefit. (#465, #448)

### Removed

- **Cloud deploy recipes.** `infra/azure`, `infra/hetzner`, the Helm charts (`charts/`), `scripts/deploy-azure.sh`, the k6 load test, the Azure and Hetzner deploy guides, and their CI workflows are no longer part of this repo. It now ships the engine, the Compose stacks, the CLI, and the generic production checklist (`docs/deploy/production.md`). **Upgrade:** if you deployed from these recipes, pin a copy from tag `v0.9.0`.

## [0.9.0] — 2026-11-01

### Added

- **MCP `create_workspace` tool: create a workspace from Claude.** Takes `name` and optional `description`; needs OAuth sign-in (the token `sub` is the Clerk user id) and `kb:write`. Workspace-scoped keys and plain API keys are refused. The engine delegates to the host app (`POST $INTG_SVC_URL/internal/workspaces` with `X-Service-Secret`), which owns ownership and plan limits; plan-limit messages pass through, host outages become "try again later". New settings `INTG_SVC_URL`, `ENGINE_SERVICE_SECRET` (masked), `INTG_SVC_TIMEOUT_SECONDS`; unset = tool unavailable. Tool counts: 20 on stdio, 16 on HTTP. See `docs/reference/mcp-tools.md` (#418).

### Fixed

- **OAuth identity: an unlinked subject is now diagnosable (#424).** The `tools/call` error for a token whose `sub` maps to no user now names `OAUTH_SUBJECT_LOOKUP_FIELD` (the production path) alongside `OAUTH_USER_ID_CLAIM` and `OAUTH_SUBJECT_USERS`, and a lookup that matches nothing logs `oauth_identity_not_found` (no subject in the log). Behaviour is unchanged otherwise.

## [0.8.0] — 2026-10-24

### Added

- **Workspace members and roles: a user can act on a workspace they own or belong to (prime#331).** `inh-public-api-svc` now reads an optional `members: [{user_id, role, added_at, added_by}]` list on the Mongo `workspaces` document. Owner (`workspaces.user_id`) and members can list/read/search the workspace; roles are `owner`/`admin`/`member` (read + search + write) and `viewer` (read + search only). The role narrows the credential: a `viewer` whose API key or OAuth token has `write` is still refused on every write (upload, delete/edit documents and chunks, conversation and eval writes) on REST (`403`) and MCP (all six write tools), enforced in one place, `get_authorized_workspace_ids(..., permission="write")` (REST: `resolve_workspace_write`). A workspace-scoped key bound to a workspace its user is only a member of works, under the same role rule. Nothing is cached, so removing a member in Mongo revokes access on the next request, and the Postgres upload-history fallback does not re-admit a removed member of a workspace that has a `members` field. Workspaces without `members` behave exactly as before; an unknown role grants nothing. `DatabaseService.user_owns_workspace_in_mongo` is renamed `user_can_access_workspace_in_mongo(user_id, workspace_id, *, write=False)` (still Mongo-only, still raises on Mongo failure, #138), with new `get_workspace_role_in_mongo` and `get_read_only_workspace_ids_in_mongo`. `inh-ingestion-svc` has no per-user ownership check and needed no change. **The workspace owner's user id is the data-plane identity**, so every member sees the whole workspace: uploads (document and conversation intake), search on REST and MCP (including vertical-pack tool profiles), context expansion and eval replays use the owner's Weaviate tenant (`src/services/data_plane.py`, resolved live from `workspaces.user_id`; workspaces with no Mongo record keep the caller's id). The caller stays the identity for audit events, eval capture/feedback, quotas, `whoami` and the new additive `uploaded_by`: `processed_documents.uploaded_by` (migration 025), and an optional `uploaded_by` on `DocumentUploadMessage` and `ConversationTurnMessage` in `inh-contracts`. `inh-ingestion-svc` now resolves the tenant owner from Mongo for every `document.uploaded` event and `POST /ingest` (carrying the event's `user_id` as `uploaded_by`), so the platform's own events land in the owner's tenant too; a workspace missing from Mongo keeps the event's `user_id`, and `WORKSPACE_OWNER_LOOKUP_ENABLED=false` turns the lookup off for Mongo-less deployments. See `docs/access-control.md`. (prime#331)
- **OAuth subject to Inherent user via a Mongo lookup (prime#329).** A verified OAuth token's `sub` (e.g. a Clerk user id) can now be mapped to an Inherent user by looking it up in a Mongo collection: `OAUTH_SUBJECT_LOOKUP_COLLECTION` (e.g. `users`), `OAUTH_SUBJECT_LOOKUP_FIELD` (e.g. `clerk_id`), `OAUTH_SUBJECT_LOOKUP_ID_FIELD` (default `_id`, ObjectId stringified), `OAUTH_SUBJECT_LOOKUP_DELETED_FIELD` (default `deleted_at`). Resolution order is now claim (`OAUTH_USER_ID_CLAIM`) > Mongo lookup > static map (`OAUTH_SUBJECT_USERS`) > none. Exactly one live match resolves; more than one, or only a soft-deleted match, does not resolve (and does not fall through to the static map); no match falls through. Uncached, one indexed read per `/mcp` request, so a deleted user stops resolving on the next request. A Mongo failure fails closed with `503` instead of falling through to the static map. Names are validated as simple identifiers at startup; all unset keeps today's behaviour. `resolve_oauth_user` and `Principal.from_oauth_claims` are now async. See `docs/reference/mcp-tools.md` ("Connecting claude.ai") and `docs/reference/configuration.md`. (prime#329)
- **Usage-based ranking boost: reused chunks rank higher, per-workspace opt-in (#394).** When a newly ingested or re-ingested document contains a section that closely matches an existing chunk from an OLDER document in the same workspace, `inh-ingestion-svc` now detects that near-duplicate (cosine similarity ≥ 0.92 by default, confirmed by a cheap text-similarity check) and bumps the OLDER chunk's `reuse_count` — idempotently: re-ingesting the same unchanged document never double-counts (dedupe key: source chunk × reusing document × reusing chunk's own content hash). Off by default; a workspace opts in via `WORKSPACE_REUSE_DETECTION=ws_a,ws_b`. `document_chunks` gains `reuse_count`/`last_reused_at` (migration 024) mirrored onto a Weaviate `reuse_count` numeric property (same additive-property pattern as #390's `tags`). `inh-public-api-svc`'s `SearchService` applies a bounded boost after fusion — `score * min(1.5, 1 + weight * log1p(reuse_count))` — for semantic/hybrid/keyword alike, re-sorting afterward; `weight` is configured per workspace via `WORKSPACE_REUSE_BOOST=ws_a=0.1,...` (same shape as #391's `WORKSPACE_HYBRID_ALPHA`). Unset (the default) means zero boost and byte-for-byte identical ranking to before this feature existed. `SearchResult.reuse_count` is now exposed for transparency. See `docs/reference/search-ranking.md` and `docs/reference/configuration.md`. (#394)
- **Full workspace purge, operator-triggered and idempotent (#395).** `POST /admin/workspaces/{id}/purge` (guarded by the existing `INGESTION_API_KEY`, the same secret every other mutating ingestion route already requires) starts a Temporal `PurgeWorkspaceWorkflow` that stops new writes first (marks the workspace `purging` — `ensure_workspace_ready` now refuses ingest for it — then cancels any in-flight ingestion), then deletes the workspace's data from every store: PostgreSQL (`processed_documents`+cascaded chunks, `dead_letter_jobs`, `ingestion_events`, `redaction_audit`, `workspace_stats_ledger`, the eval_* tables, `workspace_metadata`), the whole Weaviate collection, and — by default — Mongo `audit_logs` (skippable per-run via `retain_audit_logs: true` for a compliance hold; see the runbook for the trade-off). API keys scoped to the workspace are revoked, not deleted, so access history stays visible. Every step is independently idempotent; `GET /admin/workspaces/{id}/purge/{purge_workflow_id}` returns a `{store: remaining_count}` verification report plus a durable, content-free receipt (counts and identifiers only, never document text) proving the purge. See `docs/maintainers/workspace-purge-runbook.md`. (#395)
- **Every retrieval-returning query attributed to its caller, on every surface (#393).** Before this, only REST's `POST /v1/search` published an audit event — every MCP tool call (stdio, HTTP API-key, HTTP OAuth) published nothing at all. Every MCP tool that returns retrieved chunk content (`search_documents`, `search_memory`, `get_citations`, `get_document_context`, `list_chunks`, and every vertical-pack profile tool) now publishes one audit event per call, for both API-key and OAuth callers, including denied and errored calls — wired at one choke point per transport (`src/mcp_server/audit.py`'s `dispatch_and_audit`/`audit_denied`) rather than one publish call per tool handler, so a new retrieval tool is covered by marking its registry entry rather than editing its handler. The audit event gains additive attribution fields — `principal_type` (`api_key`|`oauth`), `principal_id` (the key id or OAuth subject, never the token), `surface` (`rest`|`mcp`), `tool_name`, `workspace_ids`, `outcome` (`ok`|`error`|`denied`) — present on every new event and simply absent on any event published before this change; every existing field keeps its exact prior meaning. `inh-ingestion-svc`'s Mongo writer persists the new fields additively. See `docs/reference/audit-log.md` for the full field list. (#393)
- **Per-workspace MCP tool profiles + claude.ai OAuth discovery audit + OAuth tool execution (#392).** A vertical pack's `tools:` profiles (#390) are now served as real MCP tools on the Streamable HTTP transport: for a caller whose authorized workspace set has exactly one member and that workspace is bound to a pack, each `ToolProfile` becomes a named tool with a generated `inputSchema` (required `query`, optional `limit` bounded by `default_limit`/`max_limit`, one optional parameter per `filters` field — an `enum` tag field gets a JSON Schema `enum`), dispatched through the same search path `search_documents` uses and returning the same structured shape (text, section heading, tags, `source_url`, document id/title, score). A caller authorized for zero or several workspaces (even sharing one pack) gets no profile tools — the documented "simplest safe" rule, since there is no single workspace a bare call would unambiguously mean; a caller with no bound pack sees exactly today's tool list, byte for byte. HTTP only — stdio has no per-connection caller identity to resolve a workspace from. A profile tool name colliding with a built-in tool name is skipped with a logged warning, never registered and never a load-time error. `search_documents`/`search_memory` now also accept the `filters` shape REST's `SearchRequest` has had since #390 (previously silently dropped). `TagFilterError` (an unbound workspace, or an unknown filter field) surfaces as a plain `"Error: ..."` tool result on every affected surface, never an unhandled exception. Spec audit against the MCP authorization spec (2025-06-18): added the RFC 9728 path-suffixed metadata document (`/.well-known/oauth-protected-resource/mcp`, serving the identical document, same `OAUTH_ENABLED` gate) that some clients (including claude.ai's custom connectors) probe directly; everything else audited (resource/audience exact-match, `WWW-Authenticate` challenge shape, expired/wrong-issuer/wrong-audience/`alg=none` token rejection, CORS) was already compliant. **OAuth callers can now execute tools, including tool profiles** — #295 shipped OAuth authentication with every `tools/call` permanently answering "not yet available"; two new settings, `OAUTH_USER_ID_CLAIM` (a claim on the token itself, checked first) and `OAUTH_SUBJECT_USERS` (a static `sub=user_id` operator mapping, the same config-first shape as `WORKSPACE_VERTICAL_PACKS`), link a verified token's subject to an Inherent user — both default empty, so an unconfigured deployment is completely unaffected. Once linked, the OAuth caller runs through the exact same identity-shaped path an API key does: unscoped workspace access via `get_authorized_workspace_ids`, permissions derived from the token's own granted scopes (a read-only token cannot reach a write-permission tool), and the same tool-profile workspace-resolution rule. An unmapped subject still gets a clear, honest rejection (distinct from `insufficient_scope`) rather than a fabricated identity. See `docs/reference/vertical-packs.md`'s "MCP tool profiles" section and `docs/reference/mcp-tools.md`'s "Connecting claude.ai" section for the operator-facing setup. (#392)
- **Source links on every search result + a dataset-driven retrieval eval harness (#391).** Every search result, citation, and MCP `search_documents`/`get_citations`/`explain_lineage` output now carries `source_url` — the connector-supplied link to the ORIGINAL file in its source system (e.g. a Drive `webViewLink`), distinct from the existing `source_uri` (this engine's own stored copy). Threaded end to end: `inh-contracts`' `DocumentUploadMessage` gains `source_url` (sanitized — http/https only, length-capped, `javascript:`/etc. rejected — via the new `inh_contracts.source_url` module; a bad value degrades to `None`, it never fails an upload), accepted at both `inh-ingestion-svc` entry points (REST `POST /ingest` and the MQ `document.uploaded` event), persisted on `processed_documents`/`document_chunks` (migration 022) and denormalized onto each Weaviate chunk, and surfaced on `SearchResult`/`Citation`/`LineageResponse` in `inh-public-api-svc`. A new `inherent eval run --dataset <file> [--k N] [--min-hit-rate F] [--workspace <id>] [--json]` CLI command (see `docs/reference/retrieval-evals.md`) runs a YAML dataset of `{query, expected_ids, filters?}` cases against `POST /v1/search` on any deployment and reports hit@k + MRR, exiting non-zero below `--min-hit-rate` — CI-runnable, and usable by any vertical pack. `hit_at_k`/`mrr` (and the pre-existing `recall_at_k`/`ndcg_at_k`) moved to `inh_contracts.ranking_metrics` so the CLI (which cannot import a service's private `src` package) and `inh-public-api-svc`'s own eval runner share one implementation; `inh-public-api-svc/src/services/ranking_metrics.py` re-exports it unchanged. Hybrid search's fusion weight `alpha` can now also be set per workspace via `WORKSPACE_HYBRID_ALPHA=ws_a=0.3,ws_b=0.5` (same config-based shape as `WORKSPACE_VERTICAL_PACKS`); a request's own explicit `alpha` always overrides it, and an unconfigured workspace is unaffected (global default 0.7, unchanged). (#391)
- **Vertical packs: generic core, domain config supplied by a separate pack repo (#390).** Core has no domain terms baked in anywhere — a "vertical pack" supplies chunking rules, a tag schema (with optional per-value keyword/regex `rules`), tagger examples, and MCP tool profiles via a `vertical.yaml` manifest. `inh-contracts` gains the pack contract/loader (`load_vertical`) and discovery (`discover_packs` off a `VERTICAL_PACKS_DIR`, `discover_entry_point_packs` off the `inherent.verticals` entry-point group) — both feature-off by default. `inh-ingestion-svc` gains a `numbered_sections` chunking strategy (a new, pack-driven precedence level below the explicit per-document override) and a pluggable `Tagger`/`RulesTagger` chunk-tagging activity that writes tags into chunk metadata and a filterable Weaviate `tags` TEXT_ARRAY property. `inh-public-api-svc`'s `SearchRequest` gains `filters` (field → value/values) applied on top of `document_ids` across all search modes, validated against the workspace's bound pack. Workspace → pack binding for a hand-onboarded pilot is now wired end-to-end via one operator setting, `WORKSPACE_VERTICAL_PACKS` (`ws_abc=support,ws_def=handbook`), read identically by both services and resolved outside workflow code (Temporal determinism, #38); malformed entries fail the service to start. Every existing workspace/document/collection with no pack bound is completely unaffected. See `docs/reference/vertical-packs.md`. (#390)

### Changed

- DOCX/PDF extraction now preserves document structure instead of flattening it: DOCX walks paragraphs and tables in document order, keeps each heading on its own line, resolves automatic outline/list numbering (decimal, letter, roman, bullet) inline, and renders tables as markdown tables; PDF extraction keeps per-page line breaks intact and conservatively rejoins line-wrap hyphenation. (#389)

### Fixed

- **MCP `list_workspaces` returned `name: null` (bare UUIDs) for workspaces.** The tool only read `workspace_metadata.metadata.name`, which is usually empty; the canonical name is Mongo `workspaces.name`. It now reads Mongo first (new best-effort `DatabaseService.get_workspace_names_in_mongo`, falls back to the metadata name, then `null`; a Mongo failure degrades to ids instead of failing the listing). Authorization is unchanged.
- **`GET /admin/workspaces/{id}/purge/{job}` returned HTTP 500 for every completed purge (#395, #399).** The route read the workflow result through an untyped Temporal handle, which decodes the result to a plain dict, so `result.residue` raised; it now requests `PurgeWorkspaceResult`. Found by the pilot-flow compose E2E.
- **Search results and pack MCP profile tools never carried a section heading (#390, #392, #399).** The chunker's per-chunk `section_heading` reached Postgres only; `inh-ingestion-svc` now also writes it to a new Weaviate `section_heading` property (added to existing collections by the existing reconcile step) and `inh-public-api-svc` selects it, so `metadata.section_heading` and the profile tool's `section_heading` are populated. Upgrade `inh-ingestion-svc` before `inh-public-api-svc`, as with every earlier chunk property.
- **Audit events dropped `returned_chunk_ids` on the way into Mongo `audit_logs` (#41, #393, #399).** The public API publishes the ids on every retrieval event, but the ingestion-side writer never stored them; they are now persisted (empty list when absent).

## [0.7.1] — 2026-09-28

### Security

- **Empty-string workspace scopes now raise instead of silently widening a
  query (#212).** Three `inh-ingestion-svc` methods guarded a WHERE clause
  with a bare `if workspace_id:`, which is falsy for `""` and so dropped the
  filter entirely -- the same fail-open shape #177 closed in
  `get_dead_letter_jobs`. `WeaviateService.search_chunks` and
  `DatabaseService.get_processing_stats` now reject a blank scope outright
  (neither has a legitimate unscoped meaning; `get_processing_stats`'s
  `workspace_id` is mandatory as a result), while
  `DatabaseService.get_documents_by_tenant` keeps `None` as a deliberate
  tenant-wide opt-out and rejects only `""`. None of the three was reachable
  from an HTTP route, so this closes a latent shape rather than an active
  vulnerability.
- **Per-identity entitlement quotas (#309) now also enforced on REST v1
  writes, not just MCP (#365).** `check_quota` previously had exactly two
  call sites, both in the MCP dispatcher; `POST /v1/documents` and
  `POST /v1/conversations/{id}/turns` went straight from auth to intake, so a
  principal with `max_documents`/`writes_per_day` configured was unrestricted
  over REST. Both routes now call `check_quota` before intake and render a
  denial as REST's existing 429 `RateLimitError` contract. No-op for the
  shipped default (`NullEntitlementsProvider` = unlimited for everyone).
- **`max_documents`'s check-then-act race documented and pinned by test
  (#366).** `_check_max_documents`'s unlocked `SELECT COUNT(*)` and the
  later, separate write that increments it are not atomic; concurrent
  callers at the boundary can both pass. Left unfixed by design (moving
  enforcement past the S3 upload in `document_intake.py` is a real,
  out-of-scope design change) but now documented at the check site with its
  bound (overshoot <= concurrent racing callers) and pinned by
  `TestMaxDocumentsRace`. Unreachable in the shipped default, same as #365.

### Fixed

- **Helm chart pulls MinIO from quay.io (#384, #383).** MinIO removed the
  `minio/minio` and `minio/mc` repositories from Docker Hub, so a fresh
  `helm install`/upgrade or pod reschedule on the Azure prod profile hit
  `ImagePullBackOff` on the MinIO StatefulSet and bucket-init Job.
  `charts/inherent/values.yaml` now points both at `quay.io/minio/*` (same
  pinned tags). Clusters overriding `minio.image.repository` /
  `minio.mcImage.repository` must update the override. docker-compose is
  unaffected (it runs `s3rver`, not MinIO).
- **`_delivery_count` and five sibling Redis MQ guards survive `python -O`
  (#256).** Bare `assert self._redis is not None` statements are stripped
  under `-O`/`PYTHONOPTIMIZE=1`, moving the failure from a clear assertion to
  an `AttributeError` frames away from the cause. All six now raise
  `RuntimeError` naming the violated boundary.
- **PPTX speaker-note extraction reports object-model drift instead of
  swallowing it (#255).** `_pptx_slide_notes` reads python-pptx attributes
  via `getattr` (the library ships no usable stubs), which made a renamed or
  removed attribute indistinguishable from a slide that legitimately has no
  notes. A missing attribute now logs a warning naming it; a real
  `has_notes_slide=False` stays silent. Extraction still never fails a
  document over one slide's notes.
- **Embedder truncation comment no longer cites a model the stack does not
  run (#201).** `inh-public-api-svc`'s `embed_passage` documented "TEI's
  256-token cap" while `EMBEDDING_MODEL_ID` defaults to
  `BAAI/bge-small-en-v1.5`, whose real ceiling is 512 -- a comment naming the
  wrong token budget for anyone reasoning about chunk sizing from it. It now
  points at `EMBEDDING_MAX_TOKENS` as the source of truth, and a test pins
  that default against the default model's limit so the two cannot drift.
- **`workspace_metadata.document_count` no longer drifts permanently low
  after a conversation is deleted and re-ingested (#364).**
  `ConversationMemoryWorkflow` decided `document_delta` from workflow-local
  `self._document_created`, which stayed `True` forever once set -- a
  `DELETE /v1/conversations/{external_id}` removes the `processed_documents`
  row without terminating the still-running workflow, so the next flush's
  `INSERT ... ON CONFLICT` inserted a brand-new row but the stale flag still
  produced `document_delta=0`, under-counting the workspace's document total
  for good. `document_delta` is now derived from the database's own
  insert-vs-update signal (`(xmax = 0)` on the upsert, threaded out via
  `StoreDocumentOutput.document_row_inserted`), mirroring the #110 fencing
  check's shape of pushing the decision into the transaction that can see
  it.
- **`ConversationMemoryWorkflow` no longer loses buffered turns when a flush
  activity fails (#363).** `_flush` cleared the turn buffer before running
  redact/chunk/store/stats with nothing catching a failure, and with no
  `retry_policy` on `start_workflow` an exhausted activity retry (e.g.
  `redact_turns`, `maximum_attempts=1` by design) put the whole workflow
  execution into a terminal Failed state -- silently discarding every
  buffered turn after the caller had already received `202 Accepted`. A
  failed flush is now dead-lettered into the existing `dead_letter_jobs`
  table (`record_dead_letter`, widened by a per-batch `dedup_key` -- see
  migration 021 -- so one long-lived conversation run can dead-letter more
  than once without colliding with itself) with enough identifiers and, when
  safe, already-redacted text to replay the batch by hand; a failure at
  `redact_turns` itself stores no raw text (see `redact.py`'s "ONE AND ONLY
  place" invariant) and points at Temporal's own signal history instead. If
  the dead-letter write itself also fails, the workflow logs CRITICAL rather
  than crashing, and keeps running so later turns still flush normally.

### Changed

- **`make type-check` covers all four Python packages (#360).** It ran mypy
  for only `inh-public-api-svc` and `inh-cli` while CI's matrix typechecks
  all four, so the documented pre-push gate was strictly weaker than CI --
  #357 shipped a real ingestion-svc type error that passed locally, failed
  CI, and skipped the Test and coverage steps behind it. A parity guard test
  now fails if a package CI typechecks is absent from the target.
- Legacy `.xls`/`.ppt` upload rejections now add a bespoke sentence naming the modern replacement (`.xlsx`/`.pptx`) on top of the existing generic supported-types message, on both REST and MCP (#192).
- REST uploads declaring the generic `application/octet-stream` now store the resolved spec's specific `content_type` label (e.g. `text/x-go` for a `.go` file) instead of the generic string verbatim, matching what MCP already stores for the identical file; a specific declared type is still preserved verbatim on both surfaces (#211).
- `inherent` CLI ships as `0.7.1` on PyPI via the per-package Trusted Publisher environments, after the `0.7.1rc1` TestPyPI dry run (#398, #397, #388, #386).

### Removed

- **Legacy `DocumentProcessor` / `src/services/processor.py` deleted (#185).** The pre-Temporal synchronous ingestion pipeline was dead code (no runtime entrypoint imported it, per its own deprecation docstring from #23) carrying a duplicate file-type dispatch chain and `errors="ignore"` decoding already superseded by the live `FILE_TYPE_REGISTRY`-driven Temporal activities; its OCR/extraction test coverage was confirmed fully duplicated by `test_image_ocr.py`'s `TestActivityImageOCR`, `test_extraction_by_type.py`, and `test_temporal_activities.py` before deletion, so `processor.py` and its processor-only tests (`test_processor.py`, `test_processor_extraction.py`, `test_processor_backend.py`, `test_integration.py`, and the `TestProcessorImageOCR` / `TestProcessorCompletionPublishing` classes) were removed with no coverage loss.

## [0.7.0] — 2026-09-11

### Fixed

- **Conversations are exempt from the `is_stale` freshness rule (#306
  follow-up).** `is_stale` (#42) compares a chunk's `ingested_at` against
  `FRESHNESS_MAX_AGE_DAYS`, a rule written for documents whose chunks are all
  re-stamped together — a re-upload or refresh resets every chunk at once, so
  an old timestamp really does mean "nothing re-ingested since". A
  conversation does not have that shape: `ConversationMemoryWorkflow` appends
  each flush's NEW chunks (`append=True`) and leaves earlier flushes' chunks
  untouched by design, so an active conversation's opening turns would age
  past the threshold and read `is_stale=true` while nothing about them is
  stale — with no re-upload or refresh path to clear the flag. The shared
  `SearchService._compute_is_stale` now takes optional `content_type` /
  `document_type` signals and resolves a conversation chunk to
  `is_stale=False` at any age, on BOTH read paths (`POST /v1/search` and
  `GET /v1/documents/{id}/lineage`, which already shared this method). The
  search query selects the chunk's `content_type` property so the signal
  reaches it. File documents are unchanged: a caller passing neither signal
  gets the pre-existing behavior exactly. `CONVERSATION_CONTENT_TYPE` moved to
  the shared `inh_contracts.conversation` module (alongside the
  `document_type` values) so the writing service (`inh-ingestion-svc`) and the
  reading service (`inh-public-api-svc`) cannot drift.

### Added

- **Conversation ingestion: `/v1/conversations` API + signal-driven
  `ConversationMemoryWorkflow` (#306).** A conversation is append-only and
  grows, which `POST /v1/documents` cannot serve without either flooding the
  embedding pipeline with per-turn documents or re-chunking/re-embedding the
  whole history on every turn. `inh-public-api-svc` adds
  `POST /v1/conversations/{external_id}/turns` (202, batch append, idempotent
  per `turn_id`), `GET /v1/conversations/{external_id}` (turn/chunk counts,
  last flush time), and `DELETE /v1/conversations/{external_id}` (cascades
  chunks + vectors, reusing `delete_document_everywhere` unmodified) —
  `src/api/v1/conversations.py` / `src/services/conversation_intake.py` /
  `src/models/conversation.py`. POST publishes ONE MQ message PER TURN to the
  new `core.conversation.turn.v1` topic (`ConversationTurnMessage`,
  `inh_contracts.events`, mirroring `DocumentUploadMessage`) — public-api
  still never talks to Temporal directly.
  `inh-ingestion-svc`'s new `ConversationMemoryWorkflow`
  (`src/temporal/workflows/conversation_memory.py`) is signaled via
  `signal_with_start` with `WorkflowIDConflictPolicy.USE_EXISTING` (not
  `TERMINATE_EXISTING` like the document path — a later turn must add itself
  to the running conversation, never kill and restart it), buffers turns, and
  flushes on a size-or-idle debounce (`wait_condition`, both configurable) —
  the embedding-pipeline protection this issue exists for. Each flush runs
  `redact_turns` (#307) → `chunk_conversation` (new, turn-aware: never splits
  across a turn boundary, stamps `turn_index`/`role`/`ts`/`client` per chunk)
  → `store_in_postgresql`/`store_in_weaviate` with a new `append=True` mode
  (`StoreDocumentInput.append`, threaded through
  `DatabaseService.store_processed_document` and the Weaviate store path) →
  `update_workspace_stats`. `append=True` is additive growth (skip the
  destructive full-replace delete; grow `chunk_count`/`text_length`/
  `size_bytes` instead of overwriting them) so previously-flushed turns
  survive every later flush; `append=False` (the default) is byte-identical
  to `DocumentIngestionWorkflow`'s existing behavior. `continue_as_new` fires
  every 500 turns; 24h with no new turns finalizes the conversation and
  publishes `core.document.processed.v1`. `chunk_conversation` reads turn
  text ONLY from `redact_turns`'s output, never the workflow's raw
  pre-redaction buffer — the flush pipeline ordering is a security property,
  not just an ordering convenience. Migration `020_conversation_documents.sql`
  adds `document_type`/`external_id` (+ a partial unique index on
  `(workspace_id, external_id)`) to `processed_documents`, which had neither
  before this.
- **Per-identity entitlements and quotas in the MCP dispatcher, keyed off
  the `Principal` seam (#309).** Any valid key previously got unlimited
  access to every HTTP-exposed MCP tool — #213's rate limiting bounds a
  connection, not an identity's budget, so plan tiering on a hosted
  deployment was decorative and one runaway self-hosted agent loop could
  exhaust the box for every other tenant. `src/services/entitlements.py`
  adds an `Entitlements` value (`calls_per_month` / `writes_per_day` /
  `calls_per_minute` / `max_documents` / `upgrade_url`, all optional —
  absent means unlimited) behind a pluggable `EntitlementsProvider`; the
  shipped `NullEntitlementsProvider` returns unlimited for every principal,
  so an API-key caller with no entitlement record configured is byte-for-
  byte unchanged (no plan names or tier values ship in this repo — a
  deployment wires in its own provider via `set_entitlements_provider`).
  `src/mcp_server/quotas.py` enforces the configured limits in both
  `call_tool` and `_call_tool_oauth`, after the existing permission/scope
  check and before the handler runs, reusing #213's own
  `TokenBucketRateLimiter` (Redis-backed when configured, in-memory
  otherwise) for the three time-windowed limits rather than a second
  limiter; `max_documents` is checked against a live `COUNT(*)` on
  `processed_documents` and applies only to `upload_document` — never to
  `delete_document` / `refresh_stale_source`, which don't increase the
  count and would otherwise trap a caller at the cap with no way back
  under it. A denial is `isError=True` with `structuredContent.error_class
  == "quota_exceeded"` naming the limit, its value, the reset time (`null`
  for `max_documents`, which has no time window), and an operator
  `upgrade_url` when configured — the same shape `_call_tool_oauth`'s
  `insufficient_scope` result already uses, since the MCP SDK's
  `StreamableHTTPSessionManager(json_response=True)` has no status-code
  override reachable from inside `tools/call`, the same constraint #295's
  scope check already documented. Any infrastructure failure (entitlements
  lookup, rate-limiter backend, the document-count query) fails OPEN with a
  loud `logger.error` rather than locking out every caller on a sink blip;
  only a genuinely observed over-limit fails closed. Per-call usage is
  published via a fire-and-forget `asyncio.create_task`, so a metering sink
  can never add latency to, or fail, a tool call.
- **`redact_turns` Temporal activity: non-retryable, per-turn credential
  redaction ahead of conversation ingestion (#307).** Conversations
  captured from an assistant contain credentials by default — API keys
  pasted for debugging, connection strings, bearer tokens, private keys —
  and once embedded that material is in the vector store, in search
  results, and in every agent context that retrieves it, with no remedy
  after the fact. `services/inh-ingestion-svc/src/services/
  redaction_patterns.py` adds a pattern-based detector registry (API-key
  prefixes, JWTs, PEM private-key blocks, connection strings with embedded
  credentials, and a high-entropy-token catch-all), extensible by
  self-hosters via the new `REDACTION_PATTERNS_EXTRA` setting.
  `src/temporal/activities/redact.py`'s `redact_turns` activity applies it
  per turn: a turn whose own redaction pass raises is dropped (not the
  whole batch) and audited to the new `redaction_audit` table (migration
  `019_redaction_audit.sql`, `DatabaseService.record_redaction_failure`) —
  by construction that audit row can never carry raw turn text, only
  `turn_id`, which detector fired, and an error class/message. Two
  independent non-retryable guards (`ApplicationError(non_retryable=True)`
  plus the documented caller contract of `RetryPolicy(maximum_attempts=1)`)
  keep a redaction failure from ever being retried, since retrying risks
  storing the raw turn on a later attempt. Ships standalone and inert —
  wired into no workflow yet, changing no existing pipeline's behaviour —
  ahead of the conversation-ingestion workflow (#306) that will consume it.
- **`/mcp` can now serve as an RFC 9728 OAuth 2.1 resource server, flag-gated
  off by default (#295).** MCP clients (Claude Code included) discover an
  authorization server via `WWW-Authenticate: Bearer` + a
  `GET /.well-known/oauth-protected-resource` metadata document instead of
  guessing — the prerequisite for a browser-popup sign-in flow, ahead of a
  hosted OAuth rollout via Clerk. Everything is inert unless
  `OAUTH_ENABLED=true` (default `false`): with it off, `/mcp`'s 401 and the
  well-known route's absence are byte-identical to before this change — a
  self-hosted stack must never advertise an authorization server it doesn't
  run. With it on: `/mcp`'s 401 advertises `ApiKey` and `Bearer` together
  (never silently dropping the scheme existing clients use); a presented
  bearer token is verified against the configured authorization server's
  JWKS (signature, `iss`, `exp`, and non-negotiably `aud` — a token minted
  for a different resource is rejected, not warned about, per RFC 8707 Sec
  2); an expired token is always 401, never 403; a token missing a tool's
  required scope gets the spec's `insufficient_scope` shape as a JSON-RPC
  `tools/call` result (HTTP 200, `isError: true`,
  `structuredContent.error: "insufficient_scope"`) rather than an HTTP 403 —
  the Streamable HTTP transport has no way to attach a custom status code to
  a parsed `tools/call` response, so a per-tool scope check (which needs the
  tool name inside that parsed body) cannot raise a transport-level
  challenge the way the connection-level 401 above does; see
  `src/mcp_server/http_transport.py`'s `_call_tool_oauth` docstring.
  `X-API-Key` /
  `Bearer ink_...` auth is completely unchanged, on `/mcp` and REST alike. A
  new `Principal` abstraction (`src/services/auth.py`) is the seam #309's
  per-identity entitlements/quotas will build on; #295 itself stops at
  authentication — executing a tool call as an OAuth-authenticated identity
  needs the account-linking work the commercial platform owns, not this
  repo, so a validated OAuth caller gets an honest "not yet available"
  rather than a guessed workspace. See `docs/reference/mcp-tools.md`
  (#295).

### Changed

- **`infra/` is now segregated per cloud provider: `infra/hetzner/` and
  `infra/azure/` (#338, #355).** The Hetzner Terraform root moved from the
  flat `infra/` directory into `infra/hetzner/` unchanged — remote state
  keys are unaffected (they live in `backend.hcl`, not the path) — and
  `infra/README.md` became a per-provider index. Operator commands change
  from `cd infra` to `cd infra/hetzner`.
- **Retrieval-eval golden corpus grown from 13 to 50 gated queries, closing
  the eval gate's ~7.7pp blind spot (#265).** #236 correctly derived the
  gate's per-metric tolerance as `max(EVAL_GATE_TOLERANCE,
  min_detectable_delta(metric, n))`, but at `n = 13` the `1/n` term dominated
  every metric — a real `recall@5` regression up to ~7.7 percentage points
  could pass the gate silently. `corpus/qrels.jsonl` now carries 50 gated
  queries over 20 fixtures instead of 13 over 9 — the prior 13 plus 37 new
  gated ones among q15–q53, a range spanning 39 ids of which q25/q26 are
  `abstention` and so do not count toward `n` — which brings the
  tabular (`.xlsx`, `.csv`), binary-document (`.pdf`, `.docx`), subtitle
  (`.srt`, `.vtt`) and config (`.yaml`, `.toml`) extraction paths under the
  gate for the first time. All three tolerances now sit at the `0.02` floor
  (`recall@5` `0.0769 → 0.0200`, `mrr` `0.0385 → 0.0200`, `ndcg@5` `0.0284 →
  0.0200`), so the silent-pass window is **~2 percentage points** and `1/n`
  is no longer the binding term for any metric. `n = 50` is the deliberate
  stopping point: it is exactly where `recall@5`'s `1/n` step meets the
  floor, so further growth buys no gate sensitivity until the floor itself is
  lowered (a `0.01` floor would need `n > 100`). q3's judgment was also
  completed — it graded only `sample.txt`, marking a defensible top-1 result
  wrong and pinning the query at 0.0 in every mode; `sample.html` now grades
  `1` alongside, so `ndcg@5` (~0.13) still reports the real ranking weakness
  the query found. `retrieval_baseline.json` is re-seeded accordingly: pooled
  means over a larger query set are **not comparable** to the `n = 13`
  numbers, and two of nine metrics moved down on composition alone
  (`keyword.recall@5`, `semantic.recall@5`; the other seven rose), which the
  ratchet cannot do by construction. `_content_type()` in the compose
  eval now resolves MIME types from `inh_contracts.file_types` rather than a
  local 7-extension table, so the corpus can reference any format the product
  accepts without the test drifting behind the registry. Each
  `retrieval_history.jsonl` line now also records `n`, the gated query count
  that produced it: a history line is a pooled mean over the corpus, so two
  lines are only comparable when `n` matches, and without it this growth would
  read as a quality trend rather than the corpus change it is. Lines written
  before the field have no `n` and are not assumed to be any particular size —
  the corpus also grew during #139, so backfilling one value would invent
  precision the log never had.

### Fixed

- **Documents stored before #208 keep stale `text/markdown` content_type for
  files like Dockerfile/Makefile/README/.gitignore/archive.tar.gz — backfilled
  to `text/plain` to match the #208 fix (#288).** #208 changed the MCP fallback
  for extensionless/unregistered-extension uploads from `text/markdown` to
  `text/plain`, but only affected new uploads — existing documents retained the
  wrong label, so a caller filtering `content_type = "text/markdown"` still got
  Dockerfiles and tarballs. The correct type is now derived from the filename
  for all affected documents via `scripts/backfill_stale_content_type.py`, which
  syncs both Postgres and Weaviate in one pass. No re-indexing is required:
  both types use the same extractor and chunking hint.
- **`store_in_weaviate` no longer fails deterministically on chunk-heavy
  documents on CPU TEI (#298).** #239 scaled `store_in_weaviate`'s
  `StartToClose` with chunk count but capped it at 15 minutes so one
  pathological document couldn't pin a worker slot forever — a 60,215-chunk
  document (real-world repro, #298) needs well over 15 minutes to embed even
  with zero retries, so it hit that cap on every attempt and never
  completed. `store_chunks_with_tenant` now embeds via
  `embedder.embed_texts_with_progress`, which drives the batch loop on the
  event loop instead of one opaque blocking call, so `store_in_weaviate` can
  heartbeat real per-batch progress; the activity's `execute_activity` call
  pairs that with a `heartbeat_timeout` (~2× one batch's worst-case retry
  window) so a worker that genuinely stops advancing is still caught in
  roughly that same window, independent of document size. That is what makes
  it safe to raise the StartToClose cap 15m → 2h
  (`STORE_MAX_TIMEOUT_SECONDS`, `embedding_defaults.py`) instead of just
  moving the same indeterminate hang further out. See
  `docs/developer/learnings.md` #298 for the chunked-continuation
  alternative considered and rejected.
- **`s3rver` no longer installs itself at container start (#353).** It ran
  `npx s3rver` on a bare `node:20-alpine`, downloading from npm on every
  start while health probes were already counting against a `10s x 5 = 50s`
  budget; a slow registry pushed it past that and `up --wait` tore the whole
  stack down, failing the required `E2E smoke` gate on four unrelated
  branches. The dev/CI stack now builds `docker/s3rver`, so the install
  happens at build time and cannot race a probe. The release compose has no
  build context (a pip-installed `inherent up` runs it from a wheel), so it
  keeps `npx` with the version pinned to `s3rver@3.7.1` and the same
  `90s + 12 x 10s` budget `text-embeddings-inference` uses. Both are pinned
  to an exact version: a floating `s3rver` changed the S3 implementation
  under every integration and E2E run with no commit.
- **`inh-public-api-svc` reports its installed package version instead of a
  hardcoded `0.2.0` (#278).** The literal had drifted from `pyproject.toml`, so
  `/health/ready`, the OpenAPI document, and the new `whoami` surfaces all
  published a stale number.
- **`BOOTSTRAP_ACTION=create` now ensures the key's workspace exists (#277).**
  It previously skipped MongoDB entirely, so a key created against a new
  workspace id reported `workspace_ids: []` from `whoami` and failed every
  request with `403`. An existing workspace is never renamed.
- **A `403` from the API is no longer reported as a rejected key (#281).**
  The CLI collapsed `401` and `403` into "API key rejected", so a
  workspace-scope error told users to rotate a working key instead of passing
  `--workspace`. The server's problem+json detail is now shown as-is.
- **Table output no longer parses document content as Rich markup (#281).**
  A search snippet containing `[bold]` or `[/]` had those spans silently
  deleted, and a malformed tag raised `MarkupError`.
- **`inherent docs show` prints one field per row (#281).** Eleven columns on
  a single row elided every value at normal terminal widths.
- **`inherent status --json` reports a real `engine_version` (#280).** It read
  `/health`, which carries only `status` and `service`; the version lives on
  `/health/ready`.
- **`inherent up` names the engine version when its images are missing
  (#280).** The default tag is the CLI's own version, so an unpublished
  engine failed with a raw registry manifest error.
- **`inherent connect` leaves no backup when nothing changes (#283).** A
  re-run against the same stack wrote a fresh timestamped backup every time,
  each holding a plaintext API key.
- **Dead-letter rows left at `pending` for a document that later succeeded no
  longer read as broken, and can no longer replay a stale payload (#287).**
  #249 made a successful ingestion resolve that document's dead-letter rows,
  but scoped the write to `status='retrying'` — so it never reached rows
  nobody had pressed Retry on. Since `GET /dead-letter` **defaults to
  `status=pending`**, those were exactly the rows the default listing shows: a
  document repaired by re-uploading corrected content (same filename reuses
  the original `document_id`, the #60 reindex-on-edit path) went on being
  reported as broken forever. Pressing Retry on such a row was also still
  accepted, re-publishing the *original failed* payload over the now-healthy
  document — `supersede_running=False` is no defence, since nothing is in
  flight by then. The resolve now covers both unresolved statuses
  (`pending` and `retrying`); `abandoned` is still left alone, since it
  records an explicit operator decision. The retry route's `409` guard now
  reads the same `DEAD_LETTER_UNRESOLVED_STATUSES` constant as the resolve, so
  the two cannot drift apart and silently reopen the replay hole.

- **MCP `search_documents` / `search_memory` now mint an eval capture
  `event_id`, so `report_feedback` is usable over MCP (#241).**
  `record_query_event` was called only from the REST search handler
  (`src/api/v1/search.py`) — a single-workspace MCP search returned
  `{query, results, workspaces_searched}` and nothing else, while
  `report_feedback`'s schema told the agent to "pass the event_id from the
  search response." No MCP tool ever produced one, so the evals flywheel was
  dead on the surface the product tells customers to use
  (`claude mcp add --transport http`). The mint-record-stamp sequence now
  lives in one shared helper, `eval_capture.capture_search_event`, which both
  REST and MCP call for a single-workspace search — not a second,
  independently-written capture call on the MCP side, so a field added to
  capture in the future cannot land on one transport and silently miss the
  other. A single-workspace `search_documents` / `search_memory` result now
  carries `event_id` in its structured payload (`null` when capture is
  disabled or the write failed, exactly like REST's `SearchResponse.event_id`
  today); a multi-workspace fan-out still carries none, matching REST's own
  single-workspace-only capture scope. REST's request/response shape and
  captured fields are unchanged. Captured events also record which transport
  produced them (`eval_query_events.transport`, migration 018, backfilled
  `'rest'` for pre-existing rows), so analytics can tell MCP traffic from
  REST traffic. **Capture is opt-in at the shared `_run_search` call site,
  not an implicit side effect of calling it** (review finding): only
  `search_documents` / `search_memory` request capture; `get_citations`
  shares the identical retrieval path but never does, since it is a citation
  *view* and has never returned an `event_id` an agent could attach feedback
  to — minting one there would only have double-counted the query in MCP
  analytics and permanently depressed MCP feedback-rate metrics with events
  no agent could ever judge. Also disclosed: `eval_query_events.quality_verdict`
  is always `NULL` for `transport='mcp'` rows and never reflects a fallback —
  REST populates it from the adaptive quality gate that runs before its own
  capture, and that gate does not exist on the MCP retrieval path. Record
  *shape* cannot drift between the two transports (one shared
  `capture_search_event` call, one field list); record *inputs* already do,
  and that asymmetry is now pinned by a test and documented in
  `docs/developer/search-sequence.md` and `docs/reference/mcp-tools.md`
  rather than obscured by a test that patched the difference away.

### Security

- **The OpenAPI schema is no longer served outside development (#279).**
  `docs_url` and `redoc_url` were already gated, but the unauthenticated
  `/openapi.json` still listed every route — including the flag-gated
  `/v1/admin/*` surface, whose 404-not-403 design exists precisely so its
  existence is not confirmable.

### Added

- **Chunk CRUD on public-API REST + MCP (#133).** Agents can append, edit, and
  hard-delete individual chunks on both surfaces: `POST` /
  `PATCH` / `DELETE /v1/chunks/{document_id}/index/{chunk_index}` and MCP
  `create_chunk` / `edit_chunk` / `delete_chunk` (write permission). Ordering
  is Option A — append at `max(chunk_index)+1`, delete leaves gaps
  (`chunk_index` is a stable id). Write routes use `/index/{chunk_index}` so
  they cannot collide with `GET` by BIGSERIAL `id`. Writes run synchronously
  in public-api (PG + Weaviate via the shared `EmbeddingProvider` from #311);
  empty content is rejected on both surfaces. Vector failure compensates
  (Create rolls back PG; Update restores prior content only if this request's
  hash is still on the row; Delete aborts before PG). Create scans
  `content_risk` rather than writing `"none"`. PG delete is workspace-scoped
  and aborts (no `chunk_count` decrement) when `DELETE` rowcount ≠ 1 under
  concurrent races. A concurrent edit is refused (not silently overwritten)
  by carrying the prior content_hash forward; ingestion's reprocess path logs
  CRITICAL instead of silently discarding chunks created here; a Weaviate 204
  on merge-update no longer trips the create/update success check as a
  failure. `chunk_count` upper-bound checks in inh-ingestion-svc now ask the
  database instead of trusting a monotonic counter, since append/hard-delete
  leaves gaps. Failure parity pinned in `test_failure_parity.py`. MCP surface
  is stdio 19 / HTTP 15 (16/12 baseline on `main` + this PR's 3 write tools).

- **Release-gated PyPI wheels and CLI adopter-path smoke proof (#284, #285).** `inherent` and its shared contract dependency publish through OIDC approval, while the PR smoke lane installs the wheel into a clean virtual environment and exercises locally built engine images end to end. An image-only release tag (CLI version unchanged) now publishes `inh-contracts` without the `inherent` wheel build blocking it; the clean-venv wheel install check is now a real gate in front of PyPI publish, not a sibling job; `workflow_dispatch` runs off a tag route to TestPyPI instead of production PyPI by default; and CLI↔engine version-drift detection uses `packaging.version` so it no longer silently disables itself on PEP 440 prerelease builds (`0.7.0rc1`). `inherent up --engine-version` now hard-refuses a major-version mismatch unless passed `--force`, matching #284's acceptance criteria; `inh-contracts` publishes its normal sdist + wheel pair again (only the CLI needs the wheel-only build, for its force-included Compose file).

- **Shared `EmbeddingProvider` abstraction: provider choice, auth, and a
  Weaviate model-identity guard (#311).** inh-ingestion-svc and
  inh-public-api-svc each carried their own TEI-only HTTP client with
  divergent behavior — only the ingestion write path retried transient
  failures; the public-api query path (`embed_query`) had none at all. Both
  now build their client through one `EmbeddingProvider` interface in the
  shared `inh-contracts` package (mirroring the existing `BaseMQService` /
  `create_mq_service()` pattern), with `TEIProvider` (default, non-negotiable
  — `make up`/docker-compose with no new env vars behaves exactly as before)
  and a new `OpenAICompatibleProvider`. `EMBEDDING_PROVIDER` selects the
  backend; switching is an env change only, with no call-site changes in
  `weaviate.py` or `search.py`. `EMBEDDING_API_KEY` adds
  `Authorization: Bearer` auth (never logged, and a key accidentally
  embedded in `EMBEDDING_SERVICE_URL` is redacted before that URL is
  logged) — TEI still works with no key set. The ingestion write path's
  exponential-backoff-with-jitter retry (4xx except 429 fails fast; total
  sleep time is now an *enforced* ceiling, not just an estimate) is shared
  by both paths, closing the query-path retry gap — with independently
  tuned wall-clock budgets, since the query path sits inside a synchronous,
  user-facing request while the ingestion path embeds in a background
  Temporal activity: `inh-public-api-svc`'s query embed defaults to 2
  attempts × 5s timeout + 2s sleep budget (12s worst case, under the
  incident's own 15s consumer ceiling), not the ingestion batch path's 3 ×
  30s + 10s (100s, sized into `store_in_weaviate`'s StartToClose via
  `weaviate_store_budget.py`) — the retry-budget constant alone bounds
  cumulative sleep, not the attempts themselves, so reusing the batch
  numbers on the query path (as first shipped) let retries there add up to
  ~91.5s, blowing well past its own caller's ceiling. And a model-identity
  mismatch on the query path now fails the whole request even inside a
  multi-workspace search, instead of degrading to partial results for that
  workspace. Separately — and highest severity — Weaviate collections are
  created with `Configure.Vectorizer.none()` and never declare a dimension,
  so querying with model A against a collection built with model B
  previously returned plausible-looking noise with no error anywhere. The
  active provider's identity (`EMBEDDING_MODEL_ID` + `EMBEDDING_DIM`) is now
  persisted as each collection's Weaviate `description` and asserted on
  every write (`WeaviateService`) and vector query (`SearchService`): a
  mismatch is a hard error (`EmbeddingIdentityMismatchError`), always, never
  a warning. An unstamped legacy collection is adopted (stamped) by the
  write path only when it is verifiably EMPTY; a non-empty unstamped
  collection is refused by default (`EmbeddingIdentityAdoptionRequiredError`)
  rather than silently certified as matching the active provider, unless an
  operator opts in via `EMBEDDING_ADOPT_UNSTAMPED_COLLECTIONS=true` after
  confirming its vectors actually match. The read-only query path never
  stamps or adopts, and now logs loudly (rather than staying silent) the
  first time it queries a still-unstamped collection. See the "Embedding
  provider & model-identity guard" section of `docs/reference/
  configuration.md` for the wire formats, the full identity-guard policy,
  and how to recover from a mismatch.

- **MCP: `list_workspaces` tool returns caller's authorized workspaces and
  enables discovery of valid `workspace_id` values (#297).** Agents can now
  call `list_workspaces` to discover which workspaces an API key is authorized
  for, fixing the previous pattern where workspace-targeted tools like
  `upload_document` and `get_retrieval_health` required out-of-band knowledge
  of a valid `workspace_id`. A workspace-scoped key sees exactly its one bound
  workspace; a user-scoped key sees every workspace its owner owns. Response
  includes `workspace_id`, `name` (from workspace metadata if present), 
  `document_count`, and `is_scoped_binding` flag. Exported on both stdio and
  HTTP transports with `read` permission.

- **Azure cloud-native production Terraform target: AKS, HA, DR, one-click
  deploy script, and docs (#338, #320).** `infra/azure/` provisions a full
  production stack on AKS (3 zones, autoscaling node pools), Postgres
  Flexible Server (zone-redundant HA), Cosmos DB for MongoDB (vCore), Azure
  Cache for Redis (TLS, `noeviction`), Key Vault, and self-hosted TEI on AKS
  as the default embedding path — an Azure OpenAI resource is provisioned
  alongside it, one tfvar away, but stays inactive until the
  `openai_compatible` provider path merges
  ([#311](https://github.com/inherent-prime/inherent/issues/311),
  [PR #314](https://github.com/inherent-prime/inherent/pull/314)) — with
  MinIO on-cluster mirrored hourly to Blob Storage (GRS) for DR, keeping
  object-storage RPO within the stack's ≤1h target — see
  [#329](https://github.com/inherent-prime/inherent/issues/329) for native
  Blob support. `scripts/deploy-azure.sh` bootstraps remote state and
  applies the stack end to end; `docs/deploy/azure.md` documents every
  layer, tfvar, and TCO estimate, and `docs/deploy/azure-dr-runbook.md` covers
  zone/region-loss and PITR restore procedures. `ingress_profile = "appgw_waf"`
  and least-privilege Postgres app roles remain tracked follow-ups under this
  same epic.
- **Installable `inherent` CLI groundwork with shared config, HTTP, and
  agent-safe JSON output contracts (#276).**
- **Checkout-free release bootstrap service that idempotently seeds one local
  workspace and API key before the public API starts (#277).** `BOOTSTRAP_ACTION`
  selects `seed` (start-up), `create` (mint an extra key, creating its
  workspace only if absent and never renaming one), or `revoke` (by key prefix; refuses an ambiguous or unmatched
  prefix rather than reporting a revocation that did not happen) — this is the
  path `inherent keys create|revoke` uses so the CLI never opens a database.
- **Authenticated `GET /v1/whoami` and MCP `whoami` identity surfaces using
  the shared workspace-authorization rule (#278).**
- **Flag-gated, read-only local admin listings for workspaces and API keys,
  disabled by default for SaaS safety (#279).**

- **`inherent up/down/status/logs/doctor` — one-command local stack lifecycle
  from a pip-installed CLI, with secrets persisted at 0600 and service
  counts taken from compose rather than hardcoded (#280).**
- **`inherent docs/chunks/search` REST client commands that work against
  local and remote stacks via `INHERENT_URL` / `INHERENT_API_KEY` (#281).**
- **`inherent whoami/workspaces/keys` identity commands, with admin 404
  fallback only for workspaces list and key writes local-only (#282).**
- **`inherent connect claude|cursor` MCP config writer that merges into
  existing agent config, backs up, and verifies `POST /mcp` initialize
  (#283).**
- **Evals: `POST /v1/evals/runs` accepts optional replay scoping, and
  `DELETE /v1/evals/events` an opt-in case purge (#250).** Run-replay was
  unscoped — `start_run` and `execute_run` each independently selected *every*
  active case for the workspace — so any caller expecting a run to reflect
  only what it just promoted was fragile to promotion order and to how many
  prior sessions had run against the same workspace. The request body now
  takes optional `case_ids` and `since` filters, which AND together and are
  threaded through *both* selection paths. Omitting the body is unchanged
  behavior (replay everything active, ADR 0003's accumulate-over-time
  default), so pre-#250 clients keep working. A `case_ids` entry that is
  unknown or belongs to another workspace rejects the whole request with
  `404` rather than being silently dropped (which would quietly narrow the
  run) or silently honored (which would leak existence across tenants).
  Separately, labeled cases previously accumulated forever with no supported
  reset; `DELETE /v1/evals/events?include_cases=true` now also purges
  `eval_cases`. The default stays `false`, preserving the documented "raw
  events ephemeral, labeled cases durable" contract. Note the purge covers
  captured events and labeled cases only — `eval_feedback`, `eval_runs` and
  `eval_run_results` survive it, so a scorecard can still report a completed
  last run against zero cases.

- **Retrieval-eval baseline published on the docs site (#153).** The per-mode
  floor table already rendered into `README.md` (#158) is now also written to
  `docs/_generated/retrieval-baseline.md` by the same
  `render_baseline_table.py` / `eval-baseline-ratchet` path, and included in
  `docs/testing.md` via `pymdownx.snippets`. The docs site therefore shows the
  live gated numbers without hand-copying, and a ratchet PR updates README and
  docs together.

### Removed

- **Hetzner real-VM e2e lane removed; e2e now lives entirely in GitHub
  Actions.** `.github/workflows/hetzner-e2e.yml` is deleted. The lane had not
  produced a genuine pass since 2026-07-13, and — more seriously — its skip
  path reported **success**: the final-tag filter lived inside the first step
  while every other step carried `if: steps.meta.outputs.skip != 'true'`, so a
  skipped run completed with zero work done and a green check identical to a
  full-stack pass. `v0.6.0-rc1` produced exactly that, and since
  `docs/maintainers/releasing.md` pointed maintainers at the signal, **v0.6.0
  shipped believing it had e2e coverage it never had**. A gate that can be
  silently absent is worse than no gate. `integration.yml` (full Compose stack
  on the runner, gating every merge to `main`) is now the sole e2e lane.
  `hetzner-e2e-recover.yml` is retained as a manual cleanup tool, and
  `infra/` Terraform is untouched — production deploys and the laptop VM path
  still use it.

  When the lane first really ran (on the v0.6.0 publish) it found two genuine
  harness gaps, recorded in `docs/testing.md` for whoever reinstates it: the
  **stdio** MCP test needs direct datastore access that
  `docker-compose.release.yml` deliberately does not publish, and
  `scripts/dev/bootstrap.sh` seeds the second tenancy principal only under
  `SEED_PRINCIPAL_B=1`, so the cross-workspace isolation tests were 401ing
  rather than verifying isolation.

  **Now untested in CI:** the published GHCR images,
  `docker-compose.release.yml` itself, and real-VM behaviour. The
  published-image smoke check in `releasing.md` is upgraded to required on
  every release to partly cover this.

### Fixed

- **MCP: extensionless and unregistered-extension uploads are labelled
  `text/plain`, not `text/markdown` (#208).** Omitting `content_type` on
  `upload_document` with a filename the registry doesn't recognize stored
  `text/markdown` — so `Dockerfile`, `Makefile`, `README`, `.gitignore` and
  `archive.tar.gz` were all recorded as markdown, which none of them are.
  `content_type` is an indexed Postgres column and a Weaviate chunk property
  callers filter on, so a caller narrowing to `text/markdown` to find their
  documentation got Dockerfiles and tarball names back, with nothing
  signalling the label was a guess. Both fallback branches now return
  `text/plain`, the honest generic for "a text file whose format we did not
  recognize". Note this is a labelling fix only: contrary to the issue's
  framing, extraction and chunking are unchanged, because the `txt` and
  `markdown` registry specs both declare `extractor="text_passthrough"` and
  `chunking_hint="prose"` — affected documents chunk byte-for-byte
  identically. Documents already stored under the old fallback keep their
  stale `text/markdown` label; no backfill ships here.

- **Compose-dependent test targets no longer exit 0 having run nothing
  (#209).** `make test-integration` — documented as the release e2e gate —
  reported success with everything skipped when no stack was up, as did the
  `pytest -m benchmark` / `-m retrieval_eval` commands in `docs/testing.md`.
  A command-line `-m` *replaces* each service's `addopts` default of
  `-m 'not compose'` rather than intersecting with it, so those markers
  selected precisely the compose tests the default excluded; each then
  skipped at fixture setup, and pytest exits 0 for an all-skipped run. A
  gate that cannot fail is worse than no gate — the same silent-success
  failure that let v0.6.0 ship believing it had e2e coverage it never had.
  Two layers now: `scripts/dev/require-stack.sh` pre-flights the stack
  (wired as a `require-stack` prerequisite on every compose target) and
  fails with an actionable "run `make dev` first"; `scripts/dev/run-compose-suite.sh`
  then asserts from pytest's own JUnit report that a non-zero number of
  tests actually *executed*, catching every other way a suite can run
  nothing while exiting 0. New `test-benchmark` and `test-retrieval-eval`
  targets pass the correct `"compose and <marker>"` expressions.

- **Dead-letter jobs now reach `status=resolved` after a successful retry
  (#249).** Nothing in the codebase ever wrote `"resolved"`:
  `update_dead_letter_status` had exactly two call sites — reset to
  `"pending"` when the retry re-trigger itself fails, and `"abandoned"` on
  the abandon route. A job whose retry fully succeeded (new workflow ran,
  document reached `processed`, searchable again) therefore sat at
  `"retrying"` forever, indistinguishable from a retry still in flight or one
  that silently failed downstream — so `GET /dead-letter` could never answer
  "what is actually still broken". `DocumentIngestionWorkflow`'s success path
  now best-effort resolves the document's outstanding `retrying` rows via the
  new `resolve_dead_letter_jobs` activity and
  `DatabaseService.resolve_dead_letter_jobs_for_document`. Keyed on
  `document_id` rather than a dead-letter job id, so no id has to be threaded
  through the re-published message; scoped to `status='retrying'` only, so
  `pending` (never retried) and `abandoned` (explicitly given up on) rows are
  untouched. No migration: `status` is an unconstrained `VARCHAR(20)`.

- **Ingestion: an out-of-memory failure while extracting DOCX/XLSX/PPTX is
  retried instead of permanently dead-lettered (#215).** `_extract_docx_text`
  wrapped both the `Document()` construction and the paragraph-iteration
  comprehension in one broad `except Exception` that re-raised as
  `ApplicationError(non_retryable=True)`, so a `MemoryError` from a document
  with a very large number of paragraphs was classified as a permanent,
  property-of-the-bytes failure — dead-lettering a load-dependent failure a
  retry on a less-contended worker could plausibly resolve. The `try` is now
  scoped to only the construction call, with an `except MemoryError: raise`
  carve-out ahead of the broad handler and the iteration left unwrapped,
  exactly mirroring `_extract_pdf_text` (whose own docstring already cited
  this as the pattern to follow, from #195). The pattern sweep found the same
  missing carve-out at `_extract_xlsx_text`'s `load_workbook()` and
  `_extract_pptx_text`'s `Presentation()` construction sites; both are fixed
  here too.

- **CI: the CHANGELOG gate no longer deadlocks the automated eval-baseline
  ratchet.** `conventions.yml`'s CHANGELOG gate failed any PR touching
  `services/**` without a `CHANGELOG.md` entry, which included the PR that
  `integration.yml`'s `eval-baseline-ratchet` job opens on every green `main`
  run — its diff is only the two machine-generated corpus files
  (`retrieval_baseline.json`, `retrieval_history.jsonl`) plus the README
  table rendered from them. That PR is opened with auto-merge enabled and
  never merged, because a required check it can never satisfy sat red on it
  (observed on PR #269). The committed retrieval-eval baseline therefore
  froze at its last merged value and the enforced quality floor silently
  stopped rising — the same inert-gate failure the ratchet job was built to
  prevent, reintroduced one gate upstream. The gate now excludes those two
  generated paths specifically; service source changed alongside them still
  requires an entry, and a human test-only change to a service is
  deliberately still in scope. Pinned by four new cases in
  `tests/test_conventions_workflow_guards.py`, which now extract each gate's
  `run:` block and execute it against synthetic file lists rather than
  regex-matching the workflow YAML — text pins proved a `grep` was spelled a
  certain way, not that it classified a real diff correctly.

- **Ingestion bulk-upload path: store_in_weaviate budget, retry load, Temporal visibility (#228, #229, #230).**
  `store_in_weaviate` StartToClose now scales with chunk count and embed
  concurrency waves (`weaviate_store_budget.py`: one-wave minimum covers
  per-batch retry worst-case ≈130s, cap 15m) instead of a flat 60s that
  could not cover multi-batch embedding under TEI queue load. Activity
  retry initial/max intervals lengthened (5–60s) to reduce lockstep retry
  herds. The embedder dispatches batches with bounded concurrency
  (`EMBEDDING_MAX_CONCURRENCY`, default **2** — the product of this and
  `TEMPORAL_MAX_CONCURRENT_ACTIVITIES` is the TEI in-flight cap) and
  per-batch retry with exponential backoff + jitter so a single queue
  spike does not burn a whole Temporal attempt. Terminal document
  failures raise `ApplicationError(type=DocumentIngestionFailed)` after
  status/DLQ/completion side-effects and staging cleanup so Temporal
  close status is `Failed` (was always `Completed` with a success=False
  payload — 70 losses invisible to workflow monitoring).
  `/ingest?wait=true` and the sync trigger map that type back to
  structured `success=False` (wait body carries error string only;
  `chunks_created`/`processing_time_ms` are zero on that path).
  **Residual:** Temporal activity retries still re-embed the whole
  document — no durable partial-progress checkpoint yet (#229).

## [0.6.0] — 2026-08-13

### Added

- **Streamable HTTP transport for the MCP server (#220).** The same
  `_TOOLS` registry stdio serves is now mounted at `POST /mcp` inside
  `inh-public-api-svc` — same process, same port, same middleware stack as
  REST — so a customer connects with `claude mcp add --transport http
  inherent https://api.inherent.sh/mcp --header "X-API-Key: ink_..."` and
  needs no database credentials, Node, Docker, or config file. Previously
  the server was reachable only over stdio, which requires production
  Postgres/Mongo/Weaviate/S3 credentials to start, so no SaaS customer
  could reach it under any packaging. On HTTP the API key moves to the
  `X-API-Key` / `Authorization: Bearer` header and `api_key` is stripped
  from every advertised tool schema (computed from the registry schema, not
  hand-duplicated) so an agent is never prompted to source a secret it
  might echo into context or logs. The surface is 10 tools, not stdio's 14:
  `verify_claim` (a lexical token-overlap counter that cannot detect
  negation — it scores "Neither party may cancel this Agreement" as
  `strong, 0.833` against source text saying the opposite), `search_memory`
  and `get_citations` (documented duplicates of `search_documents`), and
  `report_feedback` are excluded via `ToolDef.http_exposed`, a data field on
  the registry rather than a second name list that could drift. Auth runs
  through REST's own `get_api_key_info`, so workspace-scoped key binding
  (#138), expiry enforcement (#180) and rate limiting (#213) apply by
  construction; tool errors on this transport set `isError=True` with a
  branchable failure class in `structuredContent` (#216). stdio behavior is
  unchanged.

- **Postgres/Weaviate index-consistency detector and reindex path (#221).** `check_workspace_index_consistency` flags documents that report
  `status=processed` with a non-zero `chunk_count` yet have no objects in
  their workspace's vector collection — documents the dashboard shows as
  ready that no search can ever return. `scripts/check_index_consistency.py`
  (`make check-index-consistency`) reports them and groups them by the
  null-`content_hash` + identical-`ingested_at` backfill signature;
  `scripts/reindex_orphaned_document.py` (`make reindex-orphaned-document`)
  repairs one by embedding its existing Postgres chunks through the same
  primitive the ingestion pipeline uses. `refresh_stale_source` is
  deliberately not that path: it re-fetches the original source, and nothing
  guarantees `storage_path` still holds bytes reproducing chunks already
  verified good. Operator runbook at
  `docs/maintainers/index-consistency-runbook.md`.

- **`workspace_ownership_lookup_degraded_total` metric for
  inh-public-api-svc's workspace-ownership lookups (#184).**
  `DatabaseService.get_user_workspace_ids`'s Mongo and Postgres-fallback
  sub-lookups, and `user_owns_workspace_in_mongo`'s raise-on-failure check,
  now bump this counter (labeled `source`: `mongo` / `postgres_fallback` /
  `mongo_ownership_check`) alongside their existing log line, mirroring the
  `AUDIT_MESSAGES_DROPPED_TOTAL` precedent (inh-ingestion-svc, #18). Before
  this, a degraded lookup was warning-log-only and could run degraded
  indefinitely with nothing to alert on. Metric emission is
  observability-only and never changes the swallow-vs-raise behavior of
  either call path.

- **XLSX and PPTX upload/extraction support (#118, #119).** Both are now
  `FILE_TYPE_REGISTRY` entries (#117): XLSX
  (`application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`,
  `.xlsx`, REST-only) extracts row-aware, sheet-boundary-preserving text
  (`## Sheet: <name>` headers, pipe-delimited rows, computed formula values
  via `openpyxl` `data_only=True`, merged cells carrying a `[merged A1:D1]`
  marker, the sheet name + header row periodically re-emitted so a
  downstream chunker splitting mid-sheet still has context). PPTX
  (`application/vnd.openxmlformats-officedocument.presentationml.presentation`,
  `.pptx`, REST-only) extracts slide-boundary text (`## Slide <n>: <title>`
  headers, in-order text frames, pipe-delimited table rows, speaker notes
  under `Notes:`) via `python-pptx`. Both are core (non-optional)
  dependencies of `inh-ingestion-svc` (`openpyxl`, `python-pptx`),
  `hard_fail` degradation. Legacy `.xls`/`.ppt` (a different, OLE2-based
  binary format) have no registry entry and continue to 400 with the
  standard unsupported-type message rather than being silently mis-parsed.
  Cost guards (evaluated-cell/slide count, per-value length, total emitted
  text length) are enforced incrementally while streaming rows/slides, not
  after materializing the full output, so a pathological file fails fast
  with bounded memory instead of risking OOM; every extraction failure
  (corrupt/truncated file, password-protected file, a cap breach, a
  mismatched OOXML sibling reaching DOCX's extractor) is deterministic given
  the uploaded bytes and raises a non-retryable error, so Temporal fails the
  document after one attempt instead of burning its retry budget on an
  outcome already known at attempt 1. XLSX, PPTX, and the existing DOCX
  format all share the same ZIP local-file-header magic bytes (`PK\x03\x04`)
  — the intake-time byte sniff cannot distinguish them from each other by
  design. A mismatched filename extension is caught at upload
  (`ExtensionMismatchError`, 400); an extensionless upload, OR one renamed to
  match the false declared type (e.g. real XLSX bytes as `report.docx`),
  reaches extraction instead, where the wrong OOXML part set fails to parse
  with a clear, filename-bearing, non-retryable error — never silently
  mis-read as another format.
- **Structured text ingestion: YAML, TOML, XML (#121).** Registered in
  `FILE_TYPE_REGISTRY` (`application/yaml`/`text/yaml`, `application/toml`,
  `application/xml`/`text/xml`; `.yaml`/`.yml`/`.toml`/`.xml`), `rest+mcp`,
  `chunking_hint="structured"`. YAML and TOML are ingested as decoded text
  with no parse step, so malformed input is still searchable rather than
  rejecting the upload. XML tags are stripped via the same BeautifulSoup
  `html.parser` path as HTML — a deliberate, XXE-safe choice (no DTD/entity
  resolution); attribute values are dropped, only element text survives.
- **Source code: explicit extension contract (#122).** A 21-extension
  allowlist (`.py .js .ts .tsx .jsx .go .java .rs .c .h .cpp .cs .rb .php
  .swift .kt .scala .sh .sql .r .lua`) plus accepted MIME aliases
  (`text/x-python`, `application/javascript`, `application/x-sh`,
  `application/sql`, and more — see `docs/reference/file-types.md`) replace
  the previous accidental `text/plain`-sniffing path. A generic or absent
  `Content-Type` (`application/octet-stream`) now falls back to the
  filename's extension when it's registered
  (`inh_contracts.file_types.get_spec_for_upload`) — completing the
  fallback-classifier design `FileTypeSpec.extensions` was reserved for at
  #117. The fallback applies only to a GENERIC content type, never to a
  specific-but-unrecognized one, so it cannot widen acceptance of arbitrary
  unknown text files. `rest+mcp`, `chunking_hint="code"` (new
  `ChunkingHint` value, not yet consumed pending #129).
- **Transcripts: SRT and WebVTT subtitle extraction (#127).** Registered as
  `application/x-subrip`/`.srt` and `text/vtt`/`.vtt`, `rest+mcp`,
  `chunking_hint="prose"`. Cue numbers and per-cue timestamp lines are
  stripped and cue text is joined into prose, with a coarse `[t=MM:SS]`
  citation marker reinserted every 10 cues so an agent can still cite
  roughly when something was said without per-line timestamp noise
  polluting retrieval. A file with no recognizable cue timestamps fails
  extraction explicitly rather than emitting empty/garbage text.
- **Ingestion-source Temporal memo on `DocumentIngestionWorkflow` starts
  (#141).** `core.document.uploaded.v1` now optionally carries `source`
  (`connector:<provider>` | `public-api` | `manual`), `connection_id`, and
  `sync_id` (`inh_contracts.events.DocumentUploadMessage`, additive/backward
  compatible, `max_length=500` each — legacy messages without these fields
  still validate; an oversized value is rejected as a validation error rather
  than silently truncated, so it hits the existing poison/dead-letter path
  instead of ever reaching Temporal). Both `TemporalWorkflowTrigger` start
  paths (`trigger_workflow`, `trigger_workflow_async` in
  `services/inh-ingestion-svc/src/temporal/trigger.py`) attach a Temporal
  memo built from these fields so the Temporal UI workflow summary shows
  where an ingestion came from; a message with no `source` memos as
  `"unknown"` rather than failing the start. `inh-public-api-svc` (both the
  REST upload route and the `upload_document` MCP tool — the only in-repo
  publisher of this event) always sets `"source": "public-api"`. Memo only —
  no namespace search-attribute registration required; workflow input itself
  is untouched.
- **File-type support registry — single contract for validation, sniffing,
  extraction, and docs (#117).** Adding a supported file type used to require
  coordinated edits across 5+ places (`ALLOWED_MIME_TYPES` in
  `inh-public-api-svc`, the MCP tool's own text-type subset, ingestion's
  extraction if/elif chain, three docs pages, and two test files), with
  nothing enforcing agreement between them. `FILE_TYPE_REGISTRY`
  (`services/inh-contracts/src/inh_contracts/file_types.py`, imported by both
  services) is now the one place a type is declared — extensions, MIME
  types, magic-byte signature, upload surfaces (REST/MCP), extraction
  dispatch key, and a `chunking_hint` field the upcoming format-aware
  chunker (#129) will consume. `docs/reference/file-types.md`'s
  supported-types table is generated from the registry
  (`scripts/generate_supported_formats.py`) and CI-verified against it
  (`services/inh-public-api-svc/tests/unit/test_docs_sync.py`) so the table
  can no longer silently drift from the code, closing the same drift class
  as #9 and the registry lesson as #100. All 8 existing formats migrated
  with no behavior change to correctly-labeled uploads.

- **Email, EPUB, RTF, and ODT upload support (#124, #125, #126).** Four new
  `FILE_TYPE_REGISTRY` entries, REST-only: `.eml` (`message/rfc822`, stdlib
  `email` — headers From/To/Cc/Date/Subject always extracted, body prefers
  text/plain and falls back to text/html through the existing HTML
  extractor, attachments are not extracted but their filenames and count
  are recorded in a clearly labeled section so an agent knows content was
  elided, nested `message/rfc822` parts inspected one level only);
  `.epub` (`application/epub+zip`, stdlib `zipfile` — chapters extracted
  in `content.opf` **spine order**, numbered by SPINE POSITION (not
  extraction-success count, so one skipped chapter never renumbers the
  rest), preferring each chapter's own `<title>`/`<h1>` as its heading, and
  run through the existing HTML extractor rather than a second parser;
  manifest hrefs are percent-decoded (EPUB OPF spec); nav/cover items
  skipped; DRM/encrypted EPUBs fail with a clear `error_message` instead of
  crashing); `.rtf` (`application/rtf` + `text/rtf` alias, new core
  dependency `striprtf`, magic-byte check anchored to the first few bytes so
  ordinary prose that mentions RTF's own signature isn't mislabeled);
  `.odt` (`application/vnd.oasis.opendocument.text`, stdlib `zipfile` +
  `content.xml` walked ODF-structure-aware via `ElementTree` — `no odfpy`
  needed — excluding `text:tracked-changes` (retracted/deleted revision
  text) and `office:annotation` (private reviewer comments) from indexed
  text, and mapping `text:s`/`text:tab` to real whitespace rather than
  markup residue). EPUB and ODT share the ZIP `PK\x03\x04` signature with
  DOCX — verified DOCX uploads still validate correctly with both
  registered (`test_docx_still_validates_with_epub_and_odt_registered`).
  Legacy `.doc` (`application/msword`) and Outlook `.msg`
  (`application/vnd.ms-outlook`) are explicitly rejected on BOTH REST and
  MCP (`upload_document`, including when `content_type` is omitted and
  would otherwise default from the file extension) with `400`/`Error` and
  an actionable "convert to .docx" / "export to .eml" message rather than
  accepted and garbled — sourced from one shared
  `inh_contracts.EXPLICITLY_UNSUPPORTED` table so the two surfaces cannot
  disagree.

- **Retrieval-eval hard gate, baseline ratcheting, and trend history (#139).**
  Implements the "v2" items ADR 0003 deferred (run-over-run regression deltas,
  a CLI/CI gate). The compose retrieval-eval baseline diff
  (`corpus/retrieval_baseline.json`) is no longer print-only: any per-mode
  metric regressing beyond `EVAL_GATE_TOLERANCE` (default 0.02) now fails the
  build (`tests/evals/eval_gate.py`), on top of the existing absolute-floor
  backstop. A green gate on `main` ratchets the baseline up to
  `max(current, baseline)` per mode/metric (never down) and appends a line to
  a new `corpus/retrieval_history.jsonl` trend log
  (`.github/workflows/integration.yml`); a failed gate on `main` or nightly
  files/updates a tracking issue instead of only failing silently in CI logs.
  Still post-merge only, not a PR gate (the full Compose stack stays too
  slow/expensive to run on every PR). Golden corpus expanded with
  `exact_id`/`stale_version`/`paraphrase`/`abstention` query categories
  (new fixtures `error-codes.txt`, `release-notes-v1.txt`/`v2.txt`) and
  per-category reporting, so "beats baseline" covers more than generic
  doc-lookup queries. No new eval-scoring dependency — metrics stay
  dependency-free/in-process per ADR 0003's no-LLM-judge boundary.

- **Retrieval baseline published in `README.md` (#158).** The enforced
  retrieval-quality floor is now rendered as a per-mode table in the README by
  `tests/evals/render_baseline_table.py`, regenerated by the
  `eval-baseline-ratchet` job in the same commit that ratchets the baseline, so
  the advertised numbers can never drift from the gated ones. Renders the
  baseline rather than `retrieval_history.jsonl` to keep README diffs
  meaningful — history appends on every main-branch run, the baseline moves
  only on a real improvement — and carries no commit SHA, since a ratcheted
  baseline is a per-metric `max()` whose values may come from different
  commits. `README.md` added to `integration.yml`'s `paths-ignore` so the
  ratchet PR's own merge cannot re-trigger the workflow. (#158)

- **Documentation site.** MkDocs Material site published to GitHub Pages
  from `docs/`, with REST API / MCP tools / configuration reference pages
  and on-site release notes rendered from this changelog. New `Docs` CI
  check builds with `--strict` on every PR. Release tagging + docs-currency
  rules added to `CLAUDE.md` and `docs/maintainers/releasing.md`. (#115)

- **Ingestion eval hardening (REQ-EVL-2).** `test_chunk_token_budget` asserts
  no chunk from any golden fixture exceeds the embedding model's token budget
  (using the existing `estimate_tokens()`/`_token_budget_char_cap()` math
  against the real sample documents, not just unit-tested in isolation).
  `text_whitespace_ratio` (a production `DataQualityService` *warning*) is now
  an eval-only *hard fail* for the bundled fixtures — a golden document
  producing noisy extraction is an extractor regression, not unpredictable
  real-world input, without changing production severity for real documents.

- **Benchmark JSON report artifacts (REQ-EVL-3).** Both services' live Compose
  benchmarks now persist a JSON summary (p50/p95/p99/QPS for search,
  docs/sec for ingestion, plus commit SHA) instead of only printing to stdout
  — `search-benchmark-report.json` / `ingestion-benchmark-report.json`,
  uploaded as CI artifacts by `integration.yml` alongside the existing
  retrieval-eval report. Visibility only; the existing loose SLO assertions
  are still what fails a build.

- **Per-document result diversification (#146).** New `enable_diversification`
  flag round-robins search results across `document_id` before truncating to
  the page size, so one long, many-chunk document can no longer silently
  crowd every other relevant document out of the result page — measured on a
  new golden-corpus category (`multi_doc_crowding`, `q14`): recall@5
  0.5 → 1.0, nDCG@5 ~0.61 → ~0.88-0.92 across all three search modes, with
  every pooled per-mode metric flat or improved and none regressed. Shipped
  opt-in (default `False`), gated behind the same eval-gate policy as the
  #47 advanced methods (documented improvement + maintainer approval before
  defaulting on) because it changes ranking order for every multi-chunk
  query, not just crowded ones. **Flipped to default `True` later in this
  same `[Unreleased]` section once both gate conditions were met — see the
  `### Changed` entry below and
  [ADR 0004](https://github.com/inherent-prime/inherent/blob/main/docs/adr/0004-per-document-diversification.md)
  and its amendment.**

### Changed

- **CI: coverage floors ratcheted to actual, closing a gate that could pass
  with half the test suite deleted.** `ci.yml`'s per-service
  `--cov-fail-under` (matrix `cov_fail_under`) was 40% for
  `inh-ingestion-svc`, 45% for `inh-public-api-svc` and 95% for
  `inh-contracts` — tens of points below measured coverage, so a PR that
  deleted roughly half of either service's test suite would still pass the
  required merge gate. Sourced from CI run 31661196233 (`main@bc6d56b`,
  2026-08-13), actual total coverage is 83.35% (ingestion), 85.36%
  (public-api) and 99.53% (contracts); floors are now `floor(actual) - 1` —
  82, 84 and 98 respectively — leaving a 1-point buffer for run-to-run
  jitter (e.g. conditional imports) without reopening the gap. The four
  per-core-module floors under each service (`auth.py`, `search.py`,
  `verify.py`, `quality_gate.py` for public-api; `quality.py`,
  `extract.py`, `store.py`, `chunk.py` for ingestion) are raised the same
  way, from as low as 35% to 71–99%; none of the eight modules' actual
  coverage was found below its old configured floor. The policy — track
  `floor(actual) - 1`, raise whenever coverage improves, never lower — is
  now stated in the comment block above the per-module step, replacing the
  previous open-ended "ratchet up over time" language.

- **CI now type-checks and security-scans all three services, not just one.**
  `mypy` and `bandit` ran for `inh-public-api-svc` only; the ingestion service
  — the largest of the three, and the one that parses untrusted uploaded files
  — and the shared `inh-contracts` package had no type or security signal at
  all. Both are now in the `service-checks` matrix, running `uv run mypy src`
  and `uv run bandit -c pyproject.toml -r src` — the bandit invocation and its
  `[tool.bandit]` config are byte-identical across all three services, so the
  severity floor cannot differ between them and an identical finding cannot
  fail one service while passing another. `inh-contracts` needed no
  suppressions at all. Ingestion had 20 mypy errors and 8 bandit findings: 5
  mypy errors were real and are fixed here (a `Redis | None` deref in
  `_delivery_count`, an SSRF-guard `getaddrinfo` result typed `str | int`, two
  attribute accesses on a `slide: object` in the PPTX notes path, and an
  `int | None` index in the subtitle-cue parser); the other 15 are all
  `[no-any-return]` from stubless clients and are baselined via a **per-module**
  `warn_return_any = false` override rather than a service-wide one, so every
  other check still applies to those modules. The 8 bandit findings each carry
  an inline `# nosec` with a justification — the `0.0.0.0` container bind, an
  f-string whose only interpolation is an in-code literal, and two best-effort
  `except: pass` fallbacks are permanent; the `xml.etree` import and the three
  parses of customer-uploaded EPUB/ODT XML should move to `defusedxml`. Both
  baselines are tracked in #247.

- **CI: required merge gates — hardened CI, Conventions gate, E2E smoke
  lane.** `ci.yml` now declares `permissions: contents: read` at the workflow
  level (it previously inherited whatever the repository default grants),
  cancels superseded in-flight runs per pull request via a `concurrency`
  group — while leaving push-to-`main` runs uncancelled, since that history is
  the merge-gate record — and sets `timeout-minutes` on every job (30 for
  `service-checks` and `Required tests before merge`, 10 for `root tests/`).
  Previously a hung Postgres service container or a wedged `uvx` resolve could
  hold a job — soon to be a required status check — pending for the runner's
  6-hour default. A new `conventions.yml` workflow adds a `Conventions`
  required check: it fails a PR that touches `services/**` without a
  `CHANGELOG.md` entry, or that changes API routers / the MCP tool registry /
  shared contracts without touching `docs/` — unless the PR carries the
  `no-changelog` or `no-docs-needed` label respectively (both labels are
  re-evaluated live, via the workflow's `labeled`/`unlabeled` triggers, so
  applying one un-blocks an already-failing PR without a new push). A new
  `e2e-smoke.yml` workflow adds an `E2E smoke` required check — the first
  end-to-end signal this repo has ever had before merge. Until now the only
  proof that the real stack boots and a document survives ingest → search
  lived in `integration.yml`, which runs the full compose suite plus
  benchmarks and is deliberately restricted to pushes to `main`, nightly cron
  and manual dispatch: a PR could break the
  Compose wiring and stay green until after it merged. The smoke lane boots
  the identical stack (same images, same `RATE_LIMIT_ENABLED=false` and
  `INTEGRATION_TIMEOUT=600` env, same `make bootstrap`, same failure-path log
  and document-state dumps) but runs only tests tagged with the new `smoke`
  marker via `-m "smoke and compose"`, and with `--no-cov` since coverage is
  the fast lane's job. Today that is four tests —
  `test_ingestion_to_search_roundtrip`, the two MCP ones below,
  `test_cross_workspace_search_is_empty`, `test_pdf_becomes_searchable` and
  `test_search_event_id_is_usable_on_the_next_request` — which take ~25s
  against a booted stack; the other roundtrip variants stay in the
  full lane. That gate is now backed by the first live E2E coverage the MCP
  server has ever had (`test_compose_mcp.py`): every previous MCP test drove
  the handlers in-process with `get_database` / `get_search_service` mocked,
  so nothing proved a real MCP client could reach a running stack at all.
  The new suite points the `mcp` SDK's `streamablehttp_client` at `POST
  /mcp` for a genuine initialize → `tools/list` → `tools/call` round trip
  (pinning the 10 advertised tools and that no HTTP schema leaks `api_key`,
  retrieving a REST-seeded document, and running upload → poll →
  `delete_document` → `not_found` entirely through tools), and connects the
  SDK's in-memory client/server session to the real stdio server object with
  settings pointed at the compose-published backend ports — in-memory
  streams replace the pipe, not the backends, so its 14 tools and its search
  execute against the same live Postgres/Mongo/Weaviate/TEI. Both tool lists
  are hardcoded rather than derived from `_TOOLS`, so registry drift breaks
  a live test instead of silently republishing the surface. Writing it
  surfaced #241 — no MCP search ever mints an `event_id`, leaving
  `report_feedback` unusable over MCP — which had been auto-closed in error
  by the #240 fix commit and is now reopened and pinned as a strict xfail.
  The same lane also carries the first LIVE proof of the tenancy boundary
  (`test_compose_tenancy.py`). Cross-tenant leakage is this product's worst
  failure mode — issue #1 was a real one — yet every test of it was offline,
  driving the auth helpers with a mocked database: they prove the decision
  logic, never that a real request through the real middleware against real
  Postgres/Mongo/Weaviate is denied. `scripts/dev/bootstrap.sh` now seeds two
  principals rather than one (its PG-insert + Mongo-upsert refactored into a
  reusable `seed_principal` function, still idempotent): `ink_dev_local_key_002`
  / `user_local_002` / `ws_local_002` joins the existing 001 identity with the
  same read/write/search permissions, so no denial below can pass merely
  because the second key is under-privileged. Both principals are fully
  provisioned on purpose — pointing one key at an invented workspace id is
  refused at the key-binding check and proves nothing about whether one real
  tenant can reach another's content. **The second principal is gated**: it is
  seeded only when `API_KEY` is the local dev default or `SEED_PRINCIPAL_B=1`
  is passed. README and `docs/deploy/production.md` §8 both document running
  this script against real deployments with `API_KEY` overridden, and
  `hetzner-e2e.yml` pipes it onto a VM with a public IP, so an unconditional
  second seed would have planted a publicly-known active read/write/search key
  there; `make bootstrap`, `e2e-smoke.yml` and `integration.yml` all bootstrap
  with the defaults and keep getting it (the tenancy tests fail, not skip,
  without it). `KEY_ID`/`KEY_ID_B` now default to empty and mint a uuid rather
  than a literal — `key_id` is `UNIQUE` while the upsert arbitrates on
  `key_hash`, so a pinned id made re-running with a rotated key value fail on
  the unique constraint. A uuid sentinel, fresh per module run so
  a dirty stack cannot false-pass, is uploaded by A and then hunted by B over
  REST and MCP: search, `GET /v1/documents/{id}`, `GET /v1/chunks/{id}`,
  `/chunks/{id}/context`, `DELETE`, and the MCP `search_documents` tool. The
  asserted statuses are the DOCUMENTED ones — 403 for a scoped key naming
  another workspace in `X-Workspace-Id` (it refuses the caller's own binding),
  404 for every cross-workspace document read or delete (a 403 there would be
  an existence oracle, the #138 follow-up's bug) — and the delete test
  re-reads the document and its chunks as A afterwards, since a handler that
  deleted before checking the workspace would also answer 404. B uploads a
  decoy document of its own first, so its workspace has a real Weaviate
  collection and tenant: without it every "B finds nothing" answer comes from
  the missing-collection short-circuit in `search.py` rather than from scoped
  retrieval, and the smoke-lane test would stay green on a build with tenant
  scoping removed outright. Every surface and verb carries a negative control —
  the owner must FIND the sentinel over that same transport, READ the same
  route, and successfully DELETE the probe on teardown — so a retrieval outage
  or a broken route reads as failure rather than as perfect isolation. All four
  tests pass against the live stack, and all four fail loudly when B is pointed
  at A's credentials. Two more live suites join the same lane. The first
  (`test_compose_lifecycle.py`) covers what happens to a document *after* the
  happy-path roundtrip: an owner's `DELETE` must evict the document from the
  vector store as well as from Postgres — every prior delete assertion was
  either offline or a cross-tenant refusal, so a delete that dropped the row
  and left the vectors would have looked perfect from `GET /v1/documents/{id}`
  while every search kept serving the erased content; `POST
  /v1/documents/{id}/refresh` (#42), which had no live coverage at all, is
  pinned to its documented contract (an uploaded document needs no source URI,
  the response is a `DocumentUploadResponse` with the same id and
  `status="pending"`, and the document returns to `processed` with its content
  intact, which is the only way to prove the stored S3 object, the MQ publish
  and the pending-row reset all still work together); and PDF/DOCX ingest
  through their real third-party extractors rather than the constructed UTF-8
  every other live test uploads, asserting the fixture's sentinel comes back in
  the retrieved *content* — a document whose extractor returned an empty string
  is still findable by filename signal, so a document-id-only assertion would
  call that a pass. Three additive binary fixtures back it
  (`docs/examples/sample-documents/e2e-lifecycle.pdf`, `e2e-lifecycle.docx`,
  `e2e-tabular.xlsx`, each under 40 KB); the pre-existing
  `sample.pdf`/`.docx`/`.xlsx` were deliberately left alone, since
  `test_extraction_by_type.py` pins their exact sheet names, merged-cell
  markers and header rows and they feed the extraction/chunking eval corpus.
  The 500-row `e2e-tabular.xlsx` is the live regression guard for #129's
  format-aware chunking: `docs/architecture/overview.md` §6.2 describes a
  spreadsheet collapsing into one giant chunk (pipe-delimited rows contain no
  `.`/`!`/`?`-plus-whitespace, so `_chunk_by_sentences` finds no split point
  and the size guard never fires), which TEI then silently truncates at the
  embedding ceiling — measured on this fixture, that path still yields a
  28,344-character chunk, while the shipped `tabular` → `_chunk_by_rows` path
  it now takes yields 51 chunks with a 786-character maximum. The test asserts
  the bound rather than xfailing the defect, because #129 merged after §6.2 was
  written and the defect no longer reproduces (§6.2's "planned, not shipped"
  note is stale). The second suite (`test_compose_event_durability.py`) is the
  live pin for #240: it searches, and posts `POST /v1/evals/feedback` on the
  returned `event_id` with no sleep, no retry and no polling in between —
  deliberately, since a retry is exactly the workaround the bug forced on
  callers — then checks `GET /v1/evals/scorecard`'s counters actually moved,
  because a 200 from feedback proves the row was found but not that an operator
  can see it. That race lived in FastAPI's response lifecycle rather than in any
  function under test, so no offline test could ever have observed it. A third
  new suite (`inh-ingestion-svc`'s `test_compose_dead_letter_recovery.py`)
  joins the full compose lane (not smoke — it stops and restarts the
  `weaviate` container, ~53s wall-clock, too slow and disruptive for the
  PR-blocking lane): with `weaviate` stopped, an upload's parallel
  Postgres/Weaviate storage step retries the Weaviate side 5x
  (2s/4s/8s/16s backoff, ~30s floor) before the workflow marks the document
  failed and records a `dead_letter_jobs` row; the test polls the ingestion
  service's own `GET /dead-letter` (a separate authenticated REST surface
  from the public API, port 18002 by default) until that job appears,
  restarts `weaviate` and waits for it healthy, `POST`s the job's
  `/retry` endpoint, and confirms the document reaches `processed` and is
  searchable again — the first live proof this recovery path actually
  works end to end, not just that the pieces are individually mocked-unit-
  tested (`tests/failure_injection/` was entirely mocked before this). A
  canary upload before the fault injection is a positive control: it
  proves the pipeline is healthy going in, so a failure lower down is the
  dead-letter/retry path's fault, not a pre-broken stack. Cleanup runs
  `docker compose start weaviate` unconditionally in a `finally`, since
  later full-lane tests need the shared stack left healthy regardless of
  outcome. Reading the retry path surfaced a real gap worth tracking
  separately: nothing ever transitions a dead-letter job to
  `status="resolved"` after a successful retry, so the dead-letter listing
  can't distinguish "retried and now fine" from "still mid-retry" no matter
  how long ago the retry succeeded (#249).
  The retrieval-baseline hard gate is deliberately excluded: its baseline is
  ratcheted only by runs on `main`, so enforcing it per-PR would block merges
  on metric drift unrelated to the PR. Unlike the other lanes this one sets
  `cancel-in-progress: true`, since only the newest commit on a PR gates
  merge.
  With the real live suites above landed, `inh-public-api-svc`'s
  `tests/e2e/` — fully mocked via `AsyncMock`/`MagicMock` overrides of
  `get_database`, `get_search_service` and auth, never touching a real
  dependency — no longer earned that name; it is renamed to
  `tests/app_flows/` and its `conftest.py` docstring now says plainly that
  it is in-process app-flow testing, NOT end-to-end, and that live E2E
  lives in `tests/integration/test_compose_*.py`.
  The GitHub ruleset backing all of this (`main-protect`, id 16976743) was
  itself inert until now: its branch-name condition was a single malformed
  string (`"refs/heads/main, release*"`) that matched no ref, so every rule
  on it — including `pull_request` and the two review rules above — was
  silently not applied to `main`. It is repaired to the array form
  (`refs/heads/main`, `refs/heads/release*`) and live, with 0 required
  approvals (a sole-maintainer repo can't self-approve, so the human gate is
  green checks plus a human clicking merge), required review-thread
  resolution, and squash/rebase-only merges. `AGENTS.md`'s "raise PRs
  against `dev`" rule, stale since `main` became the integration branch, is
  replaced with the corrected policy plus a merge-gate table (PR-blocking /
  post-merge / release-only); `docs/testing.md` gains the `smoke` marker,
  the smoke lane's scope and time budget, and the `tests/app_flows` rename
  above. Registering the three PR-blocking checks
  (`Required tests before merge` / `E2E smoke` / `Conventions`) as the
  ruleset's `required_status_checks` is deliberately deferred to a follow-up
  change, so it can confirm the live check-run names on an actual PR first —
  registering the wrong name would leave `main` requiring a check that can
  never report, which blocks every PR permanently.
  A verification pass against a long-lived local stack surfaced two more
  gaps in this lane, fixed on the same branch. `test_compose_mcp.py`'s
  `_structured_payload` test helper parsed the appended `` ```json `` block
  with a naive `str.find("```")` for the closing fence; once the shared dev
  workspace accumulated enough documents, one contained a literal
  triple-backtick inside its indexed content, which that naive search
  matched before the block's real closing fence and truncated the JSON
  mid-string (`test_compose_tenancy.py`, which imports the same helper,
  failed identically). It now decodes with `json.JSONDecoder.raw_decode`,
  which parses exactly one JSON value from the given offset and so cannot
  mistake an embedded backtick for a fence. Second, "exactly 6 smoke
  tests" — the invariant that keeps `e2e-smoke.yml` inside its 40-minute
  budget — was enforced only by comments; a new repo-root guard test
  (`tests/test_smoke_lane_size.py`) counts `@pytest.mark.smoke` occurrences
  across `services/*/tests/` and pins the count, so growing the lane now
  requires a conscious update to the pinned constant rather than a silent
  addition.

- **⚠️ `GET /v1/chunks/{document_id}/context` is now bounded and pageable
  (#219).** The endpoint concatenated every chunk with no limit: one
  169-chunk contract returned 298 KB / 117,086 chars (~29,300 tokens) in a
  single response, and the same handler backs the MCP
  `get_document_context` tool, where an agent could exhaust its own context
  in one call with no way to ask for less. New `max_chars` (default 20,000,
  max 100,000) and `offset` query parameters, plus `truncated`,
  `total_chars`, `offset` and `next_offset` response fields. Both
  `full_text` and `chunks` are windowed to the same character range —
  truncating only `full_text` would not have bounded the payload, since the
  chunk objects carried most of those 298 KB. REST and MCP share one
  windowing function so the default bound cannot drift between surfaces.
  **Breaking for any caller that relied on one call returning the whole
  document**: check `truncated` and page with `offset=next_offset`.

- **Retired `inherent.systems` origins dropped from the default
  `cors_origins` (#222).** The default allow-list is now the canonical `.sh`
  origins only, rather than carrying both. A retired domain left in a
  credentialed-CORS allow-list is a dangling-domain risk: whoever
  re-registers it inherits a standing grant. Deployments still serving
  `.systems` frontends mid-migration must add those origins explicitly via
  `CORS_ORIGINS`.

- **Config defaults single-sourced to stop silent drift (#202).** The
  Postgres database name is now `DEFAULT_DATABASE_NAME` in
  `inh-public-api-svc`'s `config/constants.py`, feeding both the
  `database_url` default and `cloud_sql_database` instead of being spelled
  `"knowledge_base"` twice; both services' `embedder.py` now derive
  `_DEFAULT_URL`/`_DEFAULT_DIM` from `Settings.model_fields[...].default`
  rather than re-hardcoding the TEI URL and embedding dimension as separate
  literals; `inh-ingestion-svc`'s dead `TASK_QUEUE_NAME` constant (a stale
  duplicate of `settings.temporal_task_queue`) is removed. Same values, no
  behavior change — asserted by test. Recovered from an unmerged branch
  authored by Prime and rebased onto the current registry-derived
  `ALLOWED_MIME_TYPES`.
- **Two more cross-service config defaults single-sourced: bucket name and
  mongodb_uri (#176).** Same drift shape #132 fixed for the S3 region:
  `inh-ingestion-svc`'s `storage_bucket` defaulted to `""` while
  `inh-public-api-svc`'s `aws_s3_bucket` defaulted to `"inherent-documents"`.
  Public-api is the writer (it stamps its own bucket into both the DB row
  and the MQ upload payload); ingestion only reads (`BaseStorageBackend`
  exposes `read_file`/`file_exists`/`get_size`, no write path), falling back
  to its own `storage_bucket` default only for a bucket-less event. So the
  empty default didn't misdirect a write — it made ingestion unable to
  resolve ANY bucket for such an event, raising `RuntimeError("No bucket
  specified")` and leaving the document stuck `failed`. Both now default
  from the shared `inh_contracts.defaults.DEFAULT_S3_BUCKET`
  (`"inherent-documents"`) — ingestion's default changes from `""` to that
  value, so a bucket-less event now resolves instead of failing. Both
  services'
  `mongodb_uri` defaults (`.../27017` vs `.../27017/main`) are now also
  single-sourced (`DEFAULT_MONGODB_URI`, no path segment); functionally a
  no-op either way since both services select the database explicitly via
  `mongodb_db_name`, not the URI path. Anti-drift contract tests added on
  each side (extends `test_settings_config_dedup_contract.py`).
- **⚠️ BREAKING (behavior) — format-aware chunking driven by the registry
  `chunking_hint` (#129).** `chunk_text` previously resolved
  sentences/paragraphs/tokens purely from config — the same rule for a
  one-page memo and a 10,000-row XLSX. **Measured cost, using the SHIPPED
  defaults** (`CHUNKING_STRATEGY=sentences`, `MAX_CHUNK_SIZE=1000`,
  `CHUNK_OVERLAP=200`, `EMBEDDING_MAX_TOKENS=512` → effective 787-char
  budget — every value `.env.example`/`settings.py` actually ship, not a
  hypothetical `tokens` config): a 10,000-row XLSX (510,258 extracted chars)
  produced exactly **ONE chunk**, because the sentence splitter (`[.!?]`)
  never finds a boundary in pipe-delimited rows with no sentence-ending
  punctuation — and `embedder.py`'s TEI call uses `truncate=True` at the
  embedding model's ~256-token input limit, so **~99.8% of that single
  chunk's content was silently discarded before a vector was ever
  computed.** This is not a worst case; it is what the out-of-the-box
  configuration does today. A synthetic `.eml` under the same defaults
  produced 14 chunks, of which exactly 1 carried both `From:` and
  `Subject:`. `chunk_text` now resolves its strategy by precedence:
  per-document override > registry `chunking_hint`
  (`inh_contracts.FILE_TYPE_REGISTRY`, #117) > global `CHUNKING_STRATEGY`.
  Every one of the 14 currently-registered formats has a hint, so
  **`CHUNKING_STRATEGY` no longer governs chunking for any of them** — it is
  now consulted only for a content type with no registry entry (already a
  rare, near-error path since #117 hard-fails unregistered types at
  extraction). **Upgrade:** there is currently no per-document lever to force
  one strategy uniformly after this change — `DocumentIngestionInput.
  chunking_strategy` exists at the workflow/activity layer but neither the
  REST `POST /v1/documents` route nor the MCP `upload_document` tool expose
  it yet (tracked separately, #198); a deployment that relied on
  `CHUNKING_STRATEGY` for non-default behavior across every format has no
  workaround until #198 lands. Hint dispatch: `tabular` (csv, xlsx)
  row-based chunking that never splits a row and carries the table header
  (+ XLSX sheet heading, "(continued)" suffix stripped from injected copies)
  into every chunk, packing reserves room for that injection up front so
  content never exceeds the configured budget; `structured` (json, pptx)
  section-based chunking split at the extractor's own `## ` markers,
  degrading to size-based chunking when none exist; `prose` (txt, markdown,
  docx, eml, epub, rtf, odt, pdf, html) unchanged sentence chunking unless
  the text opens with a `Key: value` header block that's at least 2 lines
  long (an email's From/To/Cc/Date/Subject), in which case that block is
  carried into every chunk instead of only the one positionally containing
  it — each field/line capped independently at 200 chars rather than
  truncating the whole block from the tail, so a large recipient list
  trims itself rather than dropping `Subject:` (the field emitted last,
  and the one with the most retrieval value); the sentence chunker's
  `overlap` is clamped to at most half of the header-reserved budget so a
  large header can't collapse chunking stride toward zero. `media` (png)
  unchanged size-based chunking. Any injected context (table header,
  section heading) is capped at min(500, max_size / 3) chars and a slicer
  for an oversized single row/line guarantees at least `max_size / 5` chars
  of real forward progress per chunk regardless of context size — both
  scale with the configured budget instead of using a fixed absolute cap,
  which could otherwise turn one oversized row into one chunk per
  character at a small `MAX_CHUNK_SIZE` or embedding token budget. Measured
  after (same shipped defaults): the same XLSX produces 801 chunks, 801/801
  (100%) self-describing, at **+6.9%** total content chars (context
  injection, no overlap on the row-based path); the same `.eml` produces
  17/17 (100%) self-describing chunks at **+27%** chars (the injected
  header cost, now correctly bounded regardless of recipient-list size —
  a large recipient count no longer explodes chunk count: two independent
  reviews measured a naive unclamped overlap turning a 32-chunk email into
  348 chunks with only 1/348 still carrying `Subject:`; this is fixed).
  Every chunk now records the strategy that produced it in
  `metadata.chunking_strategy` (`rows` / `sections` / `prose_header` /
  `sentences` / `paragraphs` / `tokens`) for eval attribution, persisted in
  Postgres `document_chunks` metadata JSONB and as a new Weaviate
  `chunking_strategy` TEXT property, `index_searchable=False` since it's a
  closed set of internal names, not prose to keyword-match (added to
  `_get_chunk_properties`; existing collections pick it up via the existing
  `_reconcile_collection_properties` add-missing-property path — additive,
  no manual migration needed). Surfacing it through `inh-public-api-svc`'s
  search response is tracked separately (#196) — that service's GraphQL
  query has an explicit field list that doesn't select it yet. See
  `docs/reference/configuration.md`'s "Format-aware chunking" subsection,
  `docs/examples/README.md`'s note on the relaxed chunk-offset invariant,
  and the module docstring in
  `services/inh-ingestion-svc/src/temporal/activities/chunk.py`.
  **Existing indexed documents are unaffected by this release** — they keep
  their old chunk boundaries until re-ingested/refreshed; there is no
  migration or backfill in this change, so search results mix old- and
  new-style chunks until a workspace's documents are re-ingested. Follow-up
  work tracked separately: #196 (surface `chunking_strategy` through
  search), #198 (wire the per-document override through the upload
  surface), #199 (tabular/structured judgments in the retrieval-eval
  corpus — the tabular hint's row-based chunking, the largest behavioral
  change here, is currently invisible to the eval gate).

- **⚠️ BREAKING (behavior) — per-document result diversification now on by
  default (#146).** `enable_diversification` (added opt-in, off by default,
  in the entry above) now defaults to `True`: both eval-gate conditions this
  ADR required — documented eval improvement (recall@5 0.5 → 1.0 on the
  `multi_doc_crowding` golden-corpus category, every other pooled per-mode
  metric flat or improved) and maintainer approval — are now met (ADR 0004's
  2026-08-06 amendment). Search results for every caller now round-robin
  across `document_id` before truncating to the page size instead of a plain
  score-sorted truncate, so a query where one document's chunks previously
  filled the whole result page will now surface other genuinely relevant
  documents too; ranking order can shift for any multi-chunk-per-document
  query, not just crowded ones, even when nothing about that query's own
  relevance changed. Reproduced concretely by this same release's #129
  chunking change: `sample.json` going from 1 to 4 chunks crowded the
  keyword-mode top-5 on the golden corpus (`keyword.mrr` 0.8205 → 0.7821,
  `keyword.ndcg@5` 0.7137 → 0.6835, both beyond the 0.02 gate tolerance,
  `recall@5` unchanged in all three modes — the right document stayed
  retrievable, only its rank slipped); diversification exists to prevent
  exactly this. The mechanism (`SearchService._diversify_by_document`, the
  wider Weaviate over-fetch in `_build_graphql`) is unchanged code — only the
  default moved. **Upgrade:** an operator who wants the pre-#146 ranking sets
  `ENABLE_DIVERSIFICATION=false`. See
  [ADR 0004](https://github.com/inherent-prime/inherent/blob/main/docs/adr/0004-per-document-diversification.md)
  and its amendment.

- **Package versions bumped for the release unit that changed.** Bumps
  `inh-ingestion-svc` 0.5.0 → 0.6.0 (breaking `workspace_id` requirements
  across eight routes, plus the file-type registry) and `inh-public-api-svc`
  0.2.0 → 0.3.0 (MCP Streamable HTTP transport, breaking MCP auth binding).
  `inh-contracts` stays at 2.2.0 — already bumped during this cycle by the
  changes that touched it. Both `uv.lock` files were regenerated to match, so
  the images (which build from the lock since #226) carry the same versions.
  These remain package versions: the published **image** tag is the
  repository-level release tag, decoupled by design.

### Removed

- **Unused runtime dependencies dropped** to shrink the install surface of
  both service images: `aiobreaker` and `psycopg[binary]` from
  `inh-public-api-svc` (DB access is async-only via `asyncpg`; no circuit
  breaker or sync driver is imported), and `packaging` from
  `inh-ingestion-svc` (not imported anywhere). No behavior change.
- **Dead `PLAN_RATE_LIMITS` pricing-tier constant removed** from
  `inh-public-api-svc/src/config/constants.py` (and its `config/__init__`
  re-export). It hardcoded commercial plan pricing (`starter`/`pro`/`team`/
  `enterprise`, `$149`–`$2K+`/month) that this OSS repo has no billing system
  for and that was read nowhere — per-key limits come from `ApiKey.rate_limit`
  (default `DEFAULT_RATE_LIMIT`/`RATE_LIMIT_DEFAULT`). No behavior change
  (#151).

### Fixed

- **CI's `inh-ingestion-svc` Postgres schema now matches dev/prod
  (schema-fidelity gap).** `ci.yml`'s ingestion job provisioned its
  `postgres:15` service container solely via `DatabaseService.ensure_schema()`
  (SQLAlchemy `metadata.create_all()`), never `scripts/migrations/*.sql` —
  the same path `docker-compose.yml`'s `postgres-init` service and the
  in-image `SERVICE_MODE=migrate` runner use for dev/staging/prod. The two
  schema sources had already silently diverged: migration 012 adds
  `workspace_metadata.user_id -> tenants.user_id` (`fk_workspace_tenant`),
  a foreign key the SQLAlchemy `Table` never declared, so CI's schema
  structurally lacked it and any test violating it passed in CI while
  failing against a real migrated database. `tests/test_database.py`'s
  `test_upsert_workspace_metadata`, `test_update_workspace_stats`, and
  `test_delete_workspace_data` now create the owning `tenants` row first
  (`db_service.upsert_tenant(user_id)`), mirroring what
  `TenantManager.ensure_tenant_exists` always does in production. `ci.yml`
  now applies every `scripts/migrations/*.sql` file, in filename order,
  against the service container before tests run, failing loudly
  (`set -e` + `ON_ERROR_STOP=1`) on the first error. The SQLAlchemy
  `workspace_metadata.user_id` column also gained the missing
  `ForeignKey("tenants.user_id", ondelete="CASCADE")` so `ensure_schema()`
  (test-only — no production or Compose path calls it) agrees with the
  migration. A new root-suite guard (`tests/test_ci_schema_fidelity.py`)
  pins that `ci.yml` keeps applying the migrations.

- **Eval-gate tolerance derived from corpus resolution (#236).** The
  compose retrieval-eval hard gate compared each per-mode metric to the
  committed baseline against a single fixed `EVAL_GATE_TOLERANCE` (`0.02`),
  which is finer than what a 13-query golden corpus can actually resolve:
  the smallest possible move a single query's rank change can produce in
  pooled `mrr` is `0.5/13 ≈ 0.0385`, already above `0.02`. Any single-query
  rank slip therefore hard-failed the gate regardless of how every other
  metric moved — this hit `main` on ~5 of the last 7 nightly runs and once
  blocked it for three days on a net-positive change (#237). `tests/evals/eval_gate.py`
  gains `min_detectable_delta(metric, n)` (the smallest single-query step
  for a metric family — `0.5/n` for `mrr`, `1/n` for `recall@k`,
  `(1 - 1/log2(3))/n` for `ndcg@k`) and `effective_tolerance(metric, n,
  floor)` (`max(floor, min_detectable_delta(...))`). `EVAL_GATE_TOLERANCE`
  keeps its name and default but now means the *floor* under the derived
  per-metric tolerance, not the tolerance itself; `n` is the number of gated
  golden queries (`category != "abstention"`, currently 13), computed from
  the same in-memory pool `test_compose_retrieval_regression.py` already
  uses for its pooled averages. The `check` CLI subcommand gains
  `--num-queries`/`--qrels` to opt into the same derivation; omitting both
  preserves the exact pre-fix flat-tolerance behavior.
  `corpus/retrieval_baseline.json`'s values are unchanged — only its
  `_comment` was updated to describe the new tolerance semantics. See
  `docs/testing.md`'s "Tolerance is derived from corpus resolution" section
  and [ADR 0003](https://github.com/inherent-prime/inherent/blob/main/docs/adr/0003-traffic-mined-retrieval-evals.md)'s
  2026-08-12 amendment for the full formula and CLI/CI precedence.

- **`POST /v1/search` returned an `event_id` before the capture row existed
  (#242, #240).** The id was minted, attached to the response, and the INSERT
  scheduled via `BackgroundTasks` — which Starlette runs *after* the response
  is sent. A caller that posted `/v1/evals/feedback` on the next round trip
  raced the write and got `404 Unknown event_id`. The insert usually won, so
  this surfaced as an intermittent CI failure, but it was a live contract bug:
  `report_feedback` is an MCP tool, ADR 0003 makes `event_id` the public join
  key for external eval stacks, and the documented flywheel is search →
  feedback back to back. Search now awaits the insert before returning, and
  omits `event_id` entirely when capture fails rather than advertising an id
  that resolves to nothing. Capture still cannot fail or raise into a search;
  the retention purge stays write-behind. The `404` message no longer blames
  the retention window as the sole cause — it sent this investigation down the
  wrong path first.

- **Any evals failure was reported as a ranking regression (#242, #240).** The
  CI gate step selected `-m 'retrieval_eval and compose'`, which matched both
  the ranking-regression test and the flywheel test, so an unrelated failure
  surfaced as `##[error] retrieval-eval hard gate failed -- a per-mode metric
  regressed beyond tolerance` and filed a ranking-regression issue. A narrower
  `eval_gate` marker now carries the hard gate alone; the flywheel test moved
  to the general compose step, where its failure is reported as itself. Test
  coverage is unchanged — the two steps still partition the same 9 compose
  tests, 1 + 8 instead of 2 + 7.

- **Retrieval-eval baseline re-seeded to the shipped diversification default,
  unblocking `main` (#237, #146).** The compose retrieval-eval hard gate had
  failed every push and nightly on `main` since sha `edd9f0c`, on one metric:
  `keyword.mrr` 0.8205 → 0.7821. ADR 0004's 2026-08-06 amendment deliberately
  left `corpus/retrieval_baseline.json` at flag-**off** numbers so CI would
  judge the flag-**on** default (#146) together with format-aware chunking
  (#129) on its own merits. That verdict came back bit-identical on two runs:
  eight of nine gated metrics flat or improved (recall@5 +0.038 semantic and
  hybrid, +0.077 keyword; nDCG@5 up in all three modes; `multi_doc_crowding`
  recall 0.5 → 1.0) and one regressed by exactly 0.5/13 — a single golden
  query whose judged-relevant document moved from rank 1 to rank 2 in keyword
  mode. The baseline now records the flag-on measurement. No behavior change:
  `Settings.enable_diversification` has defaulted to `True` since 2026-08-06,
  and the ranking code is untouched. The gate's own resolution limit — a 0.02
  tolerance is finer than the 0.0385 minimum single-query MRR step on a
  13-query corpus, so the automated `max(current, baseline)` ratchet can never
  express this trade — is tracked in #236. **Fixed later in this same
  `[Unreleased]` section** — `EVAL_GATE_TOLERANCE` is now a floor under a
  per-metric tolerance derived from corpus resolution
  (`max(floor, min_detectable_delta(metric, n))`), so a single query's rank
  slip no longer requires a manual re-seed like this one; see the "Eval-gate
  tolerance derived from corpus resolution" entry below and
  [ADR 0003](https://github.com/inherent-prime/inherent/blob/main/docs/adr/0003-traffic-mined-retrieval-evals.md)'s
  2026-08-12 amendment.

- **Service images ignored `uv.lock` and shipped a different dependency set
  than CI tested (#226, #225).** Both service Dockerfiles installed with
  `uv pip install --system [-e] .`, which ignores the lockfile and re-resolves
  every `>=` constraint against PyPI at build time, while CI's test venv used
  `uv sync --frozen`. The image's dependencies were therefore a function of
  its build date rather than of anything in the repo — the tests vouched for
  one set while the image shipped another. The two had drifted to 58 differing
  packages and 9 major-version jumps (`starlette` 0.50→1.6, `redis` 7→8,
  `cryptography` 46→50, …) before `mcp` 2.0.0 shipped a low-level `Server`
  without the `@server.list_tools()` / `@server.call_tool()` decorators that
  `src/mcp_server/` builds on, crashing `inh-public-api-svc` on startup with
  `AttributeError: 'Server' object has no attribute 'list_tools'` and turning
  the integration workflow red with no code change on our side. Both images
  now install the locked set (`uv export --frozen` → `uv pip install -r` →
  project install with `--no-deps`), so image deps, lockfile deps and test-venv
  deps are the same by construction. `mcp` is additionally capped `<2` so the
  incompatibility is a declared constraint rather than an accident of lock
  timing. No runtime test can catch this class — the test venv is correct by
  construction and only the image is wrong — so it is pinned statically in
  `tests/test_docker_lockfile_pinning.py`.

- **`POST /v1/search` returned HTTP 500 whenever `document_ids` was supplied
  (#218).** The Weaviate GraphQL `where` clause was built by `json.dumps`-ing
  a dict and regex-stripping quotes off its keys only, which left `operator`
  — a GraphQL enum Weaviate requires unquoted — wrapped in quotes, and
  emitted `valueTextArray`, the Python-client v3 field name that is not a
  GraphQL argument at all. Every filtered search was a syntax error Weaviate
  surfaced as an opaque 500, on REST and on the MCP `search_documents` tool
  alike. The clause is now built from typed parts with the operator
  validated against an explicit allow-list. Fixing the syntax alone would
  have traded a crash for silent wrong answers: `document_id` is a
  `DataType.TEXT` property on Weaviate's default `word` tokenization, so
  `ContainsAny` matches tokens rather than whole strings and a hyphenated
  UUID splits into five — a chunk from an unrelated document sharing one
  token passed the filter. An exact client-side post-filter closes that, and
  the over-fetch that previously triggered on `min_score` alone now also
  triggers on `document_ids` so discarded rows cannot starve the page. The
  underlying tokenization migration is tracked in #223.

- **`trace_id` was always null on unhandled-exception 500s (#222).** The
  catch-all was registered via `@app.exception_handler(Exception)`, and
  Starlette's `build_middleware_stack` special-cases `Exception`/500: it
  moves that handler out of the innermost `ExceptionMiddleware` and installs
  it on `ServerErrorMiddleware`, the outermost layer, which wraps
  `RequestContextMiddleware` entirely — so the handler ran with no request
  context to read `request_id` from. `InherentAPIError`,
  `RequestValidationError` and `HTTPException` stay on `ExceptionMiddleware`
  and were never affected, which is why the gap only showed on the
  unexpected-error path a production reporter actually hits. The previously
  dead `ErrorHandlerMiddleware` is now wired into the stack directly inside
  `RequestContextMiddleware`.

- **RFC-7807 error `type` URIs pointed at the retired `inherent.systems`
  domain (#222).** Served error payloads and the published OpenAPI examples
  disagreed with the documented `.sh` form, and `type` is meant to be a
  dereferenceable identifier — a developer pasting one into a browser landed
  nowhere. The base is now a configurable `error_base_url` setting
  (`ERROR_BASE_URL`, default `https://api.inherent.sh/errors`) read at call
  time, so changing domains is one setting rather than a grep.

- **MCP `upload_document` tool schema described a stale, false
  `content_type` contract (#193).** The `_TOOLS["upload_document"]`
  description and its `content_type` schema property both hardcoded
  "must be one of text/plain, text/markdown (default), text/csv, text/html"
  and "must be text/*" — stale since #121/#122/#127 added YAML/TOML/XML,
  source code, and SRT/WebVTT: ~30 types are accepted today, several not
  `text/*`-prefixed (`application/typescript`, `application/x-sh`,
  `application/sql`, `application/yaml`), and the default is derived from
  the filename's extension, not a flat `text/markdown`. This is the surface
  an MCP agent reads via `list_tools` before ever opening `docs/`. Both
  strings are now built from `SUPPORTED_TEXT_MIME_TYPES`
  (`inh_contracts.file_types.mcp_mime_types()`) at module load, so they
  cannot restate a stale subset again. The module docstring's matching
  stale list was also corrected to describe the mechanism instead of a
  literal type enumeration.

- **MCP `upload_document` schema advertised a client-visible `content_type`
  default, defeating #197's extension-derived default for any client that
  auto-fills an omitted argument from its advertised default (#193 review
  follow-up).** The `content_type` schema property still carried
  `"default": "text/markdown"` after the #193 fix above — a JSON Schema
  `default` is sent to the CLIENT, and several real MCP clients pre-fill an
  omitted argument from it before the server ever observes an omission, so
  `content_type = declared_content_type or _default_upload_content_type(...)`
  received an explicit `"text/markdown"` on every such client's upload
  regardless of the real extension, silently reintroducing #197's "code
  file mislabelled as prose" defect through the schema (measured: `main.go`
  with `content_type` absent stored `text/x-go`/`chunking_hint=code`; with
  the client-filled `text/markdown` default it stored
  `text/markdown`/`chunking_hint=prose`). The `default` is removed; the
  fallback behavior is documented in the property's `description` text only
  (never advertised as a schema default), and an explicitly-declared
  `content_type` is still always honored as-is, never re-derived from the
  filename.

- **PDF and JSON extractors retried deterministic (unfixable) failures 3x
  (#195).** `_extract_pdf_text`/`_extract_json_text`
  (`services/inh-ingestion-svc/src/temporal/activities/extract.py`) left
  `pypdf.PdfReader()` construction and `json.loads` completely unwrapped — a
  corrupt/truncated/password-protected PDF or malformed JSON upload raised
  the library's raw exception directly, and Temporal's default 3-attempt
  `RetryPolicy` retried it 3x before giving up on an outcome already known
  at attempt 1 (the same defect the #118/#119 review fixed for XLSX/PPTX/
  DOCX). Both now raise a non-retryable `ApplicationError` naming the likely
  cause (corrupt/truncated/password-protected/wrong format). PDF's wrap is
  scoped to ONLY `PdfReader()` construction — matching `_extract_xlsx_text`'s
  `load_workbook`-only precedent — so a `MemoryError` from a pathological
  PDF during page iteration stays retryable (a load-dependent condition, not
  a property of the bytes) instead of being permanently dead-lettered.
  Review follow-up: `DocumentIngestionWorkflow.run`
  (`services/inh-ingestion-svc/src/temporal/workflows/document_ingestion.py`)
  interpolated `str(e)` on the Temporal `ActivityError` wrapping every
  activity failure — `ActivityError`'s own message is always the generic,
  hardcoded `"Activity task failed"`; the real cause lives on `.cause` (the
  same trap `chunk_edit.py` already documents and works around). Every
  extraction failure's `error_message`, dead-letter row, and completion
  event read `"Activity task failed"` regardless of this fix, and
  `_classify_error("Activity task failed")` matches none of its keywords —
  classifying as `"unknown"` and never surfacing via
  `GET /dead-letter?error_type=extraction_failed`. Now uses
  `str(getattr(e, "cause", None) or e)` at all four sites, so the real cause
  (this fix's non-retryable `ApplicationError`, or any other activity
  failure) actually reaches the document's `error_message` and classifies
  correctly. Pattern sweep found the same unwrapped-extractor defect,
  unfixed, in EPUB, RTF, ODT, and SRT/WebVTT extraction — filed separately
  as #206 (out of this issue's scope).
- **EPUB, RTF, ODT, and SRT/WebVTT extractors retried deterministic
  (unfixable) failures 3x (#206).** `_extract_epub_text` (10 sites),
  `_extract_rtf_text` (3), `_extract_odt_text` (6), and
  `_extract_subtitle_text` (1)
  (`services/inh-ingestion-svc/src/temporal/activities/extract.py`) raised a
  bare `RuntimeError` on corrupt/truncated zips, DRM-protected EPUBs,
  missing/unparseable container.xml/content.opf/content.xml, a missing
  spine or `office:body`, a missing `striprtf` dependency, an unparseable
  RTF/EPUB/ODT payload, or no cues with a recognizable timestamp line — all
  deterministic given the uploaded bytes, so Temporal's default 3-attempt
  `RetryPolicy` retried an outcome already known at attempt 1. Same fix
  shape as #195 and the #118/#119 precedent: all 20 sites now raise a
  non-retryable `ApplicationError` naming the likely cause. Every EPUB/ODT
  except clause is scoped to a narrow exception type
  (`zipfile.BadZipFile`/`KeyError`/`ET.ParseError`), so a `MemoryError` from
  a pathological zip or oversized XML part is never caught and stays
  retryable; RTF's `rtf_to_text` wrap explicitly re-raises `MemoryError`
  before its broad `except Exception`, mirroring `_extract_pdf_text`'s
  construction-only wrap (#195 review follow-up). Pattern sweep of the rest
  of this file plus both services found one related, unfixed defect (not in
  this issue's scope): `_extract_docx_text`'s own broad except wraps its
  paragraph-iteration loop with no `MemoryError` carve-out, unlike the
  PDF/EPUB/ODT precedent it should be following — filed as #215.
- **MCP upload labelled every source-code file `text/x-python` when
  `content_type` was omitted (#197).** `_default_upload_content_type`
  (`services/inh-public-api-svc/src/mcp_server/server.py`) took
  `spec.mime_types[0]` as "the" MIME type for a resolved spec — correct for
  every format registered before #122, each of which describes exactly one
  format, but the `code` spec (#122) pools 22 MIME aliases across 21
  distinct languages under one registry entry, so `mime_types[0]` was always
  `"text/x-python"` regardless of the real language: `app.js`, `lib.go`,
  `Main.java`, `q.sql`, `s.sh`, and `x.rs` all resolved to `text/x-python`.
  `inh_contracts.file_types.FileTypeSpec` gained a `mime_type_by_extension`
  override (populated for the `code` spec only) and a
  `mime_type_for_extension` helper that consults it, falling back to
  `mime_types[0]` unchanged for every single-format spec. Functionally
  harmless (every code MIME routes to the same extractor) but a wrong
  language label on a retrieved code chunk is an integrity problem for an
  agent citing search results. Pinned cross-surface in
  `tests/contract/test_failure_parity.py::TestUploadCodeContentTypeLabelParity`
  (REST's client-declared `Content-Type` and MCP's now-fixed default must
  store the identical label for the same file).
- **`HEALTH_CHECK_TIMEOUT_SECONDS` was declared but had zero call sites;
  setting it silently did nothing (#203).** `inh-public-api-svc`'s
  `/health/ready` endpoint read hardcoded `DATABASE_HEALTH_CHECK_TIMEOUT` /
  `WEAVIATE_HEALTH_CHECK_TIMEOUT` constants instead of
  `settings.health_check_timeout_seconds` — an operator raising the timeout
  to stop a liveness/readiness probe from flapping against a slow Postgres
  or Weaviate changed nothing; the probe kept timing out at the hardcoded
  5.0s. Replaced with two independent knobs,
  `database_health_check_timeout_seconds` (env
  `DATABASE_HEALTH_CHECK_TIMEOUT_SECONDS`) and
  `weaviate_health_check_timeout_seconds` (env
  `WEAVIATE_HEALTH_CHECK_TIMEOUT_SECONDS`), rather than reconnecting the
  single dead knob — the readiness check already treats the two
  dependencies as having different latency tolerances (100ms vs 500ms
  "high latency" thresholds; Weaviate vector search is expected to be
  slower), so one shared timeout would force one dependency's probe to
  inherit the other's budget. No behavior change: both new knobs default to
  `5.0`, identical to the two constants they replace, and the removed
  `HEALTH_CHECK_TIMEOUT_SECONDS` had no reader to begin with (both
  services' `model_config` uses `extra="ignore"`, so a value an operator had
  set for it is silently dropped, not an error). Also fixes a deeper
  instance of the same defect found while wiring this up:
  `SearchService.is_connected()` hardcoded its own 5.0s `httpx` timeout
  independently of the `wait_for` wrapping it in `health.py`, so raising the
  new Weaviate setting above 5.0 still would not have worked; `timeout` is
  now a required parameter the caller must supply explicitly.
- **⚠️ BREAKING (deploy) — S3 region default drift between inh-ingestion-svc
  and inh-public-api-svc (#132).** public-api's `AWS_S3_REGION` defaulted to
  `eu-central-1` while ingestion's `AWS_REGION` defaulted to `nbg1` (a Hetzner
  Object Storage location code, never actually reachable as an app default);
  a deployment that set only one of these two differently-named env vars
  silently left the other service on its own default, so uploads and reads
  could target different regions/buckets. Both now default from a single
  `inh_contracts.defaults.DEFAULT_S3_REGION` (`us-east-1`, matching the
  deployed default already in `docker-compose.yml` / `infra/server.tf` /
  `.env.example`), and public-api now also accepts a lone `AWS_REGION` (with
  `AWS_S3_REGION` still taking precedence when both are set), so setting
  ingestion's var alone — as `docs/deploy/production.md` step 3 already
  instructs — now configures both services identically. An anti-drift
  contract test on each side pins the shared constant and the alias fallback.
  **Upgrade:** any deployment that did not explicitly set `AWS_REGION` /
  `AWS_S3_REGION` changes its S3 signing region on upgrade (`nbg1` /
  `eu-central-1` → `us-east-1`); set the var explicitly before upgrading if
  your bucket lives elsewhere.
- **⚠️ BREAKING (behavior) — re-indexing a document while its prior ingestion
  workflow was still open stalled ~10min instead of completing (#110).**
  `DocumentIngestionWorkflow` is started with a fixed id
  (`ingest-{document_id}`) so status queries can address a run by
  document_id. A re-index/refresh enqueued while the prior run for that
  document_id was still open (edited-content re-upload, or the
  `/documents/{id}/refresh` endpoint under load) collided on that id:
  Temporal's default `id_conflict_policy` raised `WorkflowAlreadyStartedError`,
  which propagated out of the MQ handler
  (`TemporalWorkflowTrigger.trigger_workflow_async`,
  `services/inh-ingestion-svc/src/temporal/trigger.py`) so the message was
  never ACKed. Every `RedisMQService` redelivery hit the same still-open run
  and failed again, so the caller waited out however long the stale run took
  to close on its own (~10min observed in CI run 29222060795 — not a fixed
  timeout). The MQ upload/refresh path now passes
  `id_conflict_policy=WorkflowIDConflictPolicy.TERMINATE_EXISTING`, so a
  fresh re-index/refresh always supersedes a stale in-flight run instead of
  colliding with it — the newest content wins immediately instead of after a
  stall. **This changes two caller-visible behaviors**: (1) rapid successive
  re-index/refresh requests for the same document now mean only the LAST one
  completes — an in-flight ingestion can be terminated by an unrelated
  actor's re-index/refresh for the same document, where previously both ran
  to completion in sequence; (2) `POST /ingest?wait=true` can now return
  `409 {"status": "superseded_by_newer_request"}` if a concurrent
  upload/refresh for the same document terminates the run it was waiting on,
  where previously that call always blocked until its own run finished.
  Termination does not stop an already-dispatched Temporal ACTIVITY (only the
  workflow) — a fencing token (`processed_documents.active_run_id`, migration
  016) on the store activities stops a superseded run's late write from
  clobbering the newer run's already-committed content; a dead-letter retry
  (`POST /dead-letter/{id}/retry`) deliberately keeps the OLD
  reject-on-collision behavior instead, since it may be replaying stale
  content. A background sweep (`worker.py::_periodic_staging_cleanup`, every
  15 min) now also cleans `ingestion_staging` rows a terminated run orphans,
  since termination skips the workflow's own cleanup step. The claim itself
  (`create_pending_document`) is ordered by each run's Temporal start time
  (`active_run_claimed_at`, migration 017), not by which claim write commits
  last — otherwise an earlier-starting, terminated run's still-in-flight
  claim could land after, and overwrite, a later-starting run's claim,
  fencing the legitimate newest run out of its own store step (found in
  follow-up review). `update_document_status` is fenced the same way, so a
  terminated run's stale status write can't leave `status='processing'`
  stuck forever on a document whose content is otherwise correct.
  **Upgrade:** run migrations `016_active_run_fencing.sql` and
  `017_active_run_claim_ordering.sql` (`scripts/migrations/`, applied
  automatically by `postgres-init` / `run_migrations.sh`) before deploying —
  the store and status-write activities depend on the `active_run_id` /
  `active_run_claimed_at` columns existing. No configuration changes
  required.
- **⚠️ BREAKING (API) — genuinely mislabeled uploads (byte/type or
  filename/type contradictions) are now rejected at intake; unregistered
  types reaching extraction hard-fail instead of silently garbling (#117).**
  No correctly-labeled upload of any of the 8 supported types is newly
  rejected — that was the bar an internal review held this to, catching and
  fixing four false-positive rejections before merge (see PR discussion):
  sibling text/* mislabeling (`README.md` sent as `text/plain`, `data.csv`
  as `text/plain`, etc. — `text/plain` is a truthful, IANA-valid
  Content-Type for any text file and is routinely what real clients send),
  a PDF whose bytes start with a BOM/leading whitespace before `%PDF-`
  (pypdf parses these fine; the sniff now scans a 1024-byte window instead
  of requiring the signature at byte 0), and a structural bug that would
  have made the registry reject EVERY `.docx` upload the moment a sibling
  OOXML format (#118 XLSX) is registered (shared-signature formats are now
  explicitly tolerated as "cannot disambiguate, allow both" rather than
  "reject both"). What IS newly rejected: (1) bytes that contradict the
  declared type at the binary-signature level (e.g. PNG bytes declared
  `text/plain`, or a file declared `application/pdf` whose bytes are not a
  PDF) — `POST /v1/documents` and the MCP `upload_document` tool (sharing
  the same `intake_document` pipeline) now return `400 Bad Request` before
  anything is stored, no document row, no S3 object; (2) a filename with a
  recognized BINARY extension (`.pdf`, `.docx`, `.png`, ...) that contradicts
  the declared type (e.g. `report.pdf` declared `text/plain`) — a
  text-format extension never triggers this, only a binary one; (3) a
  content type accepted at upload but missing from ingestion's extraction
  dispatch, which fell through to `content.decode("utf-8", errors="ignore")`
  producing empty/corrupted chunks, now fails the document with a clear
  `error_message` instead. Also **benign widening**, not a tightening:
  `Content-Type` matching is now case-insensitive and strips parameters
  (`TEXT/PLAIN` and `text/plain; charset=utf-8` were both previously
  rejected by exact string match and are now accepted as `text/plain`) —
  same 8 supported types, just more of their real-world spellings
  recognized. Text extraction also switched from `errors="ignore"` (which
  silently DELETED any non-UTF-8 byte) to `charset-normalizer` encoding
  detection. **Upgrade note**: a client uploading a file whose declared
  type, filename, and bytes genuinely disagree with each other — previously
  silently "working" with garbled or truncated extracted text — now gets a
  `400` at upload or a `failed` document status instead; this is the
  intended fix, not a regression. A client sending any consistent,
  correctly-labeled upload of the 8 supported types is unaffected.

- **Retrieval-eval baseline ratchet silently never ran (#139 follow-up).**
  `eval-baseline-ratchet` pushed its ratchet commit straight to `main`, but
  branch protection rejects direct `github-actions[bot]` pushes — every
  attempt failed with `remote rejected (protected branch hook declined)`, so
  the committed baseline stayed at its seeded zeros on every green run since
  #139 shipped, leaving the relative gate a no-op (only the absolute
  `RETRIEVAL_MIN_RECALL5` floor was ever live). The job now ratchets on a
  dedicated branch and opens (or updates) a PR instead of pushing to `main`,
  with auto-merge requested so a clean ratchet still needs no human action
  (`.github/workflows/integration.yml`). The PR-based fix went through two
  more rounds of cross-review before landing: the open-PR check
  (`gh pr view`) also matched an already-merged PR on the same reused branch,
  which would have silently skipped `gh pr create` forever after the first
  merge (fixed via `gh pr list --state open`); the branch's own
  baseline/history are now pulled forward before recomputing when a prior
  ratchet PR is still open, instead of resetting to `main`'s older copy,
  so a not-yet-merged rise is never dropped; and `--force-with-lease` now has
  the remote branch actually fetched first, since leasing against a ref that
  was never fetched was rejected as stale on any run after the first. The
  default `GITHUB_TOKEN` also doesn't trigger `ci.yml` on the PR it opens
  (GitHub excludes actions performed with it from firing other workflow
  runs), so the job now prefers an optional `RATCHET_PR_TOKEN` repo secret
  and falls back to a normal maintainer-merged PR if that secret isn't set.
  Seeded the first `corpus/retrieval_history.jsonl` line from a real
  measured run on `main` (commit `201363a`) instead of zeros, so the
  relative gate is live immediately; `corpus/retrieval_baseline.json` was
  seeded from that same run and then re-seeded again below once the golden
  corpus grew (see the diversification entry) — the committed baseline
  reflects the later measurement, not `201363a`, and the `_comment` field
  states which commit it came from. Also corrected
  `docs/advanced-indexes.md`'s placeholder eval targets from `@10` to `@5`
  — the compose gate only ever computes `recall@5`/`nDCG@5`, so a future
  advanced method cleared against `@10` numbers would not be measurable
  against the gate that exists.

- **Rate limiting never applied per-API-key in production (#149).** Starlette's
  `add_middleware` makes the *last*-added middleware run *first*; `main.py`
  registered `AuthenticationMiddleware` before `RateLimitingMiddleware`/
  `AuditLoggingMiddleware`, so the real dispatch order was
  `RateLimit → Audit → Auth`, the reverse of the file's own comment.
  `RateLimitingMiddleware` therefore always read `request.state.api_key_info`
  before auth had set it, bucketing every request — valid key or not — at the
  30/min unauthenticated-IP tier and causing cascading 429s under load.
  Reordered registration to match the documented flow; added
  `tests/integration/test_middleware_order.py` against the assembled app so a
  future reordering regresses here, not in production traffic. Also hardens
  the originally-suspected cause: a key-validation backend error is now
  distinguished (`request.state.auth_error`) from a simple missing/invalid
  key, logged at `warning` with an `auth_backend_error` metric instead of
  silently falling to `debug`, and bucketed at the moderate `DEFAULT_RATE_LIMIT`
  rather than the harshest unauthenticated tier.
- **Ingestion audit-log workflow retried forever — its Temporal namespace was
  never registered (#148).** `temporalio/auto-setup` only auto-creates
  `default`; the ingestion audit worker dispatches to a separate `audit`
  namespace (`TEMPORAL_AUDIT_NAMESPACE`) that nothing ever created, so every
  audit-log write failed with `NotFound` and retried in a tight loop for the
  lifetime of the stack. Added a `temporal-init` one-shot compose service
  (`docker-compose.yml`, `docker-compose.release.yml`) that registers it via
  `tctl`, gated on an idempotent `describe` check and wired as a dependency of
  the ingestion service. `tctl namespace describe/register <name>` silently
  ignores a trailing positional namespace and operates on `default` instead —
  the check uses the global `--namespace` flag ahead of the subcommand, and
  only treats a `describe` failure as "missing" when the error says so,
  refusing to register blindly (and blocking ingestion boot) on any other
  failure.
- **`uv.lock` drift from the unused-deps removal.** Both services' lock files
  still listed `aiobreaker`/`psycopg[binary]` (`inh-public-api-svc`) and
  `packaging` (`inh-ingestion-svc`) as locked dependencies after those were
  dropped from `pyproject.toml`; `uv sync --frozen` (used in CI) installs
  straight from the lock without re-checking it against `pyproject.toml`, so
  the stale packages kept installing silently. Regenerated both lock files —
  no behavior change, but the image install surface actually shrinks now as
  intended.
- **Chunk-edit Weaviate vector left stale after an edit.**
  `WeaviateService.update_chunk` updated the `content` property but never
  passed a new `vector=`; chunk collections have no server-side vectorizer,
  so the old embedding stayed attached to the new text and semantic search
  kept matching stale content after a `PATCH /chunks/{document_id}/{chunk_index}`
  edit. Re-embeds the new content and writes the fresh vector; `content_hash`
  now advances alongside `content` in both stores (`update_chunk_postgresql`
  already did this — #9; Weaviate did not) and `ingested_at` now advances in
  both stores too (neither did before this fix — a just-edited chunk
  otherwise reports `is_stale=false` from the search path (Weaviate-backed)
  and `is_stale=true` from the chunk/lineage path (PG-backed) at once). The
  Weaviate-update Temporal activity also now re-raises on failure instead of
  swallowing it into a false success: a permanent Weaviate failure surfaces
  as a 5xx to the caller and is recorded as a compensating `ingestion_events`
  row (itself retried, with CRITICAL-log + metric on exhaustion) instead of
  silently leaving PostgreSQL and the vector store diverged with no signal
  and no record. (#137)

### Security

- **MCP's `call_tool` dispatcher now checks `key_info.is_expired()` itself,
  closing a dispatcher-level failure-parity gap with REST (#180).** REST's
  `require_api_key` (`services/inh-public-api-svc/src/services/auth.py`)
  re-checks expiry after `validate_api_key` returns, rather than trusting the
  DB layer alone. MCP's dispatcher
  (`services/inh-public-api-svc/src/mcp_server/server.py`) previously
  dispatched straight to the tool handler once `validate_api_key` returned a
  non-`None` key, trusting every current and future `DatabaseService`
  implementation to independently filter expired rows. The real
  Postgres-backed implementation already does this (so it was not
  exploitable through it), but any alternate implementation that returned an
  already-expired `key_info` would have been silently accepted by MCP while
  the identical request was correctly rejected by REST. Pinned in
  `tests/contract/test_failure_parity.py::TestExpiredKeyDispatcherParity`.

- **`POST /ingest` (inh-ingestion-svc) accepted a caller-supplied
  `storage_path` alongside a caller-supplied `workspace_id` with no check
  that the two were related — a cross-tenant read path that #175/#177 had
  explicitly scoped this route out of on the reasoning that it is "a
  creation endpoint with nothing to own yet."** That reasoning was wrong:
  the endpoint doesn't just create a `processed_documents` row, it READS an
  object the caller names. A caller holding the single shared
  `INGESTION_API_KEY` could pair another tenant's genuine `storage_path`
  with their OWN `workspace_id`; the pipeline fetched those bytes,
  extracted, chunked, embedded, and filed the result into the attacker's
  own Weaviate tenant — readable afterwards through the attacker's own
  legitimate key, via ordinary search, with no need to compromise the
  victim's workspace at all.

  There is no existing PostgreSQL row for this endpoint to resolve
  ownership against (unlike every other route #175/#177 hardened), so the
  fix checks the one thing that IS knowable up front: the storage layout is
  workspace-prefixed, so `storage_path` must name the claimed `workspace_id`
  as its own path prefix (`workspaces/{workspace_id}/...` or
  `{workspace_id}/...` — both conventions are live in this codebase, see
  `src/api/ownership.py::require_storage_path_workspace_prefix`). The path
  is normalized (`posixpath.normpath`) before the prefix is read off it, so
  a `..`-disguised path can't nominally satisfy the check while actually
  resolving into a different workspace's subtree. Mismatch → **403**;
  `workspace_id` is additionally hardened the same three-layer way #177's
  post-review fix established (`Field(..., min_length=1)` on the request
  body, the shared `require_workspace_id` boundary check, and the resolver
  itself raising on a blank claim rather than silently widening).

  **This is NOT tenant-safety and must not be described as such.**
  `INGESTION_API_KEY` is one shared secret with no key→workspace binding
  (#177 follow-up, still open) — every tenant presents the identical
  secret. This fix proves `storage_path` is CONSISTENT with the
  `workspace_id` the caller CLAIMS; it does not, and cannot, prove the
  caller is ENTITLED to claim that `workspace_id`. A caller who knows or
  guesses a genuine `workspaces/{victim}/...` path can still pair it with
  `workspace_id={victim}` and pass this check. Only the key→workspace
  binding tracked in #177 closes that gap; until it lands, `POST /ingest`
  remains only as safe as every other route this codebase gates with
  `verify_api_key` alone. Pattern sweep (both services, for the same
  "caller-supplied fetch target with no workspace check" shape) found one
  more instance NOT covered by this fix and NOT fixable the same way:
  `storage_backend="azure"` on this same route fetches via an arbitrary
  caller-supplied `storage_url` instead of `storage_path`, bypassing this
  check entirely — no workspace-prefixed invariant exists for an arbitrary
  URL to be checked against. Filed as #214 rather than silently expanding
  this fix's scope or leaving it unmentioned. (#210)
- **`storage_backend="azure"` (the #214 bypass above) is now OFF by
  default.** `fetch_document` and `extract_text` (`inh-ingestion-svc`) both
  treat `storage_backend="azure"` as "fetch `storage_url` directly" — there
  is no real Azure Blob client anywhere in this codebase, and no in-repo
  caller ever sets `storage_backend="azure"` (`inh-public-api-svc`'s intake
  path always emits `s3`). Both activities now reject this branch with a
  clear error unless the new `ALLOW_URL_BASED_INGESTION` setting (default
  `false`) is explicitly turned on, closing #214's `storage_path`-less
  vector for every deployment that hasn't opted in. **This is not full
  closure**: an operator who does turn it on is knowingly left with only
  #34's SSRF guard (blocks metadata/loopback/RFC1918 targets, permits any
  other reachable http/https URL) between a caller-supplied URL and their
  tenant's Weaviate store — the gate controls whether the vector exists at
  all, not what it can reach once enabled. Both activities carry their own
  copy of the gate rather than trusting the workflow's earlier step, since
  Temporal activities are independently retryable/replayable. (#214)
- **`POST /ingest` started `DocumentIngestionWorkflow` with no `source`
  memo, the one of three start sites #141 didn't cover.** `trigger.py`'s two
  MQ-driven start sites have carried a `{"source": ..., "connection_id":
  ..., "sync_id": ...}` Temporal memo since #141, so operators can tell a
  connector sync apart from a manual/API trigger in the Temporal UI summary
  panel. This direct HTTP path showed no memo at all — not even
  `"unknown"` — because its request model (`IngestRequest`) has no
  `source`/`connection_id`/`sync_id` fields to build one from. Rather than
  add unused fields with nothing to populate them, this route now calls the
  same memo-shape function (extracted to module-level
  `build_ingestion_source_memo` in `trigger.py`, `_build_source_memo`
  delegates to it) with a hardcoded `source="api-direct"` — this path is
  inherently a direct/manual trigger with no connector to attribute it to.
  (#178)
- **Seven more inh-ingestion-svc endpoints trusted a caller-supplied
  `workspace_id`/`document_id`/`job_id` with no ownership check, closing the
  `GET /dead-letter` → `PATCH /chunks` cross-tenant harvesting vector #134
  flagged as unresolved — and closing a bypass an adversarial review found
  in this fix's own first draft.** `DELETE /documents/{document_id}` (#175)
  and six more routes (#177) — `GET /ingest/{document_id}/status`,
  `GET /lineage/{document_id}`, `GET /dead-letter`,
  `GET /dead-letter/{job_id}`, `POST /dead-letter/{job_id}/retry`,
  `POST /dead-letter/{job_id}/abandon` — were gated only by `verify_api_key`.
  `DELETE /documents` additionally used the caller-supplied
  `workspace_id`/`user_id` UNVERIFIED to pick the Weaviate tenant to delete
  from and never scoped the PostgreSQL delete at all. `GET /dead-letter` was
  the sharpest edge: `workspace_id` was an *optional* filter, so omitting it
  returned dead-letter rows — each carrying a genuine `(document_id,
  workspace_id, user_id)` triple — across every tenant. A caller holding
  only the shared `INGESTION_API_KEY` could harvest a real cross-tenant pair
  there and present it to `PATCH /chunks/{document_id}/{chunk_index}`:
  #134's guard checks `(document_id, workspace_id)` *consistency*, which a
  harvested pair genuinely satisfies, so it would pass and let the caller
  overwrite (and re-embed) a victim's chunk.

  All seven routes now mirror #134's match-or-404 guard
  (`src/api/ownership.py`: `resolve_owned_document`,
  `resolve_owned_dead_letter_job`): resolve the row against PostgreSQL
  first, 404 unless its stored `workspace_id` matches the caller's claim
  (same response for missing vs. foreign-workspace, so existence doesn't
  leak), and use only the *resolved* workspace_id/user_id downstream —
  never the caller-supplied ones. `GET /dead-letter` also makes
  `workspace_id` a *required*, always-enforced filter instead of an
  optional one.

  **This fix's own first draft was itself bypassable and was caught before
  merge, not after.** `Query(..., min_length=1)` alone rejects a fully
  empty `?workspace_id=` but not a whitespace-only one, and — the actual
  hole — presence validation on the route said nothing about what
  `DatabaseService.get_dead_letter_jobs` then did with the value: it
  guarded its WHERE clause with a bare `if workspace_id:`, falsy for `""`,
  so `?workspace_id=` skipped the filter entirely and returned every
  tenant's rows. `workspace_id` is now validated at three independent
  layers before it can reach a query: `min_length=1` on the `Query`, a
  shared `require_workspace_id` boundary check (strips and rejects
  whitespace-only values, used by every route above), and
  `get_dead_letter_jobs`/`delete_document` themselves now REQUIRE
  `workspace_id` and raise rather than silently widening scope on a falsy
  value — so a future caller of either DB method can't reintroduce the same
  fail-open shape by skipping the route-level check. Every denial (blank
  `workspace_id`, unknown document/job, workspace mismatch) is now logged
  as `workspace_access_denied` (mirrors inh-public-api-svc's
  `services/auth.py`), where none of this was visible before.

  A PostgreSQL failure during any of these lookups propagates as a 5xx;
  none of them fail open.

  **This remains workspace<->row CONSISTENCY, not caller<->workspace
  ENTITLEMENT.** `verify_api_key` is one shared secret with no
  key→workspace binding (unlike the public API's `resolve_workspace_read`),
  so these checks only prove the caller named a workspace/document pair
  that is genuinely consistent in PostgreSQL — not that the caller is
  actually entitled to that workspace. Giving `INGESTION_API_KEY` real
  key→workspace binding is a separate, larger design decision #177's issue
  body tracks as a follow-up; it is NOT resolved by this change. (#175,
  #177)
- **⚠️ BREAKING (API) — `workspace_id` is now a required, non-blank query
  param on six more inh-ingestion-svc routes, and on
  `DELETE /documents/{document_id}` it is now verified, not just
  accepted.** Required by the fix above; a request omitting `workspace_id`,
  or passing it blank/whitespace-only (`?workspace_id=`, `?workspace_id=%20`),
  on `GET /ingest/{document_id}/status`, `GET /lineage/{document_id}`,
  `GET /dead-letter`, `GET /dead-letter/{job_id}`,
  `POST /dead-letter/{job_id}/retry`, or `POST /dead-letter/{job_id}/abandon`
  now gets **422** instead of the previous (unscoped) behavior. Every
  existing caller of these inh-ingestion-svc-internal endpoints must add
  `?workspace_id=<ws>`. (#175, #177)
- **`edit_chunk` wrote to Weaviate with no workspace scoping.**
  `PATCH /chunks/{document_id}/{chunk_index}` (inh-ingestion-svc) was gated
  only by `verify_api_key`, with `workspace_id`/`user_id` left unset on
  `ChunkEditInput` — the downstream Weaviate write derived its
  collection/tenant from empty strings. The endpoint now resolves
  `document_id` against PostgreSQL, 404s unless its stored `workspace_id`
  matches the caller's claimed one, and forwards only the resolved
  `workspace_id`/`user_id` into `ChunkEditInput` so a self-consistent pair
  always lands the write in the document's real tenant. This proves
  workspace<->document *consistency*, not caller<->workspace *entitlement*:
  `verify_api_key` is one shared secret with no key->workspace binding
  (unlike the public API's `resolve_workspace_read`), so a caller that
  already holds a valid `(document_id, workspace_id)` pair for a workspace
  it doesn't own is still not stopped by this fix on its own — seven more
  inh-ingestion-svc endpoints shared that gap, including a
  `GET /dead-letter` → `PATCH /chunks` harvesting vector; see the (#175,
  #177) entry above, which closes that specific harvesting vector by making
  `GET /dead-letter` unable to hand out a genuine cross-tenant pair (verified
  filtering, not just an accepted parameter — see that entry for the
  bypass an adversarial review caught in the first attempt). It does NOT
  close the underlying consistency-vs-entitlement gap those entries both
  describe. (#134)
- **⚠️ BREAKING (API) — `workspace_id` is now a required query param on
  `PATCH /chunks/{document_id}/{chunk_index}`.** Required by the fix above;
  a request omitting it now gets **422** instead of editing the chunk. Every
  existing caller of this inh-ingestion-svc-internal endpoint must add
  `?workspace_id=<ws>`. (#134)
- **⚠️ BREAKING (auth) — MCP now enforces workspace-scoped API key binding,
  and REST/MCP document lookups no longer leak cross-workspace existence
  (#138).** REST's `_resolve_workspace` binds a workspace-scoped key to
  exactly its one workspace; MCP's `_get_workspace_ids` derived access from
  the user's full owned-workspace set instead, letting a scoped key reach any
  workspace its owner also owned via an MCP tool call — silently allowed
  where REST 403'd the identical request. Both surfaces now share one rule
  (`get_authorized_workspace_ids` in `src/services/auth.py`), which also
  fails CLOSED if a key's bound workspace is no longer owned by its user
  (e.g. deleted/transferred after the key was issued) instead of trusting a
  stale binding. This check is a MONGO-ONLY membership lookup
  (`DatabaseService.user_owns_workspace_in_mongo`) — deliberately not the
  broader `get_user_workspace_ids` (which unions Mongo with a Postgres
  upload-history fallback and would keep granting access via that fallback's
  stale rows for a workspace transferred away from its original owner); a
  Mongo failure during this check now raises instead of silently granting or
  denying, so a scoped key's requests error rather than bypass revocation
  during a Mongo outage. **Existing MCP callers using a workspace-scoped key
  may see new errors**: a `workspace_id` argument naming a different (but
  owner-owned) workspace now returns an `Error: ...` result instead of
  succeeding, with wording that now matches REST's (`API key is scoped to
  workspace 'X' and cannot access workspace 'Y'`) instead of a generic "you
  don't have access". **The reverse also happens**: `upload_document` with no
  `workspace_id` and a key scoped to one workspace out of several the owner
  holds previously errored ("multiple workspaces; pass workspace_id") and now
  succeeds directly into the bound workspace. Every document-scoped MCP tool
  (`get_document`, `list_chunks`, `explain_lineage`, `delete_document`,
  `refresh_stale_source`, `get_document_context`) now answers a document that
  exists in an unauthorized workspace with the SAME undifferentiated
  `Error: Document 'X' not found` used for a document that doesn't exist at
  all — closing a cross-workspace existence oracle the previous distinct
  "you don't have access to document" message created (REST's equivalent
  routes were never affected: the workspace-scoped DB query already returned
  `None`, hence `404`, in both cases). `search_documents` / `search_memory` /
  `get_citations` / `list_documents` responses now state the actual set of
  workspaces covered (never claim "all workspaces" when a scoped key narrowed
  to one) and carry a `workspaces_searched` field in their structured JSON
  payload so a caller can verify coverage programmatically; `list_documents`
  gains a structured JSON block it did not have before.

## [0.5.0] — 2026-07-13

Repository-level release tag, continuing from the last published tag
`v0.4.1` (an out-of-band ingestion-svc hotfix — see below). `v0.1.0`/
`v0.1.0-rc1` and `v0.2.0` were never fully published (see
[releasing.md](https://github.com/inherent-prime/inherent/blob/main/docs/maintainers/releasing.md) for the image-publishing flow);
this is the first repository-level tag published since `v0.4.1`. Per-service
package versions (independent of this tag) moved to `inh-contracts` 2.0.0,
`inh-ingestion-svc` 0.5.0, and `inh-public-api-svc` 0.2.0 alongside this tag.

### Fixed

- **Re-uploading identical content no longer re-indexes it (#109).** A
  content-hash dedup match (#75) means the exact bytes are already ingested, so
  the shared `document_intake` (REST + MCP) now returns the existing document
  as-is instead of resetting its row to `pending` and re-running
  extract→chunk→embed→index. Besides saving the agent redundant compute, this
  removes a hazard: because the ingestion workflow id is fixed per document,
  a redundant re-index could serialize behind the in-flight run and strand the
  document non-`processed` for minutes under load. Filename-dedup and
  edited-content re-uploads (#60) differ in content_hash and still re-index; a
  match on a `failed` document still re-indexes to recover. The deeper
  fixed-workflow-id re-index stall (still reachable via edited-content re-upload
  and refresh under load) is tracked in #110. Also un-blocks the Compose e2e
  release gate (`integration.yml`), which had been red since the per-key rate
  limiter (#5) 429'd the throughput-heavy compose suite — the CI stack now runs
  rate-limiting disabled (local/dev + release parity unchanged).
- **Compensating mark-failed writes are retried (#99).** When an MQ publish
  fails and the compensating `mark_document_failed` write also fails, the mark
  is now retried with exponential backoff (3 attempts) via the new
  `src/services/compensation.py` helper. Exhaustion emits a CRITICAL log and
  bumps the new `document_compensation_exhausted_total{operation}` Prometheus
  counter instead of silently orphaning the row as `pending` while the
  response says `failed`. Applies to all three compensation sites: upload
  intake (shared REST + MCP), REST refresh, MCP refresh. The #99 contract in
  `tests/contract/test_failure_parity.py` is now enforced (xfail removed) and
  the refresh double-failure pair is pinned on both surfaces. Durable lesson
  recorded in [docs/developer/learnings.md](https://github.com/inherent-prime/inherent/blob/main/docs/developer/learnings.md).

A milestone-by-milestone push to make Inherent a self-hostable, permission-aware
agent **memory substrate** an organization can run on day one. Delivered as a
stack of reviewable PRs (merge order: #65 → #66 → #67 → #68 → #69 → #70, on top
of the already-merged M0–M2 #62/#63/#64). See
[docs/maintainers/org-readiness-requirements.md](https://github.com/inherent-prime/inherent/blob/main/docs/maintainers/org-readiness-requirements.md)
and [ADR 0001](https://github.com/inherent-prime/inherent/blob/main/docs/adr/0001-agent-memory-substrate.md).

### Changed

- **MCP tool registry (#100).** Every MCP tool is now declared exactly once in
  a `_TOOLS` registry (schema + permission + handler); `list_tools`,
  permission enforcement, and dispatch all derive from it. Previously a tool
  had to be registered in 4 disjoint places, so it could be advertised but
  unusable (or callable but hidden) with no compile-time or test signal. No
  behavior change — same tools, schemas, and permissions.

### Added

- **REST ↔ MCP failure-parity contract suite** (`tests/contract/
  test_failure_parity.py`): dependency-failure tests (MQ down, vector store
  down) asserting both surfaces leave the same document state and surface an
  error. The #98 contract (MCP refresh must mark a document failed, not strand
  it 'pending', on an MQ outage) is now **enforced** — its fix landed in #96
  (see below). One `xfail` pin remains for #99 (upload's compensating
  mark-failed is not retried), to flip to enforced the moment that fix lands.
- **CLAUDE.md defect-prevention rules** from the #98/#99/#100 retrospective:
  pattern sweep after bug fixes, dual-surface failure parity, compensated
  state mutations, registry-only MCP tool registration, and friction/unfiled-
  defect reporting.
- **Evals v1 — traffic-mined retrieval evals (#91).** Operators can now get a
  defensible retrieval-quality number for their own corpus without authoring a
  golden set. Search responses carry an `event_id`; consuming agents (or the
  new `docs/examples/eval_trial.py` trial-labeling script) report a verdict via
  `POST /v1/evals/feedback` (MCP: `report_feedback`), and positive feedback
  auto-promotes the query into a labeled eval case. `POST /v1/evals/runs`
  replays the active cases as a keyword-vs-semantic-vs-hybrid mode comparison
  scored with dependency-free recall@k / MRR / nDCG; `GET /v1/evals/scorecard`
  (MCP: `get_retrieval_health`) gives the day-one summary (answer rate, corpus
  gaps, labeled-case count). Rounds out with `GET /v1/evals/cases`,
  `PATCH /v1/evals/cases/{id}`, `GET /v1/evals/runs/{id}`, and
  `DELETE /v1/evals/events`. Capture is on by default (write-behind, never
  blocks or fails a search), per-tenant opt-out via
  `EVAL_CAPTURE_DISABLED_WORKSPACES`, raw events purge after
  `EVAL_RETENTION_DAYS` (default 30) or on demand. Adds migration `015_evals.sql`.
  Design boundary — retrieval-layer evals only, no answer/task grading, no LLM
  judge, no second service — is recorded in
  [ADR 0003](https://github.com/inherent-prime/inherent/blob/main/docs/adr/0003-traffic-mined-retrieval-evals.md); quickstart in
  [docs/getting-started/local.md](https://github.com/inherent-prime/inherent/blob/main/docs/getting-started/local.md#6-judge-retrieval-quality-evals).
- **Document delete — REST + MCP (#87 P1).** An agent can finally retract
  knowledge: `DELETE /v1/documents/{id}` and the MCP `delete_document` tool
  remove a document's Weaviate objects (tenant-scoped), its PostgreSQL row +
  chunks (transactional, with workspace stat decrement), and best-effort the
  stored S3 bytes. Both surfaces share one deletion orchestrator; vectors are
  deleted before the database row so a mid-flight failure stays retryable
  instead of leaving orphaned vectors in search. Requires **write** permission
  and is workspace-scoped — cross-workspace documents read as not-found. The
  `Readme.md` REST/MCP tables were refreshed to match the implemented surface.
- **Complete REST ↔ MCP API parity (#87 P2/P3, #96).** Closes the remaining
  parity gaps so an agent has full CRUD + retrieval on both surfaces. Adds
  `GET /v1/chunks/{doc_id}/{chunk_id}` single-chunk fetch (read, workspace-
  scoped), the MCP `get_document` and `list_chunks` metadata/chunk tools
  (read), and the MCP `upload_document` tool — text ingestion (markdown/plain/
  csv/html) sharing the REST upload's validate/dedup/store/enqueue pipeline via
  the new `document_intake` service; binary formats stay REST-only by design.
  `POST /v1/search` already returns a `citation` on every result, so "memory
  search" and "citations" parity needed no new endpoint. Also **fixes #98**:
  MCP `refresh_stale_source` now compensates its pending-reset with a
  mark-failed on MQ publish failure, matching the REST refresh twin (the
  failure-parity contract above is now enforced).

### Defect-register remediation (in progress)

A codescan-driven pass fixing correctness, isolation, and durability defects.

- **Completion contract restored in worker mode (#88)** — the
  `document.processed` / `document.failed` event is now published from inside
  `DocumentIngestionWorkflow` as a final Temporal activity, so fire-and-forget
  workflow starts still notify `core.document.processed.v1` (the switch to
  `trigger_workflow_async` had silently dropped it). The now-dead publish in
  the synchronous trigger path was removed so the contract has one owner.
- **Lineage table ships with migrations (#89)** — new migration
  `014_ingestion_events.sql` creates the `ingestion_events` table that
  `lineage.py` writes and the public API's lineage endpoint reads; previously
  every pipeline step warned with `UndefinedTable` and lineage was never
  recorded. Migration 013 was also amended to create `dead_letter_jobs`
  first — no migration created it either, so 013 failed outright on a fresh
  migration-provisioned database.
- **Idle Redis polls are silent (#90)** — redis-py ≥ 8 raises `TimeoutError`
  when a blocking `XREADGROUP` expires with no messages; the subscriber now
  treats that as the normal empty poll (no error log, no 1s penalty sleep)
  instead of ~20 error lines/minute per idle deployment, and the client is
  created with explicit `socket_timeout` / `health_check_interval` so blocking
  reads can't race the socket timeout.

- **⚠️ BREAKING (data) — collision-free Weaviate naming.** Workspace/user ids
  are now base32-encoded into collection/tenant names instead of stripping
  punctuation, which previously let ids differing only in punctuation
  (`ws-123` / `ws_123` / `ws123`) collapse onto one tenant — a cross-tenant
  leak (#1). Derivation is now injective. **Existing Weaviate collections use
  the old names and must be re-indexed** (drop + re-ingest) to migrate; Postgres
  is unaffected.
- **Auth** — a workspace-scoped API key can no longer be used against a
  different workspace via the `X-Workspace-Id` header, even one its owner also
  owns; the key's binding is authoritative.
- **Durable ingestion** — the `store_in_postgresql`, `store_in_weaviate`, and
  `ensure_tenant_ready` Temporal activities now re-raise on failure so the
  configured `RetryPolicy` actually fires (they previously swallowed errors
  into a success return → no retry, instant dead-letter, and NULL-tenant docs).
- **Poison messages** — a malformed upload event is now dead-lettered and
  ACKed instead of re-raising into an infinite MQ redelivery loop; the worker
  and api trigger are wired with `db_service` so dead-lettering is not a no-op.
- **Rate limiting** — unauthenticated / invalid-key requests (and all traffic
  during a transient auth-DB outage) are now bounded per client IP instead of
  bypassing the limiter; a Redis backend (selected when `REDIS_URL` is set)
  keeps limits correct across autoscaled instances, and the in-memory fallback
  now warns that limits are per-process. New `RATE_LIMIT_UNAUTHENTICATED`.
- **⚠️ BREAKING (deploy) — release Compose hardening.** `docker-compose.release.yml`
  now **refuses to start** unless `POSTGRES_PASSWORD` and `INGESTION_API_KEY`
  are set (no more shipped `postgres` / `dev-ingestion-key` defaults), and all
  backing datastores (Postgres, Mongo, Weaviate, Valkey, S3) publish their
  ports on `127.0.0.1` only. Set both variables (see `.env.example`) before
  `docker compose up`. **Weaviate now runs with API-key auth** (anonymous access
  off): set `WEAVIATE_API_KEY` too — both services authenticate to Weaviate with
  it (Bearer token), and the ports stay loopback-bound as defense-in-depth.

### M0–M2 (merged: #62, #63, #64)
- **Boundary** — agent-memory-substrate ADR + org-readiness plan (#46).
- **Foundation** — one-command `make quickstart`; OSS bootstrap creating the
  workspace in both Postgres + MongoDB; idempotent/non-destructive migrations;
  repo-level `make check`; Compose ingestion→search integration test
  (#3, #16, #5, #19, #15).
- **Durable ingestion** — document lifecycle status (no more 404-while-pending),
  durable upload→ingestion handoff, idempotent reindex + duplicate-chunk fix,
  failure-injection coverage (#7, #6, #60, #11, #31).

### M3 — Content fidelity (#65)
- README/upload/extraction format alignment + pdf/docx fixtures (#9).
- Configurable, model-aware chunking with a documented token budget (#10).
- Extraction & chunking quality evals (#34); coverage reporting added to CI.

### Deferred follow-ups (#66)
- Non-blocking ingestion with backpressure + dead-letter recording (#8, #18).
- PNG upload via OCR (Tesseract, optional extra, graceful fallback) (#61).
- Shared `inh-contracts` package for Weaviate naming + event schemas; both
  Docker build contexts moved to the repo root (#12, #17).

### M4 — Measurable retrieval (#67)
- Measurable hybrid baseline with documented scoring + score provenance (#45).
- Concurrent, bounded, ranking-safe multi-workspace search (#13).
- Golden corpus + ranking regression evals (recall@k/MRR/nDCG) (#33, #35).
- Latency/throughput benchmarks with loose SLO guards (#36).

### M5 — Trust (#68)
- Chunk-level authorization + provenance; **fixed a context-window
  cross-tenant leak** (neighbour chunks now scoped to the requesting user) (#41).
- Auth/tenancy/permission regression suite (#32).
- Freshness-aware memory (`is_stale`) + source refresh endpoint (#42).
- Claim-level citations + lexical `verify_claim` + `/v1/verify-claim` (#39).
- RAG poisoning / prompt-injection risk signals (non-blocking) (#44).
- Adaptive retrieval quality gate + bounded fallback (#43).
- Fix: reconcile Weaviate chunk-property schema on existing collections so
  search doesn't break on upgraded deployments (caught by the live E2E).

### M6 — Agent surface (#69)
- Renamed `src/mcp` → `src/mcp_server` (stopped shadowing the `mcp` SDK).
- MCP permission + feature parity with REST; shared `build_search_request` (#14).
- Memory primitive tools over MCP + REST: `search_memory`, `get_citations`,
  `verify_claim`, `explain_lineage`, `refresh_stale_source`; lineage endpoint (#40).
- REST/MCP contract regression suite (#30).
- Fix: `explain_lineage` reads provenance from the chunk columns (live-caught).

### M7 — Governance + DX (#70)
- Eval result reporting + baseline (#37); per-core-module coverage floors (#38);
  release acceptance matrix + `make release-check` (#29).
- Eval-gated advanced-index **scaffolding** (graph/hierarchy/rerank), off by
  default, no implementation (#47).
- Root pre-commit (#20); normalized dev-tool pins across services (#21);
  documented pytest markers + test profiles (#22); CI caching + step summaries
  (#27); developer-experience / local-setup issue templates (#28).

### Notes
- Every milestone was validated by a live `docker compose` end-to-end run
  (upload → ingest → embed → index → search, plus dedup/status/ranking/benchmark)
  in addition to offline suites.
- MVP-by-intent: heuristic poisoning risk (#44), lexical `verify_claim` (#39),
  and advanced indexes (#47, scaffolding only) are deliberate starting points to
  tighten behind the eval gates.

### Post-merge fixes
- search no longer 500s when a workspace isn't indexed yet — a query that races
  ahead of Weaviate class/tenant creation (or a brand-new/empty workspace) now
  returns empty results instead of an error; the retrieval regression guard was
  calibrated to the real fresh-stack baseline. Fixed the Integration (compose)
  CI workflow on `main`.
- document upload dedup no longer floods search with re-uploaded duplicates
  (#75). Dedup previously keyed only on `(workspace, filename)`, so re-uploading
  identical content under a different name created a new `document_id` with
  duplicate chunks/embeddings that monopolized top-k and pushed out distinct
  documents. Upload now computes `sha256(file_bytes)` and reuses the existing
  `document_id` on a content match (any filename) before falling back to
  filename dedup — verbatim copies collapse onto one document. Adds migration
  `010_document_content_hash.sql` (nullable `content_hash` column + lookup
  index) plus unit coverage and a compose E2E content-flood regression test.

## [0.4.1] — 2026-07-04

Out-of-band repository-level hotfix tag, published ahead of the 0.5.0
org-readiness release above (this entry was backfilled retroactively — the
tag shipped without a changelog entry at the time).

### Fixed

- **Ingestion failed permanently on NUL bytes in extracted text (#84).**
  Postgres `text`/`varchar` columns reject the NUL (0x00) byte, so
  `StagingService.write_text()` raised `ValueError`, the `extract_text`
  activity retried 3x deterministically, and the workflow failed — leaving
  the document stuck with no chunks or embeddings. The quality check already
  flagged this as a `no_binary_content` warning but only at warning severity,
  so the pipeline proceeded with the raw text anyway. The activity now strips
  NUL bytes after the quality check runs (so the diagnostic still sees the
  raw signal) and before `write_text`; a document that is entirely NUL bytes
  still fails the existing empty-text guard. Bumps `inh-ingestion-svc`
  0.4.0 → 0.4.1.
