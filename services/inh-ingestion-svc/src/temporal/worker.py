"""Temporal worker configuration and execution.

This module configures and runs the Temporal worker that executes
document ingestion workflows and activities.

Supports dual-namespace operation:
- **default** namespace: document ingestion workflows
- **audit** namespace: audit log write workflows
"""

import asyncio
import contextlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import Worker

from src.config.settings import Settings
from src.temporal.activities import (
    cancel_inflight_ingestion,
    chunk_conversation,
    chunk_text,
    claim_conversation_run,
    cleanup_staging,
    count_uploaded_files,
    create_pending_document,
    ensure_tenant_ready,
    extract_text,
    fetch_document,
    find_stored_turns,
    mark_workspace_purged,
    mark_workspace_purging,
    publish_completion,
    publish_workspace_purged,
    purge_audit_logs,
    purge_postgres_documents,
    purge_postgres_side_tables,
    purge_uploaded_files,
    purge_weaviate_collection,
    record_chunk_edit_weaviate_failure,
    record_dead_letter,
    record_purge_receipt,
    redact_turns,
    resolve_dead_letter_jobs,
    revoke_workspace_api_keys,
    set_document_status,
    store_in_postgresql,
    store_in_weaviate,
    tag_chunks,
    update_chunk_postgresql,
    update_chunk_weaviate,
    update_turn_tags,
    update_workspace_stats,
    verify_purge,
)
from src.temporal.activities.audit_activities import (
    emit_audit_metric,
    validate_audit_event,
    write_audit_log_to_mongo,
)
from src.temporal.activities.dead_letter import check_dead_letter_replay
from src.temporal.task_queues import (
    ASR_WORKER_MAX_CONCURRENT_ACTIVITIES,
    asr_task_queue,
    ocr_task_queue,
)
from src.temporal.workflows import (
    ChunkEditWorkflow,
    ConversationMemoryWorkflow,
    DocumentIngestionWorkflow,
    PurgeWorkspaceWorkflow,
)
from src.temporal.workflows.audit_log import WriteAuditLogWorkflow

logger = structlog.get_logger(__name__)


# Process-level claim: transcription and OCR are limited per process, so a
# second poller in the same process would make its files wait inside their own
# StartToClose timeout (#429, #446). Worker mode with INGESTION_API_KEY starts
# both run_temporal_worker and the API lifespan's TemporalWorkerManager; only
# the first caller gets these workers.
# (The duplicated *ingestion* worker in that mode is pre-existing and out of
# scope here.)
_media_workers_claimed = False


def _release_media_workers_claim() -> None:
    global _media_workers_claimed
    _media_workers_claimed = False


def _create_media_workers(client: Client, settings: Settings) -> list[Worker]:
    """Workers for the audio-transcription (#429) and image-OCR (#446) queues.

    Each polls its own queue for ``extract_text`` only and takes no more files
    than it can process at once. Waiting files therefore stay on the Temporal
    server (schedule-to-start) instead of using up their own StartToClose
    timeout or the main worker's activity slots. They run in the same process
    as the ingestion worker -- no extra container -- so adding replicas scales
    them too. See src/temporal/task_queues.py.

    Returns an empty list when this process already owns them.
    """
    global _media_workers_claimed
    if _media_workers_claimed:
        logger.info("ASR and OCR workers already running in this process; not starting more")
        return []
    # Claim only after construction succeeds, so a failing Worker() cannot
    # strand the claim. Whoever receives the workers owns the claim and must
    # call _release_media_workers_claim() on every later failure/shutdown path.
    workers = [
        Worker(
            client,
            task_queue=task_queue,
            activities=[extract_text],
            max_concurrent_activities=max_concurrent,
        )
        for task_queue, max_concurrent in (
            (asr_task_queue(settings.temporal_task_queue), ASR_WORKER_MAX_CONCURRENT_ACTIVITIES),
            (ocr_task_queue(settings.temporal_task_queue), settings.ocr_max_concurrency),
        )
    ]
    _media_workers_claimed = True
    return workers


