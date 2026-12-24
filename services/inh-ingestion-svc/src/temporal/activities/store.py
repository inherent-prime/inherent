"""Storage activities for persisting documents to PostgreSQL and Weaviate.

Reads chunks from staging (instead of receiving them via gRPC).
Uses shared connection pools from shared_services.
"""

import asyncio
import time

import structlog
from inh_contracts.conversation import USER_TAGS_AT_KEY
from inh_contracts.events import CONTRACT_VERSION
from temporalio import activity

from src.models.document import DocumentChunk, DocumentUploadMessage
from src.services.database import (
    DatabaseService,
    StoreProcessedDocumentInfo,
    WorkspacePurgedError,
)
from src.services.weaviate import WeaviateService
from src.temporal.models import StoreDocumentInput, StoreDocumentOutput

logger = structlog.get_logger(__name__)


def _risk_metadata(chunk_dict: dict) -> dict | None:
    """Build chunk metadata carrying the RAG-poisoning risk signal (#44) and
    the format-aware chunking strategy attribution (#129).

    Additive: each signal is only added to the dict when the staged chunk
    actually carries it, so a chunk with neither keeps a clean/None metadata
    payload (name kept as `_risk_metadata` -- it predates #129 and callers
    already import it by this name; the #44 risk signal is still its
    primary purpose, chunking_strategy just rides along in the same JSONB
    write rather than needing a second column/migration).
    """
    metadata: dict = {}

    risk = chunk_dict.get("content_risk")
    if risk and risk != "none":
        metadata["content_risk"] = risk
        metadata["content_risk_reasons"] = list(chunk_dict.get("content_risk_reasons") or [])

    # Which strategy (#129: "rows" | "sections" | "prose_header" |
    # "sentences" | "paragraphs" | "tokens") actually produced this chunk --
    # lets the #34 eval suite attribute retrieval quality per strategy, not
    # just per file type. Empty string (a chunk that somehow bypassed the
    # chunk activity's dispatch, e.g. an older staged chunk from before this
    # field existed) is treated as "nothing to record", not a real value.
    strategy = chunk_dict.get("chunking_strategy")
    if strategy:
        metadata["chunking_strategy"] = strategy

    # Section heading (inherent#390's numbered_sections strategy) -- same
    # additive, empty-means-absent pattern as chunking_strategy above.
    section_heading = chunk_dict.get("section_heading")
    if section_heading:
        metadata["section_heading"] = section_heading

    # Pack tags (inherent#390 item 4): the rules tagger writes
    # {field_name: value} straight into the staged chunk dict under "tags"
    # for a pack-enabled workspace; every other chunk simply never carries
    # this key. Kept in metadata JSONB (structured) -- the Weaviate
    # "field=value" TEXT_ARRAY projection lives in weaviate.py, built from
    # this same dict so the two representations can't drift apart.
    tags = chunk_dict.get("tags")
    if tags:
        metadata["tags"] = tags
        # Precomputed "field=value" strings for the Weaviate TEXT_ARRAY
        # property (see tagging.py's _tags_as_weaviate_strings) -- carried
        # alongside the structured dict so weaviate.py's promote-from-
        # metadata write (store_chunks_with_tenant) doesn't need to recompute
        # or re-import the tagging module.
        metadata["tags_weaviate"] = chunk_dict.get("tags_weaviate") or []

    # Conversation turn attribution (#306): chunk_conversation stamps these
    # onto every staged chunk dict; an ordinary document chunk from chunk_text
    # simply never carries the "turn_id" key, so this block is a no-op for
    # every non-conversation document. Keyed on "turn_id" presence (not
    # "role", which could theoretically collide with a future document-level
    # field) as the single signal "this chunk came from chunk_conversation".
    if chunk_dict.get("turn_id") is not None:
        metadata["turn_index"] = chunk_dict.get("turn_index")
        metadata["turn_id"] = chunk_dict.get("turn_id")
        metadata["role"] = chunk_dict.get("role")
        metadata["turn_ts"] = chunk_dict.get("turn_ts")
        metadata["client"] = chunk_dict.get("client")
        # An empty list is kept: its time stops an older message from bringing
        # removed tags back (#449).
        if chunk_dict.get("user_tags") is not None:
            metadata["user_tags"] = chunk_dict["user_tags"]
            metadata[USER_TAGS_AT_KEY] = chunk_dict.get(USER_TAGS_AT_KEY, 0)

    return metadata or None


