"""A conversation keeps its turns across runs, deletes and upgrades (#443-#445).

`_Backend` stands in for PostgreSQL and enforces the same rule as the real
store: a write from a run that does not own the row is skipped and reported as
superseded. The real SQL is covered by test_conversation_run_claim.py.

`fixtures/conversation_history_pre_*.json` are histories of a run recorded with
the code from before those issues were fixed. Replaying them proves an upgrade
does not break conversations that are already in flight.
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import asdict
from pathlib import Path

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError, WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from src.services.database import WorkspacePurgedError
from src.temporal.models import (
    ChunkConversationInput,
    ChunkConversationOutput,
    ClaimConversationRunInput,
    FindStoredTurnsInput,
    PublishCompletionInput,
    RecordDeadLetterInput,
    StoreDocumentInput,
    StoreDocumentOutput,
    UpdateTurnTagsInput,
)
from src.temporal.workflows.conversation_memory import ConversationMemoryWorkflow, _payload_bytes
from tests.temporal.test_conversation_memory_workflow import (
    _input,
    _turn,
    mock_cleanup_staging,
    mock_ensure_tenant_ready,
    mock_redact_turns_noop,
    mock_update_workspace_stats,
)

QUEUE = "conversation-continuity-test-queue"
FIXTURES = Path(__file__).parent / "fixtures"
# Two flushes with a re-sent turn in between, still running.
HISTORIES = ["conversation_history_pre_444.json", "conversation_history_pre_449.json"]


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database here: `_Backend` replaces it."""
    yield


class _Backend:
    """One conversation's document row, owned by one workflow run at a time."""

    def __init__(self) -> None:
        self.row_exists = False
        self.owner: str | None = None
        self.stored: list[str] = []  # turn ids currently in the database
        self.turn_count = 0
        self.dead_lettered: list[RecordDeadLetterInput] = []
        self.document_ids: set[str] = set()
        self.finalized = 0
        self.runs: set[str] = set()
        self.completions: list[bool] = []
        self.claimable = True
        self._staged: dict[str, list[str]] = {}
        self.largest_batch = 0
        self.tags: dict[str, list[str] | None] = {}  # by turn id
        self.tags_at: dict[str, int] = {}
        self.tag_updates: list[UpdateTurnTagsInput] = []
        self.tag_update_fails = False
        self.purged_store: str | None = None  # the store that refuses the write
        # Tests hook these to act while the workflow is inside an activity.
        self.during_store = None
        self.during_finalize = None

    def delete(self) -> None:
        self.row_exists, self.owner, self.stored, self.turn_count = False, None, [], 0

    @activity.defn(name="claim_conversation_run")
    async def claim(self, input: ClaimConversationRunInput) -> bool:
        if not self.row_exists or not self.claimable:
            return False
        self.owner = input.workflow_run_id
        return True

    @activity.defn(name="find_stored_turns")
    async def find_stored(self, input: FindStoredTurnsInput) -> list[str]:
        return [t for t in input.turn_ids if t in self.stored]

    @activity.defn(name="chunk_conversation")
    async def chunk(self, input: ChunkConversationInput) -> ChunkConversationOutput:
        self.largest_batch = max(self.largest_batch, len(input.redacted_turns))
        turn_ids = [t.turn_id for t in input.redacted_turns]
        new = [t for t in turn_ids if t not in self.stored]
        self._staged[input.workflow_run_id] = new
        # Like the real activity, the first copy of a turn in a batch wins.
        times = {m.turn_id: m.user_tags_at for m in input.turn_meta}
        for t in reversed(input.redacted_turns):
            if t.turn_id in new:
                self.tags[t.turn_id] = t.user_tags
                if t.user_tags is not None:
                    self.tags_at[t.turn_id] = times[t.turn_id]
        return ChunkConversationOutput(
            chunk_count=len(new),
            already_stored_turn_ids=[t for t in turn_ids if t in self.stored],
            turn_count=self.turn_count + len(new),
        )

    @activity.defn(name="store_in_postgresql")
    async def store_pg(self, input: StoreDocumentInput) -> StoreDocumentOutput:
        if self.purged_store == "postgresql":
            raise WorkspacePurgedError(input.workspace_id)
        if self.row_exists and self.owner != input.workflow_run_id:
            return StoreDocumentOutput(success=False, chunks_stored=0, superseded=True)
        self.runs.add(input.workflow_run_id)
        inserted = not self.row_exists
        self.row_exists, self.owner = True, input.workflow_run_id
        self.document_ids.add(input.document_id)
        self.stored += self._staged[input.workflow_run_id]
        self.turn_count = input.metadata["turn_count"]
        if self.during_store is not None:
            hook, self.during_store = self.during_store, None
            await hook()
        return StoreDocumentOutput(success=True, chunks_stored=1, document_row_inserted=inserted)

    @activity.defn(name="store_in_weaviate")
    async def store_wv(self, input: StoreDocumentInput) -> StoreDocumentOutput:
        if self.purged_store == "weaviate":
            raise WorkspacePurgedError(input.workspace_id)
        return StoreDocumentOutput(success=True, chunks_stored=1)

    @activity.defn(name="update_turn_tags")
    async def update_tags(self, input: UpdateTurnTagsInput) -> None:
        if self.tag_update_fails:
            raise RuntimeError("Weaviate is down")
        self.tag_updates.append(input)
        for t in input.turns:
            if t.user_tags_at > self.tags_at.get(t.turn_id, -1):  # like the real SQL
                self.tags[t.turn_id], self.tags_at[t.turn_id] = t.user_tags, t.user_tags_at

    @activity.defn(name="record_dead_letter")
    async def dead_letter(self, input: RecordDeadLetterInput) -> bool:
        self.dead_lettered.append(input)
        return True

    @activity.defn(name="publish_completion")
    async def finalize(self, input: PublishCompletionInput) -> None:
        self.finalized += 1
        self.completions.append(input.success)
        if self.during_finalize is not None:
            hook, self.during_finalize = self.during_finalize, None
            await hook()

    async def wait_for(self, condition) -> None:
        for _ in range(200):
            if condition(self):
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"never happened; stored={self.stored}")


