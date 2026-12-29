"""ConversationMemoryWorkflow: signal-driven conversation ingestion (#306).

Why not DocumentIngestionWorkflow / upload_document
-------------------------------------------------------
A conversation is append-only and grows. Re-uploading it whole after every
turn either duplicates documents or forces a full re-chunk/re-embed of the
entire history on every turn; uploading each turn as its own document floods
the embedding pipeline with tiny jobs (#228-#231: TEI saturates at ~83
concurrent documents); and generic chunking splits mid-turn, destroying the
speaker attribution that makes a conversation chunk useful at retrieval
time. This workflow exists to give conversations their own shape instead of
forcing them through the file-shaped path.

Identity
-----------
``workflow_id = conv-{workspace_id}-{external_id}`` (see
``conversation_identity.py``) makes starting the workflow idempotent by
construction: ``conversation_trigger.py`` calls ``signal_with_start`` with
``WorkflowIDConflictPolicy.USE_EXISTING`` (NOT ``TERMINATE_EXISTING`` like
``trigger.py``'s document path) -- a later turn must add itself to the SAME
running conversation, never kill and restart it.

The flush pipeline -- a security property, not just an ordering convenience
-------------------------------------------------------------------------------
::

    buffered turns -> redact_turns -> chunk_conversation -> store(append=True) -> update_stats

``redact_turns`` (#307, ``src/temporal/activities/redact.py``) is the ONLY
place raw, pre-redaction turn text may exist. ``chunk_conversation`` (#306,
``src/temporal/activities/conversation_chunk.py``) reads turn TEXT
exclusively from ``redact_turns``'s output (``RedactTurnsOutput.
redacted_turns``) -- `_flush` below builds ``ChunkConversationInput`` from
THAT output, never from ``self._buffer`` (the workflow's own raw,
pre-redaction turn state). ``self._buffer`` is used ONLY to source `ts`/
`client` (non-text, non-sensitive metadata `RedactedTurn` doesn't carry) by
`turn_id` lookup, and is discarded (reassigned to `[]`) the moment a flush
starts. See ``redact.py``'s module docstring ("THE SHARPEST EDGE") for why
this specific wiring is the whole point of #307 existing.

Debounce (the embedding-pipeline protection)
-------------------------------------------------
Flushes on size OR idle, whichever comes first
(``CONVERSATION_FLUSH_CHAR_THRESHOLD`` / ``CONVERSATION_FLUSH_IDLE_SECONDS``,
both configurable -- resolved from settings by ``conversation_trigger.py``
and carried on ``ConversationMemoryInput``, never read via ``get_settings()``
inside this workflow; see that model's docstring) -- one store batch per
conversation per flush instead of one per turn, which is what keeps 500
turns delivered over an hour from producing more than one embed batch per
flush window.

Turn dedup
-------------
A duplicate ``turn_id`` (MQ at-least-once redelivery, or a client retry) is
a no-op, except that its tags, if it has any, replace the stored ones
(#449): ``add_turn`` checks a bounded, most-recently-seen ``turn_id`` set
before buffering -- no per-item dedup inside a batch payload is needed
because the MQ layer publishes ONE message per turn (see
``ConversationTurnMessage``'s docstring, ``inh_contracts.events``).

continue_as_new / idle finalize
------------------------------------
``continue_as_new`` fires every ``conversation_continue_as_new_turns`` turns
(default 500) to bound Temporal history size, carrying forward the tenant
id, whether the document row has been created yet, and the bounded seen-
turn-id set (``ConversationMemoryInput``) so the new run stays behaviorally
continuous. ``conversation_idle_finalize_hours`` (default 24) of no new
turns finalizes the conversation: publish
``core.document.processed.v1`` and let the workflow run complete, rather
than waiting forever.

Reuse, not fork
-------------------
``store_in_postgresql``/``store_in_weaviate`` are the SAME activities
``DocumentIngestionWorkflow`` uses, called here with
``StoreDocumentInput.append=True`` (see that field's docstring for why an
unmodified, unconditional full-replace call on every flush would silently
destroy every previously-flushed turn's chunks from the second flush on).

Durability semantics -- what happens when a flush FAILS (#363)
---------------------------------------------------------------------
The happy path above assumes every activity in the flush pipeline succeeds.
It doesn't always: ``redact_turns`` is deliberately ``maximum_attempts=1``
(see its own module docstring), and nothing downstream has an unlimited
retry budget either. Before #363, ``_flush`` cleared ``self._buffer`` BEFORE
running the pipeline and caught nothing -- an activity failure propagated
out of ``run()``, and because ``conversation_trigger.py`` starts this
workflow with no ``retry_policy``, Temporal does not start a new run. The
workflow execution went terminally Failed, every turn buffered in that flush
was gone, and the caller had already received ``202 Accepted``.

``_flush`` now wraps the pipeline and DEAD-LETTERS the batch on failure
(``_dead_letter_flush``) instead of letting the exception escape:

* **Where it goes**: a ``dead_letter_jobs`` row (the SAME table/mechanism
  ``DocumentIngestionWorkflow`` uses via ``record_dead_letter`` --
  ``src/temporal/activities/dead_letter.py`` -- not a parallel one), keyed
  by this conversation's ``document_id``. Because ONE long-lived
  conversation run can dead-letter more than once (unlike a document
  ingestion run, which ends at its first terminal failure), the row is
  additionally keyed by a per-batch ``dedup_key`` -- see migration 021 and
  ``DatabaseService.add_dead_letter_job`` -- so a second failed flush in the
  same run gets its OWN row instead of silently no-op'ing against the
  first's.
* **What it contains, and the one deliberate exception**: workspace/
  conversation/document identifiers, the Temporal workflow_id/run_id, every
  affected ``turn_id``, the failed stage, and the error -- always enough to
  know exactly which turns were lost and why. Turn TEXT is included too,
  **but only when it is already-redacted text** (a failure at
  ``chunk_conversation``/store/stats, where ``redact_turns`` already ran
  successfully in THIS flush). When ``redact_turns`` itself is the step that
  failed, no turn text is safe to persist yet -- see redact.py's module
  docstring: it is "the ONE AND ONLY place raw pre-redaction turn text is
  allowed to exist in the pipeline", and a dead-letter row is a SECOND
  at-rest copy outside that boundary. So that case's row carries identifiers
  only, and recovery means pulling the raw text back out of Temporal's own
  event history (the ``add_turn`` signal payload for each named ``turn_id``
  in that run) -- not a second unredacted copy in Postgres.
* **Recovery**: an operator (or a future automated job) reads the row's
  ``original_message`` JSON, and either replays the included redacted turns
  through a manual re-embed, or -- for the no-safe-text case above -- looks
  up the named turn_ids in the workflow's Temporal history and re-drives
  them through the normal ingestion path by hand.
* **If the dead-letter WRITE itself fails** (it is an activity, and can
  fail like any other): the workflow does NOT crash -- crashing would only
  cost it every FUTURE turn too, without recovering this one. Instead it
  logs CRITICAL with every identifier needed to find the batch by hand
  (workspace_id/external_id/document_id, workflow_id/run_id, every
  turn_id) so the loss is never silent even when nothing durable records it
  beyond Temporal's own history. See ``_dead_letter_flush``.
* **The workflow survives either way**: ``_flush`` always returns normally
  after a dead-letter (successful or not) instead of re-raising, so
  ``run()``'s loop continues, the buffer/char accounting for the NEXT flush
  is unaffected, and later turns keep flushing normally. Proven by
  ``test_conversation_memory_workflow.py``'s dead-letter tests, which flush
  a failing batch and then a normal one on the SAME workflow run.
* **What this deliberately does NOT do** (ruled out, see issue #363): give
  ``redact_turns`` a retry budget, add a ``retry_policy`` to
  ``start_workflow``, or silently re-buffer the failed batch for a later
  flush attempt (which would turn a deterministic poison batch into an
  invisible, unbounded hot loop instead of one recorded, boundedly-retried
  dead-letter write).
"""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from inh_contracts.conversation import CONVERSATION_CONTENT_TYPE

    from src.temporal.activities.cleanup import cleanup_staging
    from src.temporal.activities.completion import publish_completion
    from src.temporal.activities.conversation_chunk import chunk_conversation
    from src.temporal.activities.conversation_run import (
        claim_conversation_run,
        find_stored_turns,
        update_turn_tags,
    )
    from src.temporal.activities.dead_letter import record_dead_letter
    from src.temporal.activities.redact import redact_turns
    from src.temporal.activities.store import store_in_postgresql, store_in_weaviate
    from src.temporal.activities.tenant import ensure_tenant_ready, update_workspace_stats
    from src.temporal.conversation_identity import legacy_conversation_id
    from src.temporal.models import (
        ChunkConversationInput,
        ClaimConversationRunInput,
        CleanupStagingInput,
        ConversationMemoryInput,
        ConversationTurnMeta,
        ConversationTurnSignal,
        EnsureTenantInput,
        FindStoredTurnsInput,
        PublishCompletionInput,
        RecordDeadLetterInput,
        RedactedTurn,
        RedactTurnInput,
        RedactTurnsInput,
        StoreDocumentInput,
        TurnTags,
        UpdateStatsInput,
        UpdateTurnTagsInput,
    )

