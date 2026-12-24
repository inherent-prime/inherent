"""Unit tests for ConversationTurnTrigger (#306).

Mirrors test_temporal_trigger.py's mocked-client pattern (no real Temporal
server needed): a mocked `Client.start_workflow` proves the CALL SHAPE --
workflow id, id_conflict_policy, start_signal/start_signal_args -- without
needing a live Temporal server.

Overrides the package-level DB-dependent `cleanup_test_data` autouse fixture
with a no-op (same as test_temporal_trigger.py) -- these tests are pure/
mocked, no PostgreSQL interaction.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs
from temporalio.client import WorkflowExecutionStatus
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.service import RPCError, RPCStatusCode

from src.temporal.conversation_identity import conversation_id, legacy_conversation_id
from src.temporal.conversation_trigger import ConversationTurnTrigger, get_conversation_trigger
from src.temporal.models import ConversationMemoryInput, ConversationTurnSignal


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No-op override so this module's tests run without a live database."""
    yield


def _make_settings():
    settings = MagicMock()
    settings.temporal_host = "localhost:7233"
    settings.temporal_namespace = "default"
    settings.temporal_task_queue = "ingestion"
    return settings


def _turn_message(**overrides) -> dict:
    base = {
        "event_type": "conversation.turn",
        "workspace_id": "ws-1",
        "user_id": "user-1",
        "external_id": "conv-abc",
        "turn_id": "turn-1",
        "role": "user",
        "text": "hello",
        "ts": "2026-08-31T10:00:00Z",
        "client": "agent-cli",
        "timestamp": "2026-08-31T10:00:01Z",
    }
    base.update(overrides)
    return base


def _ready_trigger(
    stored_id: str | None = None, legacy_run: dict | None = None
) -> ConversationTurnTrigger:
    """`stored_id`: id of the conversation's existing row. `legacy_run`: the
    status and external id of a workflow found under the legacy id."""
    db = MagicMock()
    db.get_conversation_document_id = AsyncMock(return_value=stored_id)
    trigger = ConversationTurnTrigger(_make_settings(), db_service=db)
    trigger._initialized = True
    trigger._client = MagicMock()
    trigger._client.start_workflow = AsyncMock(return_value=MagicMock())
    handle = MagicMock()
    if legacy_run is None:
        handle.describe = AsyncMock(side_effect=RPCError("none", RPCStatusCode.NOT_FOUND, b""))
    else:
        handle.describe = AsyncMock(return_value=MagicMock(status=legacy_run["status"]))
        handle.query = AsyncMock(return_value={"external_id": legacy_run["external_id"]})
    trigger._client.get_workflow_handle = MagicMock(return_value=handle)
    return trigger


class TestInitialState:
    def test_client_is_none_initially(self):
        trigger = ConversationTurnTrigger(_make_settings())
        assert trigger._client is None

    def test_initialized_is_false_initially(self):
        trigger = ConversationTurnTrigger(_make_settings())
        assert trigger._initialized is False


