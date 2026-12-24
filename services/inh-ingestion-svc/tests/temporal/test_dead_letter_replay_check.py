"""A dead-letter replay stops if its job is outdated when its run starts (#370).

Runs the real DocumentIngestionWorkflow on Temporal's test server, with the real
check, claim and dead-letter activities against real PostgreSQL. The other
activities are stubs; ``fetch_document`` fails, so a run that gets that far
records a new dead-letter job.
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlalchemy import text
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Worker

from src.services.database import DatabaseService, DocumentStatus
from src.temporal.activities.dead_letter import check_dead_letter_replay, record_dead_letter
from src.temporal.activities.status import create_pending_document, set_document_status
from src.temporal.models import (
    CleanupStagingInput,
    DocumentIngestionInput,
    EnsureTenantInput,
    EnsureTenantOutput,
    FetchDocumentInput,
    PublishCompletionInput,
    RecordDeadLetterInput,
)
from src.temporal.workflows.document_ingestion import DocumentIngestionWorkflow

WS = "test_ws_replay"
QUEUE = "replay-check-test"


@activity.defn(name="ensure_tenant_ready")
async def _tenant(input: EnsureTenantInput) -> EnsureTenantOutput:
    return EnsureTenantOutput(tenant_id=None, workspace_ready=True)


@activity.defn(name="fetch_document")
async def _fetch(input: FetchDocumentInput) -> None:
    raise ApplicationError("file is gone", non_retryable=True)


@activity.defn(name="publish_completion")
async def _publish(input: PublishCompletionInput) -> bool:
    return True


@activity.defn(name="cleanup_staging")
async def _cleanup(input: CleanupStagingInput) -> None:
    return None


@pytest.fixture(autouse=True)
def clean_jobs(db_service: DatabaseService):
    yield
    with db_service.get_session() as session:
        session.execute(text("DELETE FROM dead_letter_jobs WHERE workspace_id = :w"), {"w": WS})


def _fields(doc: str) -> dict:
    return {
        "document_id": doc,
        "workspace_id": WS,
        "user_id": "test_user",
        "filename": "a.txt",
        "original_filename": "a.txt",
        "content_type": "text/plain",
        "size_bytes": 10,
        "storage_backend": "local",
        "storage_path": f"{WS}/a.txt",
    }


async def _claimed_retry(db: DatabaseService, doc: str) -> int:
    """A failed document whose retry was accepted but whose run has not started."""
    await db.create_pending_document(
        **_fields(doc), workflow_run_id="run-1", workflow_start_time=datetime.now(UTC)
    )
    await db.update_document_status(doc, DocumentStatus.FAILED, workflow_run_id="run-1")
    job = await db.add_dead_letter_job(doc, WS, "test_user", "run-1", {}, "boom", "storage_failed")
    assert await db.increment_dead_letter_retry(
        job, expected_status="pending", expected_retry_count=0
    )
    return job


async def _run_replay(db: DatabaseService, doc: str, job: int):
    with patch("src.temporal.shared_services.get_db_service", return_value=db):
        async with (
            await WorkflowEnvironment.start_time_skipping() as env,
            Worker(
                env.client,
                task_queue=QUEUE,
                workflows=[DocumentIngestionWorkflow],
                activities=[
                    check_dead_letter_replay,
                    create_pending_document,
                    set_document_status,
                    record_dead_letter,
                    _tenant,
                    _fetch,
                    _publish,
                    _cleanup,
                ],
            ),
        ):
            return await env.client.execute_workflow(
                DocumentIngestionWorkflow.run,
                DocumentIngestionInput(**_fields(doc), dead_letter_job_id=job),
                id=f"ingest-{doc}",
                task_queue=QUEUE,
            )


@pytest.mark.parametrize("resolve_landed", [True, False])
async def test_newer_upload_that_finished_first_is_not_touched(db_service, resolve_landed):
    doc = f"test_{uuid.uuid4().hex}"
    job = await _claimed_retry(db_service, doc)
    await db_service.create_pending_document(
        **_fields(doc), workflow_run_id="run-2", workflow_start_time=datetime.now(UTC)
    )
    await db_service.update_document_status(doc, DocumentStatus.PROCESSED, workflow_run_id="run-2")
    if resolve_landed:
        await db_service.resolve_dead_letter_jobs_for_document(doc)

    result = await _run_replay(db_service, doc, job)

    assert result.success is False and "Replay stopped" in result.error
    row = await db_service.get_document_status(doc)
    assert (row["status"], row["active_run_id"]) == ("processed", "run-2")
    # No new job either: it would make the outdated payload look current.
    jobs = await db_service.get_dead_letter_jobs(WS, status=None)
    assert [(j["id"], j["status"]) for j in jobs] == [
        (job, "resolved" if resolve_landed else "pending")
    ]


async def test_document_deleted_meanwhile_is_not_created_again(db_service):
    doc = f"test_{uuid.uuid4().hex}"
    job = await _claimed_retry(db_service, doc)
    await db_service.delete_document(doc, WS)

    result = await _run_replay(db_service, doc, job)

    assert "expired" in result.error
    assert await db_service.get_document_status(doc) is None


@pytest.mark.parametrize("change", ["deleted", "failed again"])
async def test_outdated_job_is_noticed_while_another_session_holds_its_row(db_service, change):
    """Reconciling skips a locked row, so the job still reads 'retrying'."""
    doc = f"test_{uuid.uuid4().hex}"
    job = await _claimed_retry(db_service, doc)
    if change == "deleted":
        await db_service.delete_document(doc, WS)
    else:
        await db_service.add_dead_letter_job(
            doc, WS, "test_user", "run-2", {}, "boom", "storage_failed"
        )

    other = db_service.SessionLocal()
    other.execute(text("SELECT 1 FROM dead_letter_jobs WHERE id = :j FOR UPDATE"), {"j": job})
    # Released during the check, whose last step writes to the row.
    release = threading.Timer(1, other.rollback)
    release.start()
    try:
        with patch("src.temporal.shared_services.get_db_service", return_value=db_service):
            reason = await check_dead_letter_replay(job)
    finally:
        release.join()
        other.close()

    assert (
        reason
        == {
            "deleted": "the document was deleted",
            "failed again": "a newer run of this document failed; retry that job instead",
        }[change]
    )


async def test_current_job_is_replayed(db_service):
    doc = f"test_{uuid.uuid4().hex}"
    job = await _claimed_retry(db_service, doc)

    with pytest.raises(WorkflowFailureError):  # it got as far as the failing fetch
        await _run_replay(db_service, doc, job)

    jobs = await db_service.get_dead_letter_jobs(WS, status=None)
    assert {j["status"] for j in jobs if j["id"] == job} == {"superseded"}
    assert [j["retry_count"] for j in jobs if j["status"] == "pending"] == [1]


async def test_failure_is_dated_when_the_run_scheduled_it(db_service):
    """The insert may run much later than the failure it describes."""
    doc = f"test_{uuid.uuid4().hex}"
    env = ActivityEnvironment()
    with patch("src.temporal.shared_services.get_db_service", return_value=db_service):
        await env.run(
            record_dead_letter,
            RecordDeadLetterInput(doc, WS, "test_user", "run-1", {}, "boom", "storage_failed"),
        )
    [job] = await db_service.get_dead_letter_jobs(WS)
    assert job["created_at"] == env.info.scheduled_time