# Synthetic-but-real values that satisfy processed_documents' file-shaped NOT
# NULL/CHECK constraints (migration 001) for a document that has no actual
# uploaded file -- see migration 020's comment for why these constraints are
# deliberately NOT relaxed instead.
#
# CONVERSATION_CONTENT_TYPE is imported from `inh_contracts.conversation`, not
# defined here: inh-public-api-svc READS the same value off Weaviate chunks and
# the document row (conversations are exempt from the ingested_at staleness
# rule -- see SearchService._compute_is_stale), so the two services must not
# each carry their own copy of the literal. Re-exported under this module's
# name so existing `from ...conversation_memory import CONVERSATION_CONTENT_TYPE`
# call sites keep working.
CONVERSATION_STORAGE_BACKEND = "local"

# Bound on ConversationMemoryWorkflow._seen_turn_ids -- "a bounded set[str]"
# per the issue. 2000 comfortably covers several flush cycles' worth of
# recent turn_ids (default flush threshold 4000 chars, typical turns are a
# few hundred chars) without growing workflow history/state unboundedly.
_SEEN_TURN_IDS_BOUND = 2000

# Temporal patch ids. Histories recorded before each fix replay without the new
# activity calls (see `_claim_run` and `add_turn`).
_RUN_CLAIM_PATCH_ID = "conversation-run-claim-444"
_SUPERSEDED_PATCH_ID = "conversation-superseded-dead-letter-444"
_FLUSH_BATCH_PATCH_ID = "conversation-flush-batch-444"
_DELETION_AWARE_DEDUP_PATCH_ID = "conversation-deletion-aware-dedup-445"
_TAG_UPDATE_PATCH_ID = "conversation-tag-update-449"

# Most turn data put in one Temporal payload, in serialized bytes: a flush batch,
# or the turns one run hands to the next. Temporal rejects payloads over 2 MB;
# half of that leaves room for redaction markers and other fields.
_MAX_BATCH_BYTES = 1_000_000

# Most turns in one tag update: each costs a database and a Weaviate write, and
# all of them must fit in the activity's 60 seconds.
_MAX_TAG_EDITS = 100


class ConversationRunSupersededError(Exception):
    """A store was skipped because another run owns the document row (#444)."""


def stats_ledger_key(run_id: str, flush_seq: int) -> str:
    """Idempotency key for one flush's workspace-stats increment (#381).

    The ledger is keyed on a single string. Keying on ``run_id`` alone made
    every flush after the first in a run a no-op. ``flush_seq`` is a
    per-run counter advanced in workflow code, so it is deterministic under
    replay and identical across Temporal activity retries of the SAME flush
    (retry stays idempotent) while differing between flushes.
    """
    return f"{run_id}:flush-{flush_seq}"


def _payload_bytes(turn: _BufferedTurn | ConversationTurnSignal) -> int:
    """Serialized size of a turn. json.dumps escapes like Temporal's converter
    does, so an emoji counts as the 12 bytes it takes on the wire, not as 1."""
    fields = asdict(turn)
    # Runs from before #449 measured turns without these fields. Counting them could
    # split a batch elsewhere on replay and break them.
    if fields["user_tags"] is None:
        del fields["user_tags"], fields["user_tags_at"]
    return len(json.dumps(fields))


