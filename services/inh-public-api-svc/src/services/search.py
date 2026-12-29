"""Search service for semantic search operations."""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from inh_contracts.conversation import USER_TAG_INDEX_PREFIX, is_conversation
from inh_contracts.embedding.identity import decode_identity, resolve_identity
from inh_contracts.naming import (
    WORKSPACE_COLLECTION_PREFIX,
    get_user_tenant_name,
    get_workspace_collection_name,
)
from inh_contracts.reuse_boost import apply_reuse_boost
from inh_contracts.source_url import sanitize_source_url

from src.config import settings
from src.models.citation import Citation
from src.models.search import ScoreSource, SearchRequest, SearchResponse, SearchResult
from src.services.database import DatabaseService, get_database
from src.services.workspace_pack import resolve_workspace_pack
from src.utils import get_logger

logger = get_logger(__name__)


# Global default hybrid fusion weight (inherent#391): unchanged from the
# field's old fixed default of 0.7, used whenever a request omits alpha AND
# its workspace has no WORKSPACE_HYBRID_ALPHA override configured. Keeping
# this the same value that used to live directly on the field means a
# deployment with no override configured is byte-for-byte unaffected.
DEFAULT_HYBRID_ALPHA = 0.7

# Objects read or deleted per request when walking one document's vectors.
# Under Weaviate's default QUERY_MAXIMUM_RESULTS (10000). Smaller pages are
# slower for large documents: Weaviate sorts every remaining match per page.
_ID_PAGE_SIZE = 5000

# Most rows one filtered search reads while skipping rows that match the
# filter only by word (#223), so it stays bounded.
_MAX_FILTER_ROWS = 2000


class TagFilterError(ValueError):
    """`request.filters` is invalid for this workspace (inherent#390 item 5).

    Raised for: filters given on a workspace with no vertical pack bound, or
    a filter field name that isn't in the bound pack's tag schema. The API
    layer maps this to HTTP 400 with the message as-is (it never leaks
    anything beyond the pack's own public field names).
    """


def _require_safe_name(name: str, kind: str) -> None:
    """Reject a collection/tenant name that isn't safe to interpolate into GraphQL.

    An explicit raise (not ``assert``) so the guard survives ``python -O`` (#33).
    Names are ``<Prefix>_<base32>`` — alphanumerics plus the prefix underscore.
    """
    if not name.replace("_", "").isalnum():
        raise ValueError(f"Unsafe {kind} name: {name}")


# Re-exported for backward compatibility (the WORKSPACE_COLLECTION_PREFIX
# constant and the naming helpers now live in the shared contracts package).
__all__ = [
    "WORKSPACE_COLLECTION_PREFIX",
    "SearchService",
    "get_search_service",
    "close_search_service",
    "build_search_request",
    "merge_page",
]


# The full set of fields a caller may supply to construct a SearchRequest.
# Anything outside this set is ignored so transport-only keys (e.g. the MCP
# ``api_key`` / ``workspace_id`` arguments) don't leak into the model.
_SEARCH_REQUEST_FIELDS: tuple[str, ...] = (
    "query",
    "limit",
    "min_score",
    "document_ids",
    "include_context",
    "context_window",
    "search_mode",
    "alpha",
    # Vertical pack tag filters (inherent#392): search_documents/search_memory
    # now accept the SAME `filters` shape REST's SearchRequest already had
    # since #390 -- {field: value} or {field: [values]} -- instead of
    # silently dropping it. See server.py's _run_search for the friendly
    # TagFilterError -> "Error: ..." mapping (never a raw 500/traceback).
    "filters",
    "user_tags",
)


def build_search_request(params: dict[str, Any]) -> SearchRequest:
    """Construct a :class:`SearchRequest` from a flat dict of parameters.

    Single source of truth (no drift): BOTH the REST search route and the MCP
    ``search_documents`` / ``search_memory`` tools build their ``SearchRequest``
    through this helper, so the two surfaces always accept the same parameters
    with the same validation and defaults.

    Only the known search fields are read from ``params``; any extra keys (such
    as the MCP transport keys ``api_key`` and ``workspace_id``) are ignored.
    Keys whose value is ``None`` are dropped so the model's own defaults apply.
    Validation (ranges, required ``query``) is delegated to the Pydantic model.
    """
    kwargs = {
        field: params[field]
        for field in _SEARCH_REQUEST_FIELDS
        if field in params and params[field] is not None
    }
    return SearchRequest(**kwargs)


def _get_workspace_collection_name(workspace_id: str) -> str:
    """Return the Weaviate collection name for a workspace.

    Thin wrapper over the shared contracts helper (single source of truth, #12),
    kept under its existing private name so callers and golden tests still work.
    """
    return get_workspace_collection_name(workspace_id)


def _get_user_tenant_name(user_id: str) -> str:
    """Return the Weaviate tenant name for a user.

    Thin wrapper over the shared contracts helper (single source of truth, #12),
    kept under its existing private name so callers and golden tests still work.
    """
    return get_user_tenant_name(user_id)


def chunk_vector_uuid(workspace_id: str, user_id: str, document_id: str, chunk_index: int) -> str:
    """Deterministic Weaviate object UUID for one chunk (matches ingestion)."""
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_DNS,
            f"{workspace_id}:{user_id}:{document_id}:{chunk_index}",
        )
    )


def merge_page(items: list[tuple[str, SearchResult]], limit: int) -> list[tuple[str, SearchResult]]:
    """Merge results of several workspaces into one ranked page (REST and MCP).

    Ties break on chunk and document id so identical requests rank identically
    (#13, #28). Which results make the page is decided on relevance alone, so the
    stale down-weight (#161) can reorder the page but never push a result out.
    It is computed again here because it depends on the lowest score of the page
    that is returned, not of each workspace's own page.
    Items are ``(workspace_id, result)``.
    """

    def _key(result: SearchResult, score: float) -> tuple[float, str, str]:
        return (-score, result.chunk_id, result.document_id)

    page = sorted(items, key=lambda item: _key(item[1], item[1].relevance_score))[:limit]
    weighted = _weigh_stale([result for _, result in page], settings.stale_result_weight)
    merged = [(workspace_id, result) for (workspace_id, _), result in zip(page, weighted)]
    return sorted(merged, key=lambda item: _key(item[1], item[1].score))


def _weigh_stale(results: list[SearchResult], weight: float) -> list[SearchResult]:
    """Shrink each stale result's lead over the lowest score in ``results`` (#161).

    ``score = lowest + weight * (score - lowest)`` for stale results; order is
    kept. Measured from the lowest score instead of from zero because semantic
    scores all sit in a narrow high band: multiplying the raw score pushes a
    stale result that is the only right answer below unrelated ones.

    Always starts from the unweighted score, so weighing twice is safe.
    """
    if weight >= 1.0 or not any(r.is_stale for r in results):
        return results
    lowest = min(r.relevance_score for r in results)

    def _weighted(r: SearchResult) -> SearchResult:
        if not r.is_stale:
            return r
        unweighted = r.relevance_score
        score = round(lowest + weight * (unweighted - lowest), 4)
        citation = r.citation and r.citation.model_copy(update={"score": score})
        return r.model_copy(
            update={"score": score, "unweighted_score": unweighted, "citation": citation}
        )

    return [_weighted(r) for r in results]


