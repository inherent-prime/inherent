"""Application settings using Pydantic Settings for environment variable management."""

import ipaddress
import json
import re
from functools import lru_cache
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from typing import Annotated, Literal

from inh_contracts.defaults import DEFAULT_MONGODB_URI, DEFAULT_S3_BUCKET, DEFAULT_S3_REGION
from inh_contracts.workspace_hybrid_alpha import parse_workspace_hybrid_alpha
from inh_contracts.workspace_packs import parse_workspace_vertical_packs
from inh_contracts.workspace_reuse_boost import parse_workspace_reuse_boost
from pydantic import AliasChoices, Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from src.config.constants import DEFAULT_DATABASE_NAME, ERROR_BASE_URL

try:
    # Single source of truth: the installed package version (pyproject.toml),
    # mirroring inh-ingestion-svc. A hardcoded literal here silently drifted to
    # 0.2.0 while pyproject said 0.3.0, and `whoami` now reports this value to
    # users and agents over both REST and MCP.
    SERVICE_VERSION = _pkg_version("inh-public-api-svc")
except PackageNotFoundError:  # pragma: no cover - only when running uninstalled
    SERVICE_VERSION = "0.0.0+local"


# Collection/field names for the OAuth subject lookup are interpolated into a
# Mongo query as NAMES (not values), so they are restricted to plain
# identifiers -- no dots (nested paths), no leading "$" (operators).
_SIMPLE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class KVMappingError(ValueError):
    """A ``key=value,key2=value2`` setting is malformed; the message names
    the offending entry and why."""


def _parse_kv_mapping(raw: str, *, setting_name: str) -> dict[str, str]:
    """Parse ``"k1=v1,k2=v2"`` into ``{k1: v1, k2: v2}`` (inherent#392
    follow-up, for ``OAUTH_SUBJECT_USERS``).

    Same rules as ``inh_contracts.workspace_packs.parse_workspace_vertical_packs``
    (comma-separated, surrounding whitespace trimmed, a blank entry
    skipped, exactly one ``=`` per entry, no empty key/value, no key bound
    twice) -- deliberately NOT imported from there: that module is shared
    with ``inh-ingestion-svc`` specifically because ``WORKSPACE_VERTICAL_PACKS``
    must parse identically on both services, and its error messages are
    hardcoded to that one setting's name. ``OAUTH_SUBJECT_USERS`` is a
    ``inh-public-api-svc``-only setting with no cross-service sharing need,
    so a tiny local, setting-name-parameterized parser here is simpler than
    generalizing a shared one for a single caller. ``None``/empty/whitespace
    -> ``{}`` (the deliberate "unset" case, not an error).
    """
    if not raw or not raw.strip():
        return {}

    mapping: dict[str, str] = {}
    for raw_entry in raw.split(","):
        entry = raw_entry.strip()
        if not entry:
            continue  # a stray/trailing comma, not a real entry

        if "=" not in entry:
            raise KVMappingError(
                f"{setting_name} entry {entry!r} is missing '=' (expected key=value)"
            )
        key, _, value = entry.partition("=")
        key = key.strip()
        value = value.strip()

        if not key or not value:
            raise KVMappingError(f"{setting_name} entry {entry!r} has an empty key or value")
        if "=" in value:
            raise KVMappingError(
                f"{setting_name} entry {entry!r} has more than one '=' (values cannot contain '=')"
            )
        if key in mapping:
            raise KVMappingError(
                f"{setting_name}: key {key!r} is bound twice ({mapping[key]!r} and {value!r})"
            )
        mapping[key] = value

    return mapping


