"""Document ingestion workflow orchestrating the full processing pipeline.

This workflow coordinates the following steps:
1. Ensure tenant infrastructure is ready
2. Validate document exists in storage
3. Extract text from document (fetches from storage, writes to staging)
4. Chunk text (reads from staging, writes to staging)
5. Store in PostgreSQL and Weaviate (reads from staging, parallel)
6. Update workspace statistics
7. Publish document.processed / document.failed completion event (#88)
8. Clean up staging data
"""

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

# Import activities using workflow.unsafe.imports_passed_through()
# This is required because activities run in a separate context.
# Import directly from submodules (not through __init__.py) to avoid
# sandbox import issues where nested package imports may fail silently.
with workflow.unsafe.imports_passed_through():
    from inh_contracts.file_types import get_spec_for_upload

    from src.temporal.activities.chunk import chunk_text
    from src.temporal.activities.cleanup import cleanup_staging
    from src.temporal.activities.completion import publish_completion
    from src.temporal.activities.dead_letter import (
        check_dead_letter_replay,
        record_dead_letter,
        resolve_dead_letter_jobs,
    )
    from src.temporal.activities.extract import extract_text
    from src.temporal.activities.fetch import fetch_document
    from src.temporal.activities.status import create_pending_document, set_document_status
    from src.temporal.activities.store import store_in_postgresql, store_in_weaviate
    from src.temporal.activities.tagging import tag_chunks
    from src.temporal.activities.tenant import ensure_tenant_ready, update_workspace_stats
    from src.temporal.document_failure import DOCUMENT_INGESTION_FAILED_TYPE
    from src.temporal.models import (
        PUBLISH_COMPLETION_MAX_ATTEMPTS,
        ChunkTextInput,
        CleanupStagingInput,
        CreatePendingDocumentInput,
        DocumentIngestionInput,
        EnsureTenantInput,
        ExtractTextInput,
        FetchDocumentInput,
        PublishCompletionInput,
        RecordDeadLetterInput,
        ResolveDeadLetterJobsInput,
        SetDocumentStatusInput,
        StoreDocumentInput,
        TagChunksInput,
        UpdateStatsInput,
        WorkflowResult,
    )
    from src.temporal.task_queues import asr_task_queue, ocr_task_queue
    from src.temporal.weaviate_store_budget import (
        weaviate_store_heartbeat_timeout,
        weaviate_store_timeout,
    )


def _document_failure(message: str) -> ApplicationError:
    """Non-retryable error so Temporal close status is Failed after cleanup (#230)."""
    return ApplicationError(
        message,
        type=DOCUMENT_INGESTION_FAILED_TYPE,
        non_retryable=True,
    )


def _is_audio_content_type(content_type: str, filename: str = "") -> bool:
    """True for audio uploads (parameters such as ``; charset=`` ignored).

    ``audio/*`` content types, plus a generic content type (e.g.
    ``application/octet-stream``) whose ``filename`` extension resolves to the
    ASR extractor -- the same ``get_spec_for_upload`` resolution extract_text
    uses, so queue routing and timeout cannot disagree with extraction. Pure
    and deterministic (no I/O), so safe inside the workflow.
    """
    if content_type.split(";", 1)[0].strip().lower().startswith("audio/"):
        return True
    spec = get_spec_for_upload(content_type, filename) if filename else None
    return spec is not None and spec.extractor == "audio_asr"


def _is_ocr_image(content_type: str, filename: str = "") -> bool:
    """True for uploads that extract_text sends to image OCR (#446).

    Uses the same lookup as extract_text, so routing and extraction agree.
    """
    spec = get_spec_for_upload(content_type, filename)
    return spec is not None and spec.extractor == "image_ocr"


def _extract_timeout_for_content_type(content_type: str, filename: str = "") -> timedelta:
    """Activity start_to_close timeout for extract_text (#128).

    Audio ASR on CPU can run far longer than the 5-minute default (Sprint 0
    timings). Pure function of workflow input so Temporal determinism is
    preserved — no settings reads inside the workflow sandbox.
    """
    if _is_audio_content_type(content_type, filename):
        return timedelta(minutes=60)
    return timedelta(minutes=5)


