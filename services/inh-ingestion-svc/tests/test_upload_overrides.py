"""Per-upload values the producer sets on ``document.uploaded`` reach the workflow.

#198: the per-document ``chunking_strategy`` override travels
``DocumentUploadMessage`` -> ``DocumentIngestionInput`` (both trigger paths
and ``POST /ingest``) -> ``ChunkTextInput.strategy``.

#411: the producer's ``correlation_id`` is bound into this service's logs
while the message is handled, travels on ``DocumentIngestionInput``, and is
echoed on the ``document.processed`` / ``document.failed`` event.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
from fastapi.testclient import TestClient

from src.temporal.trigger import TemporalWorkflowTrigger
from tests.test_api import _INGEST_PAYLOAD, VALID_API_KEY
from tests.test_workflow_completion import (
    HAPPY_OUTPUTS,
    FakeWorkflowModule,
    make_workflow_input,
)


# Pure/mocked module: replace the package-level DB autouse fixtures.
@pytest.fixture(autouse=True)
def cleanup_test_data():
    yield


@pytest.fixture()
def db_service():
    yield None


def _settings() -> MagicMock:
    settings = MagicMock()
    settings.temporal_task_queue = "ingestion"
    settings.workspace_vertical_packs = {}
    settings.workspace_owner_lookup_enabled = False  # no Mongo here
    return settings


def _ready_trigger() -> TemporalWorkflowTrigger:
    """A trigger whose Temporal client records start_workflow calls."""
    trigger = TemporalWorkflowTrigger(_settings())
    trigger._initialized = True
    trigger._client = MagicMock()
    handle = MagicMock()
    handle.result = AsyncMock(return_value=MagicMock())
    trigger._client.start_workflow = AsyncMock(return_value=handle)
    return trigger


def _started_input(trigger: TemporalWorkflowTrigger):
    args, _kwargs = trigger._client.start_workflow.call_args
    return args[1]


# ---------------------------------------------------------------------------
# #198 chunking_strategy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_trigger_maps_chunking_strategy(sample_upload_message):
    sample_upload_message["chunking_strategy"] = "paragraphs"
    trigger = _ready_trigger()

    await trigger.trigger_workflow_async(sample_upload_message)

    assert _started_input(trigger).chunking_strategy == "paragraphs"


@pytest.mark.asyncio
async def test_sync_trigger_maps_chunking_strategy(sample_upload_message):
    sample_upload_message["chunking_strategy"] = "tokens"
    trigger = _ready_trigger()

    await trigger.trigger_workflow(sample_upload_message)

    assert _started_input(trigger).chunking_strategy == "tokens"


@pytest.mark.asyncio
async def test_message_without_chunking_strategy_keeps_default(sample_upload_message):
    """Messages from producers older than #198 start the workflow unchanged."""
    trigger = _ready_trigger()

    await trigger.trigger_workflow_async(sample_upload_message)

    assert _started_input(trigger).chunking_strategy is None


@pytest.mark.asyncio
async def test_workflow_passes_override_to_chunk_text():
    from src.temporal.workflows import document_ingestion

    fake = FakeWorkflowModule(dict(HAPPY_OUTPUTS))
    workflow = document_ingestion.DocumentIngestionWorkflow()
    with patch.object(document_ingestion, "workflow", fake):
        await workflow.run(make_workflow_input(chunking_strategy="sentences"))

    (chunk_input,) = fake.calls_for("chunk_text")
    assert chunk_input.strategy == "sentences"


@pytest.fixture()
def ingest_client():
    """TestClient for the ingestion HTTP API with Temporal mocked out."""
    from tests.test_api import _FakeWorkflowResult, _make_mock_settings

    settings = _make_mock_settings()
    temporal = AsyncMock()
    handle = AsyncMock()
    handle.result = AsyncMock(return_value=_FakeWorkflowResult())
    temporal.start_workflow = AsyncMock(return_value=handle)
    with (
        patch("src.api.app.TemporalWorkerManager") as manager_cls,
        patch("src.api.auth.get_settings", return_value=settings),
    ):
        manager = manager_cls.return_value
        manager.start = AsyncMock()
        manager.stop = AsyncMock()
        manager.get_client = AsyncMock(return_value=temporal)
        manager.is_running = True

        from src.api.app import create_app

        with TestClient(create_app(settings)) as client:
            client._temporal = temporal  # type: ignore[attr-defined]  # test handle
            yield client


def test_ingest_endpoint_maps_chunking_strategy(ingest_client):
    response = ingest_client.post(
        "/ingest",
        json={**_INGEST_PAYLOAD, "chunking_strategy": "paragraphs"},
        headers={"X-API-Key": VALID_API_KEY},
    )

    assert response.status_code == 202, response.text
    workflow_input = ingest_client._temporal.start_workflow.call_args[0][1]
    assert workflow_input.chunking_strategy == "paragraphs"