class TestTriggerTurnAsync:
    """The core #306 contract: signal_with_start with USE_EXISTING, never
    TERMINATE_EXISTING -- a later turn must never kill a running
    conversation (see conversation_trigger.py's module docstring)."""

    @pytest.mark.asyncio
    async def test_uses_signal_with_start_and_use_existing_conflict_policy(self):
        trigger = _ready_trigger()

        await trigger.trigger_turn_async(_turn_message())

        _, kwargs = trigger._client.start_workflow.call_args
        assert kwargs["id_conflict_policy"] == WorkflowIDConflictPolicy.USE_EXISTING
        assert kwargs["start_signal"] == "add_turn"
        assert len(kwargs["start_signal_args"]) == 1
        assert isinstance(kwargs["start_signal_args"][0], ConversationTurnSignal)

    @pytest.mark.asyncio
    async def test_workflow_id_is_deterministic_from_workspace_and_external_id(self):
        trigger = _ready_trigger()

        await trigger.trigger_turn_async(_turn_message(workspace_id="ws-x", external_id="conv-y"))

        _, kwargs = trigger._client.start_workflow.call_args
        assert kwargs["id"] == conversation_id("ws-x", "conv-y")
        # A workspace purge finds the workspace's conversations by this memo (#450).
        assert kwargs["memo"] == {"workspace_id": "ws-x"}

    @pytest.mark.asyncio
    async def test_two_turns_for_same_conversation_use_the_same_workflow_id(self):
        """The property that makes USE_EXISTING correct: turn 2 must target
        the SAME workflow id as turn 1."""
        trigger = _ready_trigger()

        await trigger.trigger_turn_async(_turn_message(turn_id="t1"))
        await trigger.trigger_turn_async(_turn_message(turn_id="t2"))

        first_id = trigger._client.start_workflow.call_args_list[0].kwargs["id"]
        second_id = trigger._client.start_workflow.call_args_list[1].kwargs["id"]
        assert first_id == second_id

    @pytest.mark.asyncio
    async def test_run_args_carry_conversation_identity(self):
        trigger = _ready_trigger()

        await trigger.trigger_turn_async(
            _turn_message(workspace_id="ws-1", external_id="conv-abc", user_id="user-9")
        )

        args, _ = trigger._client.start_workflow.call_args
        run_input = args[1]
        assert isinstance(run_input, ConversationMemoryInput)
        assert run_input.workspace_id == "ws-1"
        assert run_input.external_id == "conv-abc"
        assert run_input.user_id == "user-9"

    @pytest.mark.asyncio
    async def test_signal_args_carry_turn_fields(self):
        trigger = _ready_trigger()

        await trigger.trigger_turn_async(
            _turn_message(
                turn_id="turn-42", role="assistant", text="the answer is 42", client="sdk-py"
            )
        )

        _, kwargs = trigger._client.start_workflow.call_args
        signal = kwargs["start_signal_args"][0]
        assert signal.turn_id == "turn-42"
        assert signal.role == "assistant"
        assert signal.text == "the answer is 42"
        assert signal.client == "sdk-py"

    @pytest.mark.asyncio
    async def test_poison_message_is_dropped_not_raised(self):
        trigger = _ready_trigger()

        result = await trigger.trigger_turn_async({"not": "a valid conversation turn message"})

        assert result == ""
        trigger._client.start_workflow.assert_not_called()

    @pytest.mark.asyncio
    async def test_poison_log_has_ids_but_no_text_or_tags(self):
        with capture_logs() as logs:
            await _ready_trigger().trigger_turn_async(
                _turn_message(role="system", text="raw text", user_tags=["raw tag"])
            )

        assert logs[-1]["log_level"] == "error"
        assert logs[-1]["turn_id"] == _turn_message()["turn_id"]
        assert [e["field"] for e in logs[-1]["validation_errors"]] == ["role"]
        assert "raw t" not in str(logs)

    @pytest.mark.asyncio
    async def test_tags_reach_the_signal_and_are_optional(self):
        trigger = _ready_trigger()
        for extra in ({"user_tags": ["billing"]}, {}):
            await trigger.trigger_turn_async(_turn_message(**extra))

        calls = trigger._client.start_workflow.call_args_list
        assert [c.kwargs["start_signal_args"][0].user_tags for c in calls] == [["billing"], None]

    @pytest.mark.parametrize(
        ("timestamp", "expected"),
        [
            ("2026-12-24T10:00:00.000001+00:00", 1_798_106_400_000_001),
            ("2026-12-24T12:00:00.000001+02:00", 1_798_106_400_000_001),
            ("2026-12-24T10:00:00", 1_798_106_400_000_000),
            ("not a time", 0),
        ],
    )
    @pytest.mark.asyncio
    async def test_publish_time_reaches_the_signal_as_a_number(self, timestamp, expected):
        """#449: as text, the first two would not compare as equal."""
        trigger = _ready_trigger()
        await trigger.trigger_turn_async(_turn_message(timestamp=timestamp))

        signal = trigger._client.start_workflow.call_args.kwargs["start_signal_args"][0]
        assert signal.user_tags_at == expected

    @pytest.mark.asyncio
    async def test_transient_temporal_failure_propagates(self):
        """A malformed message is dropped (poison); a genuinely transient
        Temporal-unavailable failure must propagate so the MQ consumer
        leaves the message pending for redelivery."""
        trigger = _ready_trigger()
        trigger._client.start_workflow = AsyncMock(side_effect=RuntimeError("temporal down"))

        with pytest.raises(RuntimeError, match="temporal down"):
            await trigger.trigger_turn_async(_turn_message())