@pytest.fixture
async def env():
    async with await WorkflowEnvironment.start_time_skipping() as environment:
        yield environment


def _worker(env: WorkflowEnvironment, backend: _Backend) -> Worker:
    return Worker(
        env.client,
        task_queue=QUEUE,
        workflows=[ConversationMemoryWorkflow],
        activities=[
            mock_ensure_tenant_ready,
            mock_redact_turns_noop,
            mock_update_workspace_stats,
            mock_cleanup_staging,
            backend.claim,
            backend.find_stored,
            backend.update_tags,
            backend.chunk,
            backend.store_pg,
            backend.store_wv,
            backend.dead_letter,
            backend.finalize,
        ],
    )


async def _start(
    env: WorkflowEnvironment,
    turn_id: str,
    *,
    user_tags: list[str] | None = None,
    user_tags_at: int = 0,
    **input_overrides,
):
    """Start the conversation; every turn is long enough to flush on its own."""
    overrides = {"flush_char_threshold": 1, "document_id": "convh-test", **input_overrides}
    return await env.client.start_workflow(
        ConversationMemoryWorkflow.run,
        _input(**overrides),
        id="convh-test",
        task_queue=QUEUE,
        start_signal="add_turn",
        start_signal_args=[_turn(turn_id=turn_id, user_tags=user_tags, user_tags_at=user_tags_at)],
    )