@activity.defn
async def store_in_postgresql(input: StoreDocumentInput) -> StoreDocumentOutput:
    """Store processed document and chunks in PostgreSQL.

    This activity:
    1. Reads chunks from staging
    2. Stores document metadata in processed_documents table
    3. Stores all chunks in document_chunks table with FK relationship
    4. Updates document status to 'processed'

    Args:
        input: Contains document metadata and workflow_run_id to read chunks from staging

    Returns:
        StoreDocumentOutput with success status and chunks stored count
    """
    from src.temporal.shared_services import get_db_service, get_staging_service

    staging = get_staging_service()
    chunk_dicts = staging.read_chunks(input.workflow_run_id)

    db_service = get_db_service()
    start = time.monotonic()

    try:
        # Convert chunk dicts to DocumentChunk objects. The per-chunk risk
        # signal (#44) is carried in metadata so it lands in the document_chunks
        # metadata JSONB column without a new migration.
        chunks = [
            DocumentChunk(
                document_id=c["document_id"],
                content=c["content"],
                chunk_index=c["chunk_index"],
                start_char=c["start_char"],
                end_char=c["end_char"],
                token_count=c.get("token_count"),
                metadata=_risk_metadata(c),
            )
            for c in chunk_dicts
        ]

        # Create a DocumentUploadMessage-like object for the database service
        message = DocumentUploadMessage(
            event_type="document.uploaded",
            document_id=input.document_id,
            workspace_id=input.workspace_id,
            user_id=input.user_id,
            filename=input.filename,
            original_filename=input.original_filename,
            content_type=input.content_type,
            size_bytes=input.size_bytes,
            storage_backend=input.storage_backend,  # type: ignore[arg-type]
            storage_path=input.storage_path,
            storage_bucket=None,
            storage_url=None,
            timestamp="",  # Not needed for storage
            # These four are all default-valued/optional on the shared
            # contract (inh_contracts.events) and irrelevant to this
            # internal DocumentUploadMessage-like construction, but are
            # passed explicitly (not omitted) because inh_contracts has no
            # mypy plugin configured here -- without one, mypy's plain
            # dataclass_transform handling of pydantic models does not
            # recognize a `Field(default, ...)` call as making a field
            # optional, so it flags any omitted field as a missing required
            # argument regardless of its runtime default.
            contract_version=CONTRACT_VERSION,
            source=None,
            connection_id=None,
            sync_id=None,
            # Source link (inherent#391): carried through from the workflow
            # input so store_processed_document can persist it per chunk.
            source_url=input.source_url,
            uploaded_by=input.uploaded_by,
        )

        # #364: out-parameter that store_processed_document fills in with
        # whether its upsert INSERTed a new processed_documents row or
        # UPDATEd an existing one -- the DB-verified signal ConversationMemory
        # Workflow needs for document_delta (see StoreDocumentOutput.
        # document_row_inserted's docstring for why this replaces trusting
        # the workflow's own in-memory "have I created this document" flag).
        result_info = StoreProcessedDocumentInfo()

        doc_pk = await db_service.store_processed_document(
            message=message,
            chunks=chunks,
            text_length=input.text_length,
            processing_time_ms=input.processing_time_ms,
            workflow_run_id=input.workflow_run_id,
            tenant_id=input.tenant_id,
            # #306: append/document_type/external_id/metadata all default to
            # DocumentIngestionWorkflow's pre-#306 values (False/"file"/None/
            # None), so this call is byte-identical for every existing caller.
            append=input.append,
            document_type=input.document_type,
            external_id=input.external_id,
            metadata=input.metadata,
            result_info=result_info,
        )

        duration_ms = int((time.monotonic() - start) * 1000)

        if doc_pk is None:
            # Fenced out (#110): a newer workflow run claimed this document
            # since this run started -- most likely this run was terminated
            # (TERMINATE_EXISTING) and this activity, already dispatched
            # before that happened, is only completing now. Not an error:
            # return normally (do NOT raise) so Temporal's RetryPolicy does
            # not retry an outcome that can never change. By the time this
            # can happen the owning workflow has already been terminated, so
            # nothing consumes this result -- it exists for the lineage
            # event below and for tests.
            logger.warning(
                "PostgreSQL store skipped: superseded by a newer workflow run",
                document_id=input.document_id,
                workflow_run_id=input.workflow_run_id,
            )
            try:
                await db_service.record_ingestion_event(
                    workflow_run_id=input.workflow_run_id,
                    document_id=input.document_id,
                    workspace_id=input.workspace_id,
                    event_type="stored_postgresql",
                    status="superseded",
                    duration_ms=duration_ms,
                )
            except Exception as rec_err:
                logger.warning(
                    "Failed to record lineage event",
                    event_type="stored_postgresql",
                    error=str(rec_err),
                )
            return StoreDocumentOutput(
                success=False,
                chunks_stored=0,
                error="superseded_by_newer_workflow_run",
                superseded=True,
            )

        logger.info(
            "Stored document in PostgreSQL",
            document_id=input.document_id,
            chunks_stored=len(chunks),
            tenant_id=input.tenant_id,
        )

        # Record lineage event on success
        try:
            await db_service.record_ingestion_event(
                workflow_run_id=input.workflow_run_id,
                document_id=input.document_id,
                workspace_id=input.workspace_id,
                event_type="stored_postgresql",
                status="succeeded",
                duration_ms=duration_ms,
            )
        except Exception as rec_err:
            logger.warning(
                "Failed to record lineage event",
                event_type="stored_postgresql",
                error=str(rec_err),
            )

        return StoreDocumentOutput(
            success=True,
            chunks_stored=len(chunks),
            error=None,
            document_row_inserted=result_info.row_was_inserted,
        )

    except Exception as e:
        duration_ms = int((time.monotonic() - start) * 1000)

        logger.error(
            "Failed to store document in PostgreSQL",
            document_id=input.document_id,
            error=str(e),
            exc_info=True,
        )

        # Record lineage event on failure
        try:
            await db_service.record_ingestion_event(
                workflow_run_id=input.workflow_run_id,
                document_id=input.document_id,
                workspace_id=input.workspace_id,
                event_type="stored_postgresql",
                status="failed",
                duration_ms=duration_ms,
                metadata={"error": str(e)},
            )
        except Exception as rec_err:
            logger.warning(
                "Failed to record lineage event",
                event_type="stored_postgresql",
                error=str(rec_err),
            )

        # Re-raise so Temporal's RetryPolicy (maximum_attempts=5) fires. Returning
        # success=False here is a *successful* activity completion → no retry and
        # an instant dead-letter on the first transient blip. If retries are
        # exhausted, the workflow's outer handler dead-letters the doc (#2).
        raise