NEW_ID = conversation_id("team", "a-notes")


class TestConversationId:
    """#443: ids can't collide across workspaces, and old conversations keep theirs."""

    async def _started_ids(self, trigger: ConversationTurnTrigger) -> tuple[str, str]:
        """(workflow id, document id)"""
        await trigger.trigger_turn_async(_turn_message(workspace_id="team", external_id="a-notes"))
        args, kwargs = trigger._client.start_workflow.call_args
        signal = kwargs["start_signal_args"][0]
        assert (signal.workspace_id, signal.external_id) == ("team", "a-notes")
        return kwargs["id"], args[1].document_id

    def test_pairs_that_shared_a_legacy_id_no_longer_do(self):
        assert legacy_conversation_id("team-a", "notes") == legacy_conversation_id(
            "team", "a-notes"
        )
        assert conversation_id("team-a", "notes") != conversation_id("team", "a-notes")

    def test_id_fits_the_document_id_column(self):
        assert len(conversation_id("w" * 255, "e" * 255)) <= 100

    @pytest.mark.asyncio
    async def test_new_conversation_gets_the_unambiguous_id(self):
        assert await self._started_ids(_ready_trigger()) == (NEW_ID, NEW_ID)

    @pytest.mark.asyncio
    async def test_stored_conversation_keeps_its_document_id(self):
        trigger = _ready_trigger(stored_id="conv-team-a-notes")
        assert await self._started_ids(trigger) == (NEW_ID, "conv-team-a-notes")

    @pytest.mark.asyncio
    async def test_stored_conversation_never_signals_another_workspaces_workflow(self):
        """team-a's workflow runs under the id our row has; it would reject our turn."""
        trigger = _ready_trigger(
            stored_id="conv-team-a-notes",
            legacy_run={"status": WorkflowExecutionStatus.RUNNING, "external_id": "notes"},
        )
        assert await self._started_ids(trigger) == (NEW_ID, "conv-team-a-notes")

    @pytest.mark.asyncio
    async def test_own_running_legacy_workflow_is_reused_before_its_first_flush(self):
        trigger = _ready_trigger(
            legacy_run={"status": WorkflowExecutionStatus.RUNNING, "external_id": "a-notes"}
        )
        assert await self._started_ids(trigger) == ("conv-team-a-notes", "conv-team-a-notes")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "legacy_run",
        [
            {"status": WorkflowExecutionStatus.RUNNING, "external_id": "notes"},  # team-a's
            {"status": WorkflowExecutionStatus.COMPLETED, "external_id": "a-notes"},
        ],
    )
    async def test_other_legacy_workflows_are_never_signalled(self, legacy_run):
        trigger = _ready_trigger(legacy_run=legacy_run)
        assert await self._started_ids(trigger) == (NEW_ID, NEW_ID)

    @pytest.mark.asyncio
    async def test_failed_legacy_lookup_leaves_the_message_for_redelivery(self):
        trigger = _ready_trigger()
        trigger._client.get_workflow_handle.return_value.describe = AsyncMock(
            side_effect=RPCError("down", RPCStatusCode.UNAVAILABLE, b"")
        )
        with pytest.raises(RPCError):
            await trigger.trigger_turn_async(_turn_message())
        trigger._client.start_workflow.assert_not_called()


class TestGetConversationTrigger:
    def test_returns_same_instance_on_repeated_calls(self):
        import src.temporal.conversation_trigger as mod

        mod._conversation_trigger = None
        settings = _make_settings()
        t1 = get_conversation_trigger(settings)
        t2 = get_conversation_trigger(settings)
        assert t1 is t2
        mod._conversation_trigger = None

    def test_backfills_db_service_without_downgrading_to_none(self):
        import src.temporal.conversation_trigger as mod

        mod._conversation_trigger = None
        settings = _make_settings()
        db = MagicMock()
        t1 = get_conversation_trigger(settings)
        assert t1._db_service is None
        t2 = get_conversation_trigger(settings, db_service=db)
        assert t1 is t2
        assert t2._db_service is db
        mod._conversation_trigger = None