class TestRunClaim:
    """#444: a new run of a conversation can store its turns."""

    async def test_turns_added_after_the_conversation_finalized_are_stored(self, env):
        backend = _Backend()
        async with _worker(env, backend):
            for turn_id in ("t1", "t2"):
                handle = await _start(env, turn_id)
                await handle.signal(ConversationMemoryWorkflow.close)
                await handle.result()

        assert backend.stored == ["t1", "t2"]
        assert backend.turn_count == 2, "the second run must continue the count"
        assert backend.dead_lettered == []

    async def test_turn_retried_after_finalize_is_not_stored_twice(self, env):
        backend = _Backend()
        async with _worker(env, backend):
            for turn_id in ("t1", "t1"):
                handle = await _start(env, turn_id)
                await handle.signal(ConversationMemoryWorkflow.add_turn, _turn(turn_id="t2"))
                await handle.signal(ConversationMemoryWorkflow.close)
                await handle.result()

        assert backend.stored == ["t1", "t2"]
        assert backend.turn_count == 2

    async def test_run_that_only_saw_a_retry_finalizes_as_a_success(self, env):
        backend = _Backend()
        async with _worker(env, backend):
            for _ in range(2):
                handle = await _start(env, "t1")
                await handle.signal(ConversationMemoryWorkflow.close)
                await handle.result()

        assert backend.completions == [True, True]

    async def test_duplicate_that_beats_the_new_runs_first_task_is_not_stored_twice(self, env):
        """Signals sent with the start run before `run()` restores the seen ids."""
        backend = _Backend()
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

            handle = await _start(env, "t1", seen_turn_ids=["t1"], document_created=True)
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.stored == ["t1"]

    async def test_turns_added_after_continue_as_new_are_stored(self, env):
        backend = _Backend()
        async with _worker(env, backend):
            await _start(env, "t1", continue_as_new_turns=1)
            handle = env.client.get_workflow_handle("convh-test")
            for n in (2, 3):
                await backend.wait_for(lambda b, n=n: len(b.stored) == n - 1)
                await handle.signal(ConversationMemoryWorkflow.add_turn, _turn(turn_id=f"t{n}"))
            await backend.wait_for(lambda b: len(b.stored) == 3)

        assert backend.stored == ["t1", "t2", "t3"]
        assert backend.document_ids == {"convh-test"}, "the id must survive continue_as_new"

    async def test_turn_arriving_during_the_last_flush_survives_continue_as_new(self, env):
        backend = _Backend()
        async with _worker(env, backend):

            async def add_t2() -> None:
                await env.client.get_workflow_handle("convh-test").signal(
                    "add_turn", _turn(turn_id="t2")
                )

            backend.during_store = add_t2
            await _start(env, "t1", continue_as_new_turns=1)
            await backend.wait_for(lambda b: len(b.stored) == 2)

        assert backend.stored == ["t1", "t2"]
        assert len(backend.runs) == 2, "a waiting turn must not postpone the hand-over"

    async def test_turns_over_the_payload_limit_are_flushed_in_batches(self, env):
        """18 turns of 10k emoji are 180k characters but over 2 MB serialized."""
        backend = _Backend()
        async with _worker(env, backend):

            async def add_large_turns() -> None:
                handle = env.client.get_workflow_handle("convh-test")
                for n in range(18):
                    await handle.signal(
                        "add_turn", _turn(turn_id=f"big{n}", text="\U0001f600" * 10_000)
                    )

            backend.during_store = add_large_turns
            await _start(env, "t1", continue_as_new_turns=1)
            await backend.wait_for(lambda b: len(b.stored) == 19)

        assert backend.stored == ["t1", *(f"big{n}" for n in range(18))]
        # A 10k-emoji turn is 120 KB, so at most 8 fit in a 1 MB batch.
        assert backend.largest_batch <= 8

    async def test_resent_turn_waiting_at_the_hand_over_is_still_checked(self, env):
        """The conversation is deleted and t1 re-sent while t2's flush finishes."""
        backend = _Backend()
        async with _worker(env, backend):
            handle = await _start(env, "t1", continue_as_new_turns=2)
            await backend.wait_for(lambda b: b.stored == ["t1"])

            async def delete_and_resend() -> None:
                backend.delete()
                await env.client.get_workflow_handle("convh-test").signal(
                    "add_turn", _turn(turn_id="t1")
                )

            backend.during_store = delete_and_resend
            await handle.signal(ConversationMemoryWorkflow.add_turn, _turn(turn_id="t2"))
            await backend.wait_for(lambda b: b.stored == ["t1"] and len(b.runs) == 2)

    async def test_turn_arriving_while_finalizing_is_stored(self, env):
        backend = _Backend()
        async with _worker(env, backend):

            async def add_t2() -> None:
                await env.client.get_workflow_handle("convh-test").signal(
                    "add_turn", _turn(turn_id="t2")
                )

            backend.during_finalize = add_t2
            handle = await _start(env, "t1")
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.stored == ["t1", "t2"]
        assert backend.finalized == 2

    async def test_superseded_store_is_dead_lettered_not_reported_as_stored(self, env):
        backend = _Backend()
        backend.row_exists, backend.owner, backend.claimable = True, "a-newer-run", False
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.stored == []
        (row,) = backend.dead_lettered
        assert row.original_message["turn_ids"] == ["t1"]
        assert row.original_message["redacted_turns"], "the text must be recoverable"


