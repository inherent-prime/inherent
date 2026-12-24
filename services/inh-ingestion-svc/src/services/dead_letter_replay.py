"""Replay one dead-letter job (#370).

The single-retry route and the bulk drain both go through
``replay_dead_letter_job``, so a row's status and retry count change the same
way whichever one an operator uses.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import structlog
from inh_contracts.events import DocumentUploadMessage
from pydantic import ValidationError
from temporalio.exceptions import WorkflowAlreadyStartedError

from src.services.database import DatabaseService

if TYPE_CHECKING:
    from src.temporal.trigger import TemporalWorkflowTrigger

logger = structlog.get_logger(__name__)


@dataclass
class ReplayOutcome:
    """What happened to one job.

    ``skipped``: nothing was started and the row was left as it is.
    ``failed``: the workflow could not be started; the row can be retried again.
    """

    job_id: int
    document_id: str
    outcome: Literal["retried", "skipped", "failed"]
    reason: str | None = None
    workflow_id: str | None = None


def _not_replayable_reason(job: dict[str, Any]) -> str | None:
    """Say why this row's payload cannot start a document workflow, if so.

    Checked before the trigger sees the payload: the trigger treats an invalid
    message as a new poison message and would record a second dead-letter row.
    """
    if str(job.get("error_type") or "").startswith(DatabaseService.CONVERSATION_ERROR_TYPE_PREFIX):
        return "conversation flush: it has no source document to re-ingest"
    try:
        DocumentUploadMessage(**(job.get("original_message") or {}))
    except ValidationError as e:
        fields = sorted({".".join(str(p) for p in err["loc"]) for err in e.errors()})
        return f"original message is not a valid upload event (fields: {', '.join(fields)})"
    return None


async def replay_dead_letter_job(
    db_svc: DatabaseService,
    trigger: TemporalWorkflowTrigger,
    job: dict[str, Any],
    *,
    keep_user_chunks: bool = False,
) -> ReplayOutcome:
    """Re-publish one job's original message. The caller has checked ownership.

    keep_user_chunks: skip a document with chunks that a user added or edited,
    because re-processing replaces them.
    """
    job_id = int(job["id"])
    document_id = str(job["document_id"])

    def outcome(kind: Literal["retried", "skipped", "failed"], **extra: Any) -> ReplayOutcome:
        return ReplayOutcome(job_id=job_id, document_id=document_id, outcome=kind, **extra)

    status = str(job.get("status"))
    if status not in DatabaseService.DEAD_LETTER_UNRESOLVED_STATUSES:
        return outcome("skipped", reason=f"status is '{status}'")
    if reason := _not_replayable_reason(job):
        return outcome("skipped", reason=reason)

    # Close the row first if the document is known to be deleted, repaired or has a newer
    # failure: replaying would bring back deleted or outdated content. The claim
    # below then refuses it, because the status is no longer the one we read.
    await db_svc.reconcile_dead_letter_jobs(document_id=document_id)
    if reason := await db_svc.get_dead_letter_replay_blocker(job_id):
        # A row that reconcile just closed says so more precisely.
        current = await db_svc.get_dead_letter_job(job_id)
        if current and current.get("status") == status:
            return outcome("skipped", reason=reason)
    if keep_user_chunks and await db_svc.has_user_written_chunks(document_id):
        return outcome(
            "skipped",
            reason="a retry would replace chunks added or edited by a user; "
            "retry this job on its own to accept that",
        )
    if not await db_svc.increment_dead_letter_retry(
        job_id, expected_status=status, expected_retry_count=int(job["retry_count"])
    ):
        current = await db_svc.get_dead_letter_job(job_id)
        now_status = current.get("status") if current else "deleted"
        if now_status == status:
            return outcome("skipped", reason="another retry of this job just started")
        return outcome("skipped", reason=f"status is now '{now_status}'")

    # Our own marker, not part of the upload event.
    message = {
        k: v
        for k, v in job["original_message"].items()
        if k != DatabaseService.DOCUMENT_EXISTED_KEY
    }
    try:
        # supersede_running=False (#110 blocker 3): the payload may be stale, so
        # it must never terminate a healthy newer run of the same document. A newer
        # run may also finish before this one starts; dead_letter_job_id makes the
        # workflow check for that before it touches the document.
        workflow_id = await trigger.trigger_workflow_async(
            message, supersede_running=False, dead_letter_job_id=job_id
        )
    except Exception as e:
        in_flight = isinstance(e, WorkflowAlreadyStartedError)
        # A row that was already 'retrying' stays so while a run is open.
        # expected_status: that run may have resolved the row meanwhile, and
        # reopening it would allow a stale replay (#287).
        await db_svc.update_dead_letter_status(
            job_id, status if in_flight else "pending", expected_status="retrying"
        )
        logger.warning(
            "Dead-letter replay did not start",
            job_id=job_id,
            document_id=document_id,
            error=str(e),
        )
        reason = "a run for this document is already in progress" if in_flight else str(e)
        return outcome("failed", reason=reason or type(e).__name__)
    return outcome("retried", workflow_id=workflow_id)
