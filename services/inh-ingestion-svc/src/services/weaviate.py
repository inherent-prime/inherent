"""Weaviate v4 service for vector storage and search with multi-tenancy support.

Multi-tenancy Design:
- Each Workspace becomes a Weaviate Collection (e.g., Workspace_6953c161551d)
- Each User becomes a Tenant within that collection (e.g., User_6952cca0ac4118d)
- This enables efficient per-user data isolation within workspace-level organization
"""

import asyncio
import hashlib
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import structlog
import weaviate

# Weaviate naming now lives in the shared contracts package (single source of
# truth, #12). Re-exported here so existing imports keep working:
#   from src.services.weaviate import get_workspace_collection_name
from inh_contracts.conversation import USER_TAG_INDEX_PREFIX
from inh_contracts.embedding.identity import (
    EmbeddingIdentityMismatchError,
    decode_identity,
    encode_identity,
    resolve_identity,
)
from inh_contracts.naming import (
    WORKSPACE_COLLECTION_PREFIX,
    get_user_tenant_name,
    get_workspace_collection_name,
)
from temporalio import activity
from weaviate.classes.config import Configure, DataType, Property, Tokenization
from weaviate.classes.init import Auth
from weaviate.classes.query import Filter, MetadataQuery, Sort
from weaviate.classes.tenants import Tenant, TenantActivityStatus
from weaviate.exceptions import WeaviateQueryError

from src.config.settings import Settings
from src.models.document import DocumentChunk

__all__ = [
    "WeaviateService",
    "DOCUMENT_CHUNKS_COLLECTION",
    "WORKSPACE_COLLECTION_PREFIX",
    "get_workspace_collection_name",
    "get_user_tenant_name",
]

logger = structlog.get_logger(__name__)

# Legacy collection name (kept for backward compatibility)
DOCUMENT_CHUNKS_COLLECTION = "DocumentChunk"

# Objects read or deleted per request when walking one document's chunks.
# Under Weaviate's default QUERY_MAXIMUM_RESULTS (10000). Smaller pages are
# slower for large documents: Weaviate sorts every remaining match per page.
_ID_PAGE_SIZE = 5000


def _heartbeat_embed_progress(completed_batches: int, total_batches: int) -> None:
    """Heartbeat with real embedding progress (#298).

    Passed as ``embed_texts_with_progress``'s ``on_batch_done`` callback in
    ``store_chunks_with_tenant`` below. Only takes effect inside a Temporal
    activity -- ``store_chunks_with_tenant`` is also called directly by
    ``processor.py`` and ``reindex_from_postgres.py`` outside any activity,
    where ``activity.heartbeat()`` raises "not in an activity". Progress is
    a genuine batch-completion count, not a timer, so the heartbeat_timeout
    set on the store_in_weaviate activity (see
    ``weaviate_store_budget.weaviate_store_heartbeat_timeout``) still
    detects a worker that has actually stopped making progress rather than
    one that is merely slow.
    """
    if activity.in_activity():
        activity.heartbeat(
            {"chunk_batches_done": completed_batches, "chunk_batches_total": total_batches}
        )


def _indexed_user_tags(tags: list[str] | None) -> list[str]:
    return [USER_TAG_INDEX_PREFIX + tag for tag in tags or []]