class Settings(BaseSettings):
    """Application configuration from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        # Tests construct Settings by field name (e.g. eval_capture_disabled_workspaces=...);
        # env loading still resolves via aliases. Without this, extra="ignore"
        # silently drops by-name kwargs for aliased fields instead of erroring.
        populate_by_name=True,
    )

    # Service configuration
    service_name: str = "inh-public-api-svc"
    service_mode: Literal["api", "mcp", "both"] = "both"
    # PORT is Cloud Run's standard env var, API_PORT is a fallback
    port: int = 8080
    api_port: int | None = None

    @property
    def effective_api_port(self) -> int:
        """Get the effective API port (API_PORT overrides PORT)."""
        return self.api_port if self.api_port is not None else self.port

    mcp_port: int = 8001
    log_level: str = "INFO"
    environment: str = "development"
    version: str = SERVICE_VERSION

    # Database (reads + document/eval writes; not a read-only role)
    database_url: str = f"postgresql://postgres:postgres@localhost:5432/{DEFAULT_DATABASE_NAME}"

    # MongoDB (Read-only — for workspace ownership lookups; control-plane truth)
    # Default: see inh_contracts.defaults.DEFAULT_MONGODB_URI (#176) -- the
    # single source of truth shared with ingestion-svc's mongodb_uri field.
    # The URI carries no database path segment on purpose: mongodb_db_name
    # below is what actually selects the database (client[mongodb_db_name],
    # see services/mongo_client.py), so the path is not a second source of
    # truth that needs to independently agree with it.
    mongodb_uri: str = Field(
        default=DEFAULT_MONGODB_URI,
        alias="MONGODB_URI",
        description="MongoDB connection URI; reads workspaces collection for ownership checks",
    )
    mongodb_db_name: str = Field(
        default="main",
        alias="MONGODB_DB_NAME",
        description="MongoDB database containing the workspaces and users collections",
    )

    # Cloud SQL Configuration (for production deployments)
    # When use_cloud_sql_connector=True, the service will use Cloud SQL Python Connector
    # instead of direct DATABASE_URL connection.
    use_cloud_sql_connector: bool = False
    # Format: project:region:instance
    cloud_sql_instance: str | None = None
    cloud_sql_database: str = DEFAULT_DATABASE_NAME
    cloud_sql_user: str = "ingestion_user"
    # Password for Cloud SQL (optional - if not set, uses IAM authentication)
    cloud_sql_password: str | None = None
    cloud_sql_use_iam_auth: bool = True

    # Weaviate (Read-only access)
    weaviate_host: str = "localhost"
    weaviate_port: int = 8080
    weaviate_api_key: str | None = None
    weaviate_url: str | None = Field(
        default=None,
        description="Full Weaviate URL (e.g. http://weaviate:8080). Overrides weaviate_host/weaviate_port when set.",
    )

    @property
    def effective_weaviate_url(self) -> str:
        """Return the effective Weaviate URL.

        Uses ``weaviate_url`` (populated from the WEAVIATE_URL env var) when set,
        otherwise falls back to constructing the URL from ``weaviate_host`` and
        ``weaviate_port``.
        """
        if self.weaviate_url:
            return self.weaviate_url.rstrip("/")
        return f"http://{self.weaviate_host}:{self.weaviate_port}"

    # GCP
    gcp_project_id: str | None = None

    # Rate Limiting
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = 60
    rate_limit_default: int = Field(default=100, description="Default rate limit per minute")
    rate_limit_unauthenticated: int = Field(
        default=30,
        description=(
            "Per-client-IP limit for requests with no valid API key. Bounds "
            "brute-force / DB-hammering when auth fails or is absent (#5)."
        ),
    )

    # S3 Storage
    aws_s3_endpoint: str = Field(
        default="",
        description="S3-compatible endpoint URL (e.g. Hetzner Object Storage)",
    )
    aws_access_key_id: str = Field(default="", description="S3 access key ID")
    aws_secret_access_key: str = Field(default="", description="S3 secret access key")
    # Default: see inh_contracts.defaults.DEFAULT_S3_BUCKET (#176) -- the
    # single source of truth shared with ingestion-svc's storage_bucket field.
    aws_s3_bucket: str = Field(default=DEFAULT_S3_BUCKET, description="S3 bucket for documents")
    # Default: see inh_contracts.defaults.DEFAULT_S3_REGION (#132) -- the single
    # source of truth shared with ingestion-svc's s3_region field.
    #
    # Alias: ingestion-svc reads AWS_REGION (#132 blocker 1). Without accepting
    # it here too, an operator who follows docs/deploy/production.md step 3
    # ("set AWS_REGION=<your-region>") configures ingestion but leaves this
    # service on DEFAULT_S3_REGION -- the exact drift #132 exists to prevent,
    # now reintroduced one layer up (env var NAME instead of default VALUE).
    # AWS_S3_REGION is tried first so it still overrides a stray AWS_REGION
    # when an operator deliberately wants this service on a different region.
    aws_s3_region: str = Field(
        default=DEFAULT_S3_REGION,
        validation_alias=AliasChoices("AWS_S3_REGION", "AWS_REGION"),
        description="S3 region. AWS_S3_REGION wins if set; otherwise falls back "
        "to AWS_REGION (the var ingestion-svc reads) so one var configures both.",
    )

    # MQ (Redis / Valkey)
    mq_redis_url: str = Field(
        default="redis://localhost:6379",
        description="Redis URL for message queue (document upload notifications)",
    )
    mq_topic_document_uploaded: str = Field(
        default="core.document.uploaded.v1",
        # Must match the ingestion consumer's MQ_UPLOAD_TOPIC (#15) — a separate
        # env var name would let an operator override one side only and silently
        # publish uploads to a stream nobody consumes.
        alias="MQ_UPLOAD_TOPIC",
        description="MQ topic for document upload events",
    )
    # Must match ingestion-svc's MQ_CONVERSATION_TOPIC (settings.py,
    # #306) — same reasoning as mq_topic_document_uploaded above: a
    # separate env var name would let an operator override one side only
    # and silently publish conversation turns to a stream nobody consumes.
    mq_topic_conversation_turn: str = Field(
        default="core.conversation.turn.v1",
        alias="MQ_CONVERSATION_TOPIC",
        description="MQ topic for conversation-turn events (#306), one message per turn",
    )

    # Document-deletion events (#406). Published after DELETE
    # /v1/documents/{id}, the MCP delete_document tool, or a conversation
    # delete has removed the document, so consumers that mirror documents
    # (dashboards, usage counters) can drop it. No service in this repo
    # consumes it. Set to an empty string to stop publishing.
    mq_topic_document_deleted: str = Field(
        default="core.document.deleted.v1",
        alias="MQ_DELETE_TOPIC",
        description="MQ topic for document-deletion events (#406); empty disables them",
    )

    mq_publish_timeout_seconds: float = Field(
        default=2.0,
        gt=0,
        alias="MQ_DELETE_PUBLISH_TIMEOUT_SECONDS",
        description=(
            "Upper bound for connecting and publishing the best-effort "
            "document.deleted event, so a stalled Redis cannot hang a committed delete (#406)"
        ),
    )

    # Redis (optional - for distributed rate limiting)
    redis_url: str | None = Field(
        default=None,
        description="Redis URL for distributed rate limiting. Falls back to in-memory if not set.",
    )

    # Trusted reverse proxies whose X-Forwarded-For / X-Real-IP headers may be
    # believed when deriving the client IP for audit/rate-limiting (#16). Empty
    # (default) = trust nobody; the direct peer IP is always used, so a client
    # can't forge its audited IP. Set to your LB/ingress IPs in production.
    # Entries are single IPs or CIDR ranges (IPv4/IPv6); the env value may be a
    # comma-separated string or a JSON list (#336).
    trusted_proxies: Annotated[list[str], NoDecode] = Field(default=[])

    # CORS Configuration
    #
    # Judgement call (#222): the `.systems` domain is retired, not just renamed --
    # continuing to allow-list a domain we no longer control is a dangling-domain
    # risk (if it's ever re-registered by someone else, that party inherits a
    # standing credentialed-CORS grant). Unlike the RFC 7807 `type` URI (a
    # documentation reference, harmless if briefly wrong), these origins are a
    # live security boundary, so they were changed outright to `.sh` rather than
    # kept for compatibility. If `.systems` frontends are still deployed during a
    # migration window, add their `.sh`-equivalent origins here explicitly instead
    # of reinstating the retired domain.
    cors_origins: list[str] = Field(
        default=[
            "https://app.inherent.sh",
            "https://inherent.sh",
            "https://dev-api.inherent.sh",
            "https://api.inherent.sh",
        ],
        description="Allowed CORS origins. Use ['*'] for development only.",
    )
    # Off by default: the API authenticates with API-key headers, not cookies,
    # so credentialed CORS is never needed (#412).
    cors_allow_credentials: bool = False
    cors_allow_methods: list[str] = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    cors_allow_headers: list[str] = ["*"]

    # Metrics
    metrics_enabled: bool = True
    # Served on its own listener, never the public API port (#405).
    metrics_port: int = 9090

    # Security
    enable_hsts: bool = Field(
        default=True,
        description="Enable HSTS header in production",
    )
    # "app" = this service sets the security headers (and HSTS); "off" = a
    # reverse proxy owns them, so the app sets none (avoids duplicates, #412).
    security_headers: Literal["app", "off"] = "app"
    api_key_header_name: str = "X-API-Key"
    admin_api_enabled: bool = Field(
        default=False,
        alias="ADMIN_API_ENABLED",
        description="Expose read-only whole-stack admin listings for local operators only",
    )

    # RFC 7807 error `type` base URL (#222). The retired `.systems` domain used
    # to be hardcoded straight into src/config/constants.py, so a domain change
    # was a repo-wide grep-and-replace and every served `type` pointed at a dead
    # host. This is now the single knob: src/core/problem_details.py reads
    # settings.error_base_url at call time (not a frozen constant) when building
    # every served response's `type`, so pointing prod at api.inherent.sh and dev
    # at dev-api.inherent.sh (or a future domain) is one env var, not a grep.
    # Default matches constants.ERROR_BASE_URL so the two agree out of the box;
    # they're independent knobs only because src/core/exceptions.py (static
    # InherentAPIError.error_type, not on the served-response path -- see
    # problem_details.from_exception) can't depend on Settings without a
    # constants<->settings import cycle.
    error_base_url: str = Field(
        default=ERROR_BASE_URL,
        alias="ERROR_BASE_URL",
        description="Base URL for RFC 7807 problem `type` URIs, e.g. "
        "https://api.inherent.sh/errors (prod) or https://dev-api.inherent.sh/errors (dev).",
    )

    # Embedding service (TEI sidecar; same one ingestion-svc uses)
    embedding_service_url: str = Field(
        "http://text-embeddings-inference:80",
        alias="EMBEDDING_SERVICE_URL",
    )
    embedding_dim: int = Field(384, alias="EMBEDDING_DIM")
    # #311: which EmbeddingProvider backend embedder.py constructs. "tei"
    # (default) is NON-NEGOTIABLE -- `make up`/docker-compose with no new env
    # vars must behave exactly as before this setting existed. The other
    # supported value is "openai_compatible" (any /v1/embeddings-shaped API).
    embedding_provider: str = Field("tei", alias="EMBEDDING_PROVIDER")
    # #311: sent as `Authorization: Bearer <key>` to the embedding provider.
    # TEI accepts one but does not require it (zero-config local dev); an
    # openai_compatible backend generally requires one. NEVER logged.
    embedding_api_key: str | None = Field(None, alias="EMBEDDING_API_KEY")
    # #311: the model this service believes it is talking to -- feeds the
    # Weaviate collection model-identity guard (src/services/search.py), and
    # must agree with ingestion-svc's own embedding_model_id (same env var,
    # same default) or every query on an otherwise-healthy collection would
    # hard-fail. Default matches EMBEDDING_MODEL_ID's existing use as the TEI
    # sidecar's own --model-id in docker-compose.yml.
    embedding_model_id: str = Field("BAAI/bge-small-en-v1.5", alias="EMBEDDING_MODEL_ID")

    # Search (#13 — multi-workspace retrieval)
    search_max_workspace_concurrency: int = Field(
        default=8,
        ge=1,
        description=(
            "Maximum number of workspaces searched concurrently for a single "
            "multi-workspace search request. Bounds in-flight Weaviate queries "
            "so a user with many workspaces cannot exhaust the connection pool."
        ),
    )

    # Freshness (#42) — stale-evidence policy
    freshness_max_age_days: int = Field(
        default=90,
        ge=1,
        description=(
            "Evidence older than this many days is flagged is_stale=true on each "
            "SearchResult. Stale evidence is NOT filtered out — it is returned with "
            "the flag so callers can decide how to treat it (and can trigger a "
            "refresh/re-ingestion). Compared against the chunk's ingested_at."
        ),
    )

    # Lets staleness affect rank, not only the flag above (#161). Off (1.0) by
    # default: it also moves old but still correct documents down, so an
    # operator has to choose it. See docs/reference/search-ranking.md for the
    # measured effect of 0.5.
    stale_result_weight: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        alias="STALE_RESULT_WEIGHT",
        description=(
            "Down-weights is_stale results within the returned page: each keeps "
            "this share of its score lead over the page's lowest score. 1.0 is "
            "off. Never removes a result."
        ),
    )

    # Advanced retrieval methods (#47) — EXPERIMENTAL, OFF BY DEFAULT.
    #
    # Each flag gates an advanced retrieval method that is NOT yet implemented
    # (scaffolding only). They are opt-in and default to False so the production
    # default stays the measured hybrid baseline (#45). Per the eval-gate policy
    # (see docs/advanced-indexes.md), NO method may be turned on by default until
    # it shows a documented eval improvement over the hybrid baseline on the M4
    # retrieval evals (tests/evals/) AND has maintainer approval. Enable in dev
    # only, to experiment.
    enable_reranker: bool = Field(
        default=False,
        description=(
            "EXPERIMENTAL (#47), off by default. Opt-in cross-encoder reranking of "
            "assembled results. NOT implemented (scaffolding). Requires a documented "
            "eval improvement vs the hybrid baseline (#45) + maintainer approval "
            "before it may default on. See docs/advanced-indexes.md."
        ),
    )
    enable_graphrag_index: bool = Field(
        default=False,
        description=(
            "EXPERIMENTAL (#47), off by default. Opt-in GraphRAG-style graph index "
            "retrieval. NOT implemented (scaffolding). Requires a documented eval "
            "improvement vs the hybrid baseline (#45) + maintainer approval before "
            "it may default on. See docs/advanced-indexes.md."
        ),
    )
    enable_hierarchy_index: bool = Field(
        default=False,
        description=(
            "EXPERIMENTAL (#47), off by default. Opt-in hierarchical (parent/child) "
            "index retrieval. NOT implemented (scaffolding). Requires a documented "
            "eval improvement vs the hybrid baseline (#45) + maintainer approval "
            "before it may default on. See docs/advanced-indexes.md."
        ),
    )

    # Per-document diversification (#146) — ON BY DEFAULT since 2026-08-06.
    #
    # Unlike the #47 scaffolding above, this method IS implemented (it's a
    # deterministic round-robin over already-fetched candidates, not a new
    # model or index). It was gated behind the same eval-gate policy as the
    # #47 methods (no default-on without a documented eval improvement vs the
    # hybrid baseline + maintainer approval) because it changes ranking
    # order; both conditions are now met (recall@5 0.5->1.0 on the
    # multi_doc_crowding golden-corpus category, maintainer approval granted
    # 2026-08-06) so the default flipped. Set ENABLE_DIVERSIFICATION=false to
    # restore the pre-2026-08-06 (pre-#146-default-flip) behavior. See
    # docs/advanced-indexes.md and ADR 0004 (including its 2026-08-06
    # amendment).
    enable_diversification: bool = Field(
        default=True,
        description=(
            "On by default since 2026-08-06 (#146). Per-document result "
            "diversification: round-robins candidates across document_id before "
            "truncating to the page size, so one highly-relevant document can't "
            "crowd out every other result. Cleared the eval-gate policy "
            "(documented eval improvement vs the hybrid baseline + maintainer "
            "approval, see ADR 0004) before defaulting on. Set to false to "
            "restore the pre-#146-default-flip ranking behavior."
        ),
    )
    diversification_over_fetch_multiplier: int = Field(
        default=5,
        ge=1,
        description=(
            "When enable_diversification is on, fetch up to "
            "min(100, limit * this) candidates from Weaviate before "
            "diversifying and truncating back to limit, so there are enough "
            "distinct documents in the pool to diversify across. Ignored "
            "when enable_diversification is off. Must be >= 1 -- a value of "
            "0 makes min(100, limit * 0) == 0, so the max() against the "
            "base fetch_limit in _build_graphql never widens it, silently "
            "defeating diversification's over-fetch even while the flag "
            "reads as on."
        ),
    )

    # Vertical packs (inherent#390): mirrors inh-ingestion-svc's own setting
    # of the same name. A directory of mounted packs, one subdirectory per
    # pack, each with its own vertical.yaml at its root. Unset (None) by
    # default -- pack discovery is OFF and every workspace/search behaves
    # exactly as it did before this feature existed.
    vertical_packs_dir: str | None = Field(None, alias="VERTICAL_PACKS_DIR")

    # Operator-configured workspace -> pack binding for a hand-onboarded
    # pilot (inherent#390 follow-up): "ws_abc=support,ws_def=handbook". Empty
    # by default -- no bindings, every workspace unaffected. Parsed once at
    # startup (see parse_workspace_vertical_packs, below) into
    # `workspace_vertical_packs`; a malformed value fails the service to
    # start with a clear error rather than degrading quietly. Kept as a
    # plain `str` field (not `dict`) so pydantic-settings never tries to
    # JSON-decode the raw env value itself.
    workspace_vertical_packs_raw: str = Field("", alias="WORKSPACE_VERTICAL_PACKS")
    _workspace_vertical_packs: dict[str, str] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _parse_workspace_vertical_packs(self) -> "Settings":
        """Eagerly parse+validate at construction time (== service startup)
        so a malformed WORKSPACE_VERTICAL_PACKS raises here, not later when
        a search first looks up a workspace's bound pack."""
        self._workspace_vertical_packs = parse_workspace_vertical_packs(
            self.workspace_vertical_packs_raw
        )
        return self

    @property
    def workspace_vertical_packs(self) -> dict[str, str]:
        """The parsed {workspace_id: pack_name} mapping (see field above)."""
        return self._workspace_vertical_packs

    # Per-workspace hybrid alpha (inherent#391): "ws_a=0.3,ws_b=0.5" -- a
    # keyword-heavy workspace can favour BM25 without any per-request change.
    # Same config-based shape as WORKSPACE_VERTICAL_PACKS above (see
    # inh_contracts.workspace_hybrid_alpha's module docstring for why this,
    # not a vertical.yaml field, is the simplest fix). Empty by default --
    # every workspace keeps SearchService.search's global default (0.7)
    # exactly as before this setting existed. A request's own explicit
    # ``alpha`` always overrides this mapping.
    workspace_hybrid_alpha_raw: str = Field("", alias="WORKSPACE_HYBRID_ALPHA")
    _workspace_hybrid_alpha: dict[str, float] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _parse_workspace_hybrid_alpha(self) -> "Settings":
        """Eagerly parse+validate at construction time (== service startup)
        so a malformed WORKSPACE_HYBRID_ALPHA raises here, not later when a
        hybrid search first looks up a workspace's override."""
        self._workspace_hybrid_alpha = parse_workspace_hybrid_alpha(self.workspace_hybrid_alpha_raw)
        return self

    @property
    def workspace_hybrid_alpha(self) -> dict[str, float]:
        """The parsed {workspace_id: alpha} mapping (see field above)."""
        return self._workspace_hybrid_alpha

    # Usage-based ranking boost (inherent#394): "ws_a=0.1,ws_b=0.3" -- a chunk
    # whose content keeps reappearing in newer documents in the same
    # workspace (see inh-ingestion-svc's reuse_detection.py, itself opt-in
    # per workspace via WORKSPACE_REUSE_DETECTION) ranks somewhat higher for
    # the same query. Same config-based shape as WORKSPACE_HYBRID_ALPHA above
    # (see inh_contracts.workspace_reuse_boost's module docstring). Empty by
    # default -- every workspace's ranking stays byte-for-byte identical to
    # before this feature existed (SearchService._apply_reuse_boost is a
    # no-op multiply-by-1.0 for a workspace with no entry here). See
    # inh_contracts.reuse_boost for the bounded boost formula.
    workspace_reuse_boost_raw: str = Field("", alias="WORKSPACE_REUSE_BOOST")
    _workspace_reuse_boost: dict[str, float] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _parse_workspace_reuse_boost(self) -> "Settings":
        """Eagerly parse+validate at construction time (== service startup)
        so a malformed WORKSPACE_REUSE_BOOST raises here, not later when a
        search first looks up a workspace's boost weight."""
        self._workspace_reuse_boost = parse_workspace_reuse_boost(self.workspace_reuse_boost_raw)
        return self

    @property
    def workspace_reuse_boost(self) -> dict[str, float]:
        """The parsed {workspace_id: weight} mapping (see field above)."""
        return self._workspace_reuse_boost

    # Evals v1 — traffic-mined retrieval evals (design spec: evals-v1).
    # Capture is ON by default (opt-out model): every search is recorded to
    # eval_query_events by a fire-and-forget background task. Raw events are
    # purged after eval_retention_days; promoted eval_cases persist.
    eval_capture_enabled: bool = Field(
        default=True,
        alias="EVAL_CAPTURE_ENABLED",
        description="Record search query events for evals (opt-out).",
    )
    eval_retention_days: int = Field(
        default=30,
        alias="EVAL_RETENTION_DAYS",
        description="Days to keep raw eval_query_events rows before purge.",
    )
    eval_min_sample_size: int = Field(
        default=50,
        alias="EVAL_MIN_SAMPLE_SIZE",
        description="Labeled-case count under which the scorecard flags low confidence.",
    )
    eval_run_concurrency: int = Field(
        default=4,
        alias="EVAL_RUN_CONCURRENCY",
        description="Max concurrent replay searches during an eval run.",
    )
    eval_run_k: int = Field(
        default=5,
        alias="EVAL_RUN_K",
        description="Ranking-metric cutoff k for eval runs (recall@k, nDCG@k).",
    )
    eval_capture_disabled_workspaces: str = Field(
        default="",
        alias="EVAL_CAPTURE_DISABLED_WORKSPACES",
        description="Comma-separated workspace ids excluded from eval capture.",
    )

    def eval_capture_optout_set(self) -> set[str]:
        """Parse the opt-out CSV into a set (whitespace/empty entries dropped)."""
        return {w.strip() for w in self.eval_capture_disabled_workspaces.split(",") if w.strip()}

    # Health Checks (#203)
    # Two independent knobs, not one: the readiness probe already treats
    # Postgres and Weaviate as having different tolerances (see
    # api/v1/health.py's 100ms-vs-500ms "high latency" thresholds -- Weaviate
    # vector search is expected to be slower than a Postgres round-trip), so
    # a shared single timeout would force one dependency's probe to inherit
    # the other's budget. The previous single `health_check_timeout_seconds`
    # knob was declared but had ZERO call sites -- health.py read hardcoded
    # DATABASE_HEALTH_CHECK_TIMEOUT / WEAVIATE_HEALTH_CHECK_TIMEOUT constants
    # instead, so setting it silently did nothing (#203). Deleted rather than
    # kept alongside these two, to avoid leaving a second unread knob.
    database_health_check_timeout_seconds: float = Field(
        default=5.0,
        alias="DATABASE_HEALTH_CHECK_TIMEOUT_SECONDS",
        description="Timeout for the Postgres health-check query used by GET /health/ready",
    )
    weaviate_health_check_timeout_seconds: float = Field(
        default=5.0,
        alias="WEAVIATE_HEALTH_CHECK_TIMEOUT_SECONDS",
        description="Timeout for the Weaviate health-check call used by GET /health/ready",
    )

    # Audit Logging
    audit_log_enabled: bool = True
    audit_log_topic: str = "audit.log.write"

    # OAuth 2.1 resource-server support (#295) — RFC 9728 protected-resource
    # metadata + a `WWW-Authenticate: Bearer` challenge on `/mcp`, so a
    # spec-compliant MCP client (e.g. Claude Code) can discover the
    # authorization server and run a browser sign-in flow instead of
    # guessing. OFF by default and DELIBERATELY so (issue #295 comment,
    # 2026-08-18): a self-hosted stack must never advertise an authorization
    # server it does not run — a compliant client would attempt discovery
    # against it and fail instead of falling back to the API key that
    # actually works. With `oauth_enabled=False` (the default), `/mcp`'s 401
    # behavior and `/.well-known/oauth-protected-resource`'s absence are
    # byte-identical to the pre-#295 behavior; see
    # tests/unit/test_oauth_config_gate.py.
    oauth_enabled: bool = Field(
        default=False,
        alias="OAUTH_ENABLED",
        description=(
            "Enable OAuth 2.1 resource-server behavior on /mcp: RFC 9728 "
            "protected-resource metadata + WWW-Authenticate: Bearer "
            "challenges + Bearer token validation. Off by default -- a "
            "self-hosted deployment must opt in explicitly, since turning "
            "this on advertises oauth_authorization_server as a trusted "
            "issuer for this resource."
        ),
    )
    oauth_authorization_server: str | None = Field(
        default=None,
        alias="OAUTH_AUTHORIZATION_SERVER",
        description=(
            "Issuer URL of the OAuth 2.1 authorization server trusted to "
            "mint access tokens for this resource (e.g. a Clerk instance). "
            "Required when oauth_enabled=true; published verbatim in "
            "authorization_servers in the RFC 9728 metadata document and "
            "checked against every token's iss claim."
        ),
    )
    oauth_resource_identifier: str | None = Field(
        default=None,
        alias="OAUTH_RESOURCE_IDENTIFIER",
        description=(
            "This resource's own canonical identifier, e.g. "
            "https://api.inherent.sh/mcp. Required when oauth_enabled=true. "
            "Published verbatim as `resource` in the RFC 9728 metadata "
            "document and matched against every token's aud claim (RFC "
            "8707 Sec 2) -- a token whose aud does not contain this value "
            "is rejected, never merely warned about."
        ),
    )
    oauth_scopes_supported: list[str] = Field(
        default=["kb:read", "kb:search"],
        description=(
            "Minimal scope catalogue advertised in scopes_supported and in "
            "the WWW-Authenticate: Bearer challenge's scope parameter "
            "(scope-minimisation guidance in RFC 9728 -- some IdPs reject "
            "auth requests naming a full scope catalogue with "
            "invalid_scope). Write/delete access is granted via an "
            "insufficient_scope step-up on the specific tool that needs it, "
            "never by advertising it upfront -- surfaced as a JSON-RPC "
            "tools/call result (isError=True, structuredContent.error= "
            "'insufficient_scope', HTTP 200), not a transport-level 403: "
            "the MCP Streamable-HTTP transport always answers a parsed "
            "tools/call with HTTP 200; only connection-level rejection "
            "(missing/invalid/expired bearer, before the body is even "
            "parsed) can carry a real HTTP status. See "
            "src.services.auth.PERMISSION_SCOPE_MAP and "
            "src.mcp_server.http_transport._call_tool_oauth's docstring."
        ),
    )
    oauth_jwks_url: str | None = Field(
        default=None,
        alias="OAUTH_JWKS_URL",
        description=(
            "Override the JWKS endpoint used to verify token signatures. "
            "Defaults to '<oauth_authorization_server>/.well-known/"
            "jwks.json' (see effective_oauth_jwks_url) when unset."
        ),
    )
    oauth_jwks_cache_seconds: int = Field(
        default=300,
        ge=1,
        alias="OAUTH_JWKS_CACHE_SECONDS",
        description="How long a fetched JWKS key set is cached before being refetched.",
    )

    # OAuth caller -> Inherent user identity link (inherent#392 follow-up).
    # #295 shipped OAuth authentication with NO way to actually execute a
    # tool -- "identity resolution for bearer tokens... needs the identity
    # link the commercial platform owns, not this repo". That made an OAuth
    # caller (which is how claude.ai's custom connectors ALWAYS connect)
    # unable to do anything but list tools, unusable for #392's actual
    # point. These two settings add a minimal, generic, config-first link in
    # the engine -- the same shape as WORKSPACE_VERTICAL_PACKS (#390) for a
    # hand-onboarded pilot -- with a seam for the platform to take over
    # later with no engine change (see src.services.auth.resolve_oauth_user).
    # Both default empty/unset -- every OAuth caller resolves to no identity,
    # byte-for-byte the pre-#392-follow-up behaviour, until an operator
    # configures one of these.
    oauth_user_id_claim: str | None = Field(
        default=None,
        alias="OAUTH_USER_ID_CLAIM",
        description=(
            "Name of a claim on the verified access token that carries this "
            "resource's OWN Inherent user_id directly (e.g. "
            "'inherent_user_id'). Checked BEFORE OAUTH_SUBJECT_USERS. This "
            "is the seam for the platform's authorization server to mint "
            "tokens carrying the platform's own user id, needing no further "
            "change here -- unset by default (no such claim assumed)."
        ),
    )
    # Mongo lookup step of the identity link (prime#329): map the token's
    # `sub` to a user document in the SAME database the workspaces live in.
    # All three unset = step skipped (claim -> static map, as before).
    oauth_subject_lookup_collection: str | None = Field(
        default=None,
        alias="OAUTH_SUBJECT_LOOKUP_COLLECTION",
        description="Mongo collection holding the users (e.g. 'users').",
    )
    oauth_subject_lookup_field: str | None = Field(
        default=None,
        alias="OAUTH_SUBJECT_LOOKUP_FIELD",
        description=(
            "Field in that collection equal to the token's `sub` (e.g. "
            "'clerk_id'). Must be indexed by the collection's owner."
        ),
    )
    oauth_subject_lookup_id_field: str = Field(
        default="_id",
        alias="OAUTH_SUBJECT_LOOKUP_ID_FIELD",
        description="Field holding the Inherent user id (default '_id'; ObjectIds are stringified).",
    )
    oauth_subject_lookup_deleted_field: str = Field(
        default="deleted_at",
        alias="OAUTH_SUBJECT_LOOKUP_DELETED_FIELD",
        description=(
            "Soft-delete marker: a user whose document has a non-null value here "
            "never resolves. Empty string disables the check."
        ),
    )
    # Host-app (intg-svc) workspace provisioning. The engine cannot create
    # workspaces itself -- ownership and plan limits live in the host app --
    # so the `create_workspace` MCP tool calls POST {INTG_SVC_URL}/internal/
    # workspaces, authenticated with the shared service secret. Both unset =
    # the tool answers "not available on this deployment" (OSS default).
    intg_svc_url: str | None = Field(
        default=None,
        alias="INTG_SVC_URL",
        description="Base URL of the host app's integration service (e.g. http://inh-intg-svc:3001).",
    )
    engine_service_secret: SecretStr | None = Field(
        default=None,
        alias="ENGINE_SERVICE_SECRET",
        description=(
            "Shared secret sent as X-Service-Secret on engine -> host calls. "
            "SecretStr so it is masked in repr()/model_dump()/logs."
        ),
    )
    intg_svc_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        alias="INTG_SVC_TIMEOUT_SECONDS",
        description="Total timeout for one engine -> host call.",
    )
    oauth_subject_users_raw: str = Field("", alias="OAUTH_SUBJECT_USERS")
    _oauth_subject_users: dict[str, str] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _parse_oauth_subject_users(self) -> "Settings":
        """Eagerly parse+validate at construction time (== service startup)
        so a malformed OAUTH_SUBJECT_USERS raises here, not later when an
        OAuth call first tries to resolve its caller's identity."""
        self._oauth_subject_users = _parse_kv_mapping(
            self.oauth_subject_users_raw, setting_name="OAUTH_SUBJECT_USERS"
        )
        return self

    @model_validator(mode="after")
    def _validate_oauth_subject_lookup(self) -> "Settings":
        """Fail at startup on a half-configured or unsafe lookup, not on the
        first OAuth call."""
        collection = self.oauth_subject_lookup_collection
        field = self.oauth_subject_lookup_field
        if bool(collection) != bool(field):
            raise ValueError(
                "OAUTH_SUBJECT_LOOKUP_COLLECTION and OAUTH_SUBJECT_LOOKUP_FIELD "
                "must be set together"
            )
        names = {
            "OAUTH_SUBJECT_LOOKUP_COLLECTION": collection,
            "OAUTH_SUBJECT_LOOKUP_FIELD": field,
            "OAUTH_SUBJECT_LOOKUP_ID_FIELD": self.oauth_subject_lookup_id_field,
            "OAUTH_SUBJECT_LOOKUP_DELETED_FIELD": self.oauth_subject_lookup_deleted_field,
        }
        for setting_name, value in names.items():
            # None/"" = unset (for the deleted field: check disabled); only the
            # id field must always be a real name.
            if value is None or (value == "" and not setting_name.endswith("ID_FIELD")):
                continue
            if not _SIMPLE_IDENTIFIER.match(value):
                raise ValueError(
                    f"{setting_name} must be a simple identifier "
                    f"(letters, digits, underscore), got {value!r}"
                )
        return self

    @property
    def oauth_subject_lookup_enabled(self) -> bool:
        return bool(self.oauth_subject_lookup_collection and self.oauth_subject_lookup_field)

    @property
    def oauth_subject_users(self) -> dict[str, str]:
        """The parsed {token `sub` claim: Inherent user_id} mapping -- a
        static, operator-maintained fallback for a hand-onboarded OAuth
        pilot with no OAUTH_USER_ID_CLAIM minted yet (see field docstring
        above)."""
        return self._oauth_subject_users

    @property
    def effective_oauth_jwks_url(self) -> str | None:
        """Return the JWKS endpoint to verify OAuth tokens against.

        `oauth_jwks_url` wins when set (an operator whose AS publishes JWKS
        somewhere non-standard); otherwise derived from
        `oauth_authorization_server` using the convention Clerk (the AS for
        the hosted deployment, per issue #295's 2026-08-19 comment) and most
        OIDC providers use. Returns None when neither is configured, which
        callers must treat as "OAuth is not usable" rather than guessing --
        see src.services.auth.verify_oauth_token's fail-closed check.
        """
        if self.oauth_jwks_url:
            return self.oauth_jwks_url
        if self.oauth_authorization_server:
            return f"{self.oauth_authorization_server.rstrip('/')}/.well-known/jwks.json"
        return None

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def is_development(self) -> bool:
        return self.environment == "development"

    @property
    def cors_origins_list(self) -> list[str]:
        """Get CORS origins, allowing all in development if not explicitly set."""
        if self.is_development and self.cors_origins == [
            "https://app.inherent.sh",
            "https://inherent.sh",
            "https://dev-api.inherent.sh",
            "https://api.inherent.sh",
        ]:
            return ["*"]
        return self.cors_origins

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _parse_trusted_proxies(cls, value: object) -> object:
        """Accept comma-separated or JSON-list input; reject invalid IP/CIDR (#336)."""
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                value = json.loads(text)
            else:
                value = [part for part in text.split(",")]
        if isinstance(value, (list, tuple)):
            cleaned = [str(v).strip() for v in value if str(v).strip()]
            for entry in cleaned:
                # strict=False lets a host-bit CIDR like 10.0.0.1/24 through.
                ipaddress.ip_network(entry, strict=False)  # ValueError -> validation error
            return cleaned
        return value

    @property
    def cors_allow_credentials_effective(self) -> bool:
        """Never advertise credentials alongside a wildcard origin (#36).

        allow_origins=["*"] with allow_credentials=True lets any site make
        credentialed cross-origin calls (and is spec-invalid). When the origin
        list is a wildcard, force credentials off regardless of config.
        """
        if "*" in self.cors_origins_list:
            return False
        return self.cors_allow_credentials


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()  # type: ignore[call-arg]


settings = get_settings()