# All activities registered with the ingestion worker
_ALL_ACTIVITIES: list[Callable[..., Any]] = [
    create_pending_document,
    ensure_tenant_ready,
    fetch_document,
    extract_text,
    chunk_text,
    store_in_postgresql,
    store_in_weaviate,
    set_document_status,
    update_workspace_stats,
    cleanup_staging,
    update_chunk_postgresql,
    update_chunk_weaviate,
    record_chunk_edit_weaviate_failure,
    check_dead_letter_replay,
    record_dead_letter,
    resolve_dead_letter_jobs,
    publish_completion,
    # Conversation ingestion (#306, #307, #444, #445, #449)
    redact_turns,
    chunk_conversation,
    claim_conversation_run,
    find_stored_turns,
    update_turn_tags,
    # Vertical pack tagging (inherent#390)
    tag_chunks,
    # Workspace purge (inherent#395)
    mark_workspace_purging,
    mark_workspace_purged,
    cancel_inflight_ingestion,
    purge_postgres_documents,
    purge_postgres_side_tables,
    revoke_workspace_api_keys,
    purge_weaviate_collection,
    purge_audit_logs,
    purge_uploaded_files,
    count_uploaded_files,
    verify_purge,
    record_purge_receipt,
    publish_workspace_purged,
]

# All workflows registered with the ingestion worker
_ALL_WORKFLOWS = [
    DocumentIngestionWorkflow,
    ChunkEditWorkflow,
    ConversationMemoryWorkflow,
    PurgeWorkspaceWorkflow,
]

# Audit namespace activities and workflows
_AUDIT_ACTIVITIES: list[Callable[..., Any]] = [
    validate_audit_event,
    write_audit_log_to_mongo,
    emit_audit_metric,
]

_AUDIT_WORKFLOWS = [
    WriteAuditLogWorkflow,
]


# Younger runs are not checked, to save Temporal calls: a run that ends normally
# deletes its own staging rows long before this.
_STAGING_MIN_AGE = timedelta(hours=1)

# When Temporal no longer knows a run at all (its history passed the namespace
# retention, or Temporal was reset), delete its rows only after this long.
_STAGING_UNKNOWN_RUN_AGE = timedelta(days=7)


async def _staging_run_has_ended(client: Client, run_id: str, created_at: datetime) -> bool:
    """Ask Temporal whether the run that wrote these staging rows is over."""
    async for execution in client.list_workflows(f'RunId = "{run_id}"'):
        return execution.status not in (None, WorkflowExecutionStatus.RUNNING)
    return created_at < datetime.now(UTC) - _STAGING_UNKNOWN_RUN_AGE


async def _cleanup_stale_staging(settings: Settings, client: Client) -> None:
    """Delete staging rows left behind by runs that ended without their cleanup.

    Asks Temporal instead of using an age limit (#370). No age proves that a run
    is over: one Weaviate store attempt may take 2 hours and there are 5, audio
    extraction may take 3 x 1 hour, and an activity can wait on a busy task queue
    without any limit. Deleting the rows of an open run makes its next activity
    retry fail. If Temporal cannot be reached, nothing is deleted.

    Called once at worker startup (below) AND repeatedly by
    _periodic_staging_cleanup -- see that function's docstring for why a
    startup-only sweep is not sufficient (#110 blocker 2).
    """
    try:
        from src.services.staging import StagingService

        staging = StagingService(settings)
        staging.connect()
        try:
            deleted = 0
            for run_id, created_at in staging.list_old_runs(_STAGING_MIN_AGE):
                if await _staging_run_has_ended(client, run_id, created_at):
                    staging.cleanup(run_id)
                    deleted += 1
            if deleted > 0:
                logger.info("Cleaned stale staging rows", runs=deleted)
        finally:
            staging.disconnect()
    except Exception as e:
        # Non-fatal: the next pass tries again.
        logger.warning("Staging cleanup skipped", error=str(e))


async def _ingestion_is_open(client: Client, document_id: str) -> bool:
    """Whether Temporal has an open ingestion run for this document."""
    try:
        description = await client.get_workflow_handle(f"ingest-{document_id}").describe()
    except RPCError as e:
        if e.status == RPCStatusCode.NOT_FOUND:
            return False
        raise
    return description.status in (None, WorkflowExecutionStatus.RUNNING)


