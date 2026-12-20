"""Prometheus metrics service.

Provides counters and histograms for monitoring API performance and health.
"""

from prometheus_client import Counter, Gauge, Histogram

# Request metrics
REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total number of HTTP requests",
    ["method", "endpoint", "status_code"],
)

REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "endpoint"],
    buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0],
)

ACTIVE_REQUESTS = Gauge(
    "http_requests_active",
    "Number of active HTTP requests",
)

# Authentication metrics
AUTH_FAILURES = Counter(
    "auth_failures_total",
    "Total number of authentication failures",
    ["reason"],
)

# Rate limiting metrics
# No per-key label: key_id is unbounded and would create one series per key
# that Prometheus never frees (#20). Track key identity in logs/audit instead.
RATE_LIMIT_EXCEEDED = Counter(
    "rate_limit_exceeded_total",
    "Total number of rate limit exceeded events",
)

# Database metrics
DATABASE_QUERY_LATENCY = Histogram(
    "database_query_duration_seconds",
    "Database query latency in seconds",
    ["query_type"],
    buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0],
)

DATABASE_ERRORS = Counter(
    "database_errors_total",
    "Total number of database errors",
    ["error_type"],
)

# Search metrics
SEARCH_LATENCY = Histogram(
    "weaviate_search_duration_seconds",
    "Weaviate search latency in seconds",
    buckets=[0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
)

SEARCH_RESULTS = Histogram(
    "search_results_count",
    "Number of search results returned",
    buckets=[0, 1, 5, 10, 25, 50, 100],
)

# Labeled by mode only: workspace_id is unbounded and would leak a series per
# tenant (#20). Per-tenant search volume belongs in logs, not metric labels.
search_requests_total = Counter(
    "search_requests_total",
    "Number of /v1/search requests by mode",
    ["mode"],
)

search_context_requests_total = Counter(
    "search_context_requests_total",
    "Number of /v1/search requests with include_context=true, bucketed by k",
    ["k"],
)

search_chunks_missing_token_count_total = Counter(
    "search_chunks_missing_token_count_total",
    "Chunks with NULL token_count encountered during search total_tokens computation",
)

search_errors_total = Counter(
    "search_errors_total",
    "Search errors by mode and type",
    ["mode", "error_type"],
)

# Compensation metrics (#99)
# Labeled by operation (bounded set: upload_enqueue, refresh_enqueue), never
# by document/workspace id — those are unbounded (#20) and live in the
# CRITICAL log line emitted alongside this counter.
document_compensation_exhausted_total = Counter(
    "document_compensation_exhausted_total",
    "Compensating mark-failed writes that exhausted retries, leaving a "
    "document orphaned as 'pending' (#99) — alert on any increase",
    ["operation"],
)

# Best-effort domain-event publishes that failed (#406). The action the event
# describes (e.g. a delete) already happened and is not rolled back, so a
# downstream mirror can now be stale -- alert on any increase. Labeled by the
# bounded event type, never by document/workspace id (#20); those are in the
# error log line emitted alongside.
document_event_publish_failed_total = Counter(
    "document_event_publish_failed_total",
    "Best-effort document events that could not be published (#406); "
    "downstream mirrors may be stale",
    ["event_type"],
)

# Workspace-ownership lookup metrics (#184)
# `DatabaseService.get_user_workspace_ids` unions a Mongo lookup with a
# Postgres `processed_documents` fallback, and both sub-lookups log-and-swallow
# their own failures so the union degrades to "whichever source answered"
# instead of erroring (appropriate for a listing convenience). That swallow
# used to be warning-log-only, so a source degrading indefinitely was
# invisible without grepping logs — the same failure mode
# `AUDIT_MESSAGES_DROPPED_TOTAL` (inh-ingestion-svc, #18) exists to make
# observable for the audit consumer's own drop-on-swallow path. `source` is a
# small bounded set (mongo / postgres_fallback / mongo_ownership_check —
# never a user/workspace id, #20).
workspace_ownership_lookup_degraded_total = Counter(
    "workspace_ownership_lookup_degraded_total",
    "Workspace-ownership lookups that failed and fell back/degraded instead "
    "of answering from every source (#184) — alert on a sustained increase",
    ["source"],
)

# Health check metrics
HEALTH_CHECK_STATUS = Gauge(
    "health_check_status",
    "Current health check status (1=healthy, 0.5=degraded, 0=unhealthy)",
    ["component"],
)


def record_request(method: str, endpoint: str, status_code: int) -> None:
    """Record an HTTP request."""
    REQUEST_COUNT.labels(method=method, endpoint=endpoint, status_code=str(status_code)).inc()


def observe_request_latency(method: str, endpoint: str, duration_seconds: float) -> None:
    """Observe HTTP request latency."""
    REQUEST_LATENCY.labels(method=method, endpoint=endpoint).observe(duration_seconds)


def increment_active_requests() -> None:
    """Increment active requests gauge."""
    ACTIVE_REQUESTS.inc()


def decrement_active_requests() -> None:
    """Decrement active requests gauge."""
    ACTIVE_REQUESTS.dec()


def record_auth_failure(reason: str) -> None:
    """Record an authentication failure."""
    AUTH_FAILURES.labels(reason=reason).inc()


def record_rate_limit_exceeded() -> None:
    """Record a rate limit exceeded event."""
    RATE_LIMIT_EXCEEDED.inc()


def observe_database_latency(query_type: str, duration_seconds: float) -> None:
    """Observe database query latency."""
    DATABASE_QUERY_LATENCY.labels(query_type=query_type).observe(duration_seconds)


def record_database_error(error_type: str) -> None:
    """Record a database error."""
    DATABASE_ERRORS.labels(error_type=error_type).inc()


def observe_search_latency(duration_seconds: float) -> None:
    """Observe Weaviate search latency."""
    SEARCH_LATENCY.observe(duration_seconds)


def observe_search_results(count: int) -> None:
    """Observe number of search results."""
    SEARCH_RESULTS.observe(count)


def record_search_request(mode: str) -> None:
    """Record a search request by mode."""
    search_requests_total.labels(mode=mode).inc()


def record_search_context_request(k: int) -> None:
    """Record a search request with include_context=true, bucketed by k."""
    search_context_requests_total.labels(k=str(k)).inc()


def record_search_chunks_missing_token_count(count: int) -> None:
    """Record chunks with NULL token_count encountered during total_tokens computation."""
    search_chunks_missing_token_count_total.inc(count)


def record_search_error(mode: str, error_type: str) -> None:
    """Record a search error by mode and error type."""
    search_errors_total.labels(mode=mode, error_type=error_type).inc()


def record_compensation_exhausted(operation: str) -> None:
    """Record a compensating mark-failed write that exhausted its retries (#99)."""
    document_compensation_exhausted_total.labels(operation=operation).inc()


def record_workspace_ownership_lookup_degraded(source: str) -> None:
    """Record a workspace-ownership lookup that failed and degraded (#184).

    Call this from the log-and-swallow sites in
    ``DatabaseService.get_user_workspace_ids`` (source="mongo" /
    "postgres_fallback") and from ``get_workspace_role_in_mongo``'s raise
    path (source="mongo_ownership_check") — the metric emission itself must
    never be allowed to break the caller; it is observability only.
    """
    workspace_ownership_lookup_degraded_total.labels(source=source).inc()


def set_health_status(component: str, status: str) -> None:
    """Set health check status for a component.

    Args:
        component: Component name (e.g., "database", "weaviate").
        status: Status string ("healthy", "degraded", "unhealthy").
    """
    status_value = {"healthy": 1.0, "degraded": 0.5, "unhealthy": 0.0}.get(status, 0.0)
    HEALTH_CHECK_STATUS.labels(component=component).set(status_value)
