"""Activity publishing the document completion event (#88).

Worker mode starts workflows via the fire-and-forget trigger, so the MQ
consumer never observes the workflow outcome — the `document.processed` /
`document.failed` contract (DocumentCompletionMessage, consumed by intg-svc)
must be fulfilled from INSIDE the workflow as its final activity. Publishing
here (instead of from the trigger) composes with fire-and-forget admission,
survives worker restarts, and gets Temporal's retry semantics.

Unlike BaseMQService.publish_completion (which swallows errors), a publish
failure RAISES so Temporal retries it; the workflow wraps the call so an
exhausted retry policy still can't fail an otherwise-complete ingestion.
"""

import asyncio

import structlog
from temporalio import activity

from src.services.metrics import COMPLETION_PUBLISH_EXHAUSTED_TOTAL
from src.temporal.models import PUBLISH_COMPLETION_MAX_ATTEMPTS, PublishCompletionInput

logger = structlog.get_logger(__name__)


def _record_metrics(input: PublishCompletionInput) -> None:
    """Increment ingestion business metrics once per finished workflow (#411).

    Called by the attempt that settles this activity: the one that publishes,
    or the last one allowed to fail (#447). Retries before that don't count.
    Never raises: metrics must not fail the completion event.
    """
    from src.services.metrics import record_ingestion_outcome

    try:
        record_ingestion_outcome(
            content_type=input.content_type,
            success=input.success,
            chunks_created=input.chunks_created,
            processing_time_ms=input.processing_time_ms,
        )
    except Exception:
        logger.warning("Failed to record ingestion metrics", document_id=input.document_id)


def _is_last_attempt() -> bool:
    """Whether Temporal will not retry this activity after a failure.

    ``activity.info().retry_policy`` cannot tell: Temporal server 1.24 leaves
    it out, so it is None there.
    """
    return activity.in_activity() and activity.info().attempt >= PUBLISH_COMPLETION_MAX_ATTEMPTS


@activity.defn
async def publish_completion(input: PublishCompletionInput) -> bool:
    """Publish exactly one DocumentCompletionMessage for a finished workflow.

    Rebuilds the upload-event context from the workflow input and the outcome
    fields, then XADDs the canonical completion payload to the configured
    completion topic (core.document.processed.v1).

    Returns:
        True if the event was published, False if publishing is disabled
        (no completion topic configured).

    Raises:
        Any error from the MQ publish — propagated so Temporal retries.
    """
    try:
        return await _publish(input)
    except (Exception, asyncio.CancelledError):  # cancelled: the attempt timed out
        if _is_last_attempt():
            # The document's outcome is final even though nobody was told (#447).
            _record_metrics(input)
            COMPLETION_PUBLISH_EXHAUSTED_TOTAL.inc()
        raise


async def _publish(input: PublishCompletionInput) -> bool:
    """One publish attempt; see `publish_completion`."""
    from inh_contracts.events import CONTRACT_VERSION

    from src.models.document import DocumentUploadMessage, ProcessingResult
    from src.services.mq.base import build_completion_message
    from src.temporal import shared_services

    mq_service = await shared_services.get_mq_service()

    topic = mq_service.settings.mq_completion_topic
    if not topic:
        logger.warning(
            "MQ completion topic not configured, skipping completion event",
            document_id=input.document_id,
        )
        _record_metrics(input)
        return False

    result = ProcessingResult(
        document_id=input.document_id,
        success=input.success,
        chunks_created=input.chunks_created,
        error=input.error,
        processing_time_ms=input.processing_time_ms,
    )
    upload_message = DocumentUploadMessage(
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
        storage_bucket=input.storage_bucket,
        storage_url=input.storage_url,
        timestamp=input.timestamp or "1970-01-01T00:00:00Z",
        # See store.py's identical construction for why these five
        # default-valued/optional contract fields are passed explicitly
        # rather than omitted (no pydantic mypy plugin configured here).
        contract_version=CONTRACT_VERSION,
        source=None,
        connection_id=None,
        sync_id=None,
        source_url=None,
        uploaded_by=None,
        # Echoed onto the completion event by build_completion_message (#411).
        correlation_id=input.correlation_id,
    )

    message = build_completion_message(result, upload_message)
    await mq_service.publish(topic, message)
    # Count only after a successful publish so Temporal retries of this
    # activity cannot double-count the run (#411).
    _record_metrics(input)

    logger.info(
        "Published completion event",
        document_id=input.document_id,
        event_type=message["event_type"],
        success=input.success,
        topic=topic,
        correlation_id=input.correlation_id,
    )
    return True