async def _delete_expired_failed_chunks(settings: Settings, client: Client) -> None:
    """Delete stored chunks of failed runs after the retention period (#454).

    Off unless FAILED_CHUNK_RETENTION_DAYS is set. PostgreSQL decides which
    documents qualify; on top of that there must be no open run and no vectors
    in Weaviate, because search reads neighbouring chunks of every hit from
    PostgreSQL. If any check fails, the chunks are kept until the next pass.
    """
    from src.temporal.shared_services import get_db_service, get_weaviate_service

    try:
        days = settings.failed_chunk_retention_days
        if days <= 0:
            return
        db_service, weaviate_service = get_db_service(), get_weaviate_service()
        for doc in await db_service.list_expired_failed_chunk_documents(days):
            try:
                if await _ingestion_is_open(client, doc["document_id"]):
                    continue
                # Every writer of vectors changes PostgreSQL first, so the delete
                # below also notices vectors written after this count.
                if await asyncio.to_thread(weaviate_service.count_document_chunks, **doc):
                    continue
                await db_service.delete_expired_failed_chunks(doc["document_id"], days)
            except Exception as e:
                logger.warning(
                    "Kept chunks of a failed run", document_id=doc["document_id"], error=str(e)
                )
    except Exception as e:
        logger.warning("Failed-chunk retention skipped", error=str(e))


# How often the periodic staging sweep (below) runs, in addition to the
# one-shot startup sweep. #110's TERMINATE_EXISTING conflict policy lets a
# fresh re-index terminate a still-open prior run; termination closes a
# workflow execution server-side WITHOUT delivering another workflow task,
# so that run's `finally: cleanup_staging` (document_ingestion.py) never
# executes -- unlike a normal completion, failure, or even a *cancellation*
# (which the workflow's own try/except/finally CAN observe and run). Before
# #110, the only way to orphan a staging row was a hard worker crash, and
# `_cleanup_stale_staging` only ran again on the next startup -- fine for
# that case. After #110, a superseded re-index is a ROUTINE event on an
# otherwise-healthy, long-running worker, so relying on "the worker happens
# to restart" leaves each superseded run's `extracted_text` + `chunks` rows
# (the very payloads staging exists for because they exceed Temporal's 4MB
# limit -- see services/staging.py) stranded indefinitely. This interval
# task makes the sweep actually periodic, independent of worker restarts.
_STAGING_SWEEP_INTERVAL_SECONDS = 900  # 15 minutes


async def _periodic_staging_cleanup(
    settings: Settings,
    client: Client,
    interval_seconds: float = _STAGING_SWEEP_INTERVAL_SECONDS,
) -> None:
    """Run the staging sweep and failed-chunk retention on an interval until cancelled.

    Callers own the task's lifecycle: create with asyncio.create_task, cancel
    (and await, suppressing CancelledError) on shutdown -- see run_worker's
    `finally` and TemporalWorkerManager.stop().
    """
    while True:
        await asyncio.sleep(interval_seconds)
        await _cleanup_stale_staging(settings, client)
        await _delete_expired_failed_chunks(settings, client)


# Often enough for an alert on the backlog; both queries only read rows that are
# still unresolved.
_DEAD_LETTER_INTERVAL_SECONDS = 60


async def _maintain_dead_letters() -> None:
    """Close outdated dead-letter rows, then refresh the backlog gauge (#370).

    Never raises: on an error the gauge keeps its last value until the next pass.
    """
    from src.services.metrics import DEAD_LETTER_JOBS
    from src.temporal.shared_services import get_db_service

    try:
        db_service = get_db_service()
        await db_service.reconcile_dead_letter_jobs()
        counts = await db_service.count_unresolved_dead_letter_jobs()
        for (status, kind), total in counts.items():
            DEAD_LETTER_JOBS.labels(status=status, kind=kind).set(total)
    except Exception as e:
        logger.warning("Dead-letter maintenance failed", error=str(e))


async def _periodic_dead_letter_maintenance(
    interval_seconds: float = _DEAD_LETTER_INTERVAL_SECONDS,
) -> None:
    """Run _maintain_dead_letters now and then on an interval until cancelled."""
    while True:
        await _maintain_dead_letters()
        await asyncio.sleep(interval_seconds)


