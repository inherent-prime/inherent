-- Migration 027: Record which workflow run wrote each chunk (#454)
--
-- Without it, the chunks of a failed run cannot be told apart from those of the
-- last good version, so retention (FAILED_CHUNK_RETENTION_DAYS) could not know
-- what is safe to delete.
--
-- Idempotent & additive (follows the migration-safety conventions in README.md):
--   - IF NOT EXISTS guard makes re-runs a no-op.
--   - NULLABLE, with no backfill: NULL means "run unknown" (chunks from before
--     this migration, and chunks added through the public API). Retention never
--     deletes those.
--   - No data is dropped or rewritten.

ALTER TABLE document_chunks
    ADD COLUMN IF NOT EXISTS workflow_run_id VARCHAR(255);
