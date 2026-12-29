-- Migration 026: Add chunking_strategy to processed_documents (#198 follow-up)
--
-- Persists the per-document chunking override (tokens / sentences /
-- paragraphs) given at upload, so a refresh re-chunks with the same strategy
-- and a re-upload can tell whether the override changed.
--
-- Idempotent & additive (follows the migration-safety conventions in README.md):
--   - IF NOT EXISTS guard makes re-runs a no-op.
--   - NULLABLE: NULL means "no override, use the format default", which is
--     exactly how every pre-existing row already behaves.
--   - No data is dropped or rewritten.

ALTER TABLE processed_documents
    ADD COLUMN IF NOT EXISTS chunking_strategy VARCHAR(20);