def test_ingest_endpoint_rejects_unknown_chunking_strategy(ingest_client):
    response = ingest_client.post(
        "/ingest",
        json={**_INGEST_PAYLOAD, "chunking_strategy": "words"},
        headers={"X-API-Key": VALID_API_KEY},
    )

    assert response.status_code == 422
    ingest_client._temporal.start_workflow.assert_not_awaited()


# ---------------------------------------------------------------------------
# #411 correlation_id across the MQ hop
# ---------------------------------------------------------------------------


def _record_log_context(trigger: TemporalWorkflowTrigger) -> list[dict]:
    """Make start_workflow record the structlog context active when it runs,
    i.e. what every log line emitted while handling the message carries."""
    seen: list[dict] = []
    handle = MagicMock()
    handle.result = AsyncMock(return_value=MagicMock())

    async def start_workflow(*_args, **_kwargs):
        seen.append(dict(structlog.contextvars.get_contextvars()))
        return handle

    trigger._client.start_workflow = AsyncMock(side_effect=start_workflow)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["trigger_workflow_async", "trigger_workflow"])
async def test_trigger_binds_correlation_id_while_handling(sample_upload_message, method):
    sample_upload_message["correlation_id"] = "req-411"
    trigger = _ready_trigger()
    seen = _record_log_context(trigger)

    await getattr(trigger, method)(sample_upload_message)

    assert seen == [{"correlation_id": "req-411"}]
    assert _started_input(trigger).correlation_id == "req-411"
    # Unbound afterwards, so the next message on this consumer starts clean.
    assert "correlation_id" not in structlog.contextvars.get_contextvars()


@pytest.mark.asyncio
async def test_message_without_correlation_id_binds_nothing(sample_upload_message):
    trigger = _ready_trigger()
    seen = _record_log_context(trigger)

    await trigger.trigger_workflow_async(sample_upload_message)

    assert seen == [{}]
    assert _started_input(trigger).correlation_id is None


@pytest.mark.asyncio
async def test_poison_message_log_still_carries_correlation_id():
    """The dead-letter log line is the one an operator most needs to find."""
    trigger = _ready_trigger()
    seen: list[dict] = []

    async def record_dead_letter(**_kwargs):
        seen.append(dict(structlog.contextvars.get_contextvars()))

    trigger._record_dead_letter = record_dead_letter  # type: ignore[method-assign]

    await trigger.trigger_workflow_async({"document_id": "d", "correlation_id": "req-bad"})

    assert seen == [{"correlation_id": "req-bad"}]


@pytest.mark.asyncio
async def test_conversation_trigger_binds_correlation_id():
    from src.temporal.conversation_trigger import ConversationTurnTrigger

    trigger = ConversationTurnTrigger(_settings())
    trigger._initialized = True
    trigger._client = MagicMock()
    seen: list[dict] = []

    async def signal_with_start(*_args, **_kwargs):
        seen.append(dict(structlog.contextvars.get_contextvars()))

    trigger._client.start_workflow = AsyncMock(side_effect=signal_with_start)
    # No workflow is running under the conversation's pre-#443 id.
    trigger._client.get_workflow_handle.return_value.describe = AsyncMock(
        return_value=MagicMock(status=None)
    )
    await trigger.trigger_turn_async(
        {
            "event_type": "conversation.turn",
            "workspace_id": "ws-1",
            "user_id": "u",
            "external_id": "conv-1",
            "turn_id": "t1",
            "role": "user",
            "text": "hi",
            "ts": "2026-12-19T00:00:00Z",
            "timestamp": "2026-12-19T00:00:00Z",
            "correlation_id": "req-turn",
        }
    )

    assert seen == [{"correlation_id": "req-turn"}]


@pytest.mark.asyncio
async def test_workflow_echoes_correlation_id_on_the_completion_event():
    from src.temporal.workflows import document_ingestion

    fake = FakeWorkflowModule(dict(HAPPY_OUTPUTS))
    workflow = document_ingestion.DocumentIngestionWorkflow()
    with patch.object(document_ingestion, "workflow", fake):
        await workflow.run(make_workflow_input(correlation_id="req-411"))

    (completion,) = fake.calls_for("publish_completion")
    assert completion.correlation_id == "req-411"


@pytest.mark.asyncio
async def test_publish_completion_puts_correlation_id_on_the_event():
    from src.temporal.activities.completion import publish_completion
    from tests.test_workflow_completion import make_completion_input, make_mock_mq

    mq = make_mock_mq()
    with patch("src.temporal.shared_services.get_mq_service", new=AsyncMock(return_value=mq)):
        await publish_completion(make_completion_input(correlation_id="req-411"))

    _topic, message = mq.publish.call_args[0]
    assert message["correlation_id"] == "req-411"
