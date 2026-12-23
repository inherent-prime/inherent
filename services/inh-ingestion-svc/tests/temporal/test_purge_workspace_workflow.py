"""The purge announces itself once, and never fails because of it (#450).

`fixtures/purge_history_pre_450.json` is the history of a purge recorded with
the code from before the publish step existed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from src.temporal.models import PurgeWorkspaceInput, PurgeWorkspaceResult
from src.temporal.workflows.purge_workspace import PurgeWorkspaceWorkflow

HISTORY = Path(__file__).parent / "fixtures" / "purge_history_pre_450.json"
QUEUE = "purge-test-queue"


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database here."""
    yield


class _Backend:
    def __init__(self, publish_failures: int = 0) -> None:
        self.calls: list[str] = []
        self.published: list[tuple[str, str]] = []
        self._publish_failures = publish_failures

    def _step(self, name: str, result: Any = None):
        async def step(input: PurgeWorkspaceInput) -> Any:
            self.calls.append(name)
            return result

        return activity.defn(name=name)(step)

    @activity.defn(name="record_purge_receipt")
    async def receipt(
        self, input: PurgeWorkspaceInput, wf_id: str, before: dict[str, int], after: dict[str, int]
    ) -> None:
        self.calls.append("record_purge_receipt")

    @activity.defn(name="publish_workspace_purged")
    async def publish(self, input: PurgeWorkspaceInput, purged_at: str) -> bool:
        self.calls.append("publish_workspace_purged")
        self.published.append((input.workspace_id, purged_at))
        if len(self.published) <= self._publish_failures:
            raise ConnectionError("mq down")
        return True

    def activities(self) -> list:
        return [
            self._step("mark_workspace_purging"),
            self._step("mark_workspace_purged"),
            self._step("verify_purge", {"processed_documents": 0}),
            self._step("cancel_inflight_ingestion", 1),
            self._step("purge_postgres_documents", 2),
            self._step("purge_postgres_side_tables", {}),
            self._step("purge_weaviate_collection", True),
            self._step("purge_audit_logs", 0),
            self._step("revoke_workspace_api_keys", 1),
            self.receipt,
            self.publish,
        ]


async def _purge(backend: _Backend) -> PurgeWorkspaceResult:
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[PurgeWorkspaceWorkflow],
            activities=backend.activities(),
        ),
    ):
        return await env.client.execute_workflow(
            PurgeWorkspaceWorkflow.run,
            PurgeWorkspaceInput(workspace_id="ws1", operator="op@example.com"),
            id="purge-ws1",
            task_queue=QUEUE,
        )


@pytest.mark.asyncio
class TestWorkspacePurgedEvent:
    async def test_published_once_after_everything_is_deleted(self):
        backend = _Backend()

        result = await _purge(backend)

        assert result.verified is True
        assert [ws for ws, _ in backend.published] == ["ws1"]
        assert backend.calls[-2:] == ["record_purge_receipt", "publish_workspace_purged"]

    async def test_a_retry_sends_the_same_event(self):
        backend = _Backend(publish_failures=2)

        await _purge(backend)

        assert len(backend.published) == 3
        assert len(set(backend.published)) == 1

    async def test_purge_succeeds_when_the_event_cannot_be_published(self):
        backend = _Backend(publish_failures=1000)

        result = await _purge(backend)

        assert result.verified is True
        assert len(backend.published) == 5

    async def test_purge_started_before_the_upgrade_replays(self):
        history = WorkflowHistory.from_json("purge-ws1", HISTORY.read_text())
        await Replayer(workflows=[PurgeWorkspaceWorkflow]).replay_workflow(history)
