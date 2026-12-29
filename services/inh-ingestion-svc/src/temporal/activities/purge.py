"""Activities backing `PurgeWorkspaceWorkflow` (inherent#395).

Operator-triggered, idempotent purge of everything a workspace left
behind, for data-deletion commitments (pilot end, customer request). Each
activity below is safe to re-run: every delete is a plain
``WHERE workspace_id = ...`` (or, for Weaviate, "delete the collection if
it still exists") so a retry after a step already ran just does nothing
the second time.

Store coverage (see the workflow module docstring for ordering):
  - Postgres: processed_documents + document_chunks (FK cascade),
    dead_letter_jobs, ingestion_events, redaction_audit,
    workspace_stats_ledger, the (public-api-owned) eval_* tables, and
    workspace_metadata itself.
  - Weaviate: the workspace's whole collection.
  - Mongo: audit_logs referencing the workspace (default; skippable via
    `retain_audit_logs`).
  - Object storage: the original files that inh-public-api-svc uploads under
    ``<workspace_id>/`` (see uploaded_files.py).
  - API keys: revoked, not deleted (see `revoke_api_keys`'s docstring).

NOT covered: files whose key public-api could not have written (they stay, and
are counted if they are under ``<workspace_id>/``), and files in any bucket but
the configured one.

Explicitly OUT of scope, and why (see also CHANGELOG/docs): there is no
per-workspace Redis/Valkey state to purge, the ingestion_staging table is keyed by
`workflow_run_id`/self-cleaning on workflow completion (not workspace_id),
and the Redis/Valkey message queue is a transient, topic-scoped stream with
no per-workspace keys. `cancel_inflight_ingestion` still covers the "stop
new writes" half of that staging table's story: cancelling in-flight
DocumentIngestionWorkflow runs stops them from writing MORE staging rows or
processed_documents/chunks for this workspace.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import structlog
from inh_contracts.events import CONTRACT_VERSION, WorkspacePurgedMessage
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from src.temporal.models import (
    ConversationMemoryInput,
    PurgeWorkspaceInput,
    UploadedFilesCheck,
)

if TYPE_CHECKING:
    from src.services.uploaded_files import UploadedFiles
    from src.services.weaviate import WeaviateService

logger = structlog.get_logger(__name__)


@activity.defn
async def mark_workspace_purging(input: PurgeWorkspaceInput) -> None:
    """Set the workspace's purge marker so `ensure_workspace_ready` refuses new ingest.

    Must run BEFORE any delete step below -- this is the "stop new writes
    first" half of the ordering the workflow enforces.
    """
    from src.temporal.shared_services import get_db_service

    db = get_db_service()
    await db.set_workspace_purge_status(input.workspace_id, "purging")
    logger.info("Marked workspace purging", workspace_id=input.workspace_id)


@activity.defn
async def mark_workspace_purged(input: PurgeWorkspaceInput) -> None:
    """Flip the purge marker to its terminal state, once every delete step has run."""
    from src.temporal.shared_services import get_db_service

    db = get_db_service()
    await db.set_workspace_purge_status(input.workspace_id, "purged")
    logger.info("Marked workspace purged", workspace_id=input.workspace_id)


@activity.defn
async def cancel_inflight_ingestion(input: PurgeWorkspaceInput) -> int:
    """Stop every workflow that can still write into this workspace.

    Document ingestion workflows are found via PostgreSQL (documents still
    `pending`/`processing` in this workspace), not Temporal's visibility
    API: workflow ids are deterministic (``f"ingest-{document_id}"``,
    trigger.py) but not searchable by workspace_id without a custom search
    attribute this deployment does not register, and every in-flight
    document for the workspace already has a PostgreSQL row naming it. A
    workflow that has already finished (or a stale/deleted document_id) is
    a no-op cancel, caught below -- idempotent by construction, same as
    every other step here.

    Conversations: see `_stop_conversation_workflows`.

    Returns the number of workflows actually stopped (a handle that no longer
    exists does not count).
    """
    from src.temporal.shared_services import get_db_service, get_temporal_client

    db = get_db_service()
    document_ids = await db.get_in_flight_document_ids(input.workspace_id)

    client: Client = await get_temporal_client()
    cancelled = 0
    for document_id in document_ids:
        workflow_id = f"ingest-{document_id}"
        try:
            handle = client.get_workflow_handle(workflow_id)
            await handle.cancel()
            cancelled += 1
            logger.info(
                "Cancelled in-flight ingestion workflow",
                workspace_id=input.workspace_id,
                document_id=document_id,
                workflow_id=workflow_id,
            )
        except RPCError as e:
            # Already closed/never existed -- fine, nothing to cancel.
            logger.debug(
                "In-flight ingestion workflow already gone",
                workflow_id=workflow_id,
                error=str(e),
            )

    return cancelled + await _stop_conversation_workflows(client, input.workspace_id)


async def _stop_conversation_workflows(client: Client, workspace_id: str) -> int:
    """Terminate this workspace's running ConversationMemoryWorkflow runs.

    A conversation stays open for a day after its last turn and checks the
    purge marker only in its first run, so it would write its next flush into
    the purged workspace.

    Found through Temporal visibility rather than PostgreSQL: a conversation
    has no row until its first flush.

    Terminated, not cancelled: a workflow cancelled in the middle of a flush
    treats it as a failed flush, saves its turns to `dead_letter_jobs` and
    keeps running.
    """
    workflow_ids = []
    async for execution in client.list_workflows(
        "WorkflowType = 'ConversationMemoryWorkflow' AND ExecutionStatus = 'Running'"
    ):
        # The memo lets us skip other workspaces without a request per run.
        # Runs started before #450 have none, so they are checked below.
        if (await execution.memo()).get("workspace_id", workspace_id) == workspace_id:
            workflow_ids.append(execution.id)

    stopped = 0
    for workflow_id in workflow_ids:
        stopped += await _terminate_if_owned(client, workflow_id, workspace_id)
    return stopped


async def _terminate_if_owned(client: Client, workflow_id: str, workspace_id: str) -> bool:
    """Terminate the conversation's current run, only if this workspace owns it.

    Ownership comes from the run's own start input. The workflow id cannot
    prove it: new ids are hashes and legacy ids are ambiguous between
    workspaces (see conversation_identity.py). The exact run that was checked is
    the one terminated, so a run that replaced it meanwhile is checked again.
    """
    while True:
        try:
            description = await client.get_workflow_handle(workflow_id).describe()
        except RPCError as e:
            if e.status != RPCStatusCode.NOT_FOUND:
                raise
            return False
        if description.status != WorkflowExecutionStatus.RUNNING:
            return False

        handle = client.get_workflow_handle(workflow_id, run_id=description.run_id)
        started = await anext(handle.fetch_history_events(page_size=1))
        [conversation] = await client.data_converter.decode(
            started.workflow_execution_started_event_attributes.input.payloads,
            [ConversationMemoryInput],
        )
        if conversation.workspace_id != workspace_id:
            return False
        try:
            await handle.terminate(reason="workspace purged")
        except RPCError as e:
            if e.status != RPCStatusCode.NOT_FOUND:
                raise
            continue  # this run just closed; check whatever replaced it
        logger.info(
            "Terminated running conversation workflow",
            workspace_id=workspace_id,
            workflow_id=workflow_id,
        )
        return True


@activity.defn
async def purge_postgres_documents(input: PurgeWorkspaceInput) -> int:
    """Delete processed_documents (+ cascaded document_chunks) and the workspace_metadata row.

    Reuses the existing `delete_workspace_data` (database.py) rather than
    duplicating it -- this was the ONE store `tenant_manager.delete_workspace`
    already covered before this feature; everything else in this module is
    new coverage.
    """
    from src.temporal.shared_services import get_db_service

    db = get_db_service()
    deleted_count: int = await db.delete_workspace_data(input.workspace_id)
    return deleted_count


@activity.defn
async def purge_postgres_side_tables(input: PurgeWorkspaceInput) -> dict[str, int]:
    """Delete dead_letter_jobs, ingestion_events, redaction_audit, workspace_stats_ledger, and eval_* rows."""
    from src.temporal.shared_services import get_db_service

    db = get_db_service()
    deleted: dict[str, int] = await db.delete_workspace_side_tables(input.workspace_id)
    deleted.update(await db.delete_workspace_eval_data(input.workspace_id))
    return deleted


@activity.defn
async def revoke_workspace_api_keys(input: PurgeWorkspaceInput) -> int:
    """Revoke every active API key scoped to this workspace (see database.py's docstring for revoke-vs-delete)."""
    from src.temporal.shared_services import get_db_service

    db = get_db_service()
    revoked_count: int = await db.revoke_workspace_api_keys(input.workspace_id)
    return revoked_count


def _require_weaviate() -> WeaviateService:
    """The Weaviate service, or an error that Temporal retries (#450).

    Weaviate is a required store, so "not available" is always an outage. The
    purge must not carry on as if the workspace had no vectors.
    """
    from src.temporal.shared_services import get_weaviate_service

    weaviate: WeaviateService | None = get_weaviate_service()
    if weaviate is None:
        raise RuntimeError("Weaviate is unavailable; cannot purge or verify its data")
    return weaviate


@activity.defn
async def purge_weaviate_collection(input: PurgeWorkspaceInput) -> bool:
    """Delete the workspace's whole Weaviate collection (idempotent -- checks existence first)."""
    weaviate = _require_weaviate()
    deleted_collection: bool = await weaviate.delete_workspace_collection(input.workspace_id)
    return deleted_collection


def _uploaded_files(workspace_id: str) -> UploadedFiles | None:
    """This workspace's uploads, or None when STORAGE_BACKEND is not S3 (#464).

    public-api can only store uploads in S3. With another backend this service
    has no access to them, so the report lists them as not checked.
    """
    from src.config.settings import get_settings
    from src.services.storage import S3StorageBackend
    from src.services.uploaded_files import UploadedFiles
    from src.temporal.shared_services import get_storage_service

    settings = get_settings()
    if settings.storage_backend != "s3":
        logger.warning(
            "Uploaded files are not purged: STORAGE_BACKEND is not s3",
            workspace_id=workspace_id,
            storage_backend=settings.storage_backend,
        )
        return None
    backend: S3StorageBackend = get_storage_service().get_backend("s3")
    return UploadedFiles(backend.client, settings.storage_bucket, workspace_id)


async def _pages(files: UploadedFiles) -> AsyncIterator[list[dict[str, str]]]:
    """List page by page in a thread, with a heartbeat after each."""
    pages = files.pages()
    while (page := await asyncio.to_thread(next, pages, None)) is not None:
        activity.heartbeat()
        yield page


@activity.defn
async def purge_uploaded_files(input: PurgeWorkspaceInput) -> int:
    """Delete the workspace's original uploads from object storage (#464).

    Must run before the documents are deleted: their rows tell whether some
    uploads went to a bucket this service is not configured for. Those cannot be
    deleted here, and the count, which looks only at the configured bucket,
    would not see them.
    """
    from src.temporal.shared_services import get_db_service

    files = _uploaded_files(input.workspace_id)
    if files is None:
        return 0

    elsewhere = await get_db_service().count_uploads_outside_bucket(
        input.workspace_id, files.bucket
    )
    if elsewhere:
        raise RuntimeError(
            f"{elsewhere} uploads of this workspace are not in the configured bucket "
            f"{files.bucket!r}. Set STORAGE_BUCKET to the bucket that public-api uses "
            "(AWS_S3_BUCKET), or see the purge runbook."
        )

    # List everything first. Deleting between pages can make a server skip some,
    # because the next page starts at a key that is gone.
    pages = [page async for page in _pages(files)]
    deleted = 0
    for page in pages:
        deleted += await asyncio.to_thread(files.delete, page)
        activity.heartbeat()
    logger.info(
        "Deleted uploaded files",
        workspace_id=input.workspace_id,
        bucket=files.bucket,
        deleted=deleted,
    )
    return deleted


@activity.defn
async def count_uploaded_files(input: PurgeWorkspaceInput) -> UploadedFilesCheck:
    """Count what is under the workspace's prefix, old versions included (#464).

    Names the bucket, because files in any other bucket go unnoticed. Not
    part of `verify_purge`, because purges that started before #464 still run
    that activity and do not delete the files.
    """
    files = _uploaded_files(input.workspace_id)
    if files is None:
        return UploadedFilesCheck()

    left = sum([len(page) async for page in _pages(files)])
    return UploadedFilesCheck(bucket=files.bucket, left=left)


@activity.defn
async def purge_audit_logs(input: PurgeWorkspaceInput) -> int:
    """Delete Mongo audit_logs referencing this workspace, unless the operator opted to retain them.

    Default behavior (see PurgeWorkspaceInput.retain_audit_logs docstring):
    purges, because the deletion commitment this workflow exists for names
    "index and logs" explicitly.
    """
    if input.retain_audit_logs:
        logger.info(
            "Retaining audit logs for workspace (operator opt-in)", workspace_id=input.workspace_id
        )
        return 0

    from src.config.settings import get_settings
    from src.services.audit_mongo_writer import delete_workspace_audit_logs

    settings = get_settings()
    deleted_audit_count: int = await delete_workspace_audit_logs(
        input.workspace_id,
        mongo_uri=settings.mongodb_uri,
        db_name=settings.mongodb_db_name,
    )
    return deleted_audit_count


@activity.defn
async def verify_purge(input: PurgeWorkspaceInput) -> dict[str, int]:
    """Count remaining rows/objects per store. All zeros (retained-audit rows aside) means the purge is proven.

    A store that cannot be checked raises; it is never counted as 0 (#450).

    Runs LAST, after every delete activity above, so its counts are the
    real post-purge residue -- this dict IS the verification report the
    issue asks for (`{store: remaining_count}`).
    """
    from src.config.settings import get_settings
    from src.temporal.shared_services import get_db_service

    db = get_db_service()
    residue: dict[str, int] = await db.count_workspace_residue(input.workspace_id)

    residue["weaviate_collection_objects"] = _require_weaviate().workspace_collection_object_count(
        input.workspace_id
    )

    if input.retain_audit_logs:
        # Retained on purpose -- not residue. Left out of the report
        # entirely rather than reported as a non-zero "failure", since a
        # non-zero count elsewhere means `verified` below must be False.
        pass
    else:
        from src.services.audit_mongo_writer import count_workspace_audit_logs

        settings = get_settings()
        residue["audit_logs"] = await count_workspace_audit_logs(
            input.workspace_id,
            mongo_uri=settings.mongodb_uri,
            db_name=settings.mongodb_db_name,
        )

    return residue


@activity.defn
async def record_purge_receipt(
    input: PurgeWorkspaceInput,
    purge_workflow_id: str,
    counts_before: dict[str, int],
    counts_after: dict[str, int],
) -> None:
    """Write the durable, content-free purge receipt (idempotent upsert keyed by purge_workflow_id)."""
    from src.temporal.shared_services import get_db_service

    db = get_db_service()
    verified = all(count == 0 for count in counts_after.values())
    await db.record_purge_receipt(
        purge_workflow_id=purge_workflow_id,
        workspace_id=input.workspace_id,
        operator=input.operator,
        retain_audit_logs=input.retain_audit_logs,
        counts_before=counts_before,
        counts_after=counts_after,
        verified=verified,
        uploaded_files_bucket=input.uploaded_files_bucket,
    )


@activity.defn
async def publish_workspace_purged(input: PurgeWorkspaceInput, purged_at: str) -> bool:
    """Publish one `workspace.purged` event (#450). False if the topic is disabled.

    Raises on a failed publish, so Temporal retries it.
    """
    from src.temporal.shared_services import get_mq_service

    mq_service = await get_mq_service()
    topic = mq_service.settings.mq_workspace_purged_topic
    if not topic:
        return False

    message = WorkspacePurgedMessage(
        event_type="workspace.purged",
        workspace_id=input.workspace_id,
        purged_at=purged_at,
        # Passed explicitly because mypy runs without the pydantic plugin.
        contract_version=CONTRACT_VERSION,
        correlation_id=None,
    )
    await mq_service.publish(topic, message.model_dump())
    logger.info("Published workspace.purged", workspace_id=input.workspace_id, topic=topic)
    return True
