"""Application settings and configuration."""

from functools import lru_cache
from typing import Literal

from inh_contracts.defaults import DEFAULT_MONGODB_URI, DEFAULT_S3_BUCKET, DEFAULT_S3_REGION
from inh_contracts.events import ChunkingStrategy, StorageBackend
from inh_contracts.workspace_packs import parse_workspace_vertical_packs
from inh_contracts.workspace_reuse_detection import parse_workspace_reuse_detection
from pydantic import Field, PrivateAttr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Database Configuration
    database_url: str = Field(..., alias="DATABASE_URL")

    # Weaviate Configuration
    weaviate_url: str = Field(..., alias="WEAVIATE_URL")
    weaviate_api_key: str | None = Field(None, alias="WEAVIATE_API_KEY")
    # On the same host as WEAVIATE_URL. Compose publishes it as 15051 on the host.
    weaviate_grpc_port: int = Field(50051, ge=1, le=65535, alias="WEAVIATE_GRPC_PORT")

    # GCP Configuration (only needed when using GCS storage or Pub/Sub MQ)
    gcp_project_id: str = Field("", alias="GCP_PROJECT_ID")
    # Default: see inh_contracts.defaults.DEFAULT_S3_BUCKET (#176) -- the single
    # source of truth shared with public-api-svc's aws_s3_bucket field. Most
    # uploads carry their own bucket in the event payload
    # (message.storage_bucket), so this default is mainly a fallback
    # (services/storage.py's default_bucket) -- but it must still agree with
    # public-api's default so a deployment that sets neither env var doesn't
    # write to one bucket while public-api reads from another.
    storage_bucket: str = Field(DEFAULT_S3_BUCKET, alias="STORAGE_BUCKET")

    # Storage Configuration
    # Reuse the shared contract type so this can't drift from the wire/DB enum
    # (which already accept 'azure') (#27).
    storage_backend: StorageBackend = Field("s3", alias="STORAGE_BACKEND")

    # S3-compatible storage (Hetzner Object Storage, AWS S3, MinIO, etc.)
    s3_access_key_id: str | None = Field(None, alias="AWS_ACCESS_KEY_ID")
    s3_secret_access_key: str | None = Field(None, alias="AWS_SECRET_ACCESS_KEY")
    # Default: see inh_contracts.defaults.DEFAULT_S3_REGION (#132) -- the single
    # source of truth shared with public-api-svc's aws_s3_region field, which
    # also accepts this same AWS_REGION var (see its AliasChoices, #132 blocker 1).
    s3_region: str = Field(DEFAULT_S3_REGION, alias="AWS_REGION")
    s3_endpoint: str | None = Field(None, alias="AWS_S3_ENDPOINT")

    # Local Storage (for fetching files from integration service)
    local_storage_path: str = Field("", alias="LOCAL_STORAGE_PATH")
    intg_service_url: str = Field("http://localhost:4000", alias="INTG_SERVICE_URL")

    # #214: storage_backend="azure" has no real Azure Blob client anywhere in
    # this codebase (no AzureStorageBackend class, no azure-* SDK dependency)
    # -- fetch.py/extract.py instead treat it as "fetch storage_url directly"
    # (StorageService.read_file_from_url), completely bypassing the #210
    # storage_path/workspace_id prefix check (there is no workspace-prefixed
    # invariant to check a caller-supplied URL against). No in-repo caller
    # ever sets storage_backend="azure" (public-api-svc's document_intake.py
    # always emits "s3"), so this is dead weight from every legitimate path
    # and reachable only as an attacker-controlled bypass via POST /ingest's
    # caller-supplied storage_backend field. Off by default: an operator who
    # actually needs direct-URL ingestion must opt in explicitly, at which
    # point they are accepting that #34's SSRF guard (blocks
    # internal/metadata/loopback targets) is the ONLY remaining check on
    # what gets fetched into a tenant. See fetch.py/extract.py's azure
    # branch and CHANGELOG.md for the full story.
    allow_url_based_ingestion: bool = Field(False, alias="ALLOW_URL_BASED_INGESTION")

    # =========================================================================
    # Message Queue Configuration
    # =========================================================================

    # MQ backend: "redis" (default, recommended), "pubsub" (GCP), "memory" (tests only)
    mq_backend: Literal["redis", "pubsub", "memory"] = Field("redis", alias="MQ_BACKEND")

    # Valkey / Redis URL (used when MQ_BACKEND=redis)
    redis_url: str = Field("redis://localhost:6379", alias="REDIS_URL")

    # Topic names (same across all backends)
    mq_upload_topic: str = Field("core.document.uploaded.v1", alias="MQ_UPLOAD_TOPIC")
    mq_completion_topic: str = Field("core.document.processed.v1", alias="MQ_COMPLETION_TOPIC")
    # Announces a finished workspace purge (#450). Empty disables it.
    mq_workspace_purged_topic: str = Field(
        "core.workspace.purged.v1", alias="MQ_WORKSPACE_PURGED_TOPIC"
    )

    # Consumer group for this service
    mq_consumer_group: str = Field("ingestion-workers", alias="MQ_CONSUMER_GROUP")

    # Legacy Pub/Sub settings (only used when MQ_BACKEND=pubsub)
    pubsub_subscription: str = Field("unused", alias="PUBSUB_SUBSCRIPTION")

    # Processing Configuration
    # Same value set the per-document upload override accepts (#198).
    chunking_strategy: ChunkingStrategy = Field("sentences", alias="CHUNKING_STRATEGY")
    max_chunk_size: int = Field(1000, alias="MAX_CHUNK_SIZE", gt=0)
    chunk_overlap: int = Field(200, alias="CHUNK_OVERLAP")

    # Vertical packs (inherent#390): directory of mounted packs, one
    # subdirectory per pack, each with its own vertical.yaml at its root.
    # Unset (None) by default -- pack discovery is OFF and every workspace
    # behaves exactly as it did before this feature existed. Set this to opt
    # a deployment INTO pack support; a given workspace still only uses a
    # pack when it is explicitly bound to one (ChunkTextInput.vertical_pack).
    vertical_packs_dir: str | None = Field(None, alias="VERTICAL_PACKS_DIR")

    # Operator-configured workspace -> pack binding for a hand-onboarded
    # pilot (inherent#390 follow-up): "ws_abc=support,ws_def=handbook". Empty
    # by default -- no bindings, every workspace unaffected. Parsed once at
    # startup (see parse_workspace_vertical_packs, below) into
    # `workspace_vertical_packs`; a malformed value fails the service to
    # start with a clear error rather than degrading quietly. Kept as a
    # plain `str` field (not `dict`) so pydantic-settings never tries to
    # JSON-decode the raw env value itself -- the parsing below is the only
    # parser that ever runs on it.
    #
    # Only application code that starts a workflow (api/app.py, trigger.py)
    # reads the parsed mapping -- workflow code never touches settings
    # directly (Temporal determinism, #38); the resolved pack name is
    # threaded through DocumentIngestionInput.vertical_pack as plain
    # workflow input instead.
    workspace_vertical_packs_raw: str = Field("", alias="WORKSPACE_VERTICAL_PACKS")
    _workspace_vertical_packs: dict[str, str] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _parse_workspace_vertical_packs(self) -> "Settings":
        """Eagerly parse+validate at construction time (== service startup)
        so a malformed WORKSPACE_VERTICAL_PACKS raises here, not later when
        something first looks up a workspace."""
        self._workspace_vertical_packs = parse_workspace_vertical_packs(
            self.workspace_vertical_packs_raw
        )
        return self

    @property
    def workspace_vertical_packs(self) -> dict[str, str]:
        """The parsed {workspace_id: pack_name} mapping (see field above)."""
        return self._workspace_vertical_packs

    # Chunk reuse detection (inherent#394): usage-based ranking boost feeds on
    # a ``reuse_count`` this service bumps at ingest time -- see
    # ``src/services/reuse_detection.py``. That extra work (a near-duplicate
    # lookup per new chunk) runs ONLY for a workspace listed here; unset
    # (the default) means no workspace runs detection, so ingestion behaves
    # exactly as before this feature existed. Same "raise at startup, not
    # later" contract as WORKSPACE_VERTICAL_PACKS above.
    workspace_reuse_detection_raw: str = Field("", alias="WORKSPACE_REUSE_DETECTION")
    _workspace_reuse_detection: set[str] = PrivateAttr(default_factory=set)

    @model_validator(mode="after")
    def _parse_workspace_reuse_detection(self) -> "Settings":
        """Eagerly parse+validate at construction time (== service startup)
        so a malformed WORKSPACE_REUSE_DETECTION raises here, not later when
        a document is first ingested for that workspace."""
        self._workspace_reuse_detection = parse_workspace_reuse_detection(
            self.workspace_reuse_detection_raw
        )
        return self

    @property
    def workspace_reuse_detection(self) -> set[str]:
        """The parsed {workspace_id, ...} opt-in set (see field above)."""
        return self._workspace_reuse_detection

    # Reuse-detection tuning (inherent#394): engine-wide knobs, unlike the
    # per-workspace opt-in/weight above -- these bound the COST of detection
    # (top-k neighbours per chunk, a similarity floor, skip tiny chunks), not
    # a per-tenant ranking preference, so one sensible default suffices.
    #
    # reuse_similarity_threshold: cosine similarity (converted to Weaviate certainty = (1 + cos) / 2)
    #   floor for a vector near-duplicate candidate. 0.92 -- chosen high
    #   enough that two DIFFERENT chunks discussing the same topic (which
    #   land close in embedding space but are not the same content) rarely
    #   cross it, while an actual copy/paste or near-verbatim reuse reliably
    #   does.
    reuse_similarity_threshold: float = Field(0.92, alias="REUSE_SIMILARITY_THRESHOLD")
    # reuse_text_similarity_threshold: a cheap secondary confirmation
    #   (difflib.SequenceMatcher ratio on the raw text) applied only to the
    #   handful of candidates that already passed the vector threshold --
    #   guards against the rare vector near-duplicate that reads completely
    #   differently. 0.0 disables this secondary check entirely.
    reuse_text_similarity_threshold: float = Field(0.7, alias="REUSE_TEXT_SIMILARITY_THRESHOLD")
    # reuse_top_k: bounds the cost of detection -- each new chunk is compared
    #   against at most this many nearest neighbours, never the whole
    #   workspace.
    reuse_top_k: int = Field(5, alias="REUSE_TOP_K")
    # reuse_min_chunk_chars: chunks shorter than this are skipped entirely --
    #   a two-word chunk hits the similarity threshold against almost
    #   anything and would flood reuse_count with noise.
    reuse_min_chunk_chars: int = Field(40, alias="REUSE_MIN_CHUNK_CHARS")

    # Embedding Configuration
    # The model itself runs in a separate text-embeddings-inference (TEI) sidecar.
    # To upgrade the model, change MODEL_ID on the sidecar; this URL stays the same.
    embedding_enabled: bool = Field(True, alias="EMBEDDING_ENABLED")
    embedding_service_url: str = Field(
        "http://text-embeddings-inference:80",
        alias="EMBEDDING_SERVICE_URL",
    )
    embedding_dim: int = Field(384, alias="EMBEDDING_DIM")
    # Hard token limit of the embedding model's context window.
    # Default 512 matches bge-small-en-v1.5 (the default TEI model).
    # Chunking keeps each chunk's ESTIMATED token count under this budget so
    # we don't silently rely on TEI's server-side truncation (which would drop
    # the tail of an oversized chunk and degrade retrieval quality).
    embedding_max_tokens: int = Field(512, alias="EMBEDDING_MAX_TOKENS")
    # #311: which EmbeddingProvider backend embedder.py constructs. "tei"
    # (default) is NON-NEGOTIABLE -- `make up`/docker-compose with no new env
    # vars must behave exactly as before this setting existed. The other
    # supported value is "openai_compatible" (any /v1/embeddings-shaped API).
    embedding_provider: str = Field("tei", alias="EMBEDDING_PROVIDER")
    # #311: sent as `Authorization: Bearer <key>` to the embedding provider.
    # TEI accepts one but does not require it (zero-config local dev); an
    # openai_compatible backend generally requires one. NEVER logged.
    embedding_api_key: str | None = Field(None, alias="EMBEDDING_API_KEY")
    # #311: the model this service believes it is talking to -- feeds both
    # the openai_compatible request body's "model" field AND the Weaviate
    # collection model-identity guard (src/services/weaviate.py). Default
    # matches EMBEDDING_MODEL_ID's existing use as the TEI sidecar's own
    # --model-id in docker-compose.yml, so a stock `make up` stays
    # self-consistent out of the box. An operator who changes the TEI
    # sidecar's model (or points EMBEDDING_SERVICE_URL somewhere else) MUST
    # update this (and EMBEDDING_DIM if it changed) or the identity guard
    # will -- correctly -- refuse to serve stale-vector-space results.
    embedding_model_id: str = Field("BAAI/bge-small-en-v1.5", alias="EMBEDDING_MODEL_ID")
    # PR #314 review finding 3: an unstamped ("legacy") collection used to be
    # adopted unconditionally -- silently certifying whatever model wrote its
    # EXISTING vectors as the current active provider, with no check at all.
    # Default OFF: a non-empty unstamped collection now raises
    # EmbeddingIdentityAdoptionRequiredError instead of adopting, unless an
    # operator deliberately sets this to true (only after confirming the
    # collection's existing vectors actually match the active provider --
    # see docs/reference/configuration.md#embedding-provider-model-identity-guard).
    # An EMPTY unstamped collection always adopts silently regardless of this
    # flag -- there is nothing yet that could be wrong.
    embedding_adopt_unstamped_collections: bool = Field(
        False, alias="EMBEDDING_ADOPT_UNSTAMPED_COLLECTIONS"
    )

    # Performance Configuration
    max_workers: int = Field(4, alias="MAX_WORKERS")
    max_retries: int = Field(3, alias="MAX_RETRIES")
    retry_delay_seconds: int = Field(5, alias="RETRY_DELAY_SECONDS")

    # Backpressure: max number of MQ messages whose Temporal workflow-starts
    # may be in flight concurrently in the consume loop. Defaults to max_workers.
    # See #18: this bounds async workflow starts so the consumer doesn't fan out
    # unbounded; actual processing concurrency is bounded by the Temporal worker.
    mq_max_concurrent: int = Field(0, alias="MQ_MAX_CONCURRENT")

    # Configuration Path
    config_path: str = Field("config/sources.yaml", alias="CONFIG_PATH")

    # Logging
    log_level: str = Field("INFO", alias="LOG_LEVEL")

    # Service Mode:
    # - worker: Temporal worker + MQ subscriber (recommended for all environments)
    # - standalone: HTTP API + Temporal worker (for manual triggers, health checks)
    # Legacy modes (pubsub, temporal_worker, temporal_trigger, temporal_all) are
    # mapped to 'worker' for backward compatibility.
    service_mode: str = Field("worker", alias="SERVICE_MODE")

    # =========================================================================
    # Temporal Configuration
    # =========================================================================

    # Whether Temporal workflow orchestration is enabled
    temporal_enabled: bool = Field(False, alias="TEMPORAL_ENABLED")

    # Temporal server host (e.g., localhost:7233 for local, or Temporal Cloud endpoint)
    temporal_host: str = Field("localhost:7233", alias="TEMPORAL_HOST")

    # Temporal namespace
    temporal_namespace: str = Field("default", alias="TEMPORAL_NAMESPACE")

    # Task queue name for document ingestion workflows
    temporal_task_queue: str = Field("document-ingestion", alias="TEMPORAL_TASK_QUEUE")

    # Temporal worker concurrency limits (#18 backpressure). These cap how many
    # activities / workflow tasks the worker will execute concurrently, which is
    # the real bound on processing throughput once MQ consumption is non-blocking.
    temporal_max_concurrent_activities: int = Field(10, alias="TEMPORAL_MAX_CONCURRENT_ACTIVITIES")
    temporal_max_concurrent_workflow_tasks: int = Field(
        10, alias="TEMPORAL_MAX_CONCURRENT_WORKFLOW_TASKS"
    )

    # =========================================================================
    # Multi-Tenancy Configuration
    # =========================================================================

    # Number of days of inactivity before a tenant is considered idle
    # Idle tenants can be deactivated in Weaviate to save resources
    tenant_idle_days: int = Field(30, alias="TENANT_IDLE_DAYS")

    # Whether to automatically create tenants on first document upload
    # If False, tenants must be created explicitly
    auto_create_tenants: bool = Field(True, alias="AUTO_CREATE_TENANTS")

    # =========================================================================
    # Audit Log Configuration
    # =========================================================================

    audit_log_topic: str = Field("audit.log.write", alias="AUDIT_LOG_TOPIC")
    audit_consumer_group: str = Field("ingestion-audit-writers", alias="AUDIT_CONSUMER_GROUP")
    temporal_audit_namespace: str = Field("audit", alias="TEMPORAL_AUDIT_NAMESPACE")
    temporal_audit_task_queue: str = Field("audit-writer-queue", alias="TEMPORAL_AUDIT_TASK_QUEUE")

    # =========================================================================
    # MongoDB Configuration (for audit log writes)
    # =========================================================================

    # Default: see inh_contracts.defaults.DEFAULT_MONGODB_URI (#176) -- the
    # single source of truth shared with public-api-svc's mongodb_uri field.
    # The URI carries no database path segment on purpose: mongodb_db_name
    # below is what actually selects the database (client[mongodb_db_name]),
    # so the path is not a second source of truth to keep in sync.
    mongodb_uri: str = Field(DEFAULT_MONGODB_URI, alias="MONGODB_URI")
    mongodb_db_name: str = Field("main", alias="MONGODB_DB_NAME")
    # Team workspaces (prime#331): documents are stored under the workspace
    # OWNER's tenant, looked up from Mongo `workspaces.user_id` on every
    # ingest (see src/services/tenant_owner.py). Turn off only for a
    # deployment that runs without Mongo, where the event's user_id is used.
    workspace_owner_lookup_enabled: bool = Field(True, alias="WORKSPACE_OWNER_LOOKUP_ENABLED")

    # One-shot release-stack bootstrap. Required identity values stay optional
    # in the shared model because worker/migrate modes do not consume them;
    # bootstrap mode validates them before opening either database.
    bootstrap_api_key: str | None = Field(None, alias="BOOTSTRAP_API_KEY")
    bootstrap_workspace_id: str | None = Field(None, alias="BOOTSTRAP_WORKSPACE_ID")
    bootstrap_user_id: str | None = Field(None, alias="BOOTSTRAP_USER_ID")
    bootstrap_key_name: str = Field("Local CLI Key", alias="BOOTSTRAP_KEY_NAME")
    bootstrap_workspace_name: str = Field("Default Workspace", alias="BOOTSTRAP_WORKSPACE_NAME")
    # `seed` (compose start-up), `create` (mint one more key), `revoke`.
    bootstrap_action: str = Field("seed", alias="BOOTSTRAP_ACTION")
    bootstrap_key_prefix: str | None = Field(None, alias="BOOTSTRAP_KEY_PREFIX")

    # =========================================================================
    # Standalone API Configuration
    # =========================================================================

    # Secret key for authenticating HTTP API requests (required for standalone mode)
    ingestion_api_key: str | None = Field(None, alias="INGESTION_API_KEY")

    # Host and port for the standalone HTTP API server. Binding all interfaces
    # is required inside a container -- the process cannot know the container
    # IP, and the orchestrator, not this default, decides what is published.
    # Override with API_HOST for a bare-metal run.
    api_host: str = Field("0.0.0.0", alias="API_HOST")  # nosec B104 -- see above
    api_port: int = Field(8000, alias="API_PORT")

    # Port for Prometheus metrics server (worker mode only; standalone uses /metrics route)
    metrics_port: int = Field(9090, alias="METRICS_PORT")

    # Delete the stored chunks of never-indexed failed documents after this many
    # days (#454). 0 = never. Deleting cannot be undone.
    failed_chunk_retention_days: int = Field(0, ge=0, alias="FAILED_CHUNK_RETENTION_DAYS")

    # =========================================================================
    # Image OCR limits (#432) — only used when the `ocr` extra is installed
    # =========================================================================

    # Tesseract time limit for ONE page/frame. A page that hits it is skipped
    # and marked in the text; a document with no text left fails (#428).
    ocr_page_timeout_seconds: int = Field(60, ge=1, alias="OCR_PAGE_TIMEOUT_SECONDS")
    # Total OCR time per document (sum over pages). Keep it under the 5-minute
    # extract_text activity timeout so a slow multi-page TIFF ends with its
    # OCR'd pages instead of the whole activity timing out and retrying.
    ocr_document_timeout_seconds: int = Field(240, ge=1, alias="OCR_DOCUMENT_TIMEOUT_SECONDS")
    # Largest image/page (width x height) decoded for OCR. Checked from the
    # header BEFORE decoding; 50M pixels is ~150 MB as RGB (an A4 page at
    # 600 DPI is ~35M).
    ocr_max_image_pixels: int = Field(50_000_000, ge=1, alias="OCR_MAX_IMAGE_PIXELS")
    # Pages OCR'd at the same time per worker process, so parallel extract
    # activities cannot multiply peak memory and CPU.
    ocr_max_concurrency: int = Field(2, ge=1, alias="OCR_MAX_CONCURRENCY")

    # =========================================================================
    # Optional ASR (#128) — only used when the `asr` extra is installed
    # =========================================================================

    # Whisper model size for faster-whisper (Sprint 0 lock: base on CPU).
    asr_model_size: str = Field("base", alias="ASR_MODEL_SIZE")
    asr_device: str = Field("cpu", alias="ASR_DEVICE")
    asr_compute_type: str = Field("int8", alias="ASR_COMPUTE_TYPE")
    # Reject audio longer than this before indexing (default 2 hours).
    asr_max_duration_seconds: int = Field(7200, alias="ASR_MAX_DURATION_SECONDS")

    # --- Redaction (#307) ---
    # Extra self-hosted regex patterns for the redact_turns activity
    # (src/temporal/activities/redact.py), applied IN ADDITION to the
    # built-in detector set in src/services/redaction_patterns.py. Each
    # string is compiled as its own regex and matches are replaced with
    # "[redacted:custom]" -- lets a self-hoster catch an internal or
    # provider-specific credential shape the built-in patterns don't know
    # about without a code change. Empty by default (no extra patterns).
    # NOTE for future slices: this block is deliberately append-only -- three
    # other redaction-related settings land here later; keep new fields
    # inside this delimited block rather than scattering them.
    redaction_patterns_extra: list[str] = Field(default=[], alias="REDACTION_PATTERNS_EXTRA")
    # --- End Redaction (#307) ---

    # --- Conversation Memory (#306) ---
    # ConversationMemoryWorkflow's size-or-idle flush debounce -- "the
    # embedding-pipeline protection" per the issue: one store batch per
    # conversation per flush instead of one per turn. Both configurable.
    conversation_flush_char_threshold: int = Field(4000, alias="CONVERSATION_FLUSH_CHAR_THRESHOLD")
    conversation_flush_idle_seconds: int = Field(90, alias="CONVERSATION_FLUSH_IDLE_SECONDS")
    # continue_as_new every N turns, to bound Temporal history size for a
    # long-lived conversation.
    conversation_continue_as_new_turns: int = Field(500, alias="CONVERSATION_CONTINUE_AS_NEW_TURNS")
    # No turns for this long -> finalize (publish completion, complete the
    # workflow run) instead of waiting indefinitely.
    conversation_idle_finalize_hours: int = Field(24, alias="CONVERSATION_IDLE_FINALIZE_HOURS")
    # MQ topic public-api publishes one message per turn to (never one per
    # batch -- see ConversationTurnMessage's docstring, inh_contracts.events).
    mq_conversation_topic: str = Field("core.conversation.turn.v1", alias="MQ_CONVERSATION_TOPIC")
    mq_conversation_consumer_group: str = Field(
        "ingestion-conversation-workers", alias="MQ_CONVERSATION_CONSUMER_GROUP"
    )
    # --- End Conversation Memory (#306) ---

    @property
    def resolved_mq_max_concurrent(self) -> int:
        """Effective MQ consume-loop concurrency bound.

        Falls back to ``max_workers`` when ``mq_max_concurrent`` is unset
        (<= 0), and never returns less than 1.
        """
        value = self.mq_max_concurrent if self.mq_max_concurrent > 0 else self.max_workers
        return max(1, value)


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()  # type: ignore[call-arg]
