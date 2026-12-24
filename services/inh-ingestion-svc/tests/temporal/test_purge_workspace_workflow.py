"""A purge finishes only when every store was checked and is empty, and then
announces itself once (#450).

`fixtures/purge_history_pre_450.json` is the history of a purge recorded with
the code from before the publish step existed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError, WorkflowHistory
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
    def __init__(
        self,
        publish_failures: int = 0,
        fail_step: tuple[str, int] | None = None,
        left: int = 0,
    ) -> None:
        # (activity, n): that activity fails from its n-th call on.
        self._fail_step = fail_step
        self._left = left
        self.calls: list[str] = []
        self.published: list[tuple[str, str]] = []
        self._publish_failures = publish_failures

    def _step(self, name: str, result: Any = None):
        async def step(input: PurgeWorkspaceInput) -> Any:
            self.calls.append(name)
            if self._fail_step and name == self._fail_step[0]:
                if self.calls.count(name) >= self._fail_step[1]:
                    raise ConnectionError("store down")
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
            self._step("verify_purge", {"processed_documents": self._left}),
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
        assert backend.calls[-4:] == [
            "verify_purge",
            "record_purge_receipt",
            "mark_workspace_purged",
            "publish_workspace_purged",
        ]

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

    @pytest.mark.parametrize(
        "fail_step",
        [
            ("purge_weaviate_collection", 1),
            ("purge_audit_logs", 1),
            ("purge_postgres_side_tables", 1),
            ("verify_purge", 2),  # the first call only counts what is there
        ],
    )
    async def test_unreachable_store_leaves_the_workspace_purging(self, fail_step):
        backend = _Backend(fail_step=fail_step)

        with pytest.raises(WorkflowFailureError):
            await _purge(backend)

        assert "mark_workspace_purging" in backend.calls
        for step in ("record_purge_receipt", "mark_workspace_purged", "publish_workspace_purged"):
            assert step not in backend.calls

    async def test_conversations_are_stopped_before_a_store_can_fail(self):
        backend = _Backend(fail_step=("verify_purge", 1))

        with pytest.raises(WorkflowFailureError):
            await _purge(backend)

        assert backend.calls[:3] == [
            "mark_workspace_purging",
            "cancel_inflight_ingestion",
            "verify_purge",
        ]

    async def test_leftover_data_is_reported_but_not_announced(self):
        backend = _Backend(left=3)

        result = await _purge(backend)

        assert result.verified is False
        assert backend.calls[-1] == "record_purge_receipt"

    async def test_purge_started_before_the_upgrade_replays(self):
        history = WorkflowHistory.from_json("purge-ws1", HISTORY.read_text())
        await Replayer(workflows=[PurgeWorkspaceWorkflow]).replay_workflow(history)