class TestPurgedWorkspace:
    @pytest.mark.parametrize("store", ["postgresql", "weaviate"])
    @pytest.mark.asyncio
    async def test_conversation_ends_with_its_turns(self, env, store):
        """A purge can miss an open conversation; its next flush must end it (#450)."""
        backend = _Backend()
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            await backend.wait_for(lambda b: b.stored == ["t1"])

            backend.purged_store = store
            await handle.signal("add_turn", _turn(turn_id="t2"))
            with pytest.raises(WorkflowFailureError, match="Workflow execution failed") as failure:
                await handle.result()

        assert "workspace purged" in str(failure.value.cause)
        assert backend.dead_lettered == []
        assert backend.completions == []


class TestDeletionAwareDedup:
    """#445: save -> delete -> save the same thing again."""

    async def test_same_turn_is_stored_again_after_a_delete(self, env):
        backend = _Backend()
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            await backend.wait_for(lambda b: b.stored == ["t1"])
            backend.delete()
            await handle.signal(ConversationMemoryWorkflow.add_turn, _turn(turn_id="t1"))
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.stored == ["t1"]

    async def test_same_turn_failing_twice_gets_two_dead_letter_rows(self, env):
        backend = _Backend()
        backend.row_exists, backend.owner, backend.claimable = True, "a-newer-run", False
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            for expected in (1, 2):
                await backend.wait_for(lambda b, n=expected: len(b.dead_lettered) == n)
                await handle.signal(ConversationMemoryWorkflow.add_turn, _turn(turn_id="t1"))

        first, second = backend.dead_lettered[:2]
        assert first.dedup_key != second.dedup_key

    async def test_redelivered_turn_is_still_dropped_without_a_delete(self, env):
        backend = _Backend()
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            await backend.wait_for(lambda b: b.stored == ["t1"])
            for _ in range(2):
                await handle.signal(ConversationMemoryWorkflow.add_turn, _turn(turn_id="t1"))
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.stored == ["t1"]

    async def test_old_turn_is_accepted_after_a_different_turn_recreated_the_row(self, env):
        """The row exists again by then, so only the flush can reveal the delete."""
        backend = _Backend()
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            await backend.wait_for(lambda b: b.stored == ["t1"])
            backend.delete()
            for turn_id in ("t2", "t1", "t2"):
                await handle.signal(ConversationMemoryWorkflow.add_turn, _turn(turn_id=turn_id))
                await backend.wait_for(lambda b, t=turn_id: t in b.stored)
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.stored == ["t2", "t1"]
        assert backend.turn_count == 2, "deleted turns must not be counted"

    async def test_resent_turn_is_accepted_when_the_insert_was_reported_as_an_update(self, env):
        """A retried store sees the row its first attempt inserted, so the
        insert flag can't be used to detect a delete."""
        backend = _Backend()
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            await backend.wait_for(lambda b: b.stored == ["t1"])
            owner = backend.owner
            backend.delete()
            backend.row_exists, backend.owner = True, owner
            for turn_id in ("t2", "t1"):
                await handle.signal(ConversationMemoryWorkflow.add_turn, _turn(turn_id=turn_id))
                await backend.wait_for(lambda b, t=turn_id: t in b.stored)
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.stored == ["t2", "t1"]


class TestConversationIsolation:
    """#443: a workflow only accepts turns addressed to its own conversation."""

    async def test_turn_for_another_workspace_is_rejected(self, env):
        backend = _Backend()
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            await handle.signal(
                ConversationMemoryWorkflow.add_turn,
                _turn(turn_id="foreign", workspace_id="ws", external_id="1-conv1"),
            )
            await handle.signal(
                ConversationMemoryWorkflow.add_turn,
                _turn(turn_id="own", workspace_id="ws1", external_id="conv1"),
            )
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.stored == ["t1", "own"]