class _NoUserTagsPropertyError(Exception):
    """The collection was created before user_tags existed (#449)."""


class SearchService:
    """Service for semantic search operations.

    Scoring semantics (#45)
    -----------------------
    Each search mode derives its relevance ``score`` from a different Weaviate
    signal. The score is always normalised so results are comparable within a
    single response (and, for multi-workspace search, across workspaces):

    - ``keyword`` mode → **BM25**. Weaviate returns ``_additional.score`` as a
      ts_rank-style float (>= 0, unbounded; higher is more relevant).
      ``score_source = "bm25"`` and the raw value is echoed in ``bm25_score``.

    - ``semantic`` mode → **vector similarity**. ``nearVector`` does not populate
      ``_additional.score``; instead it returns ``certainty`` (cosine similarity
      normalised to ``[0, 1]``, higher is better) and/or ``distance`` (cosine
      distance in ``[0, 2]``, lower is better). We prefer ``certainty`` when
      present; otherwise we convert distance with::

          similarity = max(0.0, 1.0 - (distance / 2.0))

      which maps distance 0 → 1.0 (identical) and distance 2 → 0.0 (opposite).
      ``score_source = "vector"`` and the value is echoed in ``vector_similarity``.

    - ``hybrid`` mode → **Weaviate hybrid fusion**. Weaviate fuses BM25 and
      vector results using ``alpha`` (1.0 = pure vector, 0.0 = pure keyword) and
      returns the fused score in ``_additional.score``. ``score_source =
      "hybrid"`` and the fusion ``alpha`` is echoed back on each result. When a
      raw ``certainty``/``distance`` is also present we surface it in
      ``vector_similarity`` for transparency.

    Fallback priority for the ranking score (per result): ``score`` (BM25/hybrid)
    → ``certainty`` → distance→similarity → ``0.0``.

    Permission scoping (#45)
    ------------------------
    ``search()`` is always tenant-scoped: every Weaviate query carries the
    caller's ``tenant`` (derived from ``user_id``) and targets a single
    workspace collection, so a single-workspace search cannot read another
    user's data. Multi-workspace search (the API layer) only fans out over the
    workspace IDs returned by ``get_user_workspace_ids`` — the caller's
    authorised set — so merged results can never cross authorization. These
    invariants are enforced upstream; no redundant per-result filter is added.
    """

    def __init__(
        self,
        database: DatabaseService,
        weaviate_url: str,
        weaviate_api_key: str | None = None,
    ):
        self.database = database
        self.weaviate_url = weaviate_url.rstrip("/")
        self._api_key = weaviate_api_key
        self._client: httpx.AsyncClient | None = None
        # #311 item 4: collections whose embedding identity has already been
        # asserted this process lifetime -- mirrors WeaviateService's
        # _collection_cache on the ingestion side. The identity cannot change
        # mid-process (a provider swap needs a restart), so re-checking on
        # every query would only add a schema round-trip with no extra safety.
        self._identity_checked: set[str] = set()

    async def _get_client(self) -> httpx.AsyncClient:
        """Get HTTP client for Weaviate."""
        if self._client is None:
            # Authenticate when Weaviate API-key auth is enabled (#3 follow-up);
            # Weaviate accepts the key as a Bearer token.
            headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else None
            self._client = httpx.AsyncClient(
                base_url=self.weaviate_url,
                timeout=30.0,
                headers=headers,
            )
        return self._client

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client is not None:
            try:
                await self._client.aclose()
            except RuntimeError as e:
                # In FastAPI lifespan shutdown (especially under test runners),
                # the event loop may already be closing, and httpx/anyio can
                # raise "Event loop is closed". We treat that as non-fatal.
                if "Event loop is closed" in str(e):
                    logger.warning(
                        "Ignoring event-loop-closed error during search client shutdown",
                        error=str(e),
                    )
                else:
                    raise
            finally:
                self._client = None

    async def is_connected(self, timeout: float) -> bool:
        """Check if Weaviate is reachable.

        Args:
            timeout: Per-request timeout (seconds) for the readiness call.
                REQUIRED, not defaulted -- this used to hardcode its own 5.0s
                fallback, a third copy of the health-check timeout alongside
                the two `constants.py` used to carry (#203). A default here
                would silently reintroduce exactly that: any future caller
                that omits the kwarg gets a hardcoded value instead of an
                error, so an operator's configured
                ``WEAVIATE_HEALTH_CHECK_TIMEOUT_SECONDS`` would again not
                reach this call. The one real caller
                (``api/v1/health.py::_check_weaviate``) always passes
                ``settings.weaviate_health_check_timeout_seconds`` explicitly.
        """
        try:
            client = await self._get_client()
            response = await client.get("/v1/.well-known/ready", timeout=timeout)
            return response.status_code == 200
        except Exception:
            return False

    async def delete_document_vectors(
        self, workspace_id: str, user_id: str, document_id: str
    ) -> int:
        """Delete a document's objects from its workspace collection (#87).

        Finds the document's object ids in the uploader's tenant, then deletes
        by id, so another document with a similar id is never touched (#223).
        ``user_id`` must be the STORED document's uploader (vectors live in
        that user's tenant), not necessarily the caller.

        Returns the number of objects deleted. A collection or tenant that was
        never created (nothing ingested) counts as already clean (0).
        Any other Weaviate failure raises so the caller aborts BEFORE deleting
        the database row — orphaned vectors must not survive a "deleted"
        document.
        """
        deleted = 0
        async for object_ids in self.iter_document_object_ids(workspace_id, user_id, document_id):
            deleted += await self._delete_objects(workspace_id, user_id, document_id, object_ids)

        logger.info(
            "Deleted document vectors from Weaviate",
            document_id=document_id,
            workspace_id=workspace_id,
            deleted=deleted,
        )
        return deleted

    async def iter_document_object_ids(
        self, workspace_id: str, user_id: str, document_id: str
    ) -> AsyncIterator[list[str]]:
        """Yield pages of object ids whose document_id is EXACTLY ``document_id``.

        In collections created before #223 the ``where`` filter compares words,
        not the whole string ("conv-ws-chat" also matches "conv-ws-chat-2"), so
        the full id is compared here. Pages follow the object id instead of an
        offset: Weaviate rejects offsets past QUERY_MAXIMUM_RESULTS, and the
        caller may delete a page before asking for the next one.

        A missing collection or tenant yields nothing (nothing was ever stored
        there); any other failure raises.
        """
        collection_name = _get_workspace_collection_name(workspace_id)
        tenant_name = _get_user_tenant_name(user_id)
        _require_safe_name(collection_name, "collection")
        _require_safe_name(tenant_name, "tenant")

        client = await self._get_client()
        by_document = self._format_where(["document_id"], "Equal", document_id)
        where = by_document
        while True:
            query = f"""
            {{
                Get {{
                    {collection_name}(
                        tenant: "{tenant_name}"
                        where: {where}
                        sort: [{{ path: ["_id"], order: asc }}]
                        limit: {_ID_PAGE_SIZE}
                    ) {{
                        document_id
                        _additional {{ id }}
                    }}
                }}
            }}
            """
            response = await client.post("/v1/graphql", json={"query": query})
            # A Weaviate with no collections at all answers 422, not an error row.
            if response.status_code == 422 and "no graphql provider present" in response.text:
                return
            if response.status_code != 200:
                raise RuntimeError(
                    f"Weaviate lookup failed ({response.status_code}): {response.text[:500]}"
                )
            data = response.json()
            if data.get("errors"):
                message = data["errors"][0].get("message", "unknown")
                if (
                    self._is_missing_collection(message, collection_name)
                    or f'tenant not found: "{tenant_name}"' in message
                ):
                    return
                raise RuntimeError(f"Weaviate lookup failed for {document_id}: {message}")

            rows = ((data.get("data") or {}).get("Get") or {}).get(collection_name)
            if not isinstance(rows, list):
                # Never read an unexpected answer as "no vectors".
                raise RuntimeError(f"Unconfirmed Weaviate lookup for document {document_id}")
            exact = [r["_additional"]["id"] for r in rows if r.get("document_id") == document_id]
            if exact:
                yield exact
            if len(rows) < _ID_PAGE_SIZE:
                return
            after = self._format_where(["_id"], "GreaterThan", rows[-1]["_additional"]["id"])
            where = f"{{ operator: And, operands: [{by_document}, {after}] }}"

    async def _delete_objects(
        self, workspace_id: str, user_id: str, document_id: str, object_ids: list[str]
    ) -> int:
        """Batch-delete objects by id; raise unless Weaviate confirms all of them."""
        collection_name = _get_workspace_collection_name(workspace_id)
        client = await self._get_client()
        deleted = 0
        remaining = None
        while True:
            response = await client.request(
                "DELETE",
                "/v1/batch/objects",
                params={"tenant": _get_user_tenant_name(user_id)},
                json={
                    "match": {
                        "class": collection_name,
                        "where": {
                            "path": ["_id"],
                            "operator": "ContainsAny",
                            "valueTextArray": object_ids,
                        },
                    },
                    "output": "minimal",
                },
            )
            if response.status_code != 200:
                raise RuntimeError(
                    f"Weaviate batch delete failed ({response.status_code}): {response.text[:500]}"
                )

            # Weaviate can report zero failures even when its batch limit left matches (#413).
            results = response.json().get("results") or {}
            matches = results.get("matches")
            successful = results.get("successful")
            failed = results.get("failed")
            if (
                any(type(n) is not int or n < 0 for n in (matches, successful, failed))
                or failed
                or successful > matches
            ):
                raise RuntimeError(f"Unconfirmed Weaviate batch delete for document {document_id}")

            deleted += successful
            pending = matches - successful
            if not pending:
                return deleted
            if not successful or (remaining is not None and pending >= remaining):
                raise RuntimeError(f"Weaviate delete made no progress for document {document_id}")
            remaining = pending

    async def upsert_chunk_vector(
        self,
        *,
        workspace_id: str,
        user_id: str,
        document_id: str,
        chunk_index: int,
        content: str,
        content_hash: str,
        original_filename: str | None = None,
        content_type: str | None = None,
        source_uri: str | None = None,
        create: bool = False,
    ) -> None:
        """Embed ``content`` and write one chunk object to Weaviate (#133).

        Uses the same deterministic UUID as ingestion. Collections have no
        server-side vectorizer — the vector MUST be supplied or search stays
        stale after an edit. ``create=True`` POSTs a new object (append);
        ``create=False`` PATCHes properties + vector (update).
        """
        from src.services.content_risk import compute_content_risk
        from src.services.embedder import embed_passage

        collection_name = _get_workspace_collection_name(workspace_id)
        tenant_name = _get_user_tenant_name(user_id)
        _require_safe_name(collection_name, "collection")
        _require_safe_name(tenant_name, "tenant")
        object_id = chunk_vector_uuid(workspace_id, user_id, document_id, chunk_index)

        # Blocking TEI HTTP — offload so the event loop stays responsive (#19).
        # embed_passage (not embed_query): truncate=True + no query LRU cache.
        vector = list(await asyncio.to_thread(embed_passage, content))
        ingested_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        risk_level, risk_reasons = compute_content_risk(content)

        client = await self._get_client()
        if create:
            # Omit start_char/end_char: an appended chunk has no source span.
            # Writing 0,0 looks like a real highlight at the start of the file.
            properties = {
                "document_id": document_id,
                "workspace_id": workspace_id,
                "user_id": user_id,
                "content": content,
                "chunk_index": chunk_index,
                "original_filename": original_filename or "",
                "content_type": content_type or "",
                "created_at": ingested_at,
                "content_hash": content_hash,
                "source_uri": source_uri,
                "ingested_at": ingested_at,
                "content_risk": risk_level,
                "content_risk_reasons": risk_reasons,
                "chunking_strategy": "manual_append",
            }
            response = await client.request(
                "POST",
                "/v1/objects",
                json={
                    "class": collection_name,
                    "id": object_id,
                    "properties": properties,
                    "vector": vector,
                    "tenant": tenant_name,
                },
            )
        else:
            # Weaviate 1.27's merge-object PATCH does NOT accept `tenant` as a
            # query param the way GET/DELETE do -- a multi-tenant class 422s
            # with "request was without tenant" (reproduced live against
            # Compose; see PR #248 review). `tenant` has to travel in the
            # JSON body instead, alongside properties/vector.
            response = await client.request(
                "PATCH",
                f"/v1/objects/{collection_name}/{object_id}",
                json={
                    "properties": {
                        "content": content,
                        "content_hash": content_hash,
                        "ingested_at": ingested_at,
                        "content_risk": risk_level,
                        "content_risk_reasons": risk_reasons,
                    },
                    "vector": vector,
                    "tenant": tenant_name,
                },
            )

        if response.status_code not in (200, 201, 204):
            raise RuntimeError(
                f"Weaviate chunk upsert failed ({response.status_code}): " f"{response.text[:500]}"
            )
        logger.info(
            "Upserted chunk vector in Weaviate",
            document_id=document_id,
            chunk_index=chunk_index,
            workspace_id=workspace_id,
            create=create,
        )

    async def delete_chunk_vector(
        self,
        workspace_id: str,
        user_id: str,
        document_id: str,
        chunk_index: int,
    ) -> None:
        """Delete one chunk object by deterministic UUID (#133).

        404 (object or class missing) is treated as already clean so Delete is
        idempotent. Any other Weaviate failure raises so the caller aborts
        BEFORE deleting the PostgreSQL row.
        """
        collection_name = _get_workspace_collection_name(workspace_id)
        tenant_name = _get_user_tenant_name(user_id)
        _require_safe_name(collection_name, "collection")
        _require_safe_name(tenant_name, "tenant")
        object_id = chunk_vector_uuid(workspace_id, user_id, document_id, chunk_index)

        client = await self._get_client()
        response = await client.request(
            "DELETE",
            f"/v1/objects/{collection_name}/{object_id}",
            params={"tenant": tenant_name},
        )

        if response.status_code in (200, 204, 404):
            logger.info(
                "Deleted chunk vector from Weaviate",
                document_id=document_id,
                chunk_index=chunk_index,
                workspace_id=workspace_id,
                status_code=response.status_code,
            )
            return

        # Missing class/tenant (never ingested, or a ghost document whose
        # workspace tenant was never provisioned) — same "already clean"
        # posture as delete_document_vectors.
        body = response.text
        body_lower = body.lower()
        if (collection_name in body and "could not find class" in body_lower) or (
            "tenant not found" in body_lower
        ):
            return

        raise RuntimeError(f"Weaviate chunk delete failed ({response.status_code}): {body[:500]}")

    @staticmethod
    def _parse_ingested_at(value: object) -> datetime | None:
        """Parse a Weaviate DATE / ISO-8601 string into an aware datetime.

        Weaviate returns DATE properties as RFC-3339 strings (e.g.
        ``2024-01-01T00:00:00Z``). Returns ``None`` for missing/unparseable
        values so freshness is simply unknown rather than an error.
        """
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=UTC)
        if isinstance(value, str) and value:
            try:
                # Python's fromisoformat handles the trailing 'Z' from 3.11+.
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
            except ValueError:
                return None
        return None

    @staticmethod
    def _compute_is_stale(
        ingested_at: datetime | None,
        *,
        content_type: str | None = None,
        document_type: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Return True when ``ingested_at`` is older than the freshness window.

        Stale-evidence policy (#42): a result is stale when
        ``ingested_at < now - freshness_max_age_days``. When ``ingested_at`` is
        unknown (``None``) the result is treated as NOT stale (we never flag
        evidence we cannot age). Callers still receive stale results — they are
        only flagged, never dropped.

        Conversations are EXEMPT from the age rule (#306 follow-up). The rule
        assumes a document whose chunks are all re-stamped together — a
        re-upload or refresh resets every chunk's ``ingested_at`` at once, so
        an old timestamp really does mean "nothing has been re-ingested
        since". A conversation does not have that shape:
        ``ConversationMemoryWorkflow`` appends each flush's NEW chunks to the
        same document (``append=True``) and deliberately leaves earlier
        flushes' chunks untouched, so their ``ingested_at`` stays at the
        moment those turns were written. Aging them out would report a live,
        perfectly valid conversation as stale purely because its opening
        turns are old — and nothing can clear the flag, since there is no
        re-upload or refresh path for a conversation. So a conversation chunk
        always resolves ``is_stale=False``, whatever its age.

        ``content_type`` / ``document_type`` identify the document; either is
        sufficient and both are optional, because the two call paths carry
        different ones (a Weaviate search result has the chunk's
        ``content_type``; a ``processed_documents`` row has both). Omitting
        both preserves the original file-document behavior exactly.
        """
        if is_conversation(content_type=content_type, document_type=document_type):
            return False
        if ingested_at is None:
            return False
        reference = now or datetime.now(UTC)
        cutoff = reference - timedelta(days=settings.freshness_max_age_days)
        return ingested_at < cutoff

    @staticmethod
    def embed_query_vector(request: SearchRequest) -> list[float] | None:
        """Compute the query embedding for a request, or ``None`` for keyword mode.

        Keyword (BM25) search needs no vector, so we skip the embedding call.
        Computing this once and passing it into :meth:`search` lets a
        multi-workspace request embed the query a single time and reuse the
        vector across every workspace (#13), instead of re-embedding per
        workspace.
        """
        if request.search_mode == "keyword":
            return None
        from src.services.embedder import embed_query

        return list(embed_query(request.query))

    async def search(
        self,
        workspace_id: str,
        user_id: str,
        request: SearchRequest,
        query_vector: list[float] | None = None,
    ) -> SearchResponse:
        """Perform search scoped to a workspace and user tenant.

        Dispatches to the Weaviate query shape matching request.search_mode:
        - semantic: nearVector (client-side embedding, 384-dim)
        - hybrid:   hybrid (BM25 + vector with alpha fusion, client-side embedding)
        - keyword:  bm25 (pure keyword)

        ``query_vector`` may be supplied by the caller (e.g. multi-workspace
        search) to reuse a single precomputed embedding across workspaces (#13).
        When ``None`` the vector is computed lazily here for semantic/hybrid
        modes; it is ignored for keyword mode.

        Weaviate or network errors propagate to the caller — no silent fallback.
        See the API layer for the multi-workspace partial-result policy.
        """
        start_time = time.time()
        # Vertical pack tag filter validation (inherent#390 item 5) — BEFORE
        # any Weaviate call, so a bad filter never spends a query. Raises
        # TagFilterError (-> HTTP 400 at the API layer) rather than silently
        # ignoring an unusable filter.
        self._validate_tag_filters(workspace_id, request.filters)
        # Per-workspace hybrid alpha (inherent#391): a request's own explicit
        # alpha always wins; only when the caller omitted it (alpha is None)
        # do we fall back to this workspace's WORKSPACE_HYBRID_ALPHA entry,
        # then the global default. Resolved once, here, so every downstream
        # read of request.alpha (the GraphQL query builder, the provenance
        # echoed on each result) sees the same value without needing its own
        # fallback logic.
        if request.alpha is None:
            effective_alpha = settings.workspace_hybrid_alpha.get(
                workspace_id, DEFAULT_HYBRID_ALPHA
            )
            request = request.model_copy(update={"alpha": effective_alpha})
        results = await self._search_weaviate(workspace_id, user_id, request, query_vector)
        # Opt-in methods (#47, #161). NO-OP by default. See _apply_advanced_methods.
        results = self._apply_advanced_methods(results, request)
        processing_time = (time.time() - start_time) * 1000
        return SearchResponse(
            results=results,
            query=request.query,
            total_results=len(results),
            processing_time_ms=round(processing_time, 2),
            search_mode=request.search_mode,
        )

    def _apply_advanced_methods(
        self,
        results: list[SearchResult],
        request: SearchRequest,
    ) -> list[SearchResult]:
        """Dispatch point for opt-in retrieval methods, all off by default.

        Implemented: the stale down-weight (#161, ``STALE_RESULT_WEIGHT``). It
        reorders the page and never removes a result.

        Scaffolding only (#47): cross-encoder rerank, GraphRAG-style graph index
        and hierarchical index. Their flags log that the method is not
        implemented and change nothing. No method may default on without a
        documented eval improvement vs the hybrid baseline (#45) and maintainer
        approval; see docs/advanced-indexes.md.
        """
        # NOTE: scaffolding only — these three branches must NOT mutate ``results``.
        if settings.enable_reranker:
            logger.info(
                "advanced method 'reranker' enabled but not implemented (scaffolding)",
                search_mode=request.search_mode,
                issue="#47",
            )
        if settings.enable_graphrag_index:
            logger.info(
                "advanced method 'graphrag_index' enabled but not implemented (scaffolding)",
                search_mode=request.search_mode,
                issue="#47",
            )
        if settings.enable_hierarchy_index:
            logger.info(
                "advanced method 'hierarchy_index' enabled but not implemented (scaffolding)",
                search_mode=request.search_mode,
                issue="#47",
            )
        return self._down_weight_stale(results, settings.stale_result_weight)

    @staticmethod
    def _down_weight_stale(results: list[SearchResult], weight: float) -> list[SearchResult]:
        """Rank stale results lower within one workspace's page (#161)."""
        weighted = _weigh_stale(results, weight)
        if weighted is results:
            return results  # keep an order that is not by score (diversification)
        return sorted(weighted, key=lambda r: r.score, reverse=True)

    @staticmethod
    def _is_missing_collection(text: str, collection_name: str) -> bool:
        """True when Weaviate reports the *collection class* itself is unknown.

        Weaviate phrases a query against a non-existent class as
        ``Cannot query field "<Collection>" on type "GetObjectsObj"`` (the
        collection name is the unknown *field*). This is deliberately narrower
        than a missing *property* (``Cannot query field "content_hash" on type
        "<Collection>"`` — collection is the *type*), which is a real schema
        drift we still want to surface rather than swallow.
        """
        return f'Cannot query field "{collection_name}"' in text

    async def _ensure_identity_checked(self, collection_name: str) -> None:
        """Assert a Weaviate collection's persisted embedding identity (#311 item 4).

        Read-only counterpart to ``WeaviateService._check_or_stamp_collection_
        identity`` on the ingestion write path. A mismatch is a hard error
        (``EmbeddingIdentityMismatchError`` propagates, never caught here) --
        it means this query's vector would be compared against a vector space
        built by a different model, which returns plausible-looking noise
        with no other error anywhere.

        Deliberate asymmetry vs. the write path: this method NEVER adopts/
        stamps an unstamped ("legacy") collection -- it has no business
        PATCHing Weaviate schema from a read path, and (unlike the write
        path, PR #314 review finding 3) has no cheap way to prove a
        multi-tenant collection empty across every tenant, so it cannot
        apply the write path's empty-collection adopt rule either. An
        unstamped collection is therefore NEVER routed through
        ``resolve_identity``'s adopt gate at all (see that function's
        docstring) -- it is handled inline, directly below.

        What changed (PR #314 review finding 3): an unstamped collection
        used to be silently treated as fine, with no signal anywhere that
        this query ran unguarded. By the time a collection has data to
        query, ingestion's write path will USUALLY have already stamped it
        via ``ensure_workspace_collection`` -- but "usually" is not
        "always": a deployment upgrading through #311 has a window, until
        the next write touches each workspace, where a read-mostly
        collection stays unstamped indefinitely. That window is now
        VISIBLE (a WARNING log every time it's hit) instead of silent. It
        still does not fail the request: query has no way to fix what it
        finds, and hard-failing every read against every not-yet-migrated
        legacy workspace the moment this ships would be a worse regression
        than the risk being flagged.

        A schema-endpoint outage or unexpected shape fails OPEN (returns
        without asserting) rather than raising -- the real connectivity
        problem will already surface from the GraphQL query this precedes,
        and turning a schema-fetch hiccup into a confusing identity error
        here would only obscure that.
        """
        if collection_name in self._identity_checked:
            return
        from src.services.embedder import get_active_embedding_identity

        current = get_active_embedding_identity()
        client = await self._get_client()
        try:
            resp = await client.get(f"/v1/schema/{collection_name}")
        except httpx.HTTPError:
            return
        if resp.status_code != 200:
            # 404 (collection doesn't exist yet) or any other non-200:
            # nothing to assert against here -- _search_weaviate's own
            # missing-collection/tenant handling covers the empty-result case.
            return
        persisted = decode_identity(resp.json().get("description"))
        if persisted is None:
            # PR #314 review finding 3: visible, not silent -- see docstring.
            # Cached like the matched/mismatched cases below so a hot
            # collection doesn't log on every request.
            logger.warning(
                "querying_unstamped_legacy_collection",
                collection_name=collection_name,
                active_model_id=current.model_id,
                active_dimension=current.dimension,
            )
            self._identity_checked.add(collection_name)
            return
        # Raises EmbeddingIdentityMismatchError on a genuine mismatch --
        # intentionally NOT caught here, see docstring.
        resolve_identity(persisted=persisted, current=current, collection_name=collection_name)
        self._identity_checked.add(collection_name)

    async def _run_search_query(
        self, collection_name: str, graphql_query: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """POST one search query; return its rows ([] when nothing is indexed yet)."""
        client = await self._get_client()
        try:
            response = await client.post("/v1/graphql", json=graphql_query)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            # A workspace's Weaviate class/tenant only exists after its first
            # document is ingested, and Weaviate briefly returns HTTP 422 while
            # that class/tenant is being created (the ingest→search race seen on
            # fresh stacks) or for an otherwise unprocessable empty-state query.
            # In all these cases the workspace simply has nothing queryable yet,
            # so return no results instead of surfacing a 500. A genuinely
            # malformed query is still caught by unit/contract tests and by E2E
            # timeouts (a persistent 422 → no results → polling times out).
            if exc.response is not None and exc.response.status_code == 422:
                logger.warning(
                    "Weaviate search returned 422; treating as empty "
                    "(workspace class/tenant not ready or nothing indexed yet)",
                    collection=collection_name,
                    body=exc.response.text[:200],
                )
                return []
            raise

        # GraphQL returns 200 even on errors — check for them explicitly
        if data.get("errors"):
            message = data["errors"][0].get("message", "unknown")
            # Same "not indexed yet" states can also come back as 200+errors:
            # a missing collection class, or a tenant that doesn't exist yet.
            if (
                self._is_missing_collection(message, collection_name)
                or "tenant not found" in message
            ):
                return []
            if 'Cannot query field "user_tags"' in message:
                raise _NoUserTagsPropertyError(message)
            raise httpx.HTTPError(f"Weaviate GraphQL error: {message}")

        return data.get("data", {}).get("Get", {}).get(collection_name, []) or []

    async def _search_weaviate(
        self,
        workspace_id: str,
        user_id: str,
        request: SearchRequest,
        query_vector: list[float] | None = None,
    ) -> list[SearchResult]:
        """Execute the requested search mode against a workspace-specific Weaviate collection.

        Permission scoping (#45): the query is always tenant-scoped to
        ``user_id`` and targets only ``workspace_id``'s collection, so results
        cannot cross authorization (asserted indirectly by the tenant/collection
        name guards below).
        """
        # Compute the query vector here (offloaded to a thread) if the caller
        # didn't precompute it, so _build_graphql never does a blocking embed on
        # the event loop (#19). embed_query_vector returns None for keyword mode.
        if query_vector is None and request.search_mode != "keyword":
            query_vector = await asyncio.to_thread(self.embed_query_vector, request)

        collection_name = _get_workspace_collection_name(workspace_id)
        tenant_name = _get_user_tenant_name(user_id)

        _require_safe_name(collection_name, "collection")
        _require_safe_name(tenant_name, "tenant")

        # #311 item 4: assert the collection's persisted embedding identity
        # BEFORE issuing the vector query -- only relevant when a query
        # vector is actually used (semantic/hybrid); pure keyword (BM25)
        # search never touches the vector space. A mismatch raises here,
        # failing fast instead of returning plausible-looking noise.
        if query_vector is not None:
            await self._ensure_identity_checked(collection_name)

        # Exact document_id and tag filters (#218, #223). In collections created
        # before #223 the server-side `where` clause compares words, so
        # "conv-ws-chat" also returns "conv-ws-chat-2". Compare whole values
        # here, and ask again for more rows while those foreign ones leave the
        # page short (a larger limit, not an offset: hybrid scores are only
        # comparable within one query). Do NOT remove this as redundant: old
        # collections keep the word index until reindexed.
        filtered = bool(request.document_ids or request.filters or request.user_tags)
        page_size = self._fetch_limit(request)
        limit = page_size
        with_user_tags = True
        while True:
            graphql_query = self._build_graphql(
                collection_name,
                tenant_name,
                request,
                query_vector,
                fetch_limit=limit,
                with_user_tags=with_user_tags,
            )
            try:
                rows = await self._run_search_query(collection_name, graphql_query)
            except _NoUserTagsPropertyError:
                # A collection gets the property on its next write (#449). Until
                # then no chunk in it has tags, and plain searches must still work.
                if request.user_tags or not with_user_tags:
                    return []
                with_user_tags = False
                continue
            chunks = [r for r in rows if self._matches_filters(r, request)]
            if not filtered or len(rows) < limit or len(chunks) >= page_size:
                break
            if limit >= _MAX_FILTER_ROWS:
                logger.warning(
                    "Filtered search stopped early: too many rows match the filter only by word",
                    collection=collection_name,
                    rows_read=len(rows),
                    matched=len(chunks),
                )
                break
            limit = min(limit * 4, _MAX_FILTER_ROWS)
        chunks = chunks[:page_size]

        results: list[SearchResult] = []
        for chunk in chunks:
            additional = chunk.get("_additional", {}) or {}

            # Weaviate score sources differ by query type:
            # - bm25 / hybrid → _additional.score (BM25 ts_rank-style float)
            # - nearVector / nearText → _additional.score is empty; certainty (0..1) is the
            #   normalised similarity. Fall back to certainty so semantic mode surfaces a
            #   non-zero, comparable relevance value to clients.
            def _to_float(value: object) -> float:
                if isinstance(value, (int, float, str)):
                    try:
                        return float(value)
                    except ValueError:
                        return 0.0
                return 0.0

            raw_score = _to_float(additional.get("score"))
            certainty = _to_float(additional.get("certainty"))
            distance = _to_float(additional.get("distance"))

            # Resolve ranking score with the documented fallback priority:
            #   score (BM25/hybrid) → certainty → distance→similarity → 0.0
            vector_similarity: float | None = None
            if raw_score > 0:
                score = raw_score
            elif certainty > 0:
                score = certainty
                vector_similarity = certainty
            elif distance > 0:
                # cosine distance is in [0, 2]; convert to a similarity in [0, 1]
                # so it is comparable to certainty (see class docstring).
                score = max(0.0, 1.0 - (distance / 2.0))
                vector_similarity = score
            else:
                score = 0.0

            # Score provenance (#45): map the mode to its score source and the
            # raw signals that produced the score.
            if request.search_mode == "keyword":
                score_source: ScoreSource = "bm25"
                bm25_score: float | None = raw_score if raw_score > 0 else None
                result_alpha: float | None = None
            elif request.search_mode == "hybrid":
                score_source = "hybrid"
                bm25_score = raw_score if raw_score > 0 else None
                result_alpha = request.alpha
                # Surface raw vector signal too when Weaviate provides it.
                if vector_similarity is None and certainty > 0:
                    vector_similarity = certainty
            else:  # semantic
                score_source = "vector"
                bm25_score = None
                result_alpha = None
                if vector_similarity is None and certainty > 0:
                    vector_similarity = certainty

            if score < request.min_score:
                continue

            user_tags = [
                tag.removeprefix(USER_TAG_INDEX_PREFIX) for tag in chunk.get("user_tags") or []
            ] or None

            # Pass through any extra chunk fields (e.g. freshness metadata) so
            # downstream consumers keep them (#45). chunk_index is preserved for
            # backward compatibility; known core fields are not duplicated.
            metadata: dict[str, Any] = {"chunk_index": chunk.get("chunk_index")}
            _core_fields = {
                "document_id",
                "original_filename",
                "content",
                "chunk_index",
                "_additional",
                "user_tags",  # raw value with the index prefix; the result has a clean one
            }
            for key, value in chunk.items():
                if key not in _core_fields:
                    metadata[key] = value

            # Chunk provenance (#41): promote these from the chunk metadata onto
            # the result so clients can audit returned evidence. They remain in
            # metadata too (passthrough), and are simply None when absent.
            content_hash = chunk.get("content_hash")
            source_uri = chunk.get("source_uri")
            source_uri = source_uri if isinstance(source_uri, str) else None

            # Source link (inherent#391): promoted the same way as source_uri
            # above, but re-sanitized here too -- defense in depth against a
            # chunk written before this validation existed, or written
            # directly (bypassing the upload boundary's own sanitizer).
            raw_source_url = chunk.get("source_url")
            source_url = sanitize_source_url(
                raw_source_url if isinstance(raw_source_url, str) else None
            )

            # Freshness (#42): promote ingested_at and compute staleness. Stale
            # results are flagged, not dropped (see _compute_is_stale).
            # `content_type` is selected purely to identify a conversation
            # chunk, which is exempt from the age rule because each flush
            # only re-stamps its OWN new chunks (#306 follow-up) — see
            # _compute_is_stale's docstring.
            ingested_at = self._parse_ingested_at(chunk.get("ingested_at"))
            raw_content_type = chunk.get("content_type")
            is_stale = self._compute_is_stale(
                ingested_at,
                content_type=raw_content_type if isinstance(raw_content_type, str) else None,
            )

            # RAG-poisoning risk (#44): promote the heuristic ingest-time signal.
            # NON-BLOCKING — risky chunks are flagged, never dropped. "none" is
            # normalised to None so callers only see a level when it's notable.
            raw_risk = chunk.get("content_risk")
            content_risk = (
                raw_risk if isinstance(raw_risk, str) and raw_risk and raw_risk != "none" else None
            )
            raw_reasons = chunk.get("content_risk_reasons")
            content_risk_reasons = (
                [str(r) for r in raw_reasons]
                if content_risk and isinstance(raw_reasons, list) and raw_reasons
                else None
            )

            # Vertical pack tags (inherent#390 item 5): Weaviate's "field=value"
            # TEXT_ARRAY -> {field: value}. Malformed entries (no "=", e.g. from
            # a future format change) are skipped rather than raising.
            raw_tags = chunk.get("tags")
            tags: dict[str, str] | None = None
            if isinstance(raw_tags, list) and raw_tags:
                parsed = {}
                for entry in raw_tags:
                    if isinstance(entry, str) and "=" in entry:
                        field_name, _, value = entry.partition("=")
                        parsed[field_name] = value
                tags = parsed or None

            # Usage-based ranking boost (inherent#394): promote the raw
            # count so it's available both for the boost math below AND for
            # transparency on the returned result (see SearchResult.reuse_count).
            raw_reuse_count = chunk.get("reuse_count")
            reuse_count = raw_reuse_count if isinstance(raw_reuse_count, int) else 0

            rounded_score = round(score, 4)
            chunk_id = additional.get("id", "")
            document_id = chunk.get("document_id", "")
            document_name = chunk.get("original_filename", "")
            content = chunk.get("content", "")

            def _to_int(value: object) -> int | None:
                if isinstance(value, bool):
                    return None
                if isinstance(value, int):
                    return value
                if isinstance(value, (float, str)):
                    try:
                        return int(value)
                    except (ValueError, TypeError):
                        return None
                return None

            start_char = _to_int(chunk.get("start_char"))
            end_char = _to_int(chunk.get("end_char"))

            # Claim-level citation (#39): built purely from this result's own
            # fields so the evidence is citable without a second lookup.
            citation = Citation(
                chunk_id=chunk_id,
                document_id=document_id,
                document_name=document_name,
                content=content,
                start_char=start_char,
                end_char=end_char,
                score=rounded_score,
                score_source=score_source,
                source_uri=source_uri,
                source_url=source_url,
                ingested_at=ingested_at,
                is_stale=is_stale,
            )

            results.append(
                SearchResult(
                    chunk_id=chunk_id,
                    document_id=document_id,
                    document_name=document_name,
                    content=content,
                    score=rounded_score,
                    metadata=metadata,
                    score_source=score_source,
                    bm25_score=round(bm25_score, 4) if bm25_score is not None else None,
                    vector_similarity=(
                        round(vector_similarity, 4) if vector_similarity is not None else None
                    ),
                    alpha=result_alpha,
                    content_hash=content_hash if isinstance(content_hash, str) else None,
                    source_uri=source_uri,
                    source_url=source_url,
                    ingested_at=ingested_at,
                    is_stale=is_stale,
                    content_risk=content_risk,
                    content_risk_reasons=content_risk_reasons,
                    tags=tags,
                    user_tags=user_tags,
                    reuse_count=reuse_count,
                    citation=citation,
                )
            )
        # Usage-based ranking boost (inherent#394): applied AFTER fusion (the
        # Weaviate score/certainty this loop just resolved into `score`, for
        # semantic/hybrid/keyword alike -- all three modes share this method)
        # and BEFORE diversify/truncate, so a boosted chunk can win a spot in
        # the page it would otherwise have been cut from. Unset/empty
        # WORKSPACE_REUSE_BOOST (the default) makes this a no-op -- see
        # _apply_reuse_boost's docstring for the byte-for-byte-unchanged
        # guarantee that matters for #394's own ordering test.
        results = self._apply_reuse_boost(results, workspace_id)

        # Truncate back to the requested page size after min_score filtering
        # (the query may have over-fetched to avoid under-filling) (#31), or
        # diversify-then-truncate when enable_diversification is on (#146,
        # on by default since 2026-08-06 -- see settings.py; an operator can
        # still set ENABLE_DIVERSIFICATION=false to opt out).
        if settings.enable_diversification:
            return self._diversify_by_document(results, request.limit)
        return results[: request.limit]

    @staticmethod
    def _apply_reuse_boost(results: list[SearchResult], workspace_id: str) -> list[SearchResult]:
        """Boost each result's score by its chunk's reuse_count, then re-sort (inherent#394).

        ``score * min(cap, 1 + weight * log1p(reuse_count))`` (see
        ``inh_contracts.reuse_boost`` for the full formula/rationale) where
        ``weight`` is this workspace's ``WORKSPACE_REUSE_BOOST`` entry, or
        ``0.0`` when unset -- which multiplies every score by exactly 1.0,
        so a workspace with no override (the default) gets BYTE-FOR-BYTE the
        same ordering as before this feature existed (pinned by
        ``test_search_reuse_boost.py``'s "no override" ordering test). A chunk that
        was never detected as reused (``reuse_count == 0``) is likewise
        always multiplied by exactly 1.0, even for a workspace WITH a
        configured weight.

        Re-sorts by the boosted score (descending) since a boost can change
        relative order -- callers downstream (diversify/truncate) assume
        ``results`` arrives score-sorted, same invariant Weaviate's own
        response provided before any boost existed.
        """
        weight = settings.workspace_reuse_boost.get(workspace_id, 0.0)
        if weight <= 0.0:
            return results  # no override configured -- skip the no-op work entirely

        boosted = [
            r.model_copy(
                update={"score": round(apply_reuse_boost(r.score, r.reuse_count, weight), 4)}
            )
            for r in results
        ]
        boosted.sort(key=lambda r: r.score, reverse=True)
        return boosted

    @staticmethod
    def _diversify_by_document(results: list[SearchResult], limit: int) -> list[SearchResult]:
        """Round-robin diversify candidates across ``document_id`` (#146).

        Gated by ``enable_diversification`` (default True since 2026-08-06;
        an operator can set ENABLE_DIVERSIFICATION=false to disable it).
        Widening the fetch (see the diversification branch in
        ``_build_graphql``) surfaces more per-document candidates than the
        page size; without this step, a naive score-sorted truncate to
        ``limit`` lets a single highly-relevant document crowd out every
        other result in the page. This pops one result per document_id, in
        document order (each document's own best score, since ``results``
        arrives score-sorted from Weaviate) and in within-document score
        order, repeating rounds until ``limit`` is reached or every
        candidate is exhausted -- so the page still favors the
        highest-scoring items available but no longer skews toward one
        document at every other document's expense.
        """
        if limit <= 0 or not results:
            return []
        if len(results) <= limit:
            # Nothing to truncate, so nothing to crowd out -- preserve
            # Weaviate's score order rather than round-robin-reordering a
            # page that was never going to drop any result (#146 cross-review).
            return results

        buckets: dict[str, list[SearchResult]] = {}
        doc_order: list[str] = []
        for r in results:
            if r.document_id not in buckets:
                buckets[r.document_id] = []
                doc_order.append(r.document_id)
            buckets[r.document_id].append(r)

        diversified: list[SearchResult] = []
        while len(diversified) < limit and any(buckets[doc_id] for doc_id in doc_order):
            for doc_id in doc_order:
                if len(diversified) >= limit:
                    break
                if buckets[doc_id]:
                    diversified.append(buckets[doc_id].pop(0))
        return diversified

    @staticmethod
    def _fetch_limit(request: SearchRequest) -> int:
        """Rows to ask Weaviate for so client-side filtering can still fill the page."""
        # Over-fetch when a client-side filter is active: Weaviate returns
        # exactly `limit` rows, then filtering is applied client-side, so
        # without this a page could come back short even when more matches
        # exist. Two independent client-side filters need this:
        #   - min_score  (#31): rows below the threshold are dropped.
        #   - document_ids (#218, #223): the server-side filter can match
        #     other documents too (see _search_weaviate), so their rows are
        #     dropped after the fact.
        # Results are truncated back to request.limit after filtering.
        needs_over_fetch = request.min_score > 0 or bool(request.document_ids)
        fetch_limit = min(100, request.limit * 3) if needs_over_fetch else request.limit
        # Diversification (#146, on by default since 2026-08-06) needs a wider
        # candidate pool to diversify across -- fetching exactly `limit` rows
        # leaves nothing to round-robin against once the top document's
        # chunks fill the page. Takes the max with the min_score branch above
        # rather than replacing it, since both may be active together.
        if settings.enable_diversification:
            fetch_limit = max(
                fetch_limit,
                min(100, request.limit * settings.diversification_over_fetch_multiplier),
            )
        return fetch_limit

    def _build_graphql(
        self,
        collection_name: str,
        tenant_name: str,
        request: SearchRequest,
        query_vector: list[float] | None = None,
        fetch_limit: int | None = None,
        *,
        with_user_tags: bool = True,
    ) -> dict:
        """Compose the GraphQL query body for the requested search mode.

        ``query_vector`` is an optional precomputed embedding. When supplied it
        is reused (avoiding a redundant embedding call); when ``None`` it is
        computed here for semantic/hybrid modes (#13).
        """
        escaped_query = request.query.replace("\\", "\\\\").replace('"', '\\"')
        if fetch_limit is None:
            fetch_limit = self._fetch_limit(request)
        # Combine the document_ids filter (#218) with pack tag filters
        # (inherent#390 item 5) -- both apply together (ANDed) when both are
        # given, exactly like #218's own "keep document_ids working" bar.
        where_operands: list[str] = []
        if request.document_ids:
            where_operands.append(
                self._format_where(["document_id"], "ContainsAny", request.document_ids)
            )
        where_operands.extend(self._tag_filter_operands(request.filters))
        if request.user_tags:
            where_operands.append(
                self._format_where(
                    ["user_tags"],
                    "ContainsAny",
                    [USER_TAG_INDEX_PREFIX + tag for tag in request.user_tags],
                )
            )

        where_clause = ""
        if len(where_operands) == 1:
            where_clause = f"where: {where_operands[0]}"
        elif len(where_operands) > 1:
            joined = ", ".join(where_operands)
            where_clause = f"where: {{ operator: And, operands: [{joined}] }}"

        if request.search_mode == "keyword":
            search_args = f'bm25: {{ query: "{escaped_query}" }}'
        else:
            # Semantic and hybrid both need the query vector computed client-side
            # because Weaviate is configured without a text vectorizer module.
            # Reuse the caller's precomputed vector when provided (#13) so a
            # multi-workspace request embeds the query only once.
            # _search_weaviate always precomputes the vector for semantic/hybrid
            # (offloaded to a thread, #19), so it is present here. Guard defensively.
            if query_vector is None:
                raise ValueError("query_vector is required for semantic/hybrid search")
            vector_list = query_vector
            vector_literal = "[" + ", ".join(f"{v:.6f}" for v in vector_list) + "]"
            if request.search_mode == "hybrid":
                search_args = (
                    f'hybrid: {{ query: "{escaped_query}", '
                    f"vector: {vector_literal}, alpha: {request.alpha} }}"
                )
            else:  # semantic
                search_args = f"nearVector: {{ vector: {vector_literal} }}"

        gql = f"""
        {{
            Get {{
                {collection_name}(
                    {search_args}
                    tenant: "{tenant_name}"
                    {where_clause}
                    limit: {fetch_limit}
                ) {{
                    document_id
                    original_filename
                    content
                    chunk_index
                    start_char
                    end_char
                    content_hash
                    source_uri
                    source_url
                    ingested_at
                    content_type
                    content_risk
                    content_risk_reasons
                    tags
                    {"user_tags" if with_user_tags else ""}
                    section_heading
                    chunking_strategy
                    reuse_count
                    _additional {{ id score certainty distance }}
                }}
            }}
        }}
        """
        return {"query": gql}

    # GraphQL enum values Weaviate's `where.operator` argument accepts that
    # this service actually emits. An explicit allowlist (not just a type
    # hint) so a typo or a future new operator fails loudly at call time
    # instead of being interpolated unchecked into a GraphQL query string
    # (#218 pattern sweep).
    _WHERE_OPERATORS = frozenset({"Equal", "ContainsAny", "ContainsAll", "GreaterThan"})

    @staticmethod
    def _validate_tag_filters(
        workspace_id: str, filters: dict[str, str | list[str]] | None
    ) -> None:
        """Validate `filters` against the workspace's bound vertical pack.

        No filters given -> no-op (the overwhelming majority of requests,
        completely unaffected). Filters given but the workspace has no pack
        bound, or a filter names a field the pack's tag schema doesn't
        declare -> ``TagFilterError`` (see its docstring).
        """
        if not filters:
            return
        vertical = resolve_workspace_pack(workspace_id)
        if vertical is None:
            raise TagFilterError(
                "search filters require the workspace to be bound to a vertical pack; "
                "this workspace has none"
            )
        unknown = set(filters) - set(vertical.tags.fields)
        if unknown:
            raise TagFilterError(
                f"unknown filter field(s) {sorted(unknown)}; "
                f"this pack's tag schema declares {sorted(vertical.tags.fields)}"
            )

    @staticmethod
    def _matches_filters(row: dict[str, Any], request: SearchRequest) -> bool:
        """Whether a row matches document_ids and every tag filter by whole value."""
        if request.document_ids and row.get("document_id") not in request.document_ids:
            return False
        # If ingestion could not add the user_tags property (#449), Weaviate may
        # have created it itself, matching single words.
        if request.user_tags:
            wanted = {USER_TAG_INDEX_PREFIX + tag for tag in request.user_tags}
            if not wanted & set(row.get("user_tags") or []):
                return False
        tags = row.get("tags") or []
        return all(
            any(f"{field}={v}" in tags for v in (value if isinstance(value, list) else [value]))
            for field, value in (request.filters or {}).items()
        )

    @staticmethod
    def _tag_filter_operands(filters: dict[str, str | list[str]] | None) -> list[str]:
        """Render `filters` as Weaviate `where` operand strings on the `tags`
        TEXT_ARRAY property (inherent#390 item 5's recommended representation:
        "field=value" strings). One operand per field (ANDed together by the
        caller); within a field, any of its given values matches (ContainsAny).
        Assumes `_validate_tag_filters` already ran -- this never itself checks
        field names against a schema.
        """
        operands = []
        for field, value in (filters or {}).items():
            values = value if isinstance(value, list) else [value]
            wanted = [f"{field}={v}" for v in values]
            operands.append(SearchService._format_where(["tags"], "ContainsAny", wanted))
        return operands

    @staticmethod
    def _format_where(path: list[str], operator: str, value: str | list[str]) -> str:
        """Render a Weaviate GraphQL ``where`` filter from typed parts (#218).

        Built from typed inputs rather than ``json.dumps``-ing a Python dict
        and regex-stripping quotes off its keys. That approach (the pre-#218
        code) only ever unquoted dict *keys*, so ``operator`` -- a GraphQL
        **enum**, which Weaviate requires unquoted (``operator: Equal``) --
        stayed wrapped in quotes (``operator: "Equal"``), a GraphQL syntax
        error Weaviate reported as an opaque 500. It also carried over the
        Python-client v3 field name ``valueTextArray``, which is not a valid
        Weaviate GraphQL argument at all -- the GraphQL argument is always
        ``valueText``, whether the literal is a scalar (``Equal``) or an
        array (``ContainsAny`` / ``ContainsAll``).

        ``operator`` is validated against :data:`_WHERE_OPERATORS` and
        emitted unquoted; ``path`` and any string ``value`` are rendered
        through :func:`json.dumps` so a value containing a quote or
        backslash (e.g. a hostile ``document_id``) is escaped *inside* its
        own string literal and can never break out into the surrounding
        query (GraphQL and JSON string-escaping rules are compatible, and
        ``json.dumps``'s default ``ensure_ascii`` routes any
        newline-like Unicode separator through a ``\\uXXXX`` escape too).
        """
        if operator not in SearchService._WHERE_OPERATORS:
            raise ValueError(f"Unsupported where-filter operator: {operator!r}")
        path_literal = json.dumps(path)
        value_literal = json.dumps(value)
        return f"{{ path: {path_literal}, operator: {operator}, valueText: {value_literal} }}"


# Singleton
_search_service: SearchService | None = None


async def get_search_service() -> SearchService:
    """Get the search service instance."""
    global _search_service
    if _search_service is None:
        database = await get_database()
        _search_service = SearchService(
            database,
            settings.effective_weaviate_url,
            weaviate_api_key=settings.weaviate_api_key,
        )
    return _search_service


async def close_search_service() -> None:
    """Close the search service."""
    global _search_service
    if _search_service is not None:
        await _search_service.close()
        _search_service = None