# Waits between the tries of `_refuse_if_purged`; shorter than the heartbeat timeout.
_PURGE_CLEANUP_BACKOFF_SECONDS = (1, 3, 9)


async def _refuse_if_purged(
    db_service: DatabaseService, weaviate_service: WeaviateService, workspace_id: str
) -> None:
    """Raise WorkspacePurgedError for a purged workspace, once its collection is gone (#450).

    This write, or an earlier attempt of it, may have recreated the collection
    after the purge deleted it. A failed delete is raised as it is, so Temporal
    retries it. It is also retried here, because a purge closes the workflow,
    and Temporal does not retry the activities of a closed workflow.
    """

    async def check() -> None:
        if await db_service.get_workspace_purge_status(workspace_id) is None:
            return
        await weaviate_service.delete_workspace_collection(workspace_id)
        raise WorkspacePurgedError(workspace_id)

    for delay in _PURGE_CLEANUP_BACKOFF_SECONDS:
        try:
            return await check()
        except WorkspacePurgedError:
            raise
        except Exception as e:
            logger.warning(
                "Purge check or cleanup failed, trying again",
                workspace_id=workspace_id,
                error=str(e),
            )
            await asyncio.sleep(delay)
    await check()


@activity.defn
async def store_in_weaviate(input: StoreDocumentInput) -> StoreDocumentOutput:
    """Store document chunks in Weaviate for semantic search.

    This activity:
    1. Reads chunks from staging
    2. Ensures workspace collection exists
    3. Ensures user tenant exists within collection
    4. Stores all chunks with multi-tenant isolation

    Step 4 (weaviate.py's ``store_chunks_with_tenant``) heartbeats real
    per-batch embedding progress (#298) -- the workflow call site pairs that
    with ``heartbeat_timeout`` so a worker that stops advancing is caught in
    roughly one batch's worst-case retry window, without needing a low
    start_to_close_timeout to bound the same risk.

    Args:
        input: Contains document metadata and workflow_run_id to read chunks from staging

    Returns:
        StoreDocumentOutput with success status and chunks stored count
    """
    from src.temporal.shared_services import (
        get_db_service,
        get_staging_service,
        get_weaviate_service,
    )

    staging = get_staging_service()
    chunk_dicts = staging.read_chunks(input.workflow_run_id)

    weaviate_service = get_weaviate_service()
    start = time.monotonic()

    try:
        if weaviate_service is None or not weaviate_service.is_connected():
            logger.warning("Weaviate not connected, skipping storage")

            # Record lineage event for skipped weaviate
            duration_ms = int((time.monotonic() - start) * 1000)
            try:
                db_service = get_db_service()
                await db_service.record_ingestion_event(
                    workflow_run_id=input.workflow_run_id,
                    document_id=input.document_id,
                    workspace_id=input.workspace_id,
                    event_type="stored_weaviate",
                    status="failed",
                    duration_ms=duration_ms,
                    metadata={"error": "Weaviate not connected"},
                )
            except Exception as rec_err:
                logger.warning(
                    "Failed to record lineage event",
                    event_type="stored_weaviate",
                    error=str(rec_err),
                )

            # Raise so Temporal retries — a not-connected Weaviate is often a
            # transient reconnect window; the RetryPolicy should get a shot
            # before the doc is failed/dead-lettered (#2).
            raise RuntimeError("Weaviate not connected")

        # Fencing check (#110), immediately before the destructive delete+write
        # below -- as close to the mutation as possible to minimize the window.
        # Weaviate has no transactional WHERE-on-write like the Postgres upsert
        # in store_processed_document, so this is a plain check-then-write with
        # an inherent race, narrowed but not closed: check -> delete really is
        # one DB round trip immediately followed by the delete call, so that
        # part of the window is tight. But delete -> write is NOT immediate --
        # store_chunks_with_tenant (weaviate.py) embeds the chunk batch (a
        # blocking HTTP call to the TEI sidecar, offloaded via
        # asyncio.to_thread) AFTER the delete and BEFORE the actual write, so
        # there is a real gap -- tens of seconds on a full batch -- between
        # the old vectors being deleted and the new ones landing, during
        # which the document has NO vectors at all. A run that got past this
        # check still owes its whole embed+write before it can commit, so a
        # DIFFERENT, even-newer run could in principle claim and supersede it
        # again inside that gap; exposure in practice is small (whoever wins
        # the check has already survived the same race everyone else does),
        # but this is a real, not hypothetical, TOCTOU window -- not "one
        # round trip" the way the Postgres-side fence is.
        db_service = get_db_service()
        await _refuse_if_purged(db_service, weaviate_service, input.workspace_id)
        if not await db_service.is_active_run(input.document_id, input.workflow_run_id):
            duration_ms = int((time.monotonic() - start) * 1000)
            logger.warning(
                "Weaviate store skipped: superseded by a newer workflow run",
                document_id=input.document_id,
                workflow_run_id=input.workflow_run_id,
            )
            try:
                await db_service.record_ingestion_event(
                    workflow_run_id=input.workflow_run_id,
                    document_id=input.document_id,
                    workspace_id=input.workspace_id,
                    event_type="stored_weaviate",
                    status="superseded",
                    duration_ms=duration_ms,
                )
            except Exception as rec_err:
                logger.warning(
                    "Failed to record lineage event",
                    event_type="stored_weaviate",
                    error=str(rec_err),
                )
            return StoreDocumentOutput(
                success=False,
                chunks_stored=0,
                error="superseded_by_newer_workflow_run",
                superseded=True,
            )

        # Convert chunk dicts to DocumentChunk objects. metadata carries the
        # per-chunk risk signal (#44) so it can be written as Weaviate properties.
        chunks = [
            DocumentChunk(
                document_id=c["document_id"],
                content=c["content"],
                chunk_index=c["chunk_index"],
                start_char=c["start_char"],
                end_char=c["end_char"],
                token_count=c.get("token_count"),
                metadata=_risk_metadata(c),
            )
            for c in chunk_dicts
        ]

        # Idempotent reindex: delete any existing chunks for this document
        # before writing the new ones. Without this, re-processing that
        # produces fewer chunks leaves stale higher-index chunks orphaned
        # (deterministic UUIDs only overwrite matching indexes). A failed
        # delete raises so Temporal retries: writing anyway would report
        # success while the leftover old chunks stay searchable (#223).
        #
        # append (#306): SKIP the delete entirely -- a previous flush's
        # objects must survive this one (same "extend, don't fork" reasoning
        # as store_processed_document's append path). chunk_conversation
        # already assigned this flush's chunk_index values continuing from
        # the document's current chunk_count, so there is no index collision
        # to worry about even without the delete.
        try:
            if not input.append:
                # Refuse a collection written by another (or an unknown) embedding
                # model before the delete. The write checks this too, but by then
                # the old vectors are gone, and ensure_tenant_ready only logs it.
                # Inside the try, because it creates a missing collection.
                await weaviate_service.ensure_workspace_collection(input.workspace_id)
                await weaviate_service.delete_document_chunks_with_tenant(
                    workspace_id=input.workspace_id,
                    document_id=input.document_id,
                    user_id=input.user_id,
                )

            await weaviate_service.store_chunks_with_tenant(
                chunks=chunks,
                document_id=input.document_id,
                workspace_id=input.workspace_id,
                user_id=input.user_id,
                original_filename=input.original_filename,
                content_type=input.content_type,
                # Provenance (#41): record where the source bytes live.
                source_uri=input.storage_path,
                # Source link (inherent#391): the connector's link back to the
                # original file, distinct from source_uri above.
                source_url=input.source_url,
            )
        finally:
            # Embedding takes a while, and Weaviate cannot join the PostgreSQL
            # transaction. If a purge started meanwhile it may already have
            # deleted the collection, and this write recreated it (#450).
            await _refuse_if_purged(db_service, weaviate_service, input.workspace_id)

        duration_ms = int((time.monotonic() - start) * 1000)

        logger.info(
            "Stored document in Weaviate",
            document_id=input.document_id,
            workspace_id=input.workspace_id,
            user_id=input.user_id,
            chunks_stored=len(chunks),
        )

        # Usage-based ranking boost: chunk reuse detection (inherent#394).
        # Opt-in per workspace (WORKSPACE_REUSE_DETECTION, off by default) --
        # a workspace not listed pays zero extra cost here, byte-identical to
        # before this feature existed. Best-effort: the WHOLE block (settings
        # lookup included) is caught and logged, never re-raised -- this must
        # never fail ingestion, which is why it runs AFTER the document's own
        # store already succeeded.
        try:
            from src.temporal.shared_services import get_settings

            settings = get_settings()
            if input.workspace_id in settings.workspace_reuse_detection:
                from src.services.reuse_detection import detect_and_record_chunk_reuse

                reused = await detect_and_record_chunk_reuse(
                    weaviate_service=weaviate_service,
                    db_service=db_service,
                    workspace_id=input.workspace_id,
                    user_id=input.user_id,
                    document_id=input.document_id,
                    chunks=chunks,
                    vector_similarity_threshold=settings.reuse_similarity_threshold,
                    text_similarity_threshold=settings.reuse_text_similarity_threshold,
                    top_k=settings.reuse_top_k,
                    min_chunk_chars=settings.reuse_min_chunk_chars,
                )
                if reused:
                    logger.info(
                        "Recorded chunk reuse",
                        document_id=input.document_id,
                        workspace_id=input.workspace_id,
                        reuse_events_recorded=reused,
                    )
        except Exception as reuse_err:  # noqa: BLE001 -- best-effort (#394)
            logger.warning(
                "Chunk reuse detection failed (non-fatal)",
                document_id=input.document_id,
                workspace_id=input.workspace_id,
                error=str(reuse_err),
            )

        # Record lineage event on success
        try:
            db_service = get_db_service()
            await db_service.record_ingestion_event(
                workflow_run_id=input.workflow_run_id,
                document_id=input.document_id,
                workspace_id=input.workspace_id,
                event_type="stored_weaviate",
                status="succeeded",
                duration_ms=duration_ms,
            )
        except Exception as rec_err:
            logger.warning(
                "Failed to record lineage event",
                event_type="stored_weaviate",
                error=str(rec_err),
            )

        return StoreDocumentOutput(
            success=True,
            chunks_stored=len(chunks),
            error=None,
        )

    except Exception as e:
        duration_ms = int((time.monotonic() - start) * 1000)

        logger.error(
            "Failed to store document in Weaviate",
            document_id=input.document_id,
            error=str(e),
            exc_info=True,
        )

        # Record lineage event on failure
        try:
            db_service = get_db_service()
            await db_service.record_ingestion_event(
                workflow_run_id=input.workflow_run_id,
                document_id=input.document_id,
                workspace_id=input.workspace_id,
                event_type="stored_weaviate",
                status="failed",
                duration_ms=duration_ms,
                metadata={"error": str(e)},
            )
        except Exception as rec_err:
            logger.warning(
                "Failed to record lineage event",
                event_type="stored_weaviate",
                error=str(rec_err),
            )

        # Re-raise so Temporal's RetryPolicy (maximum_attempts=5) fires; a
        # swallowed success=False is a completion → no retry (#2). Exhausted
        # retries land in the workflow's outer handler → failed + dead-letter.
        raise