def _is_workspace_purged(exc: Exception) -> bool:
    """Whether a store was refused because the workspace is purged (#450)."""
    return (
        isinstance(exc, ActivityError)
        and isinstance(exc.cause, ApplicationError)
        and exc.cause.type == "WorkspacePurgedError"
    )


def _stage_from_exception(exc: Exception) -> str:
    """Best-effort "which activity failed" label for the dead-letter row's
    `error_type`/logging (#363).

    `ActivityError.activity_type` names the activity Temporal was actually
    executing when it failed, which is more precise than guessing from a
    nested try/except per activity (chunk_conversation vs. store_in_* vs.
    update_workspace_stats). Anything else (a bug in this workflow's own
    control flow between activity calls, not an activity failure itself)
    falls back to the exception's class name so the row is never blank.
    """
    if isinstance(exc, ActivityError):
        return exc.activity_type
    return type(exc).__name__


@dataclass
class _BufferedTurn:
    """One turn buffered in workflow state, PRE-redaction (#306).

    Deliberately workflow-local (not a model in models.py, never crosses an
    activity boundary as-is): `text` here is the raw, unredacted turn text --
    see the module docstring's "flush pipeline" section for why this must
    never be read by anything downstream of `redact_turns`.
    """

    turn_id: str
    role: str
    text: str
    ts: str
    client: str | None = None
    user_tags: list[str] | None = None  # raw, like `text`
    user_tags_at: int = 0


