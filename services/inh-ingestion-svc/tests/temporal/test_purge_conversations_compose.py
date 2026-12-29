"""A purge stops the workspace's conversations, and only those (#450).

Needs a real Temporal server: the time-skipping test server has no workflow
visibility, which the purge uses to find conversations. Marked `compose` like
test_chunk_edit_workflow_compose.py. The database is a fake; the ingestion half
of the activity is covered in test_purge_workspace_activities.py.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Sequence
from unittest.mock import AsyncMock, MagicMock

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import RawValue
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Worker

from src.temporal import shared_services
from src.temporal.activities.purge import cancel_inflight_ingestion
from src.temporal.conversation_identity import legacy_conversation_id
from src.temporal.conversation_trigger import ConversationTurnTrigger
from src.temporal.models import PurgeWorkspaceInput
from src.temporal.workflows.conversation_memory import ConversationMemoryWorkflow
from tests.temporal.test_conversation_memory_workflow import (
    _input,
    _turn,
    mock_ensure_tenant_ready,
)

pytestmark = [pytest.mark.compose, pytest.mark.asyncio]

TEST_TEMPORAL_HOST = os.getenv("TEST_TEMPORAL_HOST", "localhost:17233")


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database here."""
    yield


@pytest.fixture
async def client() -> Client:
    return await Client.connect(TEST_TEMPORAL_HOST, namespace="default")


@pytest.fixture
def names():
    """Unique workspaces whose legacy ids collide: `a` + `b-x` and `a-b` + `x`."""
    team = f"purge-{uuid.uuid4().hex[:8]}"
    return team, f"{team}-b"


@pytest.fixture
def purge(client, monkeypatch):
    db = MagicMock()
    db.get_in_flight_document_ids = AsyncMock(return_value=[])
    monkeypatch.setattr(shared_services, "get_db_service", lambda: db)
    monkeypatch.setattr(shared_services, "get_temporal_client", AsyncMock(return_value=client))

    async def run(workspace_id: str) -> int:
        return await ActivityEnvironment().run(
            cancel_inflight_ingestion, PurgeWorkspaceInput(workspace_id, "op@example.com")
        )

    return run


async def _status(client: Client, workflow_id: str) -> WorkflowExecutionStatus | None:
    return (await client.get_workflow_handle(workflow_id).describe()).status


async def _until_visible(client: Client, *workflow_ids: str) -> None:
    """Visibility is eventually consistent; wait until every run is listed."""
    query = "WorkflowType = 'ConversationMemoryWorkflow' AND ExecutionStatus = 'Running'"
    for _ in range(100):
        listed = {w.id async for w in client.list_workflows(query)}
        if set(workflow_ids) <= listed:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("conversations never became visible")


async def _start_through_trigger(client: Client, workspace_id: str, external_id: str) -> str:
    settings = MagicMock(
        temporal_task_queue=f"no-worker-{workspace_id}",
        conversation_flush_char_threshold=4000,
        conversation_flush_idle_seconds=90,
        conversation_continue_as_new_turns=500,
        conversation_idle_finalize_hours=24,
    )
    trigger = ConversationTurnTrigger(settings)
    trigger._client, trigger._initialized = client, True
    return await trigger.trigger_turn_async(
        {
            "event_type": "conversation.turn",
            "workspace_id": workspace_id,
            "user_id": "u",
            "external_id": external_id,
            "turn_id": "t1",
            "role": "user",
            "text": "hello",
            "ts": "2026-12-24T00:00:00Z",
            "timestamp": "2026-12-24T00:00:00Z",
        }
    )


async def test_stops_unstored_conversations_of_this_workspace_only(client, names, purge):
    purged, other = names
    mine = [await _start_through_trigger(client, purged, f"c{i}") for i in range(2)]
    theirs = await _start_through_trigger(client, other, "c0")
    try:
        await _until_visible(client, *mine, theirs)

        assert await purge(purged) == 2

        assert {await _status(client, w) for w in mine} == {WorkflowExecutionStatus.TERMINATED}
        assert await _status(client, theirs) == WorkflowExecutionStatus.RUNNING
        assert await purge(purged) == 0, "a second purge has nothing left to stop"
    finally:
        await client.get_workflow_handle(theirs).terminate()


async def test_legacy_run_without_memo_is_matched_by_its_owner(client, names, purge):
    """Runs from before the memo existed, under an id both workspaces share."""
    owner, other = names
    workflow_id = legacy_conversation_id(owner, "b-x")
    assert workflow_id == legacy_conversation_id(other, "x")
    await client.start_workflow(
        ConversationMemoryWorkflow.run,
        _input(workspace_id=owner, external_id="b-x"),
        id=workflow_id,
        task_queue=f"no-worker-{owner}",
    )
    await _until_visible(client, workflow_id)

    assert await purge(other) == 0
    assert await _status(client, workflow_id) == WorkflowExecutionStatus.RUNNING

    assert await purge(owner) == 1
    assert await _status(client, workflow_id) == WorkflowExecutionStatus.TERMINATED


async def test_purged_conversation_writes_nothing_more(client, names, purge):
    """The bug itself: an open conversation, past its purge-marker check, with
    turns still buffered. No activity may run for it after the purge."""
    workspace_id, _ = names
    queue = f"purge-{workspace_id}"
    after_purge: list[str] = []
    purged = False

    @activity.defn(dynamic=True)
    async def any_other_activity(args: Sequence[RawValue]) -> None:
        if purged:
            after_purge.append(activity.info().activity_type)

    async with Worker(
        client,
        task_queue=queue,
        workflows=[ConversationMemoryWorkflow],
        activities=[mock_ensure_tenant_ready, any_other_activity],
    ):
        handle = await client.start_workflow(
            ConversationMemoryWorkflow.run,
            _input(workspace_id=workspace_id, tenant_id=42, flush_idle_seconds=3),
            id=f"convh-{workspace_id}",
            task_queue=queue,
            memo={"workspace_id": workspace_id},
            start_signal="add_turn",
            start_signal_args=[_turn()],
        )
        await _until_visible(client, handle.id)
        purged = True
        assert await purge(workspace_id) == 1
        await asyncio.sleep(5)  # past the idle flush

    assert after_purge == []


async def test_memo_survives_continue_as_new(client, names, purge):
    """A long conversation is a chain of runs; the purge must find the last one."""
    workspace_id, _ = names
    queue = f"purge-{workspace_id}"

    @activity.defn(dynamic=True)
    async def fail(args: Sequence[RawValue]) -> None:
        raise RuntimeError("flush fails; the turn still counts towards continue_as_new")

    async with Worker(
        client,
        task_queue=queue,
        workflows=[ConversationMemoryWorkflow],
        activities=[mock_ensure_tenant_ready, fail],
    ):
        handle = await client.start_workflow(
            ConversationMemoryWorkflow.run,
            _input(
                workspace_id=workspace_id,
                tenant_id=42,
                flush_char_threshold=1,
                continue_as_new_turns=1,
            ),
            id=f"convh-{workspace_id}",
            task_queue=queue,
            memo={"workspace_id": workspace_id},
            start_signal="add_turn",
            start_signal_args=[_turn()],
        )
        for _ in range(300):
            description = await client.get_workflow_handle(handle.id).describe()
            if description.run_id != handle.first_execution_run_id:
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("never continued as new")
        assert await description.memo() == {"workspace_id": workspace_id}
        await _until_visible(client, handle.id)

        assert await purge(workspace_id) == 1
        assert await _status(client, handle.id) == WorkflowExecutionStatus.TERMINATED