# fetch_document can miss right after upload on S3-compatible stores with
# read-after-write lag (#415). Backoff 2+4+8+16+30s gives a ~60s window, so a
# transient miss succeeds on retry; dead-letter and the failed completion are
# only produced after the FINAL attempt fails.
FETCH_RETRY_POLICY = RetryPolicy(
    maximum_attempts=6,
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(seconds=30),
    backoff_coefficient=2.0,
)

# #429: marker recorded in the history of runs that schedule audio
# extract_text on the ASR task queue. Runs started before this change replay
# without it and keep their original activity options (deterministic replay).
_ASR_TASK_QUEUE_PATCH_ID = "asr-task-queue-429"

# #370: a dead-letter replay checks its job before it touches the document.
_REPLAY_CHECK_PATCH_ID = "dead-letter-replay-check-370"
# #446: same, for image extract_text on the OCR task queue.
_OCR_TASK_QUEUE_PATCH_ID = "ocr-task-queue-446"

# #429: extract_text heartbeats every ~15s while audio is queued or
# transcribing; a worker that dies mid-transcription is noticed after this
# instead of after the 60-minute StartToClose.
_AUDIO_EXTRACT_HEARTBEAT_TIMEOUT = timedelta(minutes=2)


@workflow.defn
class DocumentIngestionWorkflow:
    """Durable workflow for document ingestion processing.

    This workflow provides:
    - Per-step retry policies with configurable timeouts
    - Parallel execution of PostgreSQL and Weaviate storage
    - Progress tracking via queries
    - Fault tolerance with automatic recovery
    - Staging cleanup in finally block
    """

    def __init__(self) -> None:
        """Initialize workflow state."""
        self._current_step = "initialized"
        self._progress_percent = 0
        self._chunks_created = 0
        self._tenant_id: int | None = None

    @workflow.query
    def get_status(self) -> dict:
        """Query current workflow status.

        Returns:
            Dict with current step, progress percentage, and chunks created
        """
        return {
            "step": self._current_step,
            "progress": self._progress_percent,
            "chunks_created": self._chunks_created,
            "tenant_id": self._tenant_id,
        }

    async def _set_status_best_effort(
        self,
        document_id: str,
        workspace_id: str,
        status: str,
        workflow_run_id: str,
        error_message: str | None = None,
    ) -> None:
        """Write a document status transition without failing the workflow.

        Status writes ('processing'/'failed') are observability signals, not
        the source of truth, so a failure here is swallowed and logged.

        workflow_run_id (#110 follow-up): fences the write so a terminated
        (superseded) run's status write can't land after a newer run
        finished and leave a stale status with no self-heal -- see
        DatabaseService.update_document_status.
        """
        try:
            await workflow.execute_activity(
                set_document_status,
                SetDocumentStatusInput(
                    document_id=document_id,
                    workspace_id=workspace_id,
                    status=status,
                    error_message=error_message,
                    workflow_run_id=workflow_run_id,
                ),
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(
                    maximum_attempts=2,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=3),
                    backoff_coefficient=2.0,
                ),
            )
        except Exception:
            workflow.logger.warning(f"Failed to set document status to '{status}' (non-fatal)")

    @staticmethod
    def _classify_error(error_message: str) -> str:
        """Classify an error message into an error type for dead-letter tracking.

        Mirrors TemporalWorkflowTrigger._classify_error so dead-letter rows have
        a consistent error_type regardless of where they were recorded.
        """
        lower = error_message.lower()
        if "extract" in lower or "parse" in lower:
            return "extraction_failed"
        if "storage" in lower or "postgresql" in lower or "weaviate" in lower:
            return "storage_failed"
        if "timeout" in lower or "timed out" in lower:
            return "timeout"
        if "validation" in lower or "invalid" in lower:
            return "validation_failed"
        if "fetch" in lower or "not found" in lower or "download" in lower:
            return "fetch_failed"
        return "unknown"

    @staticmethod
    def _reconstruct_original_message(input: DocumentIngestionInput) -> dict:
        """Rebuild the original upload-event message from the workflow input.

        The dead-letter retry API re-publishes ``original_message`` to start a
        fresh workflow, so the shape must match DocumentUploadMessage (the
        upload-event contract).
        """
        return {
            "event_type": "document.uploaded",
            "document_id": input.document_id,
            "workspace_id": input.workspace_id,
            "user_id": input.user_id,
            "filename": input.filename,
            "original_filename": input.original_filename,
            "content_type": input.content_type,
            "size_bytes": input.size_bytes,
            "storage_backend": input.storage_backend,
            "storage_path": input.storage_path,
            "storage_bucket": input.storage_bucket,
            "storage_url": input.storage_url,
            "timestamp": input.timestamp,
            # A retry must keep the per-document chunking override (#198) and
            # the producer trace id (#411), or it silently changes behaviour.
            "chunking_strategy": input.chunking_strategy,
            "correlation_id": input.correlation_id,
            # Same for the uploader and the source link: without them a retried
            # document lost both (#370).
            "uploaded_by": input.uploaded_by,
            "source_url": input.source_url,
        }

    async def _record_dead_letter_best_effort(
        self,
        input: DocumentIngestionInput,
        workflow_run_id: str,
        error_message: str,
    ) -> None:
        """Record a terminal failure in the dead-letter table (best-effort).

        Must never raise: a failure to record the dead-letter row must not mask
        the original workflow error (#8). Swallows and logs any exception.
        """
        try:
            await workflow.execute_activity(
                record_dead_letter,
                RecordDeadLetterInput(
                    document_id=input.document_id,
                    workspace_id=input.workspace_id,
                    user_id=input.user_id,
                    workflow_run_id=workflow_run_id,
                    original_message=self._reconstruct_original_message(input),
                    error_message=error_message,
                    error_type=self._classify_error(error_message),
                ),
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(
                    maximum_attempts=2,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=5),
                    backoff_coefficient=2.0,
                ),
            )
        except Exception:
            workflow.logger.warning("Failed to record dead-letter job (non-fatal)")

    async def _resolve_dead_letter_best_effort(self, document_id: str) -> None:
        """Mark this document's outstanding dead-letter rows resolved
        (best-effort). Called only from the workflow's SUCCESS path.

        #249: before this existed, nothing ever wrote status='resolved' to
        dead_letter_jobs -- a job whose retry fully succeeded (new workflow
        ran, document reached 'processed', searchable again) sat at
        status='retrying' forever, indistinguishable from a retry still in
        flight or one that silently failed. Keyed on document_id (not a
        dead-letter job id) per the design: a successful ingestion of
        document X genuinely resolves X's outstanding dead-letter rows, and
        this avoids threading a job id through the re-published message
        payload -- see ResolveDeadLetterJobsInput's docstring.

        #287 widened what "outstanding" means from 'retrying' alone to
        'pending' as well. document_id is stable across a corrective
        re-upload (same workspace + filename reuses the id even when the
        bytes changed), so a 'pending' row from the ORIGINAL failure
        describes a document THIS run has just repaired -- leaving it
        pending kept the default dead-letter listing reporting a healthy
        document as broken, and left its Retry button armed with a stale
        payload.

        Temporal determinism: a workflow cannot touch the database directly,
        so this write is routed through an activity exactly like
        ``_record_dead_letter_best_effort`` below.

        Best-effort / log-and-swallow (#249, mirrors ``_record_dead_letter_
        best_effort`` and ``_publish_completion_best_effort``): this is an
        observability/recovery side-channel, not the source of truth for
        whether ingestion succeeded -- per AGENTS.md, log-and-swallow is
        acceptable here specifically BECAUSE a failure to mark a dead-letter
        row resolved must never fail an otherwise-successful ingestion. It
        does not leave persistent state that CONTRADICTS the response (the
        document itself is genuinely processed either way); at worst a
        dead-letter row stays unresolved a little longer, which is the
        pre-#249 status quo, not a regression.
        """
        try:
            await workflow.execute_activity(
                resolve_dead_letter_jobs,
                ResolveDeadLetterJobsInput(document_id=document_id),
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(
                    maximum_attempts=2,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=5),
                    backoff_coefficient=2.0,
                ),
            )
        except Exception:
            workflow.logger.warning("Failed to resolve dead-letter jobs for document (non-fatal)")

    async def _publish_completion_best_effort(
        self,
        input: DocumentIngestionInput,
        *,
        success: bool,
        chunks_created: int = 0,
        error: str | None = None,
        processing_time_ms: int = 0,
    ) -> None:
        """Publish the document.processed/document.failed completion event (#88).

        Worker mode starts this workflow fire-and-forget, so the workflow itself
        owns the completion contract (DocumentCompletionMessage on
        core.document.processed.v1) — downstream services build their document
        records from it. Transient MQ failures are retried by Temporal; if the
        policy is exhausted, the failure is logged but must not flip an
        otherwise-complete ingestion to failed.
        """
        try:
            await workflow.execute_activity(
                publish_completion,
                PublishCompletionInput(
                    document_id=input.document_id,
                    workspace_id=input.workspace_id,
                    user_id=input.user_id,
                    filename=input.filename,
                    original_filename=input.original_filename,
                    content_type=input.content_type,
                    size_bytes=input.size_bytes,
                    storage_backend=input.storage_backend,
                    storage_path=input.storage_path,
                    storage_bucket=input.storage_bucket,
                    storage_url=input.storage_url,
                    timestamp=input.timestamp,
                    success=success,
                    chunks_created=chunks_created,
                    error=error,
                    processing_time_ms=processing_time_ms,
                    # Echo the upload request's trace id (#411). Activity
                    # input only, so this is replay-safe.
                    correlation_id=input.correlation_id,
                ),
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(
                    maximum_attempts=PUBLISH_COMPLETION_MAX_ATTEMPTS,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=10),
                    backoff_coefficient=2.0,
                ),
            )
        except Exception:
            workflow.logger.warning("Failed to publish completion event (non-fatal)")

    @workflow.run
    async def run(self, input: DocumentIngestionInput) -> WorkflowResult:
        """Execute the document ingestion workflow.

        Args:
            input: DocumentIngestionInput with all document metadata

        Returns:
            WorkflowResult with success status and processing details
        """
        start_time = workflow.now()
        workflow_run_id = workflow.info().run_id
        # Deterministic, workflow-supplied (safe inside @workflow.run, unlike
        # datetime.now()) -- used to make the fencing CLAIM monotonic in
        # START order rather than commit order (#110 follow-up, migration
        # 017). See CreatePendingDocumentInput / DatabaseService
        # .create_pending_document's docstrings for the failure this closes.
        workflow_start_time = workflow.info().start_time

        # #230: capture terminal document failure, run finally cleanup, then
        # raise so Temporal close status is Failed (not Completed with a
        # success=False payload that monitoring never looks at).
        terminal_failure: ApplicationError | None = None

        # Must come before the claim below, which overwrites who owned the
        # document. Deliberately outside the try: an outdated replay changes
        # nothing, and a new dead-letter row here would make the old payload look
        # current. If the check itself cannot run, the workflow fails and the job
        # stays 'retrying', so it can be retried again.
        if input.dead_letter_job_id is not None and workflow.patched(_REPLAY_CHECK_PATCH_ID):
            stop_reason = await workflow.execute_activity(
                check_dead_letter_replay,
                input.dead_letter_job_id,
                start_to_close_timeout=timedelta(seconds=15),
                schedule_to_close_timeout=timedelta(minutes=10),
                retry_policy=RetryPolicy(maximum_interval=timedelta(seconds=30)),
            )
            if stop_reason:
                workflow.logger.info(f"Dead-letter replay stopped: {stop_reason}")
                return WorkflowResult(
                    document_id=input.document_id,
                    success=False,
                    error=f"Replay stopped: {stop_reason}",
                )

        try:
            # Create a minimal 'processing' row up front so the document is
            # observable via the status API before the store step; a failure in
            # fetch/extract/chunk then shows as 'failed', not 'not found' (#10).
            # ALSO claims this run's fencing token (active_run_id +
            # active_run_claimed_at, #110) -- this must run as early as
            # possible so a fresh run that just superseded a stale one
            # (TERMINATE_EXISTING) claims the document before the stale run's
            # own store step can commit. Best-effort: a create/claim failure
            # must not fail the workflow (unchanged from #10) -- but note the
            # residual risk this now carries is NOT symmetric with before
            # (#110 follow-up): pre-#110, a failed claim write was harmless
            # (nothing depended on it). Now, if THIS call's claim never lands
            # (both retry attempts fail) while an OLDER run's claim is still
            # on the row, THIS run's own later store commit will find
            # active_run_id pointing at that older, dead run and be fenced
            # out -- turning a ~15s transient DB blip at the very start of a
            # run into a guaranteed hard failure of a run that would
            # otherwise have succeeded minutes later. Only bites on a
            # RE-INDEX (a first-ever ingest has no prior claim to lose to;
            # active_run_id/active_run_claimed_at start NULL, which the fence
            # permits). Accepted for the same reason as before: a DB outage
            # severe enough to fail two lightweight single-row writes in a
            # row is very likely to also fail this run's later store step on
            # its own merits, so the dead-letter outcome is not novel, just
            # earlier.
            try:
                await workflow.execute_activity(
                    create_pending_document,
                    CreatePendingDocumentInput(
                        document_id=input.document_id,
                        workspace_id=input.workspace_id,
                        user_id=input.user_id,
                        filename=input.filename,
                        original_filename=input.original_filename,
                        content_type=input.content_type,
                        size_bytes=input.size_bytes,
                        storage_backend=input.storage_backend,
                        storage_path=input.storage_path,
                        workflow_run_id=workflow_run_id,
                        workflow_start_time=workflow_start_time,
                        storage_bucket=input.storage_bucket,
                        storage_url=input.storage_url,
                        uploaded_by=input.uploaded_by,
                    ),
                    start_to_close_timeout=timedelta(seconds=15),
                    retry_policy=RetryPolicy(
                        maximum_attempts=2,
                        initial_interval=timedelta(seconds=1),
                        maximum_interval=timedelta(seconds=5),
                        backoff_coefficient=2.0,
                    ),
                )
            except Exception:
                workflow.logger.warning("Failed to create/claim pending document row (non-fatal)")

            # Mark the document as 'processing' before heavy work begins.
            # Best-effort: a status-write failure must not fail the workflow.
            await self._set_status_best_effort(
                document_id=input.document_id,
                workspace_id=input.workspace_id,
                status="processing",
                workflow_run_id=workflow_run_id,
            )

            # Step 1: Ensure tenant infrastructure is ready (10%)
            self._current_step = "ensuring_tenant_ready"
            self._progress_percent = 5

            tenant_output = await workflow.execute_activity(
                ensure_tenant_ready,
                EnsureTenantInput(
                    workspace_id=input.workspace_id,
                    user_id=input.user_id,
                    workflow_run_id=workflow_run_id,
                    document_id=input.document_id,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(
                    maximum_attempts=3,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=10),
                    backoff_coefficient=2.0,
                ),
            )

            self._tenant_id = tenant_output.tenant_id
            self._progress_percent = 10

            # Step 2: Validate document in storage (30%)
            self._current_step = "fetching_document"

            await workflow.execute_activity(
                fetch_document,
                FetchDocumentInput(
                    document_id=input.document_id,
                    storage_backend=input.storage_backend,
                    storage_path=input.storage_path,
                    storage_bucket=input.storage_bucket,
                    storage_url=input.storage_url,
                    workflow_run_id=workflow_run_id,
                    workspace_id=input.workspace_id,
                ),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=FETCH_RETRY_POLICY,
            )

            self._progress_percent = 30

            # Step 3: Extract text from document (50%)
            self._current_step = "extracting_text"

            # #429: audio goes to the dedicated ASR task queue (see
            # src/temporal/task_queues.py) with a heartbeat_timeout. #446:
            # images go to the OCR one. Each patch marker is consulted only
            # for its own file type, so other histories are unchanged.
            # None = Temporal's default (the workflow's own task queue, no
            # heartbeat timeout), i.e. exactly the pre-#429 options.
            extract_task_queue: str | None = None
            extract_heartbeat_timeout: timedelta | None = None
            if _is_audio_content_type(
                input.content_type, input.original_filename
            ) and workflow.patched(_ASR_TASK_QUEUE_PATCH_ID):
                extract_task_queue = asr_task_queue(workflow.info().task_queue)
                extract_heartbeat_timeout = _AUDIO_EXTRACT_HEARTBEAT_TIMEOUT
            elif _is_ocr_image(input.content_type, input.original_filename) and workflow.patched(
                _OCR_TASK_QUEUE_PATCH_ID
            ):
                extract_task_queue = ocr_task_queue(workflow.info().task_queue)

            extract_output = await workflow.execute_activity(
                extract_text,
                ExtractTextInput(
                    workflow_run_id=workflow_run_id,
                    storage_backend=input.storage_backend,
                    storage_path=input.storage_path,
                    content_type=input.content_type,
                    original_filename=input.original_filename,
                    storage_bucket=input.storage_bucket,
                    storage_url=input.storage_url,
                    document_id=input.document_id,
                    workspace_id=input.workspace_id,
                ),
                start_to_close_timeout=_extract_timeout_for_content_type(
                    input.content_type, input.original_filename
                ),
                retry_policy=RetryPolicy(
                    maximum_attempts=3,
                    initial_interval=timedelta(seconds=2),
                    maximum_interval=timedelta(seconds=30),
                    backoff_coefficient=2.0,
                ),
                task_queue=extract_task_queue,
                heartbeat_timeout=extract_heartbeat_timeout,
            )

            self._progress_percent = 50

            # Step 4: Chunk text (60%)
            self._current_step = "chunking_text"

            # Pass per-document overrides through as-is (they may be None). The
            # chunk_text activity resolves None from settings — reading config in
            # @workflow.run is a Temporal determinism anti-pattern (#38).
            chunk_output = await workflow.execute_activity(
                chunk_text,
                ChunkTextInput(
                    workflow_run_id=workflow_run_id,
                    document_id=input.document_id,
                    strategy=input.chunking_strategy,
                    max_chunk_size=input.max_chunk_size,
                    chunk_overlap=input.chunk_overlap,
                    workspace_id=input.workspace_id,
                    # Format-aware chunking (#129): lets the activity resolve
                    # the registry chunking_hint when no explicit per-document
                    # strategy override was given.
                    content_type=input.content_type,
                    # Vertical pack (inherent#390): None for every workspace
                    # that hasn't opted into one -- unchanged dispatch.
                    vertical_pack=input.vertical_pack,
                ),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(
                    maximum_attempts=2,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=10),
                    backoff_coefficient=2.0,
                ),
            )

            self._chunks_created = chunk_output.chunk_count
            self._progress_percent = 60

            # Step 4b: Tag chunks (inherent#390 item 4) -- runs AFTER chunking,
            # only for a pack-bound workspace (vertical_pack is None for every
            # other document, in which case tag_chunks is a documented no-op).
            # Best-effort: a tagging failure must never fail the whole
            # document, since the untagged chunks are still perfectly usable.
            if input.vertical_pack:
                try:
                    await workflow.execute_activity(
                        tag_chunks,
                        TagChunksInput(
                            workflow_run_id=workflow_run_id,
                            document_id=input.document_id,
                            vertical_pack=input.vertical_pack,
                            document_metadata={"title": input.original_filename},
                        ),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=RetryPolicy(maximum_attempts=2),
                    )
                except Exception as tag_err:  # noqa: BLE001 - best-effort, see above
                    workflow.logger.warning(
                        "tag_chunks failed; continuing without tags",
                        error=str(tag_err),
                    )

            # Calculate processing time up to this point
            processing_time_ms = int((workflow.now() - start_time).total_seconds() * 1000)

            # Step 5: Store in PostgreSQL and Weaviate (parallel) (90%)
            self._current_step = "storing_document"

            store_input = StoreDocumentInput(
                workflow_run_id=workflow_run_id,
                document_id=input.document_id,
                workspace_id=input.workspace_id,
                user_id=input.user_id,
                filename=input.filename,
                original_filename=input.original_filename,
                content_type=input.content_type,
                size_bytes=input.size_bytes,
                storage_backend=input.storage_backend,
                storage_path=input.storage_path,
                text_length=extract_output.text_length,
                processing_time_ms=processing_time_ms,
                tenant_id=self._tenant_id,
                uploaded_by=input.uploaded_by,
                # Source link (inherent#391): carried through to the store
                # activities unchanged.
                source_url=input.source_url,
                # None for a run whose extract_text result predates this field.
                metadata=extract_output.metadata,
            )

            # Execute PostgreSQL and Weaviate storage in parallel
            pg_task = workflow.execute_activity(
                store_in_postgresql,
                store_input,
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(
                    maximum_attempts=5,
                    initial_interval=timedelta(seconds=2),
                    maximum_interval=timedelta(seconds=30),
                    backoff_coefficient=2.0,
                ),
            )

            # #228: budget scales with chunk count (embedding is O(batches)).
            # #229: longer initial interval spreads thundering-herd retries when
            # the TEI sidecar is saturated (Temporal also applies ~20% jitter).
            # #298: heartbeat_timeout pairs with per-batch heartbeating inside
            # the activity (weaviate.store_chunks_with_tenant) so a worker that
            # stops making progress is caught in roughly one batch's worst-case
            # retry window, independent of how large start_to_close_timeout is
            # for this document. That is what makes it safe to budget
            # start_to_close_timeout for large documents actually finishing
            # (STORE_MAX_TIMEOUT_SECONDS) rather than for bounding a hang.
            wv_task = workflow.execute_activity(
                store_in_weaviate,
                store_input,
                start_to_close_timeout=weaviate_store_timeout(chunk_output.chunk_count),
                heartbeat_timeout=weaviate_store_heartbeat_timeout(),
                retry_policy=RetryPolicy(
                    maximum_attempts=5,
                    initial_interval=timedelta(seconds=5),
                    maximum_interval=timedelta(seconds=60),
                    backoff_coefficient=2.0,
                ),
            )

            pg_result, wv_result = await asyncio.gather(pg_task, wv_task)

            self._progress_percent = 90

            # Check storage results
            if not pg_result.success:
                # PostgreSQL storage is critical
                pg_error = f"PostgreSQL storage failed: {pg_result.error}"
                await self._set_status_best_effort(
                    document_id=input.document_id,
                    workspace_id=input.workspace_id,
                    status="failed",
                    workflow_run_id=workflow_run_id,
                    error_message=pg_error,
                )
                await self._record_dead_letter_best_effort(
                    input=input,
                    workflow_run_id=workflow_run_id,
                    error_message=pg_error,
                )
                await self._publish_completion_best_effort(
                    input,
                    success=False,
                    error=pg_error,
                    processing_time_ms=processing_time_ms,
                )
                terminal_failure = _document_failure(pg_error)

            # Weaviate stores the embeddings that semantic/hybrid search reads.
            # PG is the truth layer (chunk text is durable), but a doc with no
            # vectors in Weaviate is invisible to the search API — the customer
            # sees status=ready and gets zero results.
            #
            # Decision: fail the workflow on Weaviate failure so the doc is
            # marked failed in PG (chunk_count stays the new value but status
            # transitions to "failed"). Customers can re-upload; ops can see
            # the problem in the dashboard. PG-only "ghost" docs are worse
            # than a clear failure.
            elif not wv_result.success:
                wv_error = f"Weaviate storage failed: {wv_result.error}"
                workflow.logger.error(wv_error)
                await self._set_status_best_effort(
                    document_id=input.document_id,
                    workspace_id=input.workspace_id,
                    status="failed",
                    workflow_run_id=workflow_run_id,
                    error_message=wv_error,
                )
                await self._record_dead_letter_best_effort(
                    input=input,
                    workflow_run_id=workflow_run_id,
                    error_message=wv_error,
                )
                await self._publish_completion_best_effort(
                    input,
                    success=False,
                    error=wv_error,
                    processing_time_ms=processing_time_ms,
                )
                terminal_failure = _document_failure(wv_error)

            else:

                # Step 6: Update workspace statistics (100%)
                self._current_step = "updating_stats"

                await workflow.execute_activity(
                    update_workspace_stats,
                    UpdateStatsInput(
                        workspace_id=input.workspace_id,
                        document_delta=1,
                        chunk_delta=chunk_output.chunk_count,
                        size_delta=input.size_bytes,
                        workflow_run_id=workflow_run_id,
                        document_id=input.document_id,
                    ),
                    start_to_close_timeout=timedelta(seconds=15),
                    retry_policy=RetryPolicy(
                        maximum_attempts=3,
                        initial_interval=timedelta(seconds=1),
                        maximum_interval=timedelta(seconds=5),
                        backoff_coefficient=2.0,
                    ),
                )

                self._current_step = "completed"
                self._progress_percent = 100

                # Calculate final processing time
                final_processing_time_ms = int((workflow.now() - start_time).total_seconds() * 1000)

                # Best-effort: this run genuinely succeeded, so resolve any
                # outstanding 'retrying' dead-letter rows for this document
                # (#249). This is the ONLY point in the workflow where a run
                # completes successfully -- the PostgreSQL/Weaviate failure
                # branches above and the outer except block below are all
                # terminal FAILURES that dead-letter (not resolve) the run,
                # and there is no partial/degraded-success path in this
                # workflow (both storage backends must succeed to reach here).
                await self._resolve_dead_letter_best_effort(document_id=input.document_id)

                # Tell the platform the document is ready (#88) — downstream
                # consumers finalize their document records from this event.
                await self._publish_completion_best_effort(
                    input,
                    success=True,
                    chunks_created=chunk_output.chunk_count,
                    processing_time_ms=final_processing_time_ms,
                )

                return WorkflowResult(
                    document_id=input.document_id,
                    success=True,
                    chunks_created=chunk_output.chunk_count,
                    processing_time_ms=final_processing_time_ms,
                )

        except Exception as e:
            self._current_step = "failed"
            processing_time_ms = int((workflow.now() - start_time).total_seconds() * 1000)

            # `workflow.execute_activity` wraps the activity's real exception
            # in a Temporal `ActivityError` whose OWN message is always the
            # generic, hardcoded "Activity task failed" -- the SDK puts the
            # actual cause (e.g. the `ApplicationError` `_extract_pdf_text`
            # raises, or the `ApplicationError` type name/message any other
            # activity raises) on `.cause`. Interpolating `e` directly (as
            # every site below originally did) throws away all diagnostic
            # content: the document's `error_message`, the dead-letter row,
            # the completion event, and the workflow result would all read
            # "Activity task failed" for every failure, indistinguishable
            # from each other -- and `_classify_error` below matches none of
            # its keywords against that generic string, so every one of
            # these failures classified as "unknown" and never surfaced via
            # `GET /dead-letter?error_type=extraction_failed` (etc). Same
            # defect, same fix as `chunk_edit.py`'s `cause_message` (see that
            # module's comment for the fuller trap explanation) -- this
            # workflow never got the equivalent treatment.
            cause_message = str(getattr(e, "cause", None) or e)

            workflow.logger.error(f"Workflow failed: {cause_message}")

            # Best-effort: mark the document as failed so it isn't stuck
            # in 'processing'. A status-write failure must not mask the
            # original error.
            await self._set_status_best_effort(
                document_id=input.document_id,
                workspace_id=input.workspace_id,
                status="failed",
                workflow_run_id=workflow_run_id,
                error_message=cause_message,
            )

            # Best-effort: record the terminal failure in the dead-letter table
            # so it can be retried via the dead-letter API (#8). Must not mask
            # the original error.
            await self._record_dead_letter_best_effort(
                input=input,
                workflow_run_id=workflow_run_id,
                error_message=cause_message,
            )

            # Tell the platform the document failed (#88).
            await self._publish_completion_best_effort(
                input,
                success=False,
                error=cause_message,
                processing_time_ms=processing_time_ms,
            )

            # Do not return WorkflowResult(success=False): that Completes the
            # workflow in Temporal (#230). Raise after finally cleanup instead.
            terminal_failure = _document_failure(cause_message)

        finally:
            # Always clean up staging data
            try:
                await workflow.execute_activity(
                    cleanup_staging,
                    CleanupStagingInput(workflow_run_id=workflow_run_id),
                    start_to_close_timeout=timedelta(seconds=15),
                    retry_policy=RetryPolicy(
                        maximum_attempts=2,
                        initial_interval=timedelta(seconds=1),
                        maximum_interval=timedelta(seconds=5),
                        backoff_coefficient=2.0,
                    ),
                )
            except Exception:
                workflow.logger.warning("Failed to clean up staging data")

        if terminal_failure is not None:
            raise terminal_failure

        # Unreachable: success returns inside try; failure raises above.
        raise RuntimeError("DocumentIngestionWorkflow exited without result or failure")