async def _stop_background_tasks(*tasks: asyncio.Task) -> None:
    """Cancel the periodic tasks and wait until they have stopped."""
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def create_temporal_client(settings: Settings) -> Client:
    """Create and configure a Temporal client.

    Args:
        settings: Application settings with Temporal configuration

    Returns:
        Connected Temporal client
    """
    logger.info(
        "Connecting to Temporal server",
        host=settings.temporal_host,
        namespace=settings.temporal_namespace,
    )

    client = await Client.connect(
        settings.temporal_host,
        namespace=settings.temporal_namespace,
    )

    logger.info("Connected to Temporal server")
    return client


async def create_audit_temporal_client(settings: Settings) -> Client:
    """Create a Temporal client for the audit namespace.

    Args:
        settings: Application settings

    Returns:
        Connected Temporal client for the audit namespace
    """
    logger.info(
        "Connecting to Temporal server (audit namespace)",
        host=settings.temporal_host,
        namespace=settings.temporal_audit_namespace,
    )

    client = await Client.connect(
        settings.temporal_host,
        namespace=settings.temporal_audit_namespace,
    )

    logger.info("Connected to Temporal server (audit namespace)")
    return client


async def run_worker(
    settings: Settings,
    shutdown_event: asyncio.Event | None = None,
    *,
    audit_client: Client | None = None,
) -> None:
    """Run the Temporal workers (ingestion + audit).

    This function:
    1. Initializes shared service registry (long-lived connection pools)
    2. Cleans up stale staging rows from crashed workflows
    3. Connects to Temporal server (default + audit namespaces)
    4. Registers workflows and activities on both workers
    5. Starts processing tasks from both queues concurrently
    6. Handles graceful shutdown and service cleanup

    Args:
        settings: Application settings
        shutdown_event: Optional event to signal shutdown
        audit_client: Pre-created audit Temporal client (used when
            the caller needs access to it before the worker starts)
    """
    from src.temporal import shared_services

    # Initialize shared connection pools for activities
    shared_services.initialize(settings)

    # Connect to Weaviate now instead of on the first document, so its warning
    # about unstamped collections shows at startup (#408). An unavailable
    # Weaviate returns None here and is retried by the first activity.
    await asyncio.to_thread(shared_services.get_weaviate_service)

    client = await create_temporal_client(settings)

    # Clean up stale staging rows on startup, then keep sweeping periodically
    # for the lifetime of this worker (#110 blocker 2) -- a startup-only
    # sweep is not sufficient once a terminated (superseded) workflow can
    # orphan staging rows during normal operation, not only on a crash.
    await _cleanup_stale_staging(settings, client)
    staging_sweep_task = asyncio.create_task(_periodic_staging_cleanup(settings, client))
    dead_letter_task = asyncio.create_task(_periodic_dead_letter_maintenance())

    # Registered so the cancel_inflight_ingestion purge activity (inherent#395)
    # can cancel a sibling workflow without opening a second gRPC channel.
    shared_services.set_temporal_client(client)

    # Create ingestion worker.
    # Concurrency limits (#18 backpressure): cap in-flight activities and
    # workflow tasks so a burst of async workflow starts can't overwhelm the
    # worker. This is the real throughput bound now that MQ consumption is
    # non-blocking.
    ingestion_worker = Worker(
        client,
        task_queue=settings.temporal_task_queue,
        workflows=_ALL_WORKFLOWS,
        activities=_ALL_ACTIVITIES,
        max_concurrent_activities=settings.temporal_max_concurrent_activities,
        max_concurrent_workflow_tasks=settings.temporal_max_concurrent_workflow_tasks,
    )

    media_workers = _create_media_workers(client, settings)

    logger.info(
        "Starting Temporal ingestion worker",
        task_queue=settings.temporal_task_queue,
        asr_task_queue=asr_task_queue(settings.temporal_task_queue),
        ocr_task_queue=ocr_task_queue(settings.temporal_task_queue),
        workflows=[w.__name__ for w in _ALL_WORKFLOWS],
        activities=[a.__name__ if hasattr(a, "__name__") else str(a) for a in _ALL_ACTIVITIES],
    )

    # Create audit worker (dual namespace).
    # If audit setup fails, clean up already-initialized resources
    # (shared services, plus drop references to any clients we created)
    # before re-raising so the caller doesn't leak connection pools.
    # Temporal Client has no explicit close() — its gRPC channel is
    # released when the object is garbage-collected.
    audit_client_created_here = False
    try:
        if audit_client is None:
            audit_client = await create_audit_temporal_client(settings)
            audit_client_created_here = True

        audit_worker = Worker(
            audit_client,
            task_queue=settings.temporal_audit_task_queue,
            workflows=_AUDIT_WORKFLOWS,
            activities=_AUDIT_ACTIVITIES,
        )
    except Exception:
        logger.error(
            "Failed to start audit worker; cleaning up partial state",
            audit_client_created_here=audit_client_created_here,
            exc_info=True,
        )
        # Await the cancellation (consistent with the other two cancel sites
        # in this file, #110 follow-up review item 7) -- cancel() alone only
        # schedules cancellation, it doesn't wait for the task to actually
        # stop. Harmless either way here (the task just stops sweeping), but
        # inconsistency invites someone to later "fix" one site and miss the
        # others.
        await _stop_background_tasks(staging_sweep_task, dead_letter_task)
        try:
            shared_services.shutdown()
        except Exception:
            logger.debug("Error shutting down shared_services during cleanup", exc_info=True)
        # Drop references so the gRPC channels can be GC'd
        audit_client = None
        if media_workers:
            _release_media_workers_claim()
        raise

    logger.info(
        "Starting Temporal audit worker",
        task_queue=settings.temporal_audit_task_queue,
        workflows=[w.__name__ for w in _AUDIT_WORKFLOWS],
        activities=[a.__name__ if hasattr(a, "__name__") else str(a) for a in _AUDIT_ACTIVITIES],
    )

    try:
        if shutdown_event:
            async with contextlib.AsyncExitStack() as stack:
                for w in (ingestion_worker, *media_workers, audit_worker):
                    await stack.enter_async_context(w)
                await shutdown_event.wait()
                logger.info("Shutdown signal received, stopping workers...")
        else:
            # Run all workers concurrently
            await asyncio.gather(
                *(w.run() for w in (ingestion_worker, *media_workers, audit_worker))
            )
    finally:
        if media_workers:
            _release_media_workers_claim()
        await _stop_background_tasks(staging_sweep_task, dead_letter_task)
        shared_services.shutdown()

    logger.info("Temporal workers stopped")