class TestUpgradeCompatibility:
    def test_duplicate_dropped_before_the_upgrade_does_not_disable_the_check(self, monkeypatch):
        """`patched` answers once per id, so the second duplicate needs a new id."""
        from src.temporal.workflows import conversation_memory

        answers: dict[str, bool] = {}
        replaying = True

        def patched(patch_id: str) -> bool:
            return answers.setdefault(patch_id, not replaying)

        monkeypatch.setattr(conversation_memory.workflow, "patched", patched)
        run = ConversationMemoryWorkflow(_input())
        assert run._checks_resent_turns() is False
        replaying = False
        assert run._checks_resent_turns() is True

    @pytest.mark.parametrize("name", HISTORIES)
    async def test_pre_fix_history_replays(self, name):
        history = WorkflowHistory.from_json("conv-ws1-conv1", (FIXTURES / name).read_text())
        await Replayer(workflows=[ConversationMemoryWorkflow]).replay_workflow(history)

    async def test_tagged_turns_handled_by_an_old_worker_replay(self):
        """Rolling upgrade (#449): the old worker ignored the tags in the signal."""
        history = json.loads((FIXTURES / "conversation_history_pre_449.json").read_text())
        tagged = 0
        for event in history["events"]:
            signal = event.get("workflowExecutionSignaledEventAttributes")
            if signal:
                payload = signal["input"]["payloads"][0]
                turn = json.loads(base64.b64decode(payload["data"])) | {"user_tags": ["billing"]}
                payload["data"] = base64.b64encode(json.dumps(turn).encode()).decode()
                tagged += 1
        assert tagged == 3

        await Replayer(workflows=[ConversationMemoryWorkflow]).replay_workflow(
            WorkflowHistory.from_json("conv-ws1-conv1", history)
        )

    def test_a_turn_without_tags_keeps_its_measured_size(self):
        """Batches are split by size, so a new empty field would break replay."""
        turn = _turn(user_tags_at=5)
        old_fields = {
            k: v for k, v in asdict(turn).items() if k not in ("user_tags", "user_tags_at")
        }
        assert _payload_bytes(turn) == len(json.dumps(old_fields))
        assert _payload_bytes(_turn(user_tags=["billing"])) > _payload_bytes(turn)


