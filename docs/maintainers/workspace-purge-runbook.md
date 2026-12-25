---
search:
  exclude: true
---

# Runbook: Full Workspace Purge (#395)

An operator-triggered, idempotent purge of a workspace's data in PostgreSQL,
Weaviate, the MongoDB audit logs and the uploaded files in object storage — for
data-deletion commitments (a pilot ending, a customer's deletion request). It
hands back a report of what is left in those stores. **It cannot be undone.**

## What gets purged

| Store | What | How |
|---|---|---|
| PostgreSQL | `processed_documents` (+ cascaded `document_chunks`), `workspace_metadata` | reuses the existing `DatabaseService.delete_workspace_data` |
| PostgreSQL | `dead_letter_jobs`, `ingestion_events`, `redaction_audit`, `workspace_stats_ledger` | `DatabaseService.delete_workspace_side_tables` |
| PostgreSQL | `eval_query_events`, `eval_feedback`, `eval_cases`, `eval_runs` (+ cascaded `eval_run_results`) | `DatabaseService.delete_workspace_eval_data` (these tables are written by `inh-public-api-svc`'s eval capture, but live in the same database ingestion already connects to) |
| Weaviate | the workspace's whole collection | reuses the existing `WeaviateService.delete_workspace_collection` |
| MongoDB | `audit_logs` referencing the workspace | **purged by default** — see "Audit log retention" below |
| Object storage | the original uploads: every key of the form `<workspace_id>/<uuid>/<file name>` in `STORAGE_BUCKET`, with old versions and delete markers if the bucket has versioning | see "Uploaded files" below |
| API keys | every active key scoped to the workspace | **revoked, not deleted** — see "Why revoke, not delete" below |

Nothing to purge for Redis/Valkey (the message
queue is a transient, topic-scoped stream with no per-workspace keys).
`ingestion_staging` is keyed by `workflow_run_id`, not `workspace_id`, and
already self-cleans on workflow completion; cancelling in-flight ingestion
(below) stops it from growing further for this workspace.

## Ordering: stop writes before deleting anything

1. **Mark the workspace `purging`.** `ensure_workspace_ready` (the first
   step of every ingestion) checks this marker and refuses a workspace that
   is purging or already purged. Every later write to PostgreSQL or Weaviate
   checks it again, so an ingestion that is already running cannot store
   anything either.
2. **Stop running workflows.** Any document still `pending`/`processing`
   in this workspace has its Temporal ingestion workflow cancelled, and every
   open conversation of the workspace has its workflow terminated (they stay
   open for a day after the last turn), so neither can write data back in
   after later steps have already counted the workspace as empty. Turns that
   were still buffered are discarded.
3. **Delete, store by store** (the table above).
4. **Revoke API keys.**
5. **Verify**: count what's left, per store. This is the purge report. A
   store that cannot be checked fails the purge; it is never
   counted as empty.
6. **Record a durable receipt** (see below).
7. **Mark the workspace `purged`** (terminal state), only when nothing is left.
8. **Publish `workspace.purged`**, only when nothing is left (see "Telling
   other systems").

Every step is idempotent — re-running the whole purge after a partial
failure just deletes zero rows for the steps that already ran.

## Uploaded files

public-api stores every upload under `<workspace_id>/` in its bucket. The purge
deletes them only from the bucket in ingestion's own `STORAGE_BUCKET`, never from
a bucket that a document names.

**Check `STORAGE_BUCKET` before every purge.** `verified` covers only the bucket
that is configured at that moment. The report and the receipt name it as
`uploaded_files_bucket`.

- **Permissions.** Ingestion's storage credentials must be able to list and
  delete. The production guide lists the exact ones.
- **Another bucket.** If some of the workspace's uploads went to a different
  bucket, the purge fails before it deletes anything. Set `STORAGE_BUCKET` to the
  bucket public-api uses (`AWS_S3_BUCKET`) and run it again. If the files are in
  an old bucket that is no longer used, delete them there by hand as the next
  point describes, then delete those documents (`DELETE /v1/documents/{id}`), then
  run the purge again.
- **Files in an old bucket that the purge cannot notice.** The check above reads
  the document rows, and a row names only the latest bucket. If a document was
  uploaded again after the bucket changed, or the workspace was already purged,
  the purge finds 0 files and reports `verified: true` while files remain in the
  old bucket. If the bucket ever changed, list `<workspace_id>/` in each old one
  and look through the list first. Then delete by hand only the keys that fit the
  rule in "What counts as an upload", with their old versions; do not delete the whole prefix, because
  other systems may keep files there.
- **What counts as an upload.** The purge deletes a file in this bucket when its
  key is `<workspace_id>/<uuid>/<file name>`, with a lowercase UUID and a name of
  1 to 255 characters from `a-z A-Z 0-9 . _ -`. That is exactly what public-api
  writes. A file that another system stored under such a key **is deleted too**,
  because the key does not tell who wrote it.
- **Everything else under `<workspace_id>/`**, such as `<workspace_id>/report.pdf`
  or a name with a space, stays. It is counted, so the purge ends with
  `verified: false`. List the prefix, delete or move the file by hand, and run
  the purge again.
- **Files elsewhere.** A document registered through `POST /ingest` can point at a
  file outside `<workspace_id>/` or in another bucket. The purge does not delete or
  count it. Delete it in the system that stored it.
- **Refused ids.** A workspace id that is empty, contains `/`, `..` or
  unprintable characters, or starts or ends with a space cannot be purged: its
  prefix could cover other files. Neither can a workspace called `workspaces`,
  because `workspaces/<id>/` can hold files of the workspace `<id>`. The purge
  fails.
- **Other storage backends.** With `STORAGE_BACKEND` other than `s3`, files are
  not deleted and the receipt lists `uploaded_files` under `not_checked`.
- **Not reached by the purge:** backups, replicas in other buckets, and copies
  kept by a storage provider.

A workspace purged by an older version still has its files. Check
`STORAGE_BUCKET`, then run the purge again to delete them. Its document rows are
gone, so a wrong bucket is not noticed.

## How to trigger a purge

```bash
curl -X POST "$INGESTION_URL/admin/workspaces/<workspace_id>/purge" \
  -H "X-API-Key: $INGESTION_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"operator": "you@example.com"}'
# => 202 {"purge_workflow_id": "purge-<workspace_id>", "workspace_id": "<workspace_id>"}

curl "$INGESTION_URL/admin/workspaces/<workspace_id>/purge/purge-<workspace_id>" \
  -H "X-API-Key: $INGESTION_API_KEY"
# => {"status": "purging", ...}                          (while running)
# => {"status": "failed", ...}                           (stopped; run it again)
# => {"status": "completed", "residue": {...}, "verified": true, "receipt": {...}}
```

Calling `POST .../purge` again for the same workspace while a purge is
already running (or after it completed) attaches to the SAME job — the
workflow id is deterministic (`purge-<workspace_id>`) — so triggering twice
is safe.

**Auth**: the same `X-API-Key` (`INGESTION_API_KEY`) that guards every other
mutating ingestion route. This is ingestion's internal/operator secret —
no per-tenant customer ever holds it — so no new auth mechanism was
introduced for this endpoint.

## Telling other systems

The last step publishes a `workspace.purged` event (`workspace_id`,
`purged_at`) to `core.workspace.purged.v1` (`MQ_WORKSPACE_PURGED_TOPIC`; empty
disables it). A system that mirrors documents, conversations or usage must
drop everything it holds for that workspace. The purge sends no
`document.deleted` events.

The data is already gone at this point, so a failed publish does not fail the
purge: after 5 attempts the worker logs an error that names the workspace.
Run the purge again to publish the event again.

A retry after a lost acknowledgement can deliver the same event twice, and a
rerun sends a new one. Consumers must handle duplicates.

## Limits

- A Weaviate write that was already running when the purge started can finish
  after the delete, even after the receipt says `verified`. It then finds the
  marker and deletes the collection again, with a few retries. Vectors stay
  behind if Weaviate or PostgreSQL fails longer than those retries, or if the
  worker stops first. Run the purge again after such an outage, or whenever
  `verified` is `false`.
- Turns that arrive after the purge started are discarded.
- Uploads through public-api are not checked against the marker. A user-scoped
  API key, which the purge does not revoke, can still create a `pending`
  document row and store its file while its user still has access to the
  workspace. A file that arrives in the configured bucket before the final count
  makes the purge end with `verified: false`. One that arrives after it, or in
  another bucket while the purge runs, stays unnoticed. Remove that access before
  you purge, or run the purge again afterwards.
- Temporal keeps the history of closed workflows, which includes conversation
  turns as they were sent, until the namespace retention period ends. The
  purge does not delete it, and `verified` does not cover it.

## When a store is unreachable

If PostgreSQL, Weaviate, MongoDB or object storage cannot be reached, or refuses
to list or delete files, the step is tried 3 times and then the purge fails:
`GET .../purge/<purge_workflow_id>` returns `"status": "failed"` and no event is
sent. The worker's log has the reason. Bring the store back and run the
purge again (the same `POST`); it finishes what is left.

- The workspace stays `purging` and refuses new documents. The one exception:
  if PostgreSQL was down from the start, the marker was never written and the
  workspace is still open.
- Running workflows are stopped before the first step that needs Weaviate,
  MongoDB or object storage, so an outage there does not leave conversations running.
- No receipt is written, except when PostgreSQL fails after verification, at
  the final marker. The receipt is then correct, but the purge still needs a
  rerun.

Weaviate and PostgreSQL are required by every deployment, so there is no way
to skip them. A deployment that runs without MongoDB has no audit logs:
pass `"retain_audit_logs": true`. The purge then does not contact MongoDB, the
report has no `audit_logs` entry, and the receipt records the choice.

## Audit log retention

By default, purging **deletes** the workspace's Mongo `audit_logs` too. The
data-deletion commitment this feature exists for is described as covering
"index and logs" — so audit-log deletion is the default, not an opt-in.

Pass `"retain_audit_logs": true` in the purge request only when a
retention requirement on the audit trail needs to outlive the workspace's
own data. The trade-off: retained audit logs still name the (now-deleted)
`workspace_id` and can be read later, but they contain no document content
themselves (see `docs/reference/audit-log.md`) — they are query
metadata/attribution, not the underlying index.

## Why revoke, not delete, API keys

A revoked key still shows who had access to a now-purged workspace and when
access was cut off — audit value that a hard delete would throw away. Every
key lookup already treats a non-`active` status as unusable, so revoking is
sufficient to stop all further use; nothing can still authenticate with a
revoked key.

## Reading the receipt

`GET .../purge/<purge_workflow_id>` returns the durable receipt once the
purge has completed:

```json
{
  "purge_workflow_id": "purge-ws_abc",
  "workspace_id": "ws_abc",
  "operator": "you@example.com",
  "retain_audit_logs": false,
  "counts_before": {"processed_documents": 42, "...": "..."},
  "counts_after": {"processed_documents": 0, "...": "..."},
  "verified": true,
  "checked_stores": ["audit_logs", "document_chunks", "uploaded_files", "..."],
  "not_checked": [],
  "uploaded_files_bucket": "inherent-documents",
  "requested_at": "...",
  "completed_at": "..."
}
```

`verified: true` means every "after" count was zero in the stores listed in
`checked_stores`. `not_checked` lists stores that may still hold the workspace's
data: `audit_logs` when they were retained, and `uploaded_files` when
`STORAGE_BACKEND` is not `s3` or the purge ran on a version that did not cover
them yet. `uploaded_files_bucket` is the only bucket that was checked; it is
`null` when none was. The receipt says nothing about what "Uploaded files" and "Limits" name
as not covered.
A rerun replaces the receipt, including its times, the operator and
the audit-log choice.

The receipt holds **counts only, never document content**. If `verified` is
`false`, re-run the purge (step 1's `POST` again): every step is idempotent, so
re-running is always safe, and it will finish the job.

## CLI

`inh-cli` has no admin command group today (`documents`, `search`,
`connect`, `identity`, `eval` only) — adding `inherent admin purge-workspace
<id>` would mean inventing that category from scratch, which is out of
scope here. Operators use the HTTP endpoint above (or a direct `curl`/script
against it) until an admin CLI surface exists.