class TemporalWorkerManager:
    """Manager for Temporal worker lifecycle.

    Provides methods for starting, stopping, and managing the
    Temporal worker in various deployment scenarios.

    Uses a shutdown event instead of hard-cancellation so that
    in-flight activities can drain gracefully before the worker stops.
    """

    def __init__(self, settings: Settings):
        """Initialize worker manager.

        Args:
            settings: Application settings
        """
        self.settings = settings
        self._client: Client | None = None
        self._audit_client: Client | None = None
        self._worker: Worker | None = None
        self._media_workers: list[Worker] = []
        self._audit_worker: Worker | None = None
        self._worker_task: asyncio.Task | None = None
        self._shutdown_event: asyncio.Event | None = None
        self._staging_sweep_task: asyncio.Task | None = None
        self._dead_letter_task: asyncio.Task | None = None

    async def start(self) -> None:
        """Start the Temporal workers (ingestion + audit)."""
        if self._worker_task is not None:
            logger.warning("Worker already running")
            return

        from src.temporal import shared_services

        # Initialize shared connection pools for activities
        shared_services.initialize(self.settings)

        # Same as run_worker: show the unstamped-collections warning now (#408).
        await asyncio.to_thread(shared_services.get_weaviate_service)

        self._client = await create_temporal_client(self.settings)

        # Clean up stale staging rows on startup, then keep sweeping
        # periodically for as long as this manager runs (#110 blocker 2) --
        # see _periodic_staging_cleanup's docstring for why a startup-only
        # sweep no longer bounds the leak once TERMINATE_EXISTING can
        # supersede (and thus orphan the staging of) a workflow run.
        await _cleanup_stale_staging(self.settings, self._client)
        self._staging_sweep_task = asyncio.create_task(
            _periodic_staging_cleanup(self.settings, self._client)
        )
        self._dead_letter_task = asyncio.create_task(_periodic_dead_letter_maintenance())

        self._audit_client = await create_audit_temporal_client(self.settings)
        shared_services.set_temporal_client(self._client)

        self._worker = Worker(
            self._client,
            task_queue=self.settings.temporal_task_queue,
            workflows=_ALL_WORKFLOWS,
            activities=_ALL_ACTIVITIES,
            max_concurrent_activities=self.settings.temporal_max_concurrent_activities,
            max_concurrent_workflow_tasks=self.settings.temporal_max_concurrent_workflow_tasks,
        )

        self._media_workers = _create_media_workers(self._client, self.settings)

        try:
            self._audit_worker = Worker(
                self._audit_client,
                task_queue=self.settings.temporal_audit_task_queue,
                workflows=_AUDIT_WORKFLOWS,
                activities=_AUDIT_ACTIVITIES,
            )

            self._shutdown_event = asyncio.Event()
            self._worker_task = asyncio.create_task(
                self._run_with_shutdown(
                    self._worker, self._media_workers, self._audit_worker, self._shutdown_event
                )
            )
        except BaseException:
            # We own the claim until _run_with_shutdown takes over.
            if self._media_workers:
                _release_media_workers_claim()
                self._media_workers = []
            raise

        logger.info(
            "Temporal workers started",
            ingestion_queue=self.settings.temporal_task_queue,
            asr_queue=asr_task_queue(self.settings.temporal_task_queue),
            ocr_queue=ocr_task_queue(self.settings.temporal_task_queue),
            audit_queue=self.settings.temporal_audit_task_queue,
        )

    async def _run_with_shutdown(
        self,
        worker: Worker,
        media_workers: list[Worker],
        audit_worker: Worker,
        shutdown_event: asyncio.Event,
    ) -> None:
        """Run the ingestion, ASR/OCR (#429, #446) and audit workers with graceful shutdown.

        Uses ``async with`` so the Temporal SDK properly drains
        in-flight activities before exiting.
        """
        try:
            async with contextlib.AsyncExitStack() as stack:
                for w in (worker, *media_workers, audit_worker):
                    await stack.enter_async_context(w)
                await shutdown_event.wait()
                logger.info("Shutdown signal received, draining workers...")
        finally:
            if media_workers:
                _release_media_workers_claim()

    async def stop(self) -> None:
        """Stop the Temporal worker gracefully.

        Sets the shutdown event to signal the worker to drain in-flight
        activities, then waits for the worker task to complete.
        """
        if self._worker_task is None:
            return

        logger.info("Stopping Temporal worker...")

        # Signal graceful shutdown (worker drains in-flight activities)
        if self._shutdown_event:
            self._shutdown_event.set()

        try:
            await self._worker_task
        except asyncio.CancelledError:
            pass

        for task in (self._staging_sweep_task, self._dead_letter_task):
            if task is not None:
                await _stop_background_tasks(task)
        self._staging_sweep_task = None
        self._dead_letter_task = None

        self._worker_task = None
        self._worker = None
        if self._media_workers:
            _release_media_workers_claim()
        self._media_workers = []
        self._audit_worker = None
        self._client = None
        self._audit_client = None
        self._shutdown_event = None

        # Clean up shared connection pools
        from src.temporal import shared_services

        shared_services.shutdown()

        logger.info("Temporal worker stopped")

    async def get_client(self) -> Client:
        """Get or create a Temporal client.

        Returns:
            Temporal client instance
        """
        if self._client is None:
            self._client = await create_temporal_client(self.settings)
        return self._client

    @property
    def is_running(self) -> bool:
        """Check if worker is running."""
        return self._worker_task is not None and not self._worker_task.done()


# Global worker manager instance (for use in main.py)
_worker_manager: TemporalWorkerManager | None = None


def get_worker_manager(settings: Settings) -> TemporalWorkerManager:
    """Get or create the global worker manager.

    Args:
        settings: Application settings

    Returns:
        TemporalWorkerManager instance
    """
    global _worker_manager
    if _worker_manager is None:
        _worker_manager = TemporalWorkerManager(settings)
    return _worker_manager