class TestUserTags:
    """#449: the newest call that names tags decides them."""

    # (tags, publish time): replaced, redelivered, sent by a client without tags,
    # and with a time that couldn't be read.
    EDITS = [(["new"], 7), (["old"], 5), (None, 9), (["unknown"], 0)]

    @pytest.mark.parametrize("buffered", [False, True])
    @pytest.mark.parametrize(
        ("edits", "expected"),
        [(EDITS, ["new"]), (EDITS[::-1], ["new"]), ([([], 7), (["old"], 5)], [])],
    )
    async def test_newest_edit_wins_in_any_order(self, env, buffered, edits, expected):
        backend = _Backend()
        threshold = 4000 if buffered else 1
        async with _worker(env, backend):
            handle = await _start(
                env, "t1", user_tags=["old"], user_tags_at=5, flush_char_threshold=threshold
            )
            if not buffered:
                await backend.wait_for(lambda b: b.stored == ["t1"])
            for tags, at in edits:
                await handle.signal("add_turn", _turn(user_tags=tags, user_tags_at=at))
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert (backend.stored, backend.tags) == (["t1"], {"t1": expected})

    async def test_deleted_turn_saved_again_gets_the_newest_of_its_edits(self, env):
        backend = _Backend()
        async with _worker(env, backend):
            handle = await _start(env, "t1", user_tags=["old"], user_tags_at=5)
            await backend.wait_for(lambda b: b.stored == ["t1"])
            backend.delete()

            async def resend() -> None:  # both wait for the same look-up
                for tags, at in ((["new"], 7), (["old"], 5)):
                    await handle.signal("add_turn", _turn(user_tags=tags, user_tags_at=at))

            backend.during_store = resend
            await handle.signal("add_turn", _turn(turn_id="t2"))
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.tags["t1"] == ["new"]

    async def test_new_run_replaces_or_removes_tags_and_stores_new_turns(self, env):
        backend = _Backend()
        async with _worker(env, backend):
            for tags, at in ((["old"], 5), (None, 6), ([], 7), (["old"], 5)):
                handle = await _start(env, "t1", user_tags=tags, user_tags_at=at)
                await handle.signal("add_turn", _turn(turn_id="t2", user_tags=["b"]))
                await handle.signal(ConversationMemoryWorkflow.close)
                await handle.result()

        assert backend.stored == ["t1", "t2"]
        assert backend.tags == {"t1": [], "t2": ["b"]}

    async def test_buffered_turn_forgotten_by_the_duplicate_check_gets_new_tags(self, monkeypatch):
        """Its second copy is buffered too, but only the first one is stored."""
        from src.temporal.workflows import conversation_memory

        monkeypatch.setattr(conversation_memory, "_SEEN_TURN_IDS_BOUND", 1)
        monkeypatch.setattr(conversation_memory.workflow, "now", lambda: None)
        run = ConversationMemoryWorkflow(_input())
        for turn_id, tags, at in (
            ("t1", ["old"], 5),
            ("t2", None, 6),
            ("t1", ["new"], 7),
            ("t3", None, 8),
            ("t1", ["old"], 5),
        ):
            await run.add_turn(_turn(turn_id=turn_id, user_tags=tags, user_tags_at=at))

        # Not deduplicated: old runs must flush the same batches on replay.
        assert [t.turn_id for t in run._buffer] == ["t1", "t2", "t1", "t3", "t1"]
        assert [t.user_tags for t in run._buffer if t.turn_id == "t1"] == [["new"]] * 3

    async def test_untagged_copy_of_a_buffered_turn_keeps_the_time_of_its_tags(self, monkeypatch):
        """Otherwise an edit made between the two copies would be refused as older."""
        from src.temporal.workflows import conversation_memory

        monkeypatch.setattr(conversation_memory, "_SEEN_TURN_IDS_BOUND", 1)
        monkeypatch.setattr(conversation_memory.workflow, "now", lambda: None)
        run = ConversationMemoryWorkflow(_input())
        for turn_id, tags, at in (("t1", ["old"], 5), ("t2", None, 6), ("t1", None, 9)):
            await run.add_turn(_turn(turn_id=turn_id, user_tags=tags, user_tags_at=at))

        copies = [(t.user_tags, t.user_tags_at) for t in run._buffer if t.turn_id == "t1"]
        assert copies == [(["old"], 5)] * 2

    @pytest.mark.parametrize("fails", [False, True])
    async def test_many_tag_updates_are_split_below_the_payload_limit(self, env, fails):
        backend = _Backend()
        backend.tag_update_fails = fails
        ids = [f"t{n}" for n in range(300)]
        tags = [chr(0x1F600 + n) * 64 for n in range(10)]
        async with _worker(env, backend):

            async def resend() -> None:
                handle = env.client.get_workflow_handle("convh-test")
                backend.stored += ids
                await asyncio.gather(
                    *(
                        handle.signal("add_turn", _turn(turn_id=t, user_tags=tags, user_tags_at=7))
                        for t in ids
                    )
                )

            backend.during_store = resend
            handle = await _start(env, "first", seen_turn_ids=ids)
            await backend.wait_for(lambda b: "t299" in b.stored)
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        if fails:
            rows = backend.dead_lettered
            assert sorted(t for r in rows for t in r.original_message["turn_ids"]) == sorted(ids)
            assert len({r.dedup_key for r in rows}) == len(rows) > 1
        else:
            assert len(backend.tag_updates) > 1
            assert all(len(json.dumps(asdict(u))) < 1_100_000 for u in backend.tag_updates)
            assert all(backend.tags[t] == tags for t in ids)

    async def test_tags_of_waiting_turns_survive_continue_as_new(self, env):
        backend = _Backend()
        async with _worker(env, backend):

            async def add_t2() -> None:
                await env.client.get_workflow_handle("convh-test").signal(
                    "add_turn", _turn(turn_id="t2", user_tags=["kept"])
                )

            backend.during_store = add_t2
            await _start(env, "t1", continue_as_new_turns=1)
            await backend.wait_for(lambda b: b.stored == ["t1", "t2"])

        assert backend.tags["t2"] == ["kept"]

    async def test_failed_tag_update_is_dead_lettered_without_the_raw_tags(self, env):
        backend = _Backend()
        backend.tag_update_fails = True
        async with _worker(env, backend):
            handle = await _start(env, "t1")
            await backend.wait_for(lambda b: b.stored == ["t1"])
            await handle.signal("add_turn", _turn(turn_id="t1", user_tags=["raw tag"]))
            await handle.signal("add_turn", _turn(turn_id="t2"))
            await handle.signal(ConversationMemoryWorkflow.close)
            await handle.result()

        assert backend.stored == ["t1", "t2"], "the conversation must keep working"
        [row] = backend.dead_lettered
        assert row.original_message["turn_ids"] == ["t1"]
        assert "raw tag" not in str(row)
