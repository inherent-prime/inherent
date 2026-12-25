"""Activities for the dead-letter table: recording terminal failures (#8) and
resolving jobs once a retried document succeeds (#249).

With non-blocking (async) workflow starts (#18), the MQ consumer no longer
observes the workflow's execution outcome, so terminal failures are recorded
from the WORKFLOW's failure path instead of the trigger. ``record_dead_letter``
writes a ``dead_letter_jobs`` row (via DatabaseService.add_dead_letter_job)
including the reconstructed original MQ message, so the dead-letter retry API
can re-publish it faithfully.

Both activities here are best-effort observability/recovery signals: a
failure to record OR resolve a dead-letter row must NEVER mask the original
workflow outcome. The caller in the workflow wraps each activity call so a
failure here is logged and swallowed.
"""

import structlog
from temporalio import activity

from src.temporal.models import RecordDeadLetterInput, ResolveDeadLetterJobsInput

logger = structlog.get_logger(__name__)


@activity.defn
async def record_dead_letter(input: RecordDeadLetterInput) -> bool:
    """Insert a dead-letter row for a terminally-failed ingestion job.

    Delegates to ``DatabaseService.add_dead_letter_job`` using the shared,
    already-connected database pool (same pool used by the other ingestion
    activities). Returns True on success, False if recording was skipped or
    failed (it never raises, so it cannot mask the workflow's real error).

    Args:
        input: document/workspace/user IDs, workflow run ID, the original MQ
            message dict, the error message, and the classified error type.

    Returns:
        True if a dead-letter row was written, False otherwise.
    """
    from src.temporal.shared_services import get_db_service

    db_service = get_db_service()

    job_id = await db_service.add_dead_letter_job(
        document_id=input.document_id,
        workspace_id=input.workspace_id,
        user_id=input.user_id,
        workflow_run_id=input.workflow_run_id,
        original_message=input.original_message,
        error_message=input.error_message,
        error_type=input.error_type,
        dedup_key=input.dedup_key,
        # Scheduled by the failing run while it was open, so always before any run
        # that replaced it, however late this insert lands (#370).
        failed_at=activity.info().scheduled_time if activity.in_activity() else None,
    )
    # If this run was itself a retry, its old row is now superseded by this one.
    # The failure is already recorded, so an error here must not fail the activity;
    # the periodic sweep closes the old row later.
    try:
        await db_service.reconcile_dead_letter_jobs(document_id=input.document_id)
    except Exception as e:
        logger.warning(
            "Could not close older dead-letter rows", document_id=input.document_id, error=str(e)
        )

    logger.info(
        "Recorded dead-letter job",
        document_id=input.document_id,
        workspace_id=input.workspace_id,
        error_type=input.error_type,
        dead_letter_job_id=job_id,
    )

    return True


@activity.defn
async def check_dead_letter_replay(job_id: int) -> str | None:
    """Say why the run replaying this job must stop, or None to go on (#370).

    Between the retry request and the start of its run, a newer upload may have
    finished, or the document may have been deleted. The replaying run holds the
    document's workflow id here, so no other run can finish after this check
    without first terminating this one.
    """
    from src.temporal.shared_services import get_db_service

    db_service = get_db_service()
    job = await db_service.get_dead_letter_job(job_id)
    if job is None:
        return "the dead-letter job no longer exists"
    await db_service.reconcile_dead_letter_jobs(document_id=job["document_id"])
    job = await db_service.get_dead_letter_job(job_id)
    if job is None or job["status"] != "retrying":
        return f"the dead-letter job is now '{job['status'] if job else 'deleted'}'"
    reason: str | None = await db_service.get_dead_letter_replay_blocker(job_id)
    if reason:
        # Not retrying any more: list it as open again.
        await db_service.update_dead_letter_status(job_id, "pending", expected_status="retrying")
    return reason


@activity.defn
async def resolve_dead_letter_jobs(input: ResolveDeadLetterJobsInput) -> int:
    """Mark a document's outstanding dead-letter rows resolved (#249, #287).

    Delegates to ``DatabaseService.resolve_dead_letter_jobs_for_document``
    using the shared, already-connected database pool. Called from the
    workflow's SUCCESS path once the document has genuinely finished
    processing -- see
    ``DocumentIngestionWorkflow._resolve_dead_letter_best_effort`` for why
    this closes the #249 gap (dead-letter rows previously never left
    status='retrying' after a successful retry).

    Rows in EITHER unresolved status are touched -- 'retrying' (#249) and
    'pending' (#287, a failure never retried but superseded by this
    successful run). Only 'abandoned' rows are left alone -- see the DB
    method's docstring for the full reasoning.

    Args:
        input: the document_id whose dead-letter rows to resolve.

    Returns:
        Number of dead-letter rows resolved (0 if none were outstanding).
    """
    from src.temporal.shared_services import get_db_service

    db_service = get_db_service()

    # int(...): get_db_service() is untyped (returns Any), so mypy would
    # otherwise flag this as "Returning Any from function declared to
    # return int" -- the underlying DB call already returns a real int
    # (DatabaseService.resolve_dead_letter_jobs_for_document), this just
    # makes that concrete for the type checker at the activity boundary.
    resolved_count = int(await db_service.resolve_dead_letter_jobs_for_document(input.document_id))

    if resolved_count:
        logger.info(
            "Resolved dead-letter jobs for document",
            document_id=input.document_id,
            resolved_count=resolved_count,
        )

    return resolved_count
