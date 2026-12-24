"""Prometheus metrics for the ingestion service.

Provides counters, histograms, and gauges for monitoring ingestion
workflows, HTTP requests, and database operations.
"""

from prometheus_client import Counter, Gauge, Histogram, generate_latest

# ── HTTP Metrics ─────────────────────────────────────────────────────

HTTP_REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total number of HTTP requests",
    ["method", "endpoint", "status_code"],
)

HTTP_REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "endpoint"],
    buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0],
)

# ── Ingestion Workflow Metrics ───────────────────────────────────────

WORKFLOW_RUNS_TOTAL = Counter(
    "ingestion_workflow_runs_total",
    "Total number of ingestion workflow runs",
    ["status"],
)

WORKFLOW_DURATION = Histogram(
    "ingestion_workflow_duration_seconds",
    "Ingestion workflow duration in seconds",
    buckets=[1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0],
)

CHUNKS_CREATED_TOTAL = Counter(
    "ingestion_chunks_created_total",
    "Total number of chunks created by ingestion",
)

DOCUMENTS_PROCESSED_TOTAL = Counter(
    "ingestion_documents_processed_total",
    "Total number of documents processed",
    ["content_type"],
)

# Messages dropped by the Redis MQ consumer after exceeding the max-delivery
# cap (poison messages, #182). Labelled by stream (a fixed, configured topic
# name -- bounded, never per-message).
MQ_MESSAGES_DROPPED_TOTAL = Counter(
    "ingestion_mq_messages_dropped_total",
    "MQ messages dropped after exceeding max deliveries",
    ["stream"],
)

# Audit messages dropped for a permanently-invalid payload (e.g. missing
# audit_id). Retrying can't fix these, so they are dropped — but the drop must
# be observable, not silent (#18). `reason` is a small bounded set.
AUDIT_MESSAGES_DROPPED_TOTAL = Counter(
    "ingestion_audit_messages_dropped_total",
    "Audit messages dropped due to a permanently-invalid payload",
    ["reason"],
)

# Completion notifications that failed to publish. The publish is best-effort
# (a failure must not fail the document), but the drop must be observable rather
# than a silent loss that leaves the doc stuck "processing" downstream (#37).
COMPLETION_PUBLISH_FAILURES_TOTAL = Counter(
    "ingestion_completion_publish_failures_total",
    "Completion notifications that failed to publish",
)

# A chunk-edit's compensating "mark-failed" write (record_chunk_edit_
# weaviate_failure -- the durable ingestion_events row recording a PG/vector
# divergence) exhausted its own retries and never landed (#137 follow-up,
# matching docs/developer/learnings.md's #99 pattern: compensation is itself
# fallible and its exhaustion must be loud, not a plain warning log). Each
# increment is one PG/vector divergence recorded NOWHERE -- alert on any
# increase, same as the public-API's document_compensation_exhausted_total.
CHUNK_EDIT_COMPENSATION_EXHAUSTED_TOTAL = Counter(
    "ingestion_chunk_edit_compensation_exhausted_total",
    "Chunk-edit Weaviate-failure compensation writes that exhausted retries",
)

# ── Backpressure / MQ Metrics (#18) ──────────────────────────────────

# Latency from receiving a message off the MQ to Temporal accepting the
# workflow start (i.e. the async start returns). This is the "admission"
# latency, NOT end-to-end processing time (see WORKFLOW_DURATION for that).
WORKFLOW_START_LATENCY = Histogram(
    "ingestion_workflow_start_latency_seconds",
    "Latency from MQ message receive to Temporal accepting the workflow start",
    buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0],
)

# Completion events (core.document.processed.v1) given up on after the last
# attempt. Downstream services never hear about these documents (#447).
COMPLETION_PUBLISH_EXHAUSTED_TOTAL = Counter(
    "ingestion_completion_publish_exhausted_total",
    "Completion events dropped because every publish attempt failed",
)

