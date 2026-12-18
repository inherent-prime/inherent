"""Ingestion business metrics are incremented by the completion activity (#411)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.metrics import (
    CHUNKS_CREATED_TOTAL,
    DOCUMENTS_PROCESSED_TOTAL,
    WORKFLOW_DURATION,
    WORKFLOW_RUNS_TOTAL,
    bounded_content_type,
    record_ingestion_outcome,
)
from src.temporal.activities.completion import publish_completion
from src.temporal.models import PublishCompletionInput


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
    inp = PublishCompletionInput(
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
    with patch("src.temporal.shared_services.get_mq_service", AsyncMock(return_value=mq)):
        assert await publish_completion(inp) is False
    assert _val(ok) == ok0 + 1