class WeaviateService:
    """Weaviate v4 service for vector storage and search with multi-tenancy."""

    def __init__(self, settings: Settings):
        """Initialize Weaviate service."""
        self.settings = settings
        self.client: weaviate.WeaviateClient | None = None
        self._collection_cache: set[str] = set()
        self._tenant_cache: dict[str, set[str]] = {}  # collection -> set of tenants

    def connect(self, *, prepare: bool = True) -> None:
        """Connect to Weaviate using v4 client.

        ``prepare=False`` only opens the connection: no unstamped-collection
        warning, and no creating or stamping of the legacy collection (#408).
        """
        try:
            # Parse URL to get host and port
            url = self.settings.weaviate_url

            # Remove protocol prefix
            if url.startswith("http://"):
                host = url[7:]
                use_https = False
            elif url.startswith("https://"):
                host = url[8:]
                use_https = True
            else:
                host = url
                use_https = False

            # Extract port if present
            if ":" in host:
                host_parts = host.split(":")
                hostname = host_parts[0]
                port = int(host_parts[1].split("/")[0])
            else:
                hostname = host.split("/")[0]
                port = 443 if use_https else 8080

            # Connect with or without API key
            if self.settings.weaviate_api_key:
                self.client = weaviate.connect_to_custom(
                    http_host=hostname,
                    http_port=port,
                    http_secure=use_https,
                    grpc_host=hostname,
                    grpc_port=self.settings.weaviate_grpc_port,
                    grpc_secure=use_https,
                    auth_credentials=Auth.api_key(self.settings.weaviate_api_key),
                )
            else:
                self.client = weaviate.connect_to_custom(
                    http_host=hostname,
                    http_port=port,
                    http_secure=use_https,
                    grpc_host=hostname,
                    grpc_port=self.settings.weaviate_grpc_port,
                    grpc_secure=use_https,
                )

            # Test connection
            if not self.client.is_ready():
                raise RuntimeError("Weaviate client is not ready")

            if prepare:
                # Before the legacy check: that one raises on an unstamped
                # collection, and the operator needs this message then too.
                self._warn_unstamped_collections()
                # Ensure legacy collection exists for backward compatibility
                self._ensure_legacy_collection_exists()

            logger.info("Connected to Weaviate", url=self.settings.weaviate_url)
        except Exception as e:
            logger.error("Failed to connect to Weaviate", error=str(e), exc_info=True)
            raise

    def list_chunk_collections(self) -> list[str]:
        """Every collection holding chunks: all workspaces plus the legacy one."""
        return sorted(self._chunk_collection_descriptions())

    def _chunk_collection_descriptions(self) -> dict[str, str | None]:
        """Chunk collection name -> description, from one schema request."""
        if not self.client:
            raise RuntimeError("Weaviate not connected")
        return {
            name: config.description
            for name, config in self.client.collections.list_all().items()
            if name == DOCUMENT_CHUNKS_COLLECTION or name.startswith(WORKSPACE_COLLECTION_PREFIX)
        }

    def _warn_unstamped_collections(self) -> None:
        """Log how many collections have no embedding identity (#408).

        Uploads into them fail until an operator adopts them. Best-effort: a
        failed check must not stop the service from connecting.
        """
        try:
            unstamped = sorted(
                name
                for name, description in self._chunk_collection_descriptions().items()
                if decode_identity(description) is None
            )
        except Exception as e:
            logger.warning("Could not check collections for an embedding identity", error=str(e))
            return
        if unstamped:
            logger.warning(
                "embedding_identity_unstamped_collections",
                count=len(unstamped),
                examples=unstamped[:5],
                action="uploads into non-empty ones fail; run "
                "`python -m src.services.embedding_adoption --all-workspaces` to check and adopt",
            )

    def _ensure_legacy_collection_exists(self) -> None:
        """Create the legacy DocumentChunk collection if it doesn't exist."""
        if not self.client:
            return

        try:
            if self.client.collections.exists(DOCUMENT_CHUNKS_COLLECTION):
                logger.debug("Legacy collection exists", collection=DOCUMENT_CHUNKS_COLLECTION)
                collection = self.client.collections.get(DOCUMENT_CHUNKS_COLLECTION)
                self._check_or_stamp_collection_identity(collection, DOCUMENT_CHUNKS_COLLECTION)
                return

            from src.services.embedder import get_active_embedding_identity

            current_identity = get_active_embedding_identity()
            self.client.collections.create(
                name=DOCUMENT_CHUNKS_COLLECTION,
                properties=self._get_chunk_properties(),
                vectorizer_config=Configure.Vectorizer.none(),
                # Stamp the active embedding identity at creation time (#311
                # item 4) so a mismatch is caught the moment a different
                # model/provider is later pointed at this same collection.
                description=encode_identity(current_identity),
            )
            logger.info("Created legacy collection", collection=DOCUMENT_CHUNKS_COLLECTION)
        except EmbeddingIdentityMismatchError:
            # Always a hard error (#311 item 4) -- never swallow into the
            # best-effort warning below, which exists for genuine
            # connectivity/schema failures only.
            raise
        except Exception as e:
            logger.warning("Failed to create legacy collection", error=str(e))

    def _collection_is_empty(self, collection: Any) -> bool:
        """Best-effort, CONSERVATIVE "does this collection hold any data" check.

        Used only to gate the legacy-adopt policy (#311 PR #314 review
        finding 3): adopting an unstamped collection is safe when there is
        nothing yet that could be wrong -- an empty collection cannot hold
        vectors written by a different model. Errs toward "NOT empty" (the
        conservative branch, which routes through the
        ``EMBEDDING_ADOPT_UNSTAMPED_COLLECTIONS`` opt-in instead of adopting
        silently) on anything this cannot definitively prove empty:

        - Non-multi-tenant collections (e.g. the legacy
          ``DOCUMENT_CHUNKS_COLLECTION``): a plain aggregate object count.
        - Multi-tenant collections (per-workspace, #12): Weaviate's aggregate
          endpoint needs a tenant to scope to, and checking "does ANY of
          potentially many tenants hold an object" is not one cheap call.
          The proxy used instead is "does at least one tenant exist" --
          every write requires a tenant to exist first, so zero tenants is a
          safe, EXACT "empty". Any tenant existing is conservatively treated
          as "not proven empty", even if that specific tenant holds nothing.
        - Anything that raises while checking (schema/tenant-list call
          failure) is treated as NOT proven empty -- fail closed, same
          direction as the two cases above.
        """
        try:
            config = collection.config.get()
            mt_config = config.multi_tenancy_config
            if mt_config is not None and mt_config.enabled:
                tenants = collection.tenants.get()
                return not tenants
            result = collection.aggregate.over_all(total_count=True)
            return (result.total_count or 0) == 0
        except Exception as exc:  # noqa: BLE001 -- best-effort, see docstring
            logger.warning("embedding_identity_emptiness_check_failed", error=str(exc))
            return False

    def _check_or_stamp_collection_identity(self, collection: Any, collection_name: str) -> None:
        """Assert (or adopt) a collection's persisted embedding identity (#311 item 4).

        The active provider's (model_id, dimension) is persisted as the
        collection's Weaviate ``description`` (see
        ``inh_contracts.embedding.identity`` for the encode/decode format and
        the full policy write-up). Outcomes:

        - No persisted identity, collection is EMPTY -> ADOPT silently: stamp
          the collection with the active identity now via ``config.update``.
          Nothing to be wrong about yet. This is what keeps a FRESH
          deployment working with zero manual migration.
        - No persisted identity, collection is NOT empty -> refuse by
          default (PR #314 review finding 3: adopting here would silently
          CERTIFY whatever model wrote the existing vectors as the current
          one, e.g. an operator upgrading and switching providers in the
          same deploy). Raises ``EmbeddingIdentityAdoptionRequiredError`` (a
          subclass of ``EmbeddingIdentityMismatchError`` -- see its
          docstring for why) UNLESS the operator opted in via
          ``EMBEDDING_ADOPT_UNSTAMPED_COLLECTIONS=true``, in which case it
          adopts anyway and logs loudly that it did.
        - Persisted identity matches -> return, nothing to do.
        - Persisted identity does NOT match -> raise
          ``EmbeddingIdentityMismatchError``. ALWAYS a hard error, never a
          warning -- callers must not swallow it (see the two call sites
          below, both of which are inside broad best-effort ``except``
          blocks that explicitly re-raise this one exception type -- the
          adoption-required error above is caught by the same guards, being
          a subclass).
        """
        from src.services.embedder import get_active_embedding_identity

        current = get_active_embedding_identity()
        persisted = decode_identity(collection.config.get().description)
        is_empty: bool | None = None
        allow_adopt = self.settings.embedding_adopt_unstamped_collections
        if persisted is None:
            is_empty = self._collection_is_empty(collection)
            if not is_empty and allow_adopt:
                logger.warning(
                    "embedding_identity_adopted_unstamped_nonempty_collection",
                    collection=collection_name,
                    model_id=current.model_id,
                    dimension=current.dimension,
                    reason="EMBEDDING_ADOPT_UNSTAMPED_COLLECTIONS=true operator opt-in -- "
                    "existing vectors were NOT verified to match the active provider",
                )
        resolved = resolve_identity(
            persisted=persisted,
            current=current,
            collection_name=collection_name,
            is_empty=is_empty,
            allow_adopt_unstamped=allow_adopt,
        )
        if persisted is None:
            collection.config.update(description=encode_identity(resolved))
            logger.info(
                "embedding_identity_stamped",
                collection=collection_name,
                model_id=resolved.model_id,
                dimension=resolved.dimension,
                was_empty=is_empty,
            )

    def _get_chunk_properties(self) -> list[Property]:
        """Get the standard properties for chunk collections.

        Identifier properties use FIELD tokenization (#223): the whole value is
        one token, so a filter on them is exact. Weaviate's default (WORD)
        splits "conv-ws-chat" into words, and a filter for it then also matches
        "conv-ws-chat-2". Tokenization cannot change on an existing property,
        so older collections keep WORD; code that filters on an identifier must
        still compare the full string (see ``_iter_document_objects``).
        """
        return [
            Property(name="document_id", data_type=DataType.TEXT, tokenization=Tokenization.FIELD),
            Property(name="workspace_id", data_type=DataType.TEXT, tokenization=Tokenization.FIELD),
            Property(name="user_id", data_type=DataType.TEXT, tokenization=Tokenization.FIELD),
            Property(name="content", data_type=DataType.TEXT),
            Property(name="chunk_index", data_type=DataType.INT),
            Property(name="start_char", data_type=DataType.INT),
            Property(name="end_char", data_type=DataType.INT),
            Property(name="original_filename", data_type=DataType.TEXT),
            Property(name="content_type", data_type=DataType.TEXT),
            Property(name="created_at", data_type=DataType.DATE),
            # Provenance (#41): auditable evidence trail for returned chunks.
            Property(name="content_hash", data_type=DataType.TEXT, tokenization=Tokenization.FIELD),
            Property(name="source_uri", data_type=DataType.TEXT),
            # Source link (inherent#391): the connector's link back to the
            # ORIGINAL file in its source system (e.g. a Drive webViewLink).
            # Distinct from source_uri above, which is THIS engine's own
            # stored copy. Already sanitized (http/https only) upstream.
            Property(name="source_url", data_type=DataType.TEXT),
            # Freshness (#42): when the chunk was (re)ingested, so returned
            # evidence can be aged/flagged stale by the public API.
            Property(name="ingested_at", data_type=DataType.DATE),
            # RAG-poisoning / prompt-injection risk signal (#44): a heuristic,
            # NON-BLOCKING tag so search can surface and audit can count
            # suspicious evidence. content_risk is the level ("none".."high");
            # content_risk_reasons holds the matched reason codes.
            Property(name="content_risk", data_type=DataType.TEXT),
            Property(name="content_risk_reasons", data_type=DataType.TEXT_ARRAY),
            # Format-aware chunking attribution (#129): which strategy
            # ("rows" | "sections" | "prose_header" | "sentences" |
            # "paragraphs" | "tokens") actually produced this chunk, so the
            # #34 eval suite can measure retrieval quality per strategy, not
            # just per file type. Same promote-from-chunk-metadata pattern
            # as content_risk above. `index_searchable=False` (#129 follow-up
            # item 11): this is a closed enum of internal strategy names, not
            # prose meant to be keyword-matched -- without this it silently
            # enters the BM25 index (Weaviate's TEXT default is
            # searchable=True) and a literal query for e.g. "tokens" would
            # start matching on internal metadata nobody selects today (#196
            # -- the field isn't even surfaced in search results yet).
            # `index_filterable` stays at its default (True): filtering
            # ("only rows-strategy chunks") is a legitimate, cheap use this
            # field should keep supporting once #196 wires it through.
            Property(name="chunking_strategy", data_type=DataType.TEXT, index_searchable=False),
            # Pack tags (inherent#390 item 4): "field=value" strings, e.g.
            # "section_type=pricing" -- lets the public API filter on ANY
            # pack schema field without a per-pack Weaviate schema change.
            # Empty list for every workspace with no bound pack (the vast
            # majority, unchanged) or a chunk the rules tagger left untagged.
            # `index_searchable=False`: these are exact-match filter tokens,
            # not prose meant to be keyword/BM25-matched (same reasoning as
            # chunking_strategy above).
            # FIELD (#223): "section_type=pricing" is one value, not three words.
            Property(
                name="tags",
                data_type=DataType.TEXT_ARRAY,
                index_searchable=False,
                tokenization=Tokenization.FIELD,
            ),
            # Section heading (inherent#390): the chunk's OWN heading line
            # ("1.1 Access control") from a pack's numbered_sections chunker,
            # so search results and pack MCP tools can show it. Persisted to
            # Postgres chunk metadata all along, but search reads Weaviate --
            # without this property no result could ever carry one. Display
            # only (the heading text is already inside `content`), hence not
            # BM25-indexed. Empty string for every chunk with no heading.
            Property(name="section_heading", data_type=DataType.TEXT, index_searchable=False),
            # Conversation turn attribution (#306): promoted from
            # chunk.metadata by store_chunks_with_tenant below, same
            # promote-from-metadata pattern as content_risk/chunking_strategy
            # above. Absent (never set) on an ordinary document chunk -- only
            # chunk_conversation's staged chunks carry these keys.
            Property(name="turn_index", data_type=DataType.INT),
            Property(
                name="turn_id",
                data_type=DataType.TEXT,
                index_searchable=False,
                tokenization=Tokenization.FIELD,
            ),
            Property(name="role", data_type=DataType.TEXT, index_searchable=False),
            Property(name="turn_ts", data_type=DataType.TEXT, index_searchable=False),
            Property(name="client", data_type=DataType.TEXT, index_searchable=False),
            # Tags the caller put on a turn (#449). FIELD: a filter must match
            # the whole tag, not the words in it.
            Property(
                name="user_tags",
                data_type=DataType.TEXT_ARRAY,
                index_searchable=False,
                tokenization=Tokenization.FIELD,
            ),
            # Usage-based ranking boost (inherent#394): how many times this
            # chunk's content has been detected as reused (near-duplicated)
            # in a NEWER document in this same workspace. Mirrors
            # document_chunks.reuse_count in Postgres (the source of truth
            # for the atomic increment, see database.py's
            # record_chunk_reuse) so the public API's ranking boost
            # (search.py) can read it without a DB join -- same
            # store-both-keep-consistent pattern as #390's `tags`. 0 for
            # every chunk until a later ingest's reuse-detection step
            # (reuse_detection.py, opt-in per workspace) says otherwise.
            Property(name="reuse_count", data_type=DataType.INT),
            Property(name="last_reused_at", data_type=DataType.DATE),
        ]

    def _reconcile_collection_properties(self, collection_name: str) -> bool:
        """Add any missing chunk properties to an EXISTING collection.

        Collections created before a property was introduced (e.g. the
        provenance/freshness/risk fields from #41/#42/#44) lack it. Because the
        public-API search GraphQL-selects those fields, a missing property makes
        the whole query fail with "Cannot query field ... on type ...". Weaviate
        supports adding properties to an existing class, so we reconcile the live
        schema against _get_chunk_properties() and add whatever is missing.
        Idempotent and best-effort (logged, never raises). Returns whether the
        collection now has every property.
        """
        if not self.client:
            return False
        try:
            collection = self.client.collections.get(collection_name)
            existing = {p.name for p in collection.config.get().properties}
            for prop in self._get_chunk_properties():
                if prop.name not in existing:
                    collection.config.add_property(prop)
                    logger.info(
                        "Added missing Weaviate property to existing collection",
                        collection=collection_name,
                        property_name=prop.name,
                    )
            return True
        except Exception as e:
            logger.warning(
                "Failed to reconcile collection properties; "
                "search selecting new fields may fail until fixed",
                collection=collection_name,
                error=str(e),
            )
            return False

    def disconnect(self) -> None:
        """Disconnect from Weaviate."""
        if self.client:
            try:
                self.client.close()
            except Exception as e:
                logger.warning("Error closing Weaviate client", error=str(e))
            self.client = None
        self._collection_cache.clear()
        self._tenant_cache.clear()
        logger.info("Disconnected from Weaviate")

    def is_connected(self) -> bool:
        """Check if connected to Weaviate."""
        return self.client is not None and self.client.is_ready()

    # =========================================================================
    # Multi-Tenancy Methods
    # =========================================================================

    async def ensure_workspace_collection(self, workspace_id: str) -> str:
        """Create a workspace-specific collection if it doesn't exist.

        Args:
            workspace_id: The workspace identifier

        Returns:
            The collection name that was created or already exists
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)

        # Check cache first
        if collection_name in self._collection_cache:
            return collection_name

        try:
            if self.client.collections.exists(collection_name):
                # Reconcile schema so collections created before newer chunk
                # properties (provenance/freshness/risk) gain them; otherwise a
                # search selecting those fields fails on the old schema.
                self._reconcile_collection_properties(collection_name)
                # #311 item 4: assert (or adopt, for a legacy pre-#311
                # collection) the persisted embedding identity BEFORE this
                # collection is cached as usable -- a mismatch here must
                # raise, never get cached over.
                collection = self.client.collections.get(collection_name)
                self._check_or_stamp_collection_identity(collection, collection_name)
                self._collection_cache.add(collection_name)
                logger.debug("Workspace collection exists", collection=collection_name)
                return collection_name

            from src.services.embedder import get_active_embedding_identity

            current_identity = get_active_embedding_identity()
            # Create collection with multi-tenancy enabled
            self.client.collections.create(
                name=collection_name,
                properties=self._get_chunk_properties(),
                vectorizer_config=Configure.Vectorizer.none(),
                # Enable multi-tenancy for user isolation
                multi_tenancy_config=Configure.multi_tenancy(
                    enabled=True,
                    auto_tenant_creation=False,  # We manage tenant creation explicitly
                    auto_tenant_activation=True,  # Auto-activate on access
                ),
                # Stamp the active embedding identity at creation time (#311
                # item 4) so a later mismatched provider/model is caught
                # instead of silently writing into the same vector space.
                description=encode_identity(current_identity),
            )

            self._collection_cache.add(collection_name)
            logger.info(
                "Created workspace collection with multi-tenancy",
                collection=collection_name,
                workspace_id=workspace_id,
            )
            return collection_name

        except EmbeddingIdentityMismatchError:
            # Always a hard error (#311 item 4) -- must not be caught by the
            # generic "already exists" race handling or the catch-all log+
            # raise below (which still re-raises, but this makes the intent
            # explicit and skips the "already exists" string-match entirely).
            raise
        except Exception as e:
            # Handle race condition - collection might have been created by another process
            if "already exists" in str(e).lower():
                self._collection_cache.add(collection_name)
                return collection_name
            logger.error(
                "Failed to create workspace collection",
                collection=collection_name,
                error=str(e),
                exc_info=True,
            )
            raise

    async def ensure_user_tenant(self, workspace_id: str, user_id: str) -> str:
        """Create or activate a user tenant within a workspace collection.

        Args:
            workspace_id: The workspace identifier
            user_id: The user identifier

        Returns:
            The tenant name
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)
        tenant_name = get_user_tenant_name(user_id)

        # Check cache first
        if collection_name in self._tenant_cache:
            if tenant_name in self._tenant_cache[collection_name]:
                return tenant_name

        try:
            collection = self.client.collections.get(collection_name)

            # Get existing tenants
            existing_tenants = collection.tenants.get()
            existing_tenant_names = (
                {t.name for t in existing_tenants.values()} if existing_tenants else set()
            )

            if tenant_name in existing_tenant_names:
                # Tenant exists, ensure it's active
                tenant_obj = existing_tenants.get(tenant_name)
                if tenant_obj and tenant_obj.activity_status != TenantActivityStatus.ACTIVE:
                    collection.tenants.update(
                        [Tenant(name=tenant_name, activity_status=TenantActivityStatus.ACTIVE)]
                    )
                    logger.info(
                        "Activated user tenant", tenant=tenant_name, collection=collection_name
                    )
            else:
                # Create new tenant
                collection.tenants.create(
                    [Tenant(name=tenant_name, activity_status=TenantActivityStatus.ACTIVE)]
                )
                logger.info(
                    "Created user tenant",
                    tenant=tenant_name,
                    collection=collection_name,
                    user_id=user_id,
                )

            # Update cache
            if collection_name not in self._tenant_cache:
                self._tenant_cache[collection_name] = set()
            self._tenant_cache[collection_name].add(tenant_name)

            return tenant_name

        except Exception as e:
            # Handle race condition
            if "already exists" in str(e).lower():
                if collection_name not in self._tenant_cache:
                    self._tenant_cache[collection_name] = set()
                self._tenant_cache[collection_name].add(tenant_name)
                return tenant_name
            logger.error(
                "Failed to ensure user tenant",
                tenant=tenant_name,
                collection=collection_name,
                error=str(e),
                exc_info=True,
            )
            raise

    async def deactivate_user_tenant(self, workspace_id: str, user_id: str) -> bool:
        """Deactivate a user tenant for cost optimization.

        Args:
            workspace_id: The workspace identifier
            user_id: The user identifier

        Returns:
            True if deactivated successfully
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)
        tenant_name = get_user_tenant_name(user_id)

        try:
            collection = self.client.collections.get(collection_name)
            collection.tenants.update(
                [Tenant(name=tenant_name, activity_status=TenantActivityStatus.INACTIVE)]
            )

            # Remove from cache
            if collection_name in self._tenant_cache:
                self._tenant_cache[collection_name].discard(tenant_name)

            logger.info(
                "Deactivated user tenant",
                tenant=tenant_name,
                collection=collection_name,
            )
            return True

        except Exception as e:
            logger.error(
                "Failed to deactivate user tenant",
                tenant=tenant_name,
                error=str(e),
            )
            return False

    async def delete_workspace_collection(self, workspace_id: str) -> bool:
        """Delete an entire workspace collection.

        Args:
            workspace_id: The workspace identifier

        Returns:
            True if deleted, False if Weaviate says there is no such collection.
            Any other outcome raises: a caller must never take "could not
            delete" for "nothing to delete" (#450).
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)

        try:
            if self.client.collections.exists(collection_name):
                self.client.collections.delete(collection_name)
                self._collection_cache.discard(collection_name)
                self._tenant_cache.pop(collection_name, None)
                logger.info(
                    "Deleted workspace collection",
                    collection=collection_name,
                    workspace_id=workspace_id,
                )
                return True
            return False

        except Exception as e:
            logger.error(
                "Failed to delete workspace collection",
                collection=collection_name,
                error=str(e),
            )
            raise

    def workspace_collection_object_count(self, workspace_id: str) -> int:
        """Residue count for the purge verification report (inherent#395).

        0 only when Weaviate says the collection does not exist. An existing
        collection counts at least 1, even when empty, because a finished
        purge removes the collection itself. Raises when Weaviate cannot
        answer, so an unknown count is never reported as "nothing left" (#450).

        Objects are counted per tenant, as Weaviate requires. It cannot count
        a deactivated tenant, so that one counts as 1.
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)
        if not self.client.collections.exists(collection_name):
            return 0

        collection = self.client.collections.get(collection_name)
        total = 0
        for name, tenant in collection.tenants.get().items():
            if tenant.activity_status == TenantActivityStatus.ACTIVE:
                result = collection.with_tenant(name).aggregate.over_all(total_count=True)
                total += int(result.total_count or 0)
            else:
                total += 1
        return max(total, 1)

    # =========================================================================
    # Multi-Tenant Storage Methods
    # =========================================================================

    @staticmethod
    def chunk_object_uuid(
        workspace_id: str, user_id: str, document_id: str, chunk_index: int
    ) -> uuid.UUID:
        """Deterministic Weaviate object UUID for one chunk.

        SAME formula as the public API's ``chunk_vector_uuid``
        (services/inh-public-api-svc/src/services/search.py) -- both MUST
        agree since they name the same object from two different services.
        Factored out here (inherent#394) so reuse detection can compute a
        chunk's own UUID (to look up its near-duplicates via `near_object`)
        without duplicating the f-string formula a second time in this file.
        """
        return uuid.uuid5(
            uuid.NAMESPACE_DNS, f"{workspace_id}:{user_id}:{document_id}:{chunk_index}"
        )

    @staticmethod
    def _iter_document_objects(
        collection: Any, document_id: str, return_properties: list[str] | None = None
    ) -> Iterator[list[Any]]:
        """Yield pages of the objects whose document_id is EXACTLY ``document_id``.

        In collections created before #223 the filter compares words, not the
        whole string, so Weaviate also returns other documents' objects. Those
        are dropped here. Pages follow the object id instead of an offset:
        Weaviate rejects offsets past QUERY_MAXIMUM_RESULTS, and callers may
        delete a page before asking for the next one.
        """
        by_document = Filter.by_property("document_id").equal(document_id)
        filters: Any = by_document
        while True:
            objects = collection.query.fetch_objects(
                filters=filters,
                limit=_ID_PAGE_SIZE,
                sort=Sort.by_id(),
                return_properties=return_properties,
            ).objects
            exact = [o for o in objects if o.properties.get("document_id") == document_id]
            if exact:
                yield exact
            if len(objects) < _ID_PAGE_SIZE:
                return
            filters = by_document & Filter.by_property("_id").greater_than(str(objects[-1].uuid))

    def _delete_document_objects(self, collection: Any, document_id: str) -> int:
        """Delete exactly one document's objects, by object id (#223).

        Raises when Weaviate does not confirm every delete, so a partial
        delete is never reported as success (same rule as the public API, #413).
        """
        deleted = 0
        for page in self._iter_document_objects(collection, document_id, ["document_id"]):
            by_id = Filter.by_id().contains_any([str(o.uuid) for o in page])
            remaining: int | None = None
            while True:
                result = collection.data.delete_many(where=by_id)
                pending = result.matches - result.successful
                deleted += result.successful
                if result.failed:
                    raise RuntimeError(
                        f"Weaviate failed to delete {result.failed} objects of "
                        f"document {document_id}"
                    )
                if pending <= 0:
                    break
                # Weaviate caps one batch delete; repeat while it makes progress.
                if not result.successful or (remaining is not None and pending >= remaining):
                    raise RuntimeError(f"Weaviate delete made no progress for {document_id}")
                remaining = pending
        return deleted

    async def find_similar_chunks(
        self,
        *,
        workspace_id: str,
        user_id: str,
        chunk_uuid: uuid.UUID,
        exclude_document_id: str,
        certainty_threshold: float,
        top_k: int,
    ) -> list[dict[str, Any]]:
        """Near-duplicate lookup for reuse detection (inherent#394).

        Uses Weaviate's ``near_object`` (search by an ALREADY-STORED object's
        vector) rather than re-embedding the chunk's text -- reuse detection
        runs right after that object was written, so its vector already
        exists server-side. ``certainty_threshold`` is passed straight to
        Weaviate so the similarity filter happens server-side too (never
        fetch-then-filter). ``limit=top_k`` bounds the cost: each chunk is
        compared against at most ``top_k`` neighbours, never the whole
        workspace.

        Scoped to THIS user's tenant within the workspace collection --
        Weaviate multi-tenancy (#12) isolates tenants, so a single query can
        only ever search within one. Cross-tenant (cross-user) reuse
        detection would need to iterate every tenant in the workspace and
        was judged out of proportion for this first cut; see #394's design
        notes. ``exclude_document_id`` keeps a chunk from ever matching
        itself or another chunk of the SAME document/version. It is compared
        here, on the full string: in collections created before #223 a
        server-side NotEqual also hides other documents whose id shares words
        with it. That filter is only the fallback for when this document's own
        chunks leave fewer than ``top_k`` others on a full first page, so in
        that one case an old collection can still miss a document with a
        similar id.

        Best-effort by contract of the caller (``reuse_detection.py``): this
        method itself lets a Weaviate error propagate so the caller's own
        try/except can log it -- it does not swallow anything here.
        """
        if not self.client:
            return []

        collection_name = get_workspace_collection_name(workspace_id)
        tenant_name = get_user_tenant_name(user_id)
        collection = self.client.collections.get(collection_name)
        tenant_collection = collection.with_tenant(tenant_name)

        def neighbours(limit: int, filters: Any = None) -> list[Any]:
            return list(
                tenant_collection.query.near_object(
                    near_object=chunk_uuid,
                    certainty=certainty_threshold,
                    limit=limit,
                    filters=filters,
                    return_metadata=MetadataQuery(certainty=True),
                    return_properties=["document_id", "chunk_index", "content"],
                ).objects
            )

        def is_foreign(obj: Any) -> bool:
            return bool(obj.properties.get("document_id") != exclude_document_id)

        page_size = top_k * 4
        nearest = neighbours(page_size)
        found = [o for o in nearest if is_foreign(o)]
        if len(found) < top_k and len(nearest) == page_size:
            seen = {o.uuid for o in found}
            # Everything on the first page is nearer than what it cut off, so
            # appending keeps the nearest-first order.
            found += [
                o
                for o in neighbours(
                    top_k, Filter.by_property("document_id").not_equal(exclude_document_id)
                )
                if o.uuid not in seen and is_foreign(o)
            ]

        candidates: list[dict[str, Any]] = []
        for obj in found[:top_k]:
            certainty = obj.metadata.certainty if obj.metadata is not None else None
            candidates.append(
                {
                    "uuid": obj.uuid,
                    "certainty": certainty,
                    "document_id": obj.properties.get("document_id"),
                    "chunk_index": obj.properties.get("chunk_index"),
                    "content": obj.properties.get("content"),
                }
            )
        return candidates

    async def set_chunk_reuse_count(
        self,
        *,
        workspace_id: str,
        user_id: str,
        chunk_uuid: uuid.UUID,
        reuse_count: int,
        last_reused_at: datetime,
    ) -> None:
        """Mirror a reuse-count increment onto the Weaviate object (inherent#394).

        Postgres (``document_chunks.reuse_count``) is the source of truth for
        the atomic increment (``DatabaseService.record_chunk_reuse``); this
        just PATCHes the already-computed value onto the mirrored Weaviate
        property (same store-both-keep-consistent pattern as #390's `tags`)
        so the public API's ranking boost can read it without a DB join.
        """
        if not self.client:
            return

        collection_name = get_workspace_collection_name(workspace_id)
        tenant_name = get_user_tenant_name(user_id)
        collection = self.client.collections.get(collection_name)
        tenant_collection = collection.with_tenant(tenant_name)

        tenant_collection.data.update(
            uuid=chunk_uuid,
            properties={"reuse_count": reuse_count, "last_reused_at": last_reused_at},
        )

    async def set_chunk_user_tags(
        self,
        *,
        workspace_id: str,
        user_id: str,
        document_id: str,
        chunk_indexes: list[int],
        tags: list[str],
    ) -> None:
        """Replace the user tags on stored chunks (#449); vectors stay as they are."""
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)
        # Not ensure_workspace_collection: it could recreate a purged workspace's
        # collection. An older collection only needs the property added.
        if collection_name not in self._collection_cache:
            self._reconcile_collection_properties(collection_name)
        tenant_name = await self.ensure_user_tenant(workspace_id, user_id)
        tenant_collection = self.client.collections.get(collection_name).with_tenant(tenant_name)
        for chunk_index in chunk_indexes:
            tenant_collection.data.update(
                uuid=self.chunk_object_uuid(workspace_id, user_id, document_id, chunk_index),
                properties={"user_tags": _indexed_user_tags(tags)},
            )

    async def store_chunks_with_tenant(
        self,
        chunks: list[DocumentChunk],
        document_id: str,
        workspace_id: str,
        user_id: str,
        original_filename: str,
        content_type: str,
        source_uri: str | None = None,
        source_url: str | None = None,
    ) -> int:
        """Store document chunks in a workspace collection with user tenant.

        Args:
            chunks: List of DocumentChunk objects
            document_id: ID of the source document
            workspace_id: Workspace ID (determines collection)
            user_id: User ID (determines tenant)
            original_filename: Original filename
            content_type: MIME type
            source_uri: Provenance (#41) — where the source bytes live
                (storage_path / storage_url). Optional/backward-compatible.
            source_url: Source link (inherent#391) — the connector's link
                back to the ORIGINAL file in its source system (e.g. a
                Drive webViewLink). Distinct from source_uri above.
                Optional/backward-compatible.

        Returns:
            Number of chunks stored

        append mode (#306): this method never deletes -- it only ever writes
        the ``chunks`` it is given. The caller (``store_in_weaviate``,
        activities/store.py) is what decides whether to delete existing
        objects for this document FIRST (full-replace, the default) or skip
        that delete entirely (``StoreDocumentInput.append=True``,
        ConversationMemoryWorkflow's flush) -- see that activity's own
        comment. ``chunks`` already carries GLOBAL, non-colliding
        ``chunk_index`` values in append mode (assigned once by
        ``chunk_conversation``, continuing from the document's current
        chunk_count), so this method needs no append-awareness of its own to
        stay correct either way.
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        # Ensure collection and tenant exist
        collection_name = await self.ensure_workspace_collection(workspace_id)
        tenant_name = await self.ensure_user_tenant(workspace_id, user_id)

        collection = self.client.collections.get(collection_name)
        stored_count = 0

        try:
            # Use tenant-scoped operations
            tenant_collection = collection.with_tenant(tenant_name)

            # Compute embeddings in batches (much faster than per-chunk). Each
            # batch's blocking TEI HTTP call is offloaded to a thread so it
            # never stalls the event loop (#19) -- but the batch *loop* itself
            # runs here, on this coroutine, so store_in_weaviate can heartbeat
            # with real per-batch progress instead of going dark for the whole
            # document's embed (#298: a 60k-chunk document could otherwise
            # never finish inside any activity budget short enough to also
            # catch a genuinely wedged worker fast).
            from src.services.embedder import embed_texts_with_progress

            chunk_texts = [c.content for c in chunks]
            vectors = await embed_texts_with_progress(
                chunk_texts, on_batch_done=_heartbeat_embed_progress
            )

            # Single ingest timestamp for this store call (#42): all chunks of a
            # document share one ingested_at so freshness is consistent per store.
            ingest_time = datetime.now(UTC)

            with tenant_collection.batch.dynamic() as batch:
                for chunk, vector in zip(chunks, vectors):
                    # RAG-poisoning risk signal (#44): promote from chunk.metadata
                    # (set by the store activity) onto Weaviate properties so the
                    # public API can surface it. Defaults keep benign chunks clean.
                    chunk_meta = chunk.metadata or {}
                    content_risk = chunk_meta.get("content_risk") or "none"
                    content_risk_reasons = list(chunk_meta.get("content_risk_reasons") or [])
                    # Format-aware chunking attribution (#129): same
                    # promote-from-metadata pattern as content_risk above.
                    # Empty string (not None) for a chunk staged before this
                    # field existed, so the property is always a real TEXT
                    # value Weaviate can filter/aggregate on.
                    chunking_strategy = chunk_meta.get("chunking_strategy") or ""

                    properties = {
                        "document_id": document_id,
                        "workspace_id": workspace_id,
                        "user_id": user_id,
                        "content": chunk.content,
                        "chunk_index": chunk.chunk_index,
                        "start_char": chunk.start_char,
                        "end_char": chunk.end_char,
                        "original_filename": original_filename,
                        "content_type": content_type,
                        "created_at": ingest_time,
                        # Provenance (#41): auditable evidence trail.
                        "content_hash": hashlib.sha256(chunk.content.encode("utf-8")).hexdigest(),
                        "source_uri": source_uri,
                        # Source link (inherent#391): distinct from source_uri
                        # above; None when the upload had no connector link.
                        "source_url": source_url,
                        # Freshness (#42): stamp ingest time so the public API can
                        # age returned evidence. Matches the PG document_chunks
                        # ingested_at; a refresh re-stores chunks with a new value.
                        "ingested_at": ingest_time,
                        # Risk signal (#44): additive, NON-BLOCKING.
                        "content_risk": content_risk,
                        "content_risk_reasons": content_risk_reasons,
                        "chunking_strategy": chunking_strategy,
                        # Pack tags (inherent#390 item 4): same promote-from-
                        # metadata pattern as content_risk above. Empty list
                        # (not omitted) so the property always reads as a
                        # real, filterable TEXT_ARRAY.
                        "tags": list(chunk_meta.get("tags_weaviate") or []),
                        # Section heading (inherent#390): promoted from the
                        # chunk metadata store.py already persists; "" (not
                        # omitted) when the chunker recorded none.
                        "section_heading": chunk_meta.get("section_heading") or "",
                        # Usage-based ranking boost (inherent#394): every
                        # (re)write of this chunk starts unreused. This is
                        # correct even on reprocessing -- the object was just
                        # deleted (non-append path, above) or is brand new
                        # (append path), so there is no PRIOR reuse_count on
                        # THIS object to preserve; a document that had been
                        # reused by others accumulates reuse_count again as
                        # later ingests re-detect it. `last_reused_at` is
                        # deliberately omitted (stays unset/null) rather than
                        # explicitly nulled -- reuse_detection.py is the only
                        # writer that ever sets it.
                        "reuse_count": 0,
                    }

                    # Conversation turn attribution (#306): promote from
                    # chunk.metadata, same pattern as content_risk above --
                    # ONLY set for a chunk that actually came from
                    # chunk_conversation (metadata carries "turn_id"). An
                    # ordinary document chunk never gets these properties set
                    # at all, so it reads as "not a conversation chunk"
                    # rather than a misleading turn_index=0/role="".
                    if chunk_meta.get("turn_id") is not None:
                        properties["turn_index"] = chunk_meta.get("turn_index")
                        properties["turn_id"] = chunk_meta.get("turn_id")
                        properties["role"] = chunk_meta.get("role")
                        properties["turn_ts"] = chunk_meta.get("turn_ts") or ""
                        properties["client"] = chunk_meta.get("client") or ""
                        properties["user_tags"] = _indexed_user_tags(chunk_meta.get("user_tags"))

                    # Generate deterministic UUID
                    chunk_uuid = self.chunk_object_uuid(
                        workspace_id, user_id, document_id, chunk.chunk_index
                    )

                    batch.add_object(
                        properties=properties,  # type: ignore[arg-type]
                        uuid=chunk_uuid,
                        vector=vector,
                    )

            # The v4 batch collects per-object errors in failed_objects instead
            # of raising, so a partial failure would otherwise be reported as a
            # full success -> Postgres/Weaviate divergence with no error (#8).
            # Raise so the store activity retries / dead-letters (see #2).
            failed = tenant_collection.batch.failed_objects
            if failed:
                first = getattr(failed[0], "message", failed[0])
                raise RuntimeError(
                    f"Weaviate batch store failed for {len(failed)}/{len(chunks)} "
                    f"chunks in document {document_id}: {first}"
                )
            stored_count = len(chunks)

            logger.info(
                "Stored chunks in Weaviate with multi-tenancy",
                document_id=document_id,
                workspace_id=workspace_id,
                user_id=user_id,
                collection=collection_name,
                tenant=tenant_name,
                chunk_count=stored_count,
            )
            return stored_count

        except Exception as e:
            logger.error(
                "Failed to store chunks with tenant",
                document_id=document_id,
                collection=collection_name,
                tenant=tenant_name,
                error=str(e),
                exc_info=True,
            )
            raise

    async def update_chunk(
        self,
        document_id: str,
        chunk_index: int,
        content: str,
        workspace_id: str,
        user_id: str,
    ) -> None:
        """Update a single chunk's content, hash, timestamp, AND embedding (#137).

        Uses the same deterministic UUID as store_chunks_with_tenant so we
        can update in place.

        Chunk vectors are supplied explicitly at store time -- this
        collection has no server-side vectorizer (Configure.Vectorizer.none()
        in _get_chunk_properties()/ensure_workspace_collection), so Weaviate
        never re-embeds on its own. A ``data.update`` that only sets the
        ``content`` property therefore leaves the OLD vector attached to the
        NEW text: semantic search keeps matching on stale content while
        get_document/list_chunks (which read PG) already show the edit. We
        re-embed here so the stored vector and the stored text never diverge.

        Also advances ``content_hash`` and ``ingested_at`` alongside
        ``content`` -- mirroring exactly what update_chunk_postgresql already
        does for the PG row (#9). Before this, an edit updated content here
        but left the OLD content_hash in place: the public API's
        content_hash contract (services/inh-public-api-svc/src/models/
        search.py) is "sha256 of the *returned* content", so a legitimately
        edited chunk would read back as tampered evidence, and a stale
        ingested_at could keep reporting is_stale=true right after a fresh
        edit.
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)
        tenant_name = get_user_tenant_name(user_id)

        chunk_uuid = uuid.uuid5(
            uuid.NAMESPACE_DNS,
            f"{workspace_id}:{user_id}:{document_id}:{chunk_index}",
        )

        # #311 item 4: fetch the collection and assert (or adopt) its
        # persisted embedding identity BEFORE re-embedding -- a mismatch
        # raises here, failing fast without wasting a network round-trip on
        # an embed call whose result could never be safely written anyway.
        # store_chunks_with_tenant already did this check via
        # ensure_workspace_collection when the document was first ingested;
        # re-checking here (cheaply short-circuited by _collection_cache) is
        # what protects a standalone edit reaching a fresh WeaviateService
        # instance that never called ensure_workspace_collection.
        collection = self.client.collections.get(collection_name)
        if collection_name not in self._collection_cache:
            self._check_or_stamp_collection_identity(collection, collection_name)
            self._collection_cache.add(collection_name)

        # Re-embed the new content. embed_text does blocking HTTP to the TEI
        # sidecar, so offload it to a thread -- same reasoning as the batch
        # embed in store_chunks_with_tenant (#19): otherwise this stalls the
        # event loop for the whole embedding round-trip.
        from src.services.embedder import embed_text

        vector = await asyncio.to_thread(embed_text, content)

        tenant_collection = collection.with_tenant(tenant_name)

        tenant_collection.data.update(
            uuid=chunk_uuid,
            properties={
                "content": content,
                # Same hash formula as the store path / update_chunk_postgresql
                # (#41/#9) -- keeps the evidence hash consistent with the new
                # content instead of flagging a legitimate edit as tampered.
                "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                # Freshness (#42): bump so a just-edited chunk isn't reported
                # stale using the pre-edit ingest time.
                "ingested_at": datetime.now(UTC),
            },
            vector=vector,
        )

        logger.info(
            "Updated chunk in Weaviate",
            document_id=document_id,
            chunk_index=chunk_index,
            collection=collection_name,
        )

    async def delete_document_chunks_with_tenant(
        self,
        document_id: str,
        workspace_id: str,
        user_id: str,
    ) -> int:
        """Delete all chunks for a document within a tenant.

        Args:
            document_id: ID of the document
            workspace_id: Workspace ID
            user_id: User ID

        Returns:
            Number of chunks deleted
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)
        tenant_name = get_user_tenant_name(user_id)

        try:
            collection = self.client.collections.get(collection_name)
            tenant_collection = collection.with_tenant(tenant_name)

            # Off the event loop: a large document takes seconds, and other
            # activities must keep heartbeating meanwhile.
            try:
                deleted_count = await asyncio.to_thread(
                    self._delete_document_objects, tenant_collection, document_id
                )
            except WeaviateQueryError as e:
                # The collection or tenant was never created, so nothing was
                # ever stored.
                missing = (
                    f"could not find class {collection_name} in schema",
                    f'tenant not found: "{tenant_name}"',
                )
                if not any(text in str(e) for text in missing):
                    raise
                deleted_count = 0
            logger.info(
                "Deleted chunks from tenant",
                document_id=document_id,
                collection=collection_name,
                tenant=tenant_name,
                deleted_count=deleted_count,
            )
            return deleted_count

        except Exception as e:
            logger.error(
                "Failed to delete chunks from tenant",
                document_id=document_id,
                error=str(e),
            )
            raise

    def count_document_chunks(self, workspace_id: str, document_id: str) -> int:
        """Count one document's vectors in every tenant of the workspace (#454).

        Not only the current owner's tenant: after a re-upload by another user,
        older vectors can still be in the previous one. Raises if any tenant
        cannot be counted.
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)
        if not self.client.collections.exists(collection_name):
            return 0
        collection = self.client.collections.get(collection_name)
        count = 0
        for tenant_name in collection.tenants.get():
            total = (
                collection.with_tenant(tenant_name)
                .aggregate.over_all(
                    filters=Filter.by_property("document_id").equal(document_id), total_count=True
                )
                .total_count
            )
            if total is None:
                raise RuntimeError(f"Weaviate returned no count for tenant {tenant_name}")
            count += int(total)
        return count

    async def delete_document_chunks_graceful(
        self,
        workspace_id: str,
        document_id: str,
        user_id: str,
    ) -> tuple[bool, int]:
        """Delete all chunks for a document from Weaviate, handling errors gracefully.

        Unlike delete_document_chunks_with_tenant(), this method never raises.
        It logs a warning if Weaviate is unavailable or the delete fails and
        returns a success flag so callers can report partial success.

        Args:
            workspace_id: Workspace ID (determines collection)
            document_id: ID of the document whose chunks should be removed
            user_id: User ID (determines tenant)

        Returns:
            Tuple of (success: bool, deleted_count: int)
        """
        try:
            if not self.client or not self.client.is_ready():
                logger.warning(
                    "Weaviate not available for chunk deletion",
                    document_id=document_id,
                    workspace_id=workspace_id,
                )
                return False, 0

            deleted = await self.delete_document_chunks_with_tenant(
                document_id=document_id,
                workspace_id=workspace_id,
                user_id=user_id,
            )
            return True, deleted

        except Exception as e:
            logger.warning(
                "Weaviate chunk deletion failed (non-fatal)",
                document_id=document_id,
                workspace_id=workspace_id,
                user_id=user_id,
                error=str(e),
            )
            return False, 0

    async def search_chunks_with_tenant(
        self,
        query: str,
        workspace_id: str,
        user_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search for chunks within a user's tenant in a workspace.

        Args:
            query: Search query
            workspace_id: Workspace ID
            user_id: User ID
            limit: Maximum results

        Returns:
            List of matching chunks with metadata
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)
        tenant_name = get_user_tenant_name(user_id)

        try:
            collection = self.client.collections.get(collection_name)
            tenant_collection = collection.with_tenant(tenant_name)

            # BM25 search within tenant
            results = tenant_collection.query.bm25(
                query=query,
                limit=limit,
                return_metadata=MetadataQuery(score=True),
            )

            chunks = []
            for obj in results.objects:
                chunk_data = {
                    "uuid": str(obj.uuid),
                    "score": obj.metadata.score if obj.metadata else None,
                    **obj.properties,
                }
                chunks.append(chunk_data)

            return chunks

        except Exception as e:
            logger.error(
                "Search failed in tenant",
                query=query,
                collection=collection_name,
                tenant=tenant_name,
                error=str(e),
            )
            raise

    async def get_all_chunks_for_document(
        self,
        document_id: str,
        workspace_id: str,
        user_id: str,
    ) -> list[dict[str, Any]]:
        """Get all chunks for a specific document.

        Args:
            document_id: Document ID
            workspace_id: Workspace ID
            user_id: User ID

        Returns:
            List of all chunks for the document
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)
        tenant_name = get_user_tenant_name(user_id)

        try:
            collection = self.client.collections.get(collection_name)
            tenant_collection = collection.with_tenant(tenant_name)

            chunks = [
                {"uuid": str(obj.uuid), **obj.properties}
                for page in self._iter_document_objects(tenant_collection, document_id)
                for obj in page
            ]

            # Sort by chunk_index
            chunks.sort(key=lambda x: int(x.get("chunk_index", 0)))  # type: ignore[arg-type]
            return chunks

        except Exception as e:
            logger.error(
                "Failed to get document chunks",
                document_id=document_id,
                error=str(e),
            )
            raise

    # =========================================================================
    # Legacy Methods (Backward Compatibility)
    # =========================================================================

    async def store_chunks(
        self,
        chunks: list[DocumentChunk],
        document_id: str,
        workspace_id: str,
        user_id: str,
        original_filename: str,
        content_type: str,
        source_uri: str | None = None,
        source_url: str | None = None,
    ) -> int:
        """Store document chunks - routes to multi-tenant storage.

        This method now uses multi-tenant storage by default.
        """
        return await self.store_chunks_with_tenant(
            chunks=chunks,
            document_id=document_id,
            workspace_id=workspace_id,
            user_id=user_id,
            original_filename=original_filename,
            content_type=content_type,
            source_uri=source_uri,
            source_url=source_url,
        )

    async def delete_document_chunks(self, document_id: str) -> int:
        """Delete all chunks for a document from legacy collection.

        Note: For multi-tenant deletion, use delete_document_chunks_with_tenant()
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection = self.client.collections.get(DOCUMENT_CHUNKS_COLLECTION)

        try:
            deleted_count = self._delete_document_objects(collection, document_id)
            logger.info(
                "Deleted chunks from legacy collection",
                document_id=document_id,
                deleted_count=deleted_count,
            )
            return deleted_count

        except Exception as e:
            logger.error(
                "Failed to delete chunks from legacy collection",
                document_id=document_id,
                error=str(e),
            )
            raise

    async def search_chunks(
        self,
        query: str,
        workspace_id: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search for chunks in the legacy (non-tenant-partitioned) collection.

        Note: For multi-tenant search, use search_chunks_with_tenant() --
        that method scopes to a Weaviate tenant natively and should be
        preferred for any new caller.

        Args:
            query: Search query.
            workspace_id: REQUIRED workspace scope (#212, follow-up to
                #175/#177). This is the tenant-BOUNDARY filter for this
                method -- the legacy collection has no other partitioning,
                so a falsy value here doesn't just narrow the search, it
                searches every workspace's chunks in one call. An earlier
                version guarded the ``Filter.by_property("workspace_id")``
                clause with a bare ``if workspace_id:``, which is falsy for
                ``""`` and would silently drop the filter instead of
                raising -- the exact fail-open shape #177 already fixed
                elsewhere in this service. It is now mandatory and a falsy
                value (``None`` or ``""``) RAISES rather than widening the
                search to every tenant. Unlike ``get_documents_by_tenant``
                or ``get_processing_stats``, there is no outer scope (a
                ``tenant_id`` column, an already-authorized session) this
                method's filter narrows *within* -- dropping it is a full
                cross-tenant leak, not a convenience default.
            limit: Maximum results.

        Returns:
            List of matching chunks with metadata, all scoped to
            workspace_id.

        Raises:
            ValueError: if ``workspace_id`` is falsy (``None``, ``""``, or
                whitespace-only).
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        if not workspace_id or not workspace_id.strip():
            raise ValueError(
                "search_chunks requires a non-blank workspace_id -- searching "
                "the legacy chunk collection across every workspace is not a "
                "supported operation of this method (#212)."
            )

        collection = self.client.collections.get(DOCUMENT_CHUNKS_COLLECTION)

        try:
            filters = Filter.by_property("workspace_id").equal(workspace_id)

            chunks: list[dict[str, Any]] = []
            offset = 0
            while True:
                objects = collection.query.bm25(
                    query=query,
                    limit=limit,
                    offset=offset,
                    filters=filters,
                    return_metadata=MetadataQuery(score=True),
                ).objects
                for obj in objects:
                    # The filter matches words, so "ws-1" also returns "ws-1-b".
                    # Never hand back another workspace's chunk (#223).
                    if obj.properties.get("workspace_id") != workspace_id:
                        continue
                    chunks.append(
                        {
                            "uuid": str(obj.uuid),
                            "score": obj.metadata.score if obj.metadata else None,
                            **obj.properties,
                        }
                    )
                if len(chunks) >= limit or len(objects) < limit:
                    return chunks[:limit]
                offset += limit

        except Exception as e:
            logger.error("Search failed", query=query, error=str(e))
            raise

    # =========================================================================
    # Utility Methods
    # =========================================================================

    def list_workspace_collections(self) -> list[str]:
        """List all workspace collections.

        Returns:
            List of workspace collection names
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        try:
            all_collections = self.client.collections.list_all()
            workspace_collections = [
                name
                for name in all_collections.keys()
                if name.startswith(WORKSPACE_COLLECTION_PREFIX)
            ]
            return workspace_collections

        except Exception as e:
            logger.error("Failed to list collections", error=str(e))
            return []

    async def get_tenant_stats(self, workspace_id: str) -> dict[str, Any]:
        """Get statistics for all tenants in a workspace collection.

        Args:
            workspace_id: Workspace ID

        Returns:
            Dictionary with tenant statistics
        """
        if not self.client:
            raise RuntimeError("Weaviate not connected")

        collection_name = get_workspace_collection_name(workspace_id)

        try:
            collection = self.client.collections.get(collection_name)
            tenants = collection.tenants.get()

            stats = {
                "collection": collection_name,
                "workspace_id": workspace_id,
                "tenant_count": len(tenants) if tenants else 0,
                "tenants": [],
            }

            if tenants:
                tenant_list: list[dict[str, str]] = []
                for tenant_name, tenant_obj in tenants.items():
                    tenant_list.append(
                        {
                            "name": tenant_name,
                            "status": (
                                tenant_obj.activity_status.name
                                if tenant_obj.activity_status
                                else "UNKNOWN"
                            ),
                        }
                    )
                stats["tenants"] = tenant_list  # type: ignore[assignment]

            return stats

        except Exception as e:
            logger.error(
                "Failed to get tenant stats",
                collection=collection_name,
                error=str(e),
            )
            return {"error": str(e)}