# Number of pending (delivered-but-unACKed) messages on an MQ stream/group.
# A persistently growing value indicates the consumer is falling behind
# (backpressure building up). Set best-effort via XPENDING.
MQ_STREAM_PENDING = Gauge(
    "ingestion_mq_stream_pending",
    "Number of pending (unacknowledged) messages on the MQ stream",
    ["stream", "group"],
)

# Dead-letter rows that still need attention, over all workspaces (#370). Set by
# a background task in the worker, because worker mode serves /metrics from a
# thread with no per-scrape hook. Every replica reports the same database-wide
# number, so aggregate with max(), not sum(). `kind` separates conversation
# flushes, which a retry cannot fix. No workspace label: it would be unbounded.
DEAD_LETTER_JOBS = Gauge(
    "ingestion_dead_letter_jobs",
    "Unresolved dead-letter jobs, by status and kind",
    ["status", "kind"],
)

# ── Redaction Metrics (#307) ─────────────────────────────────────────

# Credential redactions performed by the redact_turns activity, by detector
# type (e.g. 'api_key', 'jwt', 'private_key', 'connection_string',
# 'high_entropy_token', 'custom'). One increment per MATCH, not per turn --
# a turn with three API keys increments this three times.
REDACTIONS_TOTAL = Counter(
    "ingestion_redactions_total",
    "Total number of credential redactions performed, by type",
    ["redaction_type"],
)

# Turns dropped because their own redaction pass raised (#307: non-retryable
# per-turn failure -- the turn is dropped and audited rather than retried or
# stored unredacted). `detector` names which detector raised, matching
# redaction_audit.detector -- an increase here with no corresponding
# ingestion_redactions_total growth is the signal that turns are being
# silently lost rather than successfully redacted.
REDACTED_TURNS_DROPPED_TOTAL = Counter(
    "ingestion_redacted_turns_dropped_total",
    "Total number of turns dropped due to a redaction failure, by detector",
    ["detector"],
)

# ── Database Metrics ─────────────────────────────────────────────────

POSTGRES_QUERY_DURATION = Histogram(
    "postgres_query_duration_seconds",
    "PostgreSQL query latency in seconds",
    ["operation"],
    buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0],
)

WEAVIATE_WRITE_DURATION = Histogram(
    "weaviate_write_duration_seconds",
    "Weaviate write latency in seconds",
    buckets=[0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
)

# ── Worker Metrics ───────────────────────────────────────────────────

TEMPORAL_WORKER_RUNNING = Gauge(
    "temporal_worker_running",
    "Whether the Temporal worker is currently running (1=yes, 0=no)",
)


def get_metrics() -> bytes:
    """Generate Prometheus metrics output."""
    return generate_latest()


# ── Business-metric helper (#411) ────────────────────────────────────


def bounded_content_type(content_type: str | None) -> str:
    """Collapse a user-supplied MIME type into a small fixed label set.

    ``content_type`` comes from the upload, so using it raw as a Prometheus
    label would let clients create unbounded series.
    """
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct == "application/pdf":
        return "pdf"
    if ct.startswith("image/"):
        return "image"
    if ct.startswith("audio/"):
        return "audio"
    if ct.startswith("text/"):
        return "text"
    if ct.startswith("application/") and any(
        k in ct
        for k in ("word", "excel", "sheet", "presentation", "powerpoint", "opendocument", "epub")
    ):
        return "office"
    return "other"


def record_ingestion_outcome(
    *, content_type: str | None, success: bool, chunks_created: int, processing_time_ms: int
) -> None:
    """Increment the ingestion business metrics for one finished workflow.

    Called from an ACTIVITY (worker process), never from workflow code, which
    must stay deterministic. The worker process serves these via
    ``start_http_server`` (src/main.py), so they are exported.
    """
    WORKFLOW_RUNS_TOTAL.labels(status="success" if success else "failed").inc()
    WORKFLOW_DURATION.observe(max(processing_time_ms, 0) / 1000.0)
    if success:
        CHUNKS_CREATED_TOTAL.inc(chunks_created)
        DOCUMENTS_PROCESSED_TOTAL.labels(content_type=bounded_content_type(content_type)).inc()