@workflow.defn
class ConversationMemoryWorkflow:
    """Durable, signal-driven conversation ingestion workflow (#306).

    Started (and re-signaled on every later turn) via
    `signal_with_start`/`conversation_trigger.py`; never started directly by
    a caller expecting a return value the way `DocumentIngestionWorkflow` is
    -- there is no synchronous "wait for this turn to be stored" contract,
    matching `POST /v1/conversations/{external_id}/turns`'s `202 Accepted`.
    """

    @workflow.init
    def __init__(self, input: ConversationMemoryInput) -> None:
        # Set before any signal handler runs, so `add_turn` can check that a
        # turn belongs here even when it arrives with the workflow start (#443).
        self._workspace_id: str = input.workspace_id
        self._external_id: str = input.external_id
        self._user_id: str = ""
        self._document_id: str = ""
        self._tenant_id: int | None = None
        self._document_created: bool = False

        self._buffer: list[_BufferedTurn] = []
        self._buffered_chars: int = 0
        self._total_turns_flushed: int = 0
        # Per-run flush counter feeding the stats ledger key (#381).
        self._flush_seq: int = 0
        # Tag updates of this run, numbered for their dead-letter rows (#449).
        self._tag_update_seq: int = 0
        self._closed: bool = False

        # OrderedDict used as an insertion-ordered SET (values unused) so a
        # bound can be enforced with O(1) eviction of the OLDEST id --
        # `set[str]` alone has no ordering to evict by.
        self._seen_turn_ids: OrderedDict[str, None] = OrderedDict()

        self._last_activity_time: datetime | None = None  # set from workflow.now() in run()

        # Whether this run owns the document row yet (#444).
        self._run_claimed: bool = False
        # See `_checks_resent_turns` (#445).
        self._resent_check_enabled: bool = False
        self._resent_seq: int = 0
        # Already-seen turns waiting for the main loop to check whether their
        # conversation was deleted since (#445).
        self._resent_turns: list[ConversationTurnSignal] = list(input.resent_turns)
        # Loaded here so they stay ahead of turns signalled to this run.
        for turn in input.pending_turns:
            self._buffer_turn(turn)

    @workflow.query
    def get_status(self) -> dict:
        """Query current workflow status (mirrors DocumentIngestionWorkflow's)."""
        return {
            "external_id": self._external_id,
            "buffered_turns": len(self._buffer),
            "buffered_chars": self._buffered_chars,
            "total_turns_flushed": self._total_turns_flushed,
            "document_created": self._document_created,
        }

    @workflow.signal
    async def add_turn(self, turn: ConversationTurnSignal) -> None:
        """Buffer one turn (#306). A duplicate `turn_id` is a no-op, unless
        the conversation was deleted after that turn was stored (#445), or the
        duplicate brings tags: those replace the turn's tags (#449).

        The first call also carries the initial identity via
        `signal_with_start`'s companion `run()` args -- this handler only
        ever appends to the buffer, it never sets workspace_id/external_id
        (those come from `ConversationMemoryInput`, see `run()`).
        """
        if (turn.workspace_id or self._workspace_id, turn.external_id or self._external_id) != (
            self._workspace_id,
            self._external_id,
        ):
            workflow.logger.error(
                "ConversationMemoryWorkflow: rejected a turn addressed to another conversation "
                f"(turn_id={turn.turn_id}, turn_workspace_id={turn.workspace_id}, "
                f"turn_external_id={turn.external_id}, workspace_id={self._workspace_id}, "
                f"external_id={self._external_id})"
            )
            return

        if turn.turn_id in self._seen_turn_ids:
            # Deleting a conversation does not stop this workflow, so a turn
            # saved again after a delete looks like a redelivery (#445). Only
            # the database can tell them apart, so the main loop checks. A turn
            # still in the buffer is always a plain duplicate.
            if self._is_buffered(turn.turn_id):
                self._retag_buffered(turn)
            elif self._checks_resent_turns():
                self._resent_turns.append(turn)
                return
            # f-string, not kwargs: `workflow.logger` is a stdlib
            # LoggerAdapter, which raises TypeError on arbitrary keyword
            # arguments -- unlike the structlog loggers used on the activity
            # side. As kwargs this line was a latent crash that only fired
            # once DEBUG logging was enabled (#363 review).
            workflow.logger.debug(
                "ConversationMemoryWorkflow: duplicate turn_id ignored "
                f"(no-op) turn_id={turn.turn_id}"
            )
            return

        self._buffer_turn(turn)

    def _buffer_turn(self, turn: ConversationTurnSignal) -> None:
        """Accept a turn into the buffer and remember its id."""
        # Set only AFTER the dedupe check above returns early: a redelivered
        # signal (MQ at-least-once, or a client retry) must not push out the
        # idle-finalize deadline consumed in run()'s idle-wait branch --
        # idle_finalize_seconds counts "no NEW turns" (see module docstring),
        # and a duplicate is by definition not a new turn.
        self._last_activity_time = workflow.now()

        self._seen_turn_ids[turn.turn_id] = None
        if len(self._seen_turn_ids) > _SEEN_TURN_IDS_BOUND:
            self._seen_turn_ids.popitem(last=False)  # evict oldest

        self._user_id = turn.user_id
        self._buffer.append(
            _BufferedTurn(
                turn_id=turn.turn_id,
                role=turn.role,
                text=turn.text,
                ts=turn.ts,
                client=turn.client,
                user_tags=turn.user_tags,
                user_tags_at=turn.user_tags_at,
            )
        )
        self._buffered_chars += len(turn.text)
        # `_seen_turn_ids` can have forgotten a turn that is still buffered, so
        # this may be its second copy, and only the first copy is stored. Both
        # stay buffered: dropping one would change how old runs replay (#449).
        self._retag_buffered(turn)

    @workflow.signal
    async def close(self) -> None:
        """Explicit finalize signal (bonus over the issue's stated triggers:
        size/idle debounce flush + 24h idle finalize). Flushes any buffered
        turns, then completes the workflow instead of waiting for the next
        signal or the 24h idle deadline."""
        self._closed = True

    @workflow.run
    async def run(self, input: ConversationMemoryInput) -> None:
        """Buffer turns; flush on size-or-idle debounce; finalize on 24h
        idle or `close`; continue_as_new every N turns.

        Debounce/lifecycle thresholds come from `input` (resolved by
        `conversation_trigger.py` OUTSIDE the workflow sandbox), never from
        `get_settings()` called directly in here -- see
        `ConversationMemoryInput`'s docstring for why that is a Temporal
        determinism anti-pattern (#38) this workflow must not repeat.
        """
        flush_char_threshold = input.flush_char_threshold
        flush_idle_seconds = input.flush_idle_seconds
        continue_as_new_turns = input.continue_as_new_turns
        idle_finalize_seconds = input.idle_finalize_seconds

        self._workspace_id = input.workspace_id
        self._external_id = input.external_id
        self._user_id = input.user_id
        self._document_id = input.document_id or legacy_conversation_id(
            input.workspace_id, input.external_id
        )
        self._tenant_id = input.tenant_id
        self._document_created = input.document_created
        for turn_id in input.seen_turn_ids:
            self._seen_turn_ids[turn_id] = None
        # workflow.now() is deterministic/replay-safe and continuous across
        # continue_as_new, so activity always resets the idle clock at start
        # of a run -- input.last_activity_iso is carried only for
        # observability (get_status), never used to compute the idle
        # deadline (a run that continue_as_new'd because it hit the TURN
        # count boundary, not because it went idle, must not immediately
        # look close to the 24h deadline).
        self._last_activity_time = workflow.now()

        if self._tenant_id is None:
            tenant_output = await workflow.execute_activity(
                ensure_tenant_ready,
                EnsureTenantInput(
                    workspace_id=self._workspace_id,
                    user_id=self._user_id,
                    workflow_run_id=workflow.info().run_id,
                    document_id=self._document_id,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(
                    maximum_attempts=3,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=10),
                    backoff_coefficient=2.0,
                ),
            )
            self._tenant_id = tenant_output.tenant_id

        while True:
            await self._process_turns(
                flush_char_threshold=flush_char_threshold,
                flush_idle_seconds=flush_idle_seconds,
                continue_as_new_turns=continue_as_new_turns,
                idle_finalize_seconds=idle_finalize_seconds,
            )
            await self._finalize()
            # Turns can arrive while the completion event is being published.
            # The run must not complete with them still in memory (#444).
            if not self._buffer and not self._resent_turns:
                return

    async def _process_turns(
        self,
        flush_char_threshold: int,
        flush_idle_seconds: int,
        continue_as_new_turns: int,
        idle_finalize_seconds: int,
    ) -> None:
        """Buffer and flush turns until the conversation goes idle or closes."""
        assert self._last_activity_time is not None  # set at the top of run()
        turns_since_continue = 0

        while True:
            if self._resent_turns:
                await self._readmit_deleted_turns()

            if not self._buffer:
                # Idle: nothing buffered. Wait for the next turn, `close`, or
                # the 24h-idle-since-last-activity deadline -- whichever
                # comes first. A single long wait here (bounded by the
                # REMAINING idle budget) instead of polling every
                # flush_idle_seconds keeps a genuinely idle conversation from
                # accumulating a timer per debounce interval for 24h.
                elapsed = (workflow.now() - self._last_activity_time).total_seconds()
                remaining = idle_finalize_seconds - elapsed
                if remaining <= 0:
                    break  # 24h idle finalize
                try:
                    await workflow.wait_condition(
                        lambda: bool(self._buffer or self._resent_turns) or self._closed,
                        timeout=timedelta(seconds=remaining),
                    )
                except TimeoutError:
                    break  # 24h idle finalize
                if self._closed and not self._buffer and not self._resent_turns:
                    break
                continue

            # Buffer has content: debounce on size OR idle, whichever first.
            try:
                await workflow.wait_condition(
                    lambda: self._buffered_chars >= flush_char_threshold or self._closed,
                    timeout=timedelta(seconds=flush_idle_seconds),
                )
            except TimeoutError:
                pass  # idle debounce elapsed -- flush whatever is buffered

            flushed_turns = await self._flush()
            turns_since_continue += flushed_turns

            # Turns that arrived during the flush live only in this run's
            # memory (#444): store them before closing, or hand them to the
            # next run. Waiting for an empty buffer before handing over would
            # let steady traffic postpone it forever.
            if self._closed:
                if self._buffer or self._resent_turns:
                    continue
                break

            if turns_since_continue >= continue_as_new_turns and (
                sum(_payload_bytes(t) for t in self._buffer)
                + sum(_payload_bytes(t) for t in self._resent_turns)
                <= _MAX_BATCH_BYTES
            ):
                workflow.continue_as_new(
                    ConversationMemoryInput(
                        workspace_id=self._workspace_id,
                        external_id=self._external_id,
                        user_id=self._user_id,
                        tenant_id=self._tenant_id,
                        document_created=self._document_created,
                        seen_turn_ids=list(self._seen_turn_ids.keys()),
                        flush_char_threshold=flush_char_threshold,
                        flush_idle_seconds=flush_idle_seconds,
                        continue_as_new_turns=continue_as_new_turns,
                        idle_finalize_seconds=idle_finalize_seconds,
                        document_id=self._document_id,
                        pending_turns=[
                            ConversationTurnSignal(
                                turn_id=t.turn_id,
                                role=t.role,
                                text=t.text,
                                ts=t.ts,
                                user_id=self._user_id,
                                client=t.client,
                                user_tags=t.user_tags,
                                user_tags_at=t.user_tags_at,
                            )
                            for t in self._buffer
                        ],
                        resent_turns=self._resent_turns,
                    )
                )

    async def _readmit_deleted_turns(self) -> None:
        """Accept re-sent turns that are no longer stored (#445). Of the rest,
        only their tags are used, if they have any (#449)."""
        resent, self._resent_turns = self._resent_turns, []
        # No attempt limit: guessing would either lose the turn or store it
        # twice, and nothing can be flushed while the database is down anyway.
        stored = await workflow.execute_activity(
            find_stored_turns,
            FindStoredTurnsInput(
                document_id=self._document_id,
                workspace_id=self._workspace_id,
                turn_ids=[t.turn_id for t in resent],
            ),
            start_to_close_timeout=timedelta(seconds=15),
            retry_policy=RetryPolicy(maximum_interval=timedelta(seconds=30)),
        )
        for turn in resent:
            if turn.turn_id in stored:
                continue
            # Also catches a turn re-sent twice in this batch.
            if self._is_buffered(turn.turn_id):
                self._retag_buffered(turn)
            else:
                self._buffer_turn(turn)
        await self._update_stored_tags([t for t in resent if t.turn_id in stored])

    def _is_buffered(self, turn_id: str) -> bool:
        return any(t.turn_id == turn_id for t in self._buffer)

    def _retag_buffered(self, turn: ConversationTurnSignal) -> None:
        """Give every buffered copy of a turn its newest tags (#449)."""
        copies = [t for t in self._buffer if t.turn_id == turn.turn_id]
        candidates: list[_BufferedTurn | ConversationTurnSignal] = [*copies, turn]
        tagged = [t for t in candidates if t.user_tags is not None]
        if not tagged:
            return
        newest = max(tagged, key=lambda t: t.user_tags_at)
        tags, tags_at = newest.user_tags, newest.user_tags_at
        for copy in copies:
            copy.user_tags, copy.user_tags_at = tags, tags_at

    async def _update_stored_tags(
        self, turns: Sequence[_BufferedTurn | ConversationTurnSignal]
    ) -> None:
        """Replace the tags of stored turns with the newest of `turns` (#449).

        Turns without tags change nothing. Sent in parts, to stay below
        Temporal's payload limit and the activity's timeout.
        """
        newest: dict[str, TurnTags] = {}
        for turn in turns:
            if turn.user_tags is None:
                continue
            known = newest.get(turn.turn_id)
            if known is None or turn.user_tags_at > known.user_tags_at:
                newest[turn.turn_id] = TurnTags(
                    turn_id=turn.turn_id, user_tags=turn.user_tags, user_tags_at=turn.user_tags_at
                )

        part: list[TurnTags] = []
        size = 0
        for edit in newest.values():
            edit_size = len(json.dumps(asdict(edit)))
            if part and (size + edit_size > _MAX_BATCH_BYTES or len(part) >= _MAX_TAG_EDITS):
                await self._update_tags_part(part)
                part, size = [], 0
            part.append(edit)
            size += edit_size
        if part:
            await self._update_tags_part(part)

    async def _update_tags_part(self, part: list[TurnTags]) -> None:
        """Run one tag update; never raises.

        During a rolling upgrade, a worker from before this change can handle a
        turn that has tags. `patched` lets such a run replay without the update;
        the id is numbered for the same reason as in `_claim_run`.
        """
        self._tag_update_seq += 1
        if not workflow.patched(f"{_TAG_UPDATE_PATCH_ID}-{self._tag_update_seq}"):
            return
        try:
            await workflow.execute_activity(
                update_turn_tags,
                UpdateTurnTagsInput(
                    document_id=self._document_id,
                    workspace_id=self._workspace_id,
                    user_id=self._user_id,
                    turns=part,
                ),
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(
                    maximum_attempts=5,
                    initial_interval=timedelta(seconds=2),
                    maximum_interval=timedelta(seconds=30),
                    backoff_coefficient=2.0,
                ),
            )
        except Exception as exc:
            await self._dead_letter_flush(
                [edit.turn_id for edit in part],
                workflow.info().run_id,
                exc,
                stage="update_turn_tags",
                redacted_turns=None,
                dedup_prefix=f"tags-{self._tag_update_seq}",
            )

    def _checks_resent_turns(self) -> bool:
        """Whether this run looks up re-sent turns instead of dropping them (#445).

        The patch id is numbered for the same reason as in `_claim_run`: a
        duplicate dropped before the upgrade must not disable the check for
        the rest of the run.
        """
        if not self._resent_check_enabled:
            self._resent_seq += 1
            self._resent_check_enabled = workflow.patched(
                f"{_DELETION_AWARE_DEDUP_PATCH_ID}-{self._resent_seq}"
            )
        return self._resent_check_enabled

    async def _claim_run(self) -> None:
        """Take over the document row before this run's first store (#444).

        The patch id includes the flush number on purpose. `patched` answers
        once per id per run, so a fixed id would stay False for a run that had
        already flushed before the upgrade, and it would keep dropping turns.
        """
        if self._run_claimed or not workflow.patched(f"{_RUN_CLAIM_PATCH_ID}-{self._flush_seq}"):
            return
        await workflow.execute_activity(
            claim_conversation_run,
            ClaimConversationRunInput(
                document_id=self._document_id,
                workspace_id=self._workspace_id,
                workflow_run_id=workflow.info().run_id,
                workflow_start_time=workflow.info().start_time,
            ),
            start_to_close_timeout=timedelta(seconds=15),
            retry_policy=RetryPolicy(
                maximum_attempts=5,
                initial_interval=timedelta(seconds=1),
                maximum_interval=timedelta(seconds=30),
                backoff_coefficient=2.0,
            ),
        )
        self._run_claimed = True

    def _take_batch(self) -> list[_BufferedTurn]:
        """Remove the turns for the next flush from the buffer, oldest first.

        Normally that is all of them. The rest stay buffered only if together
        they would exceed Temporal's payload limit.
        """
        size = 0
        count = 0
        for turn in self._buffer:
            size += _payload_bytes(turn)
            if count and size > _MAX_BATCH_BYTES:
                break
            count += 1
        if count < len(self._buffer) and not workflow.patched(
            f"{_FLUSH_BATCH_PATCH_ID}-{self._flush_seq}"
        ):
            count = len(self._buffer)
        batch, self._buffer = self._buffer[:count], self._buffer[count:]
        self._buffered_chars = sum(len(t.text) for t in self._buffer)
        return batch

    async def _flush(self) -> int:
        """Run the redact -> chunk -> store(append=True) -> update_stats
        pipeline for the currently buffered turns. Returns the number of
        turns that were in this flush (buffered, not necessarily all
        successfully redacted -- a dropped turn per #307 still counts as
        "handled" so continue_as_new's turn count stays meaningful, and
        neither is a batch this method DEAD-LETTERED after a pipeline
        failure -- see #363 / the module docstring's "Durability semantics"
        section for why swallowing the batch here, rather than propagating
        the failure and letting the workflow execution go terminally Failed,
        is what keeps this conversation able to serve later turns)."""
        if not self._buffer:
            return 0

        run_id = workflow.info().run_id
        self._flush_seq += 1
        turns_to_flush = self._take_batch()
        stats_key = stats_ledger_key(run_id, self._flush_seq)

        # --- redact_turns: the ONLY step allowed to see raw turn text -----
        try:
            redact_output = await workflow.execute_activity(
                redact_turns,
                RedactTurnsInput(
                    turns=[
                        RedactTurnInput(
                            turn_id=t.turn_id, text=t.text, role=t.role, user_tags=t.user_tags
                        )
                        for t in turns_to_flush
                    ],
                    workflow_run_id=run_id,
                    workspace_id=self._workspace_id,
                    document_id=self._document_id,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                # Belt-and-suspenders (redact.py's own module docstring, guard 2
                # of 2): redact_turns is non_retryable=True on any activity-level
                # failure regardless, but pinning maximum_attempts=1 here means a
                # future change to that guard, or a copy-pasted call site, still
                # cannot retry a redaction failure.
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except Exception as exc:
            # #363: no output from redact_turns means NO safe (redacted) text
            # exists for this batch -- see `_dead_letter_flush`'s
            # `redacted_turns=None` handling for why we deliberately do NOT
            # fall back to `turns_to_flush`'s raw text here.
            await self._dead_letter_flush(
                [t.turn_id for t in turns_to_flush],
                run_id,
                exc,
                stage="redact_turns",
                redacted_turns=None,
            )
            return len(turns_to_flush)

        if not redact_output.redacted_turns:
            # Every turn in this flush failed redaction and was dropped
            # (audited by redact_turns itself) -- nothing left to chunk or
            # store. Still counts toward continue_as_new's turn budget.
            return len(turns_to_flush)

        # ts/client are non-text, non-sensitive -- sourced from the RAW
        # buffer by turn_id, never turn text (see module docstring).
        buffered_by_id = {t.turn_id: t for t in turns_to_flush}
        turn_meta = [
            ConversationTurnMeta(
                turn_id=rt.turn_id,
                ts=buffered_by_id[rt.turn_id].ts,
                client=buffered_by_id[rt.turn_id].client,
                user_tags_at=buffered_by_id[rt.turn_id].user_tags_at,
            )
            for rt in redact_output.redacted_turns
            if rt.turn_id in buffered_by_id
        ]

        # --- chunk -> store -> stats: everything past this point only ever
        # reads TEXT from `redact_output.redacted_turns` (already safe to
        # persist if we have to dead-letter below), never from
        # `turns_to_flush` -- see module docstring. #363: one try/except
        # around the rest of the pipeline, rather than one per activity,
        # because every failure here shares the same recovery story (the
        # batch is already-redacted and safe to dead-letter whole) --
        # `_stage_from_exception` recovers which activity actually failed
        # for the dead-letter row's `error_type`/logging without needing a
        # separate handler per call.
        try:
            chunk_output = await workflow.execute_activity(
                chunk_conversation,
                ChunkConversationInput(
                    workflow_run_id=run_id,
                    document_id=self._document_id,
                    workspace_id=self._workspace_id,
                    redacted_turns=redact_output.redacted_turns,
                    turn_meta=turn_meta,
                ),
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(
                    maximum_attempts=2,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=10),
                    backoff_coefficient=2.0,
                ),
            )

            if chunk_output.already_stored_turn_ids:
                # So a run that only saw retries still finalizes as a success.
                self._document_created = True
                await self._update_stored_tags(
                    [t for t in turns_to_flush if t.turn_id in chunk_output.already_stored_turn_ids]
                )
            if chunk_output.chunk_count == 0:
                return len(turns_to_flush)

            # Turns an earlier run already stored were left out of the chunks:
            # this run's own memory can't recognise them (#444).
            already_stored = set(chunk_output.already_stored_turn_ids)
            flush_text_length = sum(
                len(rt.text)
                for rt in redact_output.redacted_turns
                if rt.turn_id not in already_stored
            )
            # size_bytes must stay > 0 (processed_documents' CHECK, migration
            # 001) -- always true here since this branch only runs when at least
            # one turn redacted successfully, i.e. flush_text_length >= 1.
            flush_size_bytes = max(flush_text_length, 1)

            await self._claim_run()
            # Based on what is stored, not on this run's memory: an earlier run
            # may have stored turns, or a delete may have removed them.
            if chunk_output.turn_count is not None:
                self._total_turns_flushed = chunk_output.turn_count
            else:
                self._total_turns_flushed += len(turns_to_flush)

            store_input = StoreDocumentInput(
                workflow_run_id=run_id,
                document_id=self._document_id,
                workspace_id=self._workspace_id,
                user_id=self._user_id,
                filename=self._document_id,
                original_filename=self._external_id,
                content_type=CONVERSATION_CONTENT_TYPE,
                size_bytes=flush_size_bytes,
                storage_backend=CONVERSATION_STORAGE_BACKEND,
                storage_path=f"conversation://{self._workspace_id}/{self._external_id}",
                text_length=flush_text_length,
                processing_time_ms=0,
                tenant_id=self._tenant_id,
                append=True,
                document_type="conversation",
                external_id=self._external_id,
                metadata={
                    "turn_count": self._total_turns_flushed,
                    "last_flushed_at": workflow.now().isoformat(),
                },
            )

            pg_task = workflow.execute_activity(
                store_in_postgresql,
                store_input,
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(
                    maximum_attempts=5,
                    initial_interval=timedelta(seconds=2),
                    maximum_interval=timedelta(seconds=30),
                    backoff_coefficient=2.0,
                ),
            )
            wv_task = workflow.execute_activity(
                store_in_weaviate,
                store_input,
                start_to_close_timeout=timedelta(minutes=2),
                heartbeat_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(
                    maximum_attempts=5,
                    initial_interval=timedelta(seconds=5),
                    maximum_interval=timedelta(seconds=60),
                    backoff_coefficient=2.0,
                ),
            )
            pg_result, wv_result = await asyncio.gather(pg_task, wv_task)

            # A superseded store returns normally without writing anything, so
            # the turns were NOT stored: dead-letter them instead of reporting
            # success (#444). The patch covers a flush whose stores were already
            # scheduled, without a claim, when the worker was upgraded.
            if (pg_result.superseded or wv_result.superseded) and (
                self._run_claimed or workflow.patched(f"{_SUPERSEDED_PATCH_ID}-{self._flush_seq}")
            ):
                raise ConversationRunSupersededError(
                    "store skipped: another workflow run owns this conversation's document"
                )

            # `self._document_created` is workflow-LOCAL memory of "have I ever
            # successfully stored a document for this conversation" -- still the
            # right source of truth for get_status()'s observability field, the
            # continue_as_new carry-over, and _finalize()'s completion-event
            # `success` flag below, none of which need to survive the row
            # underneath the workflow being deleted and recreated. Kept for
            # those; NOT used for document_delta anymore (#364, see below).
            if pg_result.success and not self._document_created:
                self._document_created = True

            await workflow.execute_activity(
                update_workspace_stats,
                UpdateStatsInput(
                    workspace_id=self._workspace_id,
                    # #364: derived from what THIS upsert actually did in the
                    # database (StoreDocumentOutput.document_row_inserted, set
                    # from Postgres's `(xmax = 0)` on the INSERT ... ON CONFLICT
                    # in store_processed_document), NOT from whether this
                    # workflow run previously believed it had already created
                    # the row (the old `not self._document_created` check). The
                    # old check went stale forever the moment `DELETE
                    # /v1/conversations/{external_id}` removed the
                    # processed_documents row out from under this still-running
                    # workflow (that endpoint deliberately does not terminate
                    # it, to avoid racing an in-flight flush): the next flush's
                    # upsert finds no row and INSERTs a fresh one, but
                    # `self._document_created` was already True and never reset,
                    # so the old code produced document_delta=0 for a flush that
                    # just created a brand-new row -- permanently under-counting
                    # workspace_metadata.document_count. Asking the database what
                    # it just did, in the SAME transaction as the write, removes
                    # this whole class of bug instead of patching this one
                    # instance (mirrors the #110 fencing check's shape: push the
                    # decision into the transaction that can actually see it).
                    #
                    # Only the flush whose upsert INSERTs (row_was_inserted=True)
                    # counts toward document_delta; every later flush on the SAME
                    # row goes through DO UPDATE (row_was_inserted=False) and
                    # must not be re-counted the way DocumentIngestionWorkflow
                    # counts a document once per whole-document run.
                    document_delta=(
                        1 if (pg_result.success and pg_result.document_row_inserted) else 0
                    ),
                    chunk_delta=(
                        chunk_output.chunk_count if (pg_result.success or wv_result.success) else 0
                    ),
                    size_delta=flush_size_bytes if pg_result.success else 0,
                    workflow_run_id=stats_key,
                    lineage_run_id=run_id,
                    document_id=self._document_id,
                ),
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(
                    maximum_attempts=3,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=5),
                    backoff_coefficient=2.0,
                ),
            )
        except Exception as exc:
            # #363: chunk/store/stats all only ever touch ALREADY-REDACTED
            # text (`redact_output.redacted_turns`), so -- unlike the
            # redact_turns catch above -- it is safe to persist that text in
            # the dead-letter row for direct replay.
            if _is_workspace_purged(exc):
                # End here, with the turns: a purged workspace keeps nothing,
                # and running on would announce a completed conversation (#450).
                # Not behind `patched`: no older history has this error type.
                await self._cleanup_staging(run_id)
                raise ApplicationError(
                    "workspace purged; conversation closed", non_retryable=True
                ) from exc
            await self._dead_letter_flush(
                [t.turn_id for t in turns_to_flush],
                run_id,
                exc,
                stage=_stage_from_exception(exc),
                redacted_turns=redact_output.redacted_turns,
            )
            return len(turns_to_flush)

        # Staging is scoped by workflow_run_id, which stays constant across
        # MULTIPLE flushes within one run (only continue_as_new changes it) --
        # clean up after EVERY flush, not just at the end, or a later flush's
        # write_chunks would overwrite this flush's already-consumed staging
        # row before it was ever cleaned (harmless in practice since it's
        # already been read, but leaves rows to accumulate for staging's
        # periodic sweep to catch instead of being cleaned promptly).
        await self._cleanup_staging(run_id)

        return len(turns_to_flush)

    async def _cleanup_staging(self, run_id: str) -> None:
        try:
            await workflow.execute_activity(
                cleanup_staging,
                CleanupStagingInput(workflow_run_id=run_id),
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        except Exception:
            workflow.logger.warning("ConversationMemoryWorkflow: failed to clean up staging")

    async def _dead_letter_flush(
        self,
        turn_ids: list[str],
        run_id: str,
        exc: Exception,
        stage: str,
        redacted_turns: list[RedactedTurn] | None,
        dedup_prefix: str | None = None,
    ) -> None:
        """Persist a batch whose flush pipeline failed instead of losing it
        (#363). See the module docstring's "Durability semantics" section
        for the full picture; this is the mechanism behind it.

        Reuses the SAME `dead_letter_jobs` mechanism `DocumentIngestionWorkflow`
        writes via `record_dead_letter` (`src/temporal/activities/
        dead_letter.py`) -- not a parallel table/activity. `dedup_key` is set
        to the flush number plus this batch's first turn_id: stable across Temporal retrying THIS
        `record_dead_letter` call (same input, same first turn_id -> same
        row, idempotent), but distinct from any OTHER flush of this same
        long-lived run, even one that starts with the same turn, saved
        again after a delete (its own row) -- see migration 021 / `DatabaseService.add_dead_letter_job`
        for why that distinction matters here specifically (a document
        ingestion run only ever dead-letters once; a conversation run can
        dead-letter many times).

        `redacted_turns=None` means the failure happened AT `redact_turns`
        itself, before it produced any output -- there is no text for this
        batch that has ever passed through redaction, so none is written
        here (see redact.py's module docstring: it is "the ONE AND ONLY
        place raw pre-redaction turn text is allowed to exist in the
        pipeline", and this dead-letter row must not become a second,
        unaudited place that holds it). The row still carries every
        `turn_id`, so the batch can be found and its raw text recovered from
        this workflow's own Temporal event history (the `add_turn` signal
        payload for each id) if an operator needs to replay it by hand.
        Otherwise (`chunk_conversation`/store/stats failed) `redact_turns`
        already ran successfully THIS flush, so `redacted_turns` is
        already-safe, already-redacted text -- included in full for direct
        replay.
        """
        error_message = f"{type(exc).__name__}: {exc}"
        payload: dict = {
            "reason": "conversation_flush_failed",
            "stage": stage,
            "workspace_id": self._workspace_id,
            "external_id": self._external_id,
            "document_id": self._document_id,
            "user_id": self._user_id,
            "workflow_id": workflow.info().workflow_id,
            "workflow_run_id": run_id,
            "turn_ids": turn_ids,
            "turn_count": len(turn_ids),
        }
        if redacted_turns is not None:
            payload["redacted_turns"] = [
                {
                    "turn_id": rt.turn_id,
                    "role": rt.role,
                    "text": rt.text,
                    "original_index": rt.original_index,
                    "user_tags": rt.user_tags,
                }
                for rt in redacted_turns
            ]
        else:
            payload["raw_text_omitted_reason"] = (
                f"{stage} failed before producing output -- raw "
                "pre-redaction text and tags are deliberately not stored here (see "
                "redact.py's module docstring). Recover it from this "
                "workflow's own Temporal event history: the add_turn "
                "signal payload for each turn_id above."
            )

        try:
            await workflow.execute_activity(
                record_dead_letter,
                RecordDeadLetterInput(
                    document_id=self._document_id,
                    workspace_id=self._workspace_id,
                    user_id=self._user_id,
                    workflow_run_id=run_id,
                    original_message=payload,
                    error_message=error_message,
                    error_type=f"conversation_flush_{stage}_failed",
                    # Turn ids are caller-supplied, the column is VARCHAR(255).
                    dedup_key=f"{dedup_prefix or self._flush_seq}:{turn_ids[0]}"[:255],
                ),
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(
                    maximum_attempts=3,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=5),
                    backoff_coefficient=2.0,
                ),
            )
        except Exception:
            # (3) The dead-letter write is itself an activity and can itself
            # fail (exhaust its own retries). Decision: do NOT crash the
            # workflow over this -- an unhandled exception here would
            # propagate out of `run()` exactly like the original #363 bug,
            # costing every FUTURE turn's flush too, in exchange for nothing
            # (it does not bring this batch back). What must never happen is
            # SILENCE: log CRITICAL with every identifier an operator needs
            # to find the batch by hand -- at this point Temporal's own
            # event history (the add_turn signals for these turn_ids, on
            # this workflow_id/run_id) is the ONLY remaining record that
            # this batch ever existed.
            #
            # Plain f-string, not structlog-style kwargs: `workflow.logger`
            # (temporalio.workflow.LoggerAdapter) wraps the STANDARD library
            # `logging` module, whose `Logger._log` rejects arbitrary keyword
            # arguments outright (unlike the structlog loggers used
            # elsewhere in this service, e.g. dead_letter.py's activity-side
            # logger) -- every identifier is folded into the message text
            # instead so this line can never itself raise.
            workflow.logger.critical(
                "ConversationMemoryWorkflow: flush failed AND dead-letter write "
                "failed -- batch is unrecorded outside Temporal history "
                f"(stage={stage}, workspace_id={self._workspace_id}, "
                f"external_id={self._external_id}, document_id={self._document_id}, "
                f"workflow_id={workflow.info().workflow_id}, workflow_run_id={run_id}, "
                f"turn_ids={turn_ids}, turn_count={len(turn_ids)}, "
                f"original_error={error_message})"
            )
            return

        workflow.logger.error(
            "ConversationMemoryWorkflow: flush pipeline failed, batch dead-lettered "
            f"(stage={stage}, document_id={self._document_id}, turn_count={len(turn_ids)}, "
            f"error={error_message})"
        )

    async def _finalize(self) -> None:
        """Idle-24h or `close` finalize: publish completion, let the
        workflow run complete (#306: "Idle 24h -> finalize, publish
        core.document.processed.v1, complete")."""
        try:
            await workflow.execute_activity(
                publish_completion,
                PublishCompletionInput(
                    document_id=self._document_id,
                    workspace_id=self._workspace_id,
                    user_id=self._user_id,
                    filename=self._document_id,
                    original_filename=self._external_id,
                    content_type=CONVERSATION_CONTENT_TYPE,
                    size_bytes=0,
                    storage_backend=CONVERSATION_STORAGE_BACKEND,
                    storage_path=f"conversation://{self._workspace_id}/{self._external_id}",
                    timestamp=workflow.now().isoformat(),
                    success=self._document_created,
                    chunks_created=0,
                    processing_time_ms=0,
                ),
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(
                    maximum_attempts=3,
                    initial_interval=timedelta(seconds=1),
                    maximum_interval=timedelta(seconds=10),
                    backoff_coefficient=2.0,
                ),
            )
        except Exception:
            workflow.logger.warning(
                "ConversationMemoryWorkflow: failed to publish completion event (non-fatal)"
            )
