"""Ingestion business metrics are incremented by the completion activity (#411)."""

import dataclasses
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.common import RetryPolicy
from temporalio.testing import ActivityEnvironment

from src.services.metrics import (
    CHUNKS_CREATED_TOTAL,
    COMPLETION_PUBLISH_EXHAUSTED_TOTAL,
    DOCUMENTS_PROCESSED_TOTAL,
    WORKFLOW_DURATION,
    WORKFLOW_RUNS_TOTAL,
    bounded_content_type,
    record_ingestion_outcome,
)
from src.temporal.activities.completion import publish_completion
from src.temporal.models import PublishCompletionInput

_INPUT = PublishCompletionInput(
    document_id="d",
    workspace_id="w",
    user_id="u",
    filename="f",
    original_filename="f",
    content_type="text/plain",
    size_bytes=1,
    storage_backend="local",
    storage_path="p",
    success=True,
    chunks_created=2,
    processing_time_ms=10,
)


def _val(m):
    return m._value.get()


def test_bounded_content_type_collapses_unknowns():
    assert bounded_content_type("application/pdf; charset=x") == "pdf"
    assert bounded_content_type("image/png") == "image"
    assert bounded_content_type("application/x-evil-" + "a" * 50) == "other"
    assert bounded_content_type(None) == "other"


def test_record_success_and_failure():
    ok = WORKFLOW_RUNS_TOTAL.labels(status="success")
    bad = WORKFLOW_RUNS_TOTAL.labels(status="failed")
    ok0, bad0 = _val(ok), _val(bad)
    chunks0 = _val(CHUNKS_CREATED_TOTAL)
    docs0 = _val(DOCUMENTS_PROCESSED_TOTAL.labels(content_type="pdf"))
    dur0 = WORKFLOW_DURATION._sum.get()

    record_ingestion_outcome(
        content_type="application/pdf", success=True, chunks_created=5, processing_time_ms=2000
    )
    record_ingestion_outcome(
        content_type="application/pdf", success=False, chunks_created=0, processing_time_ms=1000
    )

    assert _val(ok) == ok0 + 1
    assert _val(bad) == bad0 + 1
    assert _val(CHUNKS_CREATED_TOTAL) == chunks0 + 5
    assert _val(DOCUMENTS_PROCESSED_TOTAL.labels(content_type="pdf")) == docs0 + 1
    assert WORKFLOW_DURATION._sum.get() == pytest.approx(dur0 + 3.0)


@pytest.mark.asyncio
async def test_publish_completion_activity_records_metrics():
    mq = MagicMock()
    mq.settings.mq_completion_topic = ""  # skip publish; metrics still counted
    ok = WORKFLOW_RUNS_TOTAL.labels(status="success")
    ok0 = _val(ok)
    with patch("src.temporal.shared_services.get_mq_service", AsyncMock(return_value=mq)):
        assert await publish_completion(_INPUT) is False
    assert _val(ok) == ok0 + 1


@pytest.mark.asyncio
async def test_metrics_are_recorded_once_when_every_publish_attempt_fails():
    """#447: with Redis down for all attempts, the run must still be counted, once."""
    mq = MagicMock()
    mq.settings.mq_completion_topic = "topic"
    mq.publish = AsyncMock(side_effect=ConnectionError("redis down"))
    ok = WORKFLOW_RUNS_TOTAL.labels(status="success")
    ok0, exhausted0 = _val(ok), _val(COMPLETION_PUBLISH_EXHAUSTED_TOTAL)

    counts = []
    with patch("src.temporal.shared_services.get_mq_service", AsyncMock(return_value=mq)):
        for attempt in (1, 2, 3):
            env = ActivityEnvironment()
            env.info = dataclasses.replace(
                env.info, attempt=attempt, retry_policy=RetryPolicy(maximum_attempts=3)
            )
            with pytest.raises(ConnectionError):
                await env.run(publish_completion, _INPUT)
            counts.append((_val(ok) - ok0, _val(COMPLETION_PUBLISH_EXHAUSTED_TOTAL) - exhausted0))

    assert counts == [(0, 0), (0, 0), (1, 1)]
