"""PurgeWorkspaceWorkflow (inherent#395): purge a workspace's data from every store
the engine writes to.

Operator-triggered, idempotent. Steps run in a fixed order that matters:

1. `mark_workspace_purging` -- stop new writes FIRST. `ensure_tenant_ready`
   (the ingestion workflow's own first activity) checks this marker and
   refuses to prepare tenant infrastructure for a workspace already
   purging, so nothing new can land mid-purge.
2. `cancel_inflight_ingestion` -- stop what's already running, document
   ingestion and conversations alike, so no
   in-flight run can still write AFTER step 3+ below have already counted
   this workspace as empty.
3. Delete everything: the uploaded files in object storage, Postgres
   (documents+chunks, dead-letters, ingestion events, redaction audit, eval
   rows, stats ledger, workspace_metadata
   itself), Weaviate (the whole collection), and Mongo audit logs (unless
   `retain_audit_logs` opted out -- see PurgeWorkspaceInput's docstring for
   why the default is to purge).
4. Revoke (not delete) API keys scoped to the workspace.
5. `verify_purge` and `count_uploaded_files` -- count residue per store. This is
   the purge report. A store that cannot be checked fails the purge; it is never
   counted as empty.
6. `record_purge_receipt` -- durable, content-free record of the whole run.
7. `mark_workspace_purged` -- terminal state, only when nothing is left.
8. `publish_workspace_purged` -- tell downstream mirrors to drop the workspace
   (#450), only when nothing is left. Best-effort: the data is already gone,
   so a failed publish must not fail the purge.

If a step runs out of retries the workflow fails and the workspace stays
`purging`, which still refuses new writes. Running the purge again finishes it.

Every activity is independently idempotent (see purge.py's module
docstring), so if this workflow is re-run for the same workspace after a
partial failure, every already-completed delete just deletes zero rows the
second time and the workflow still ends in the same verified state.
"""

from dataclasses import replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from src.temporal.models import (
        PurgeWorkspaceInput,
        PurgeWorkspaceResult,
        UploadedFilesCheck,
    )

_DEFAULT_RETRY = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=2))

# Object storage is listed and deleted 1000 keys at a time, with a heartbeat after each.
_FILES_TIMEOUT = timedelta(hours=2)
_FILES_HEARTBEAT = timedelta(minutes=2)


@workflow.defn
class PurgeWorkspaceWorkflow:
    """Purge every store's data for one workspace and return a verification report."""

    @workflow.run
    async def run(self, input: PurgeWorkspaceInput) -> PurgeWorkspaceResult:
        purge_workflow_id = workflow.info().workflow_id

        # Purges started before #464 neither delete nor count uploaded files.
        # Asked before the first step: any later, a purge that was still in that
        # step during the upgrade would start deleting files.
        self._covers_files = workflow.patched("purge-uploaded-files-464")
        self._files_bucket: str | None = None

        # 1. Stop new writes first.
        await workflow.execute_activity(
            "mark_workspace_purging",
            input,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_DEFAULT_RETRY,
        )

        # `patched`: purges started before #450 counted before stopping
        # anything, marked the workspace purged before verifying, and announced
        # nothing. They must replay that way.
        new_order = workflow.patched("purge-order-450")
        counts_before: dict[str, int] = {}
        if not new_order:
            counts_before = await self._count_residue(input)

        # 2. Stop what's already running, before any step that needs a store
        # which may be down.
        cancelled = await workflow.execute_activity(
            "cancel_inflight_ingestion",
            input,
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=_DEFAULT_RETRY,
        )

        # Snapshot residue BEFORE any delete, for the receipt's counts_before.
        if new_order:
            counts_before = await self._count_residue(input)

        # 3. Delete everything, store by store. Uploaded files go first: the
        # activity needs the document rows (see its docstring).
        if self._covers_files:
            await workflow.execute_activity(
                "purge_uploaded_files",
                input,
                start_to_close_timeout=_FILES_TIMEOUT,
                heartbeat_timeout=_FILES_HEARTBEAT,
                retry_policy=_DEFAULT_RETRY,
            )
        await workflow.execute_activity(
            "purge_postgres_documents",
            input,
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=_DEFAULT_RETRY,
        )
        await workflow.execute_activity(
            "purge_postgres_side_tables",
            input,
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=_DEFAULT_RETRY,
        )
        await workflow.execute_activity(
            "purge_weaviate_collection",
            input,
            start_to_close_timeout=timedelta(seconds=120),
            retry_policy=_DEFAULT_RETRY,
        )
        await workflow.execute_activity(
            "purge_audit_logs",
            input,
            start_to_close_timeout=timedelta(seconds=120),
            retry_policy=_DEFAULT_RETRY,
        )

        # 4. Revoke (not delete) API keys.
        revoked_keys = await workflow.execute_activity(
            "revoke_workspace_api_keys",
            input,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_DEFAULT_RETRY,
        )

        if not new_order:
            await self._mark_purged(input)

        # 5. Verify: this is the purge report.
        counts_after = await self._count_residue(input)
        verified = all(count == 0 for count in counts_after.values())

        # 6. Durable, content-free receipt.
        await workflow.execute_activity(
            "record_purge_receipt",
            args=[
                replace(input, uploaded_files_bucket=self._files_bucket),
                purge_workflow_id,
                counts_before,
                counts_after,
            ],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_DEFAULT_RETRY,
        )

        # 7 and 8. Only a verified purge is finished. Otherwise the workspace
        # stays `purging`, still refusing writes, until the purge is run again.
        if new_order and verified:
            await self._mark_purged(input)
            try:
                await workflow.execute_activity(
                    "publish_workspace_purged",
                    # The workflow's clock, so every retry sends the same event.
                    args=[input, workflow.now().isoformat()],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(
                        maximum_attempts=5, initial_interval=timedelta(seconds=2)
                    ),
                )
            except ActivityError as e:
                workflow.logger.error(
                    "Workspace purged, but workspace.purged was not published. "
                    "Run the purge again to publish it. workspace_id=%s error=%s",
                    input.workspace_id,
                    e.cause or e,
                )

        return PurgeWorkspaceResult(
            workspace_id=input.workspace_id,
            purge_workflow_id=purge_workflow_id,
            residue=counts_after,
            verified=verified,
            revoked_api_keys=revoked_keys,
            cancelled_ingestion_workflows=cancelled,
            # Ran the delete step (retain_audit_logs is the only reason it
            # would skip) -- not "found rows to delete", which would read
            # False for an already-empty workspace re-run.
            audit_logs_purged=not input.retain_audit_logs,
            uploaded_files_bucket=self._files_bucket,
        )

    async def _mark_purged(self, input: PurgeWorkspaceInput) -> None:
        await workflow.execute_activity(
            "mark_workspace_purged",
            input,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_DEFAULT_RETRY,
        )

    async def _count_residue(self, input: PurgeWorkspaceInput) -> dict[str, int]:
        counts: dict[str, int] = await workflow.execute_activity(
            "verify_purge",
            input,
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=_DEFAULT_RETRY,
        )
        if self._covers_files:
            files = await workflow.execute_activity(
                "count_uploaded_files",
                input,
                result_type=UploadedFilesCheck,
                start_to_close_timeout=_FILES_TIMEOUT,
                heartbeat_timeout=_FILES_HEARTBEAT,
                retry_policy=_DEFAULT_RETRY,
            )
            self._files_bucket = files.bucket
            if files.bucket is not None:
                counts = {**counts, "uploaded_files": files.left}
        return counts
