"""Audio and image extract_text run on their own task queues in a real Temporal env (#429, #446).

Runs the real DocumentIngestionWorkflow (sandbox, ``workflow.patched``,
activity routing) on Temporal's time-skipping test server with stub
activities. Workers poll the main queue, ``<queue>-asr`` and ``<queue>-ocr``; each
``extract_text`` stub records which queue it ran on. Like the other files in
tests/temporal/, this needs the conftest Postgres fixtures and the Temporal
test-server download.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from src.temporal.models import (
    ChunkTextInput,
    ChunkTextOutput,
    CleanupStagingInput,
    CreatePendingDocumentInput,
    DocumentIngestionInput,
    EnsureTenantInput,
    EnsureTenantOutput,
    ExtractTextInput,
    ExtractTextOutput,
    FetchDocumentInput,
    FetchDocumentOutput,
    PublishCompletionInput,
    ResolveDeadLetterJobsInput,
    SetDocumentStatusInput,
    StoreDocumentInput,
    StoreDocumentOutput,
    UpdateStatsInput,
)
from src.temporal.task_queues import asr_task_queue, ocr_task_queue
from src.temporal.workflows.document_ingestion import DocumentIngestionWorkflow

TASK_QUEUE = "ingestion-asr-routing-test"

# extract_text stub -> list of task queues it ran on, in call order.
_extract_queues: list[str] = []


@activity.defn(name="create_pending_document")
async def _create_pending(input: CreatePendingDocumentInput) -> bool:
    return True


@activity.defn(name="set_document_status")
async def _set_status(input: SetDocumentStatusInput) -> bool:
    return True


@activity.defn(name="ensure_tenant_ready")
async def _ensure_tenant(input: EnsureTenantInput) -> EnsureTenantOutput:
    return EnsureTenantOutput(tenant_id=1, workspace_ready=True)


@activity.defn(name="fetch_document")
async def _fetch(input: FetchDocumentInput) -> FetchDocumentOutput:
    return FetchDocumentOutput(size_bytes=10)


@activity.defn(name="extract_text")
async def _extract(input: ExtractTextInput) -> ExtractTextOutput:
    _extract_queues.append(activity.info().task_queue)
    return ExtractTextOutput(text_length=10)


@activity.defn(name="chunk_text")
async def _chunk(input: ChunkTextInput) -> ChunkTextOutput:
    return ChunkTextOutput(chunk_count=1)


@activity.defn(name="store_in_postgresql")
async def _store_pg(input: StoreDocumentInput) -> StoreDocumentOutput:
    return StoreDocumentOutput(success=True, chunks_stored=1)


@activity.defn(name="store_in_weaviate")
async def _store_wv(input: StoreDocumentInput) -> StoreDocumentOutput:
    return StoreDocumentOutput(success=True, chunks_stored=1)


@activity.defn(name="update_workspace_stats")
async def _stats(input: UpdateStatsInput) -> bool:
    return True


@activity.defn(name="resolve_dead_letter_jobs")
async def _resolve(input: ResolveDeadLetterJobsInput) -> int:
    return 0


@activity.defn(name="publish_completion")
async def _publish(input: PublishCompletionInput) -> bool:
    return True


@activity.defn(name="cleanup_staging")
async def _cleanup(input: CleanupStagingInput) -> None:
    return None


_MAIN_ACTIVITIES: list[Any] = [
    _create_pending,
    _set_status,
    _ensure_tenant,
    _fetch,
    _extract,
    _chunk,
    _store_pg,
    _store_wv,
    _stats,
    _resolve,
    _publish,
    _cleanup,
]


def _input(content_type: str, filename: str) -> DocumentIngestionInput:
    return DocumentIngestionInput(
        document_id=str(uuid.uuid4()),
        workspace_id="ws-1",
        user_id="user-1",
        filename=filename,
        original_filename=filename,
        content_type=content_type,
        size_bytes=10,
        storage_backend="s3",
        storage_path=f"ws-1/{filename}",
        storage_bucket="docs",
        storage_url=None,
        timestamp="2026-01-01T00:00:00Z",
    )


@pytest.mark.asyncio
async def test_audio_and_image_extract_run_on_their_own_queues():
    _extract_queues.clear()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue=TASK_QUEUE,
                workflows=[DocumentIngestionWorkflow],
                activities=_MAIN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=asr_task_queue(TASK_QUEUE),
                activities=[_extract],
                max_concurrent_activities=1,
            ),
            Worker(
                env.client,
                task_queue=ocr_task_queue(TASK_QUEUE),
                activities=[_extract],
                max_concurrent_activities=2,
            ),
        ):
            for content_type, filename in (
                ("audio/mpeg", "a.mp3"),
                ("image/tiff", "a.tiff"),
                ("application/octet-stream", "a.png"),
                ("text/plain", "a.txt"),
            ):
                result = await env.client.execute_workflow(
                    DocumentIngestionWorkflow.run,
                    _input(content_type, filename),
                    id=f"asr-routing-{uuid.uuid4()}",
                    task_queue=TASK_QUEUE,
                )
                assert result.success is True, result

    assert _extract_queues == [
        asr_task_queue(TASK_QUEUE),
        ocr_task_queue(TASK_QUEUE),
        ocr_task_queue(TASK_QUEUE),
        TASK_QUEUE,
    ]
