"""A purge finishes only when every store was checked and is empty, and then
announces itself once (#450).

The histories in `fixtures/` were recorded with older code: `pre_450` from before
the publish step existed, `pre_464` from before uploaded files were purged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from temporalio import activity, workflow
from temporalio.client import WorkflowFailureError, WorkflowHistory
from temporalio.common import RawValue, RetryPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from src.temporal.activities.purge import record_purge_receipt
from src.temporal.models import (
    PurgeWorkspaceInput,
    PurgeWorkspaceResult,
    UploadedFilesCheck,
)
from src.temporal.workflows.purge_workspace import PurgeWorkspaceWorkflow

FIXTURES = Path(__file__).parent / "fixtures"
QUEUE = "purge-test-queue"


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database here."""
    yield


@workflow.defn(name="PurgeWorkspaceWorkflow", sandboxed=False)
class _OldPurge:
    """The version before #464, up to its first step."""

    @workflow.run
    async def run(self, input: PurgeWorkspaceInput) -> None:
        await workflow.execute_activity(
            "mark_workspace_purging", input, start_to_close_timeout=timedelta(seconds=30)
        )


@workflow.defn(sandboxed=False)
class _SendReceipt:
    """Runs the receipt activity with payloads as they were recorded."""

    @workflow.run
    async def run(self, a: RawValue, b: RawValue, c: RawValue, d: RawValue) -> None:
        await workflow.execute_activity(
            "record_purge_receipt",
            args=[a, b, c, d],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


class _Backend:
    def __init__(
        self,
        publish_failures: int = 0,
        fail_step: tuple[str, int] | None = None,
        left: int = 0,
        left_files: int = 0,
    ) -> None:
        self._left_files = left_files
        self.receipt: dict[str, Any] = {}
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

    async def record_purge_receipt(self, **receipt: Any) -> None:
        """The database, as the real receipt activity calls it."""
        self.calls.append("record_purge_receipt")
        self.receipt = receipt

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
            self._step("count_uploaded_files", UploadedFilesCheck("uploads", self._left_files)),
            self._step("cancel_inflight_ingestion", 1),
            self._step("purge_uploaded_files", 5),
            self._step("purge_postgres_documents", 2),
            self._step("purge_postgres_side_tables", {}),
            self._step("purge_weaviate_collection", True),
            self._step("purge_audit_logs", 0),
            self._step("revoke_workspace_api_keys", 1),
            record_purge_receipt,
            self.publish,
        ]

    @contextmanager
    def database(self) -> Iterator[None]:
        with patch("src.temporal.shared_services.get_db_service", return_value=self):
            yield


async def _purge(backend: _Backend) -> PurgeWorkspaceResult:
    with backend.database():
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
        assert backend.calls[-5:] == [
            "verify_purge",
            "count_uploaded_files",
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
            ("purge_uploaded_files", 1),
            ("count_uploaded_files", 2),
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

    async def test_files_go_before_the_rows_that_name_their_bucket(self):
        backend = _Backend()

        await _purge(backend)

        assert backend.calls.index("purge_uploaded_files") < backend.calls.index(
            "purge_postgres_documents"
        )

    async def test_leftover_files_are_reported_but_not_announced(self):
        backend = _Backend(left_files=1)

        result = await _purge(backend)

        assert result.verified is False
        assert result.residue == {"processed_documents": 0, "uploaded_files": 1}
        assert backend.receipt["counts_after"]["uploaded_files"] == 1
        assert backend.calls[-1] == "record_purge_receipt"

    async def test_report_and_receipt_name_the_checked_bucket(self):
        backend = _Backend()

        result = await _purge(backend)

        assert result.uploaded_files_bucket == "uploads"
        assert backend.receipt["uploaded_files_bucket"] == "uploads"

    async def test_purge_in_its_first_step_during_the_upgrade_keeps_the_files(self):
        backend = _Backend()
        async with await WorkflowEnvironment.start_time_skipping() as env:
            # No activities: the first step is scheduled but cannot finish.
            async with Worker(
                env.client, task_queue=QUEUE, workflows=[_OldPurge], max_cached_workflows=0
            ):
                handle = await env.client.start_workflow(
                    "PurgeWorkspaceWorkflow",
                    PurgeWorkspaceInput(workspace_id="ws1", operator="op@example.com"),
                    id="purge-ws1",
                    task_queue=QUEUE,
                    result_type=PurgeWorkspaceResult,
                )
                async with asyncio.timeout(20):
                    while not (await handle.describe()).raw_description.pending_activities:
                        await asyncio.sleep(0.05)
            with backend.database():
                async with Worker(
                    env.client,
                    task_queue=QUEUE,
                    workflows=[PurgeWorkspaceWorkflow],
                    activities=backend.activities(),
                ):
                    result = await handle.result()

        assert "purge_postgres_documents" in backend.calls
        assert "purge_uploaded_files" not in backend.calls
        assert "uploaded_files" not in result.residue
        assert result.uploaded_files_bucket is None
        assert backend.receipt["workspace_id"] == "ws1"
        assert backend.receipt["uploaded_files_bucket"] is None

    async def test_receipt_step_sent_by_the_released_version_is_written(self):
        """A purge that was at this step during the upgrade: the exact old payloads."""
        history = WorkflowHistory.from_json(
            "purge-ws1", (FIXTURES / "purge_history_pre_450.json").read_text()
        )
        [sent] = [
            event.activity_task_scheduled_event_attributes.input.payloads
            for event in history.events
            if event.activity_task_scheduled_event_attributes.activity_type.name
            == "record_purge_receipt"
        ]
        backend = _Backend()
        with backend.database():
            async with (
                await WorkflowEnvironment.start_time_skipping() as env,
                Worker(
                    env.client,
                    task_queue=QUEUE,
                    workflows=[_SendReceipt],
                    activities=[record_purge_receipt],
                ),
            ):
                await env.client.execute_workflow(
                    _SendReceipt.run,
                    args=[RawValue(payload) for payload in sent],
                    id="receipt",
                    task_queue=QUEUE,
                )

        assert backend.receipt["workspace_id"] == "ws1"
        assert backend.receipt["purge_workflow_id"] == "purge-ws1"
        assert backend.receipt["uploaded_files_bucket"] is None

    async def test_leftover_data_is_reported_but_not_announced(self):
        backend = _Backend(left=3)

        result = await _purge(backend)

        assert result.verified is False
        assert backend.calls[-1] == "record_purge_receipt"

    @pytest.mark.parametrize("name", ["purge_history_pre_450", "purge_history_pre_464"])
    async def test_purge_started_before_the_upgrade_replays(self, name):
        history = WorkflowHistory.from_json("purge-ws1", (FIXTURES / f"{name}.json").read_text())
        await Replayer(workflows=[PurgeWorkspaceWorkflow]).replay_workflow(history)
