"""Dead-letter drain, reconcile and backlog count against real PostgreSQL (#370)."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from temporalio.exceptions import WorkflowAlreadyStartedError

from src.services.database import DatabaseService
from src.services.dead_letter_replay import replay_dead_letter_job

WS = "test_ws_dl"
OTHER_WS = "test_ws_dl_other"
HEADERS = {"X-API-Key": "secret"}


@pytest.fixture(autouse=True)
def clean_tables(db_service: DatabaseService):
    def wipe() -> None:
        with db_service.get_session() as session:
            for table in ("dead_letter_jobs", "workspace_stats_ledger"):
                session.execute(
                    text(f"DELETE FROM {table} WHERE workspace_id IN (:a, :b)"),
                    {"a": WS, "b": OTHER_WS},
                )

    wipe()
    yield
    wipe()


def _doc_id() -> str:
    return f"test_{uuid.uuid4().hex}"


def _message(document_id: str, workspace_id: str = WS) -> dict:
    return {
        "event_type": "document.uploaded",
        "document_id": document_id,
        "workspace_id": workspace_id,
        "user_id": "test_user",
        "filename": "a.txt",
        "original_filename": "a.txt",
        "content_type": "text/plain",
        "size_bytes": 10,
        "storage_backend": "local",
        "storage_path": f"{workspace_id}/a.txt",
        "timestamp": "2026-01-01T00:00:00Z",
    }


async def _claim(db: DatabaseService, document_id: str, run_id: str, workspace_id: str = WS):
    """What a workflow run does first: create the document row and claim it."""
    await db.create_pending_document(
        document_id=document_id,
        workspace_id=workspace_id,
        user_id="test_user",
        filename="a.txt",
        original_filename="a.txt",
        content_type="text/plain",
        size_bytes=10,
        storage_backend="local",
        storage_path=f"{workspace_id}/a.txt",
        workflow_run_id=run_id,
        workflow_start_time=datetime.now(UTC),
    )


async def _fail(
    db: DatabaseService,
    document_id: str,
    run_id: str | None = "run-1",
    workspace_id: str = WS,
    **overrides,
) -> int:
    """Record a failed run (the document row exists unless a test removes it)."""
    if run_id is not None:
        await _claim(db, document_id, run_id, workspace_id)
    return await db.add_dead_letter_job(
        **{
            "document_id": document_id,
            "workspace_id": workspace_id,
            "user_id": "test_user",
            "workflow_run_id": run_id,
            "original_message": _message(document_id, workspace_id),
            "error_message": "boom",
            "error_type": "storage_failed",
            **overrides,
        }
    )


async def _record_without_document(db: DatabaseService, document_id: str) -> int:
    """Record a failure of a run whose document row was never created."""
    return await db.add_dead_letter_job(
        document_id=document_id,
        workspace_id=WS,
        user_id="test_user",
        workflow_run_id="run-1",
        original_message=_message(document_id),
        error_message="boom",
        error_type="fetch_failed",
    )


def _set_status(db: DatabaseService, document_id: str, status: str) -> None:
    with db.get_session() as session:
        session.execute(
            text("UPDATE processed_documents SET status = :s WHERE document_id = :d"),
            {"s": status, "d": document_id},
        )


async def _job(db: DatabaseService, job_id: int) -> dict:
    job = await db.get_dead_letter_job(job_id)
    assert job is not None
    return job


@pytest.fixture()
def api(db_service: DatabaseService):
    """The real routes and database; only the Temporal start is faked."""
    settings = MagicMock()
    settings.ingestion_api_key = "secret"
    with (
        patch("src.api.app.TemporalWorkerManager") as manager,
        patch("src.api.auth.get_settings", return_value=settings),
        patch("src.temporal.shared_services.get_db_service", return_value=db_service),
    ):
        manager.return_value.start = AsyncMock()
        manager.return_value.stop = AsyncMock()
        manager.return_value.get_client = AsyncMock()
        from src.api.app import create_app

        app = create_app(settings)
        with TestClient(app) as client:
            trigger = MagicMock()
            trigger.trigger_workflow_async = AsyncMock(
                side_effect=lambda m, **_: f"ingest-{m['document_id']}"
            )
            app.state.trigger = trigger
            client.trigger = trigger  # type: ignore[attr-defined]
            yield client


def _drain(client: TestClient, **params) -> dict:
    resp = client.post("/dead-letter/retry", params={"workspace_id": WS, **params}, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestDrain:
    async def test_retries_only_the_given_workspace(self, api, db_service):
        mine, theirs = _doc_id(), _doc_id()
        job = await _fail(db_service, mine)
        other = await _fail(db_service, theirs, workspace_id=OTHER_WS)

        body = _drain(api)

        assert (body["examined"], body["retried"]) == (1, 1)
        assert body["results"][0]["workflow_id"] == f"ingest-{mine}"
        row = await _job(db_service, job)
        assert (row["status"], row["retry_count"]) == ("retrying", 1)
        assert (await _job(db_service, other))["status"] == "pending"
        # A replay must never terminate a healthy newer run (#110).
        api.trigger.trigger_workflow_async.assert_awaited_once_with(
            _message(mine), supersede_running=False, dead_letter_job_id=job
        )

    @pytest.mark.parametrize("params", [{}, {"workspace_id": ""}, {"workspace_id": " "}])
    def test_requires_a_workspace(self, api, params):
        assert api.post("/dead-letter/retry", params=params, headers=HEADERS).status_code == 422

    def test_requires_the_api_key(self, api):
        assert api.post("/dead-letter/retry", params={"workspace_id": WS}).status_code == 401

    async def test_one_failing_row_does_not_stop_the_rest(self, api, db_service):
        docs = [_doc_id() for _ in range(3)]
        jobs = [await _fail(db_service, d) for d in docs]

        def start(message, **_):
            if message["document_id"] == docs[1]:
                raise RuntimeError("temporal unavailable")
            return "wf"

        api.trigger.trigger_workflow_async.side_effect = start
        body = _drain(api)

        assert (body["retried"], body["failed"]) == (2, 1)
        failed = next(r for r in body["results"] if r["outcome"] == "failed")
        assert (failed["job_id"], failed["reason"]) == (jobs[1], "temporal unavailable")
        assert (await _job(db_service, jobs[1]))["status"] == "pending"

    async def test_database_error_on_one_row_does_not_stop_the_rest(self, api, db_service):
        docs = [_doc_id() for _ in range(2)]
        for d in docs:
            await _fail(db_service, d)
        real = db_service.reconcile_dead_letter_jobs

        async def flaky(document_id=None):
            if document_id == docs[1]:
                raise RuntimeError("db blip")
            return await real(document_id=document_id)

        with patch.object(db_service, "reconcile_dead_letter_jobs", side_effect=flaky):
            body = _drain(api)
        assert (body["retried"], body["failed"]) == (1, 1)

    async def test_pages_until_done_without_repeating_rows(self, api, db_service):
        jobs = [await _fail(db_service, _doc_id()) for _ in range(3)]

        first = _drain(api, limit=2)
        assert [r["job_id"] for r in first["results"]] == [jobs[2], jobs[1]]
        second = _drain(api, limit=2, before_id=first["next_before_id"])
        assert [r["job_id"] for r in second["results"]] == [jobs[0]]
        assert second["next_before_id"] is None

    async def test_conversation_and_poison_rows_are_skipped_untouched(self, api, db_service):
        """Sent to the trigger, either would be recorded again as a new poison row."""
        conversation = await _fail(
            db_service,
            _doc_id(),
            original_message={"reason": "conversation_flush_failed", "turn_ids": ["t1"]},
            error_type="conversation_flush_store_failed",
        )
        poison = await _fail(db_service, _doc_id(), None, original_message={"document_id": "x"})

        body = _drain(api)

        assert body["skipped"] == 2
        reasons = {r["job_id"]: r["reason"] for r in body["results"]}
        assert "conversation" in reasons[conversation]
        assert "not a valid upload event" in reasons[poison]
        api.trigger.trigger_workflow_async.assert_not_awaited()
        for job_id in (conversation, poison):
            row = await _job(db_service, job_id)
            assert (row["status"], row["retry_count"]) == ("pending", 0)
            single = api.post(
                f"/dead-letter/{job_id}/retry", params={"workspace_id": WS}, headers=HEADERS
            )
            assert single.status_code == 409

    async def test_only_the_newest_failure_of_a_document_is_replayed(self, api, db_service):
        doc = _doc_id()
        old = await _fail(db_service, doc, "run-1")
        new = await _fail(db_service, doc, "run-2")

        body = _drain(api)

        assert {r["job_id"]: r["outcome"] for r in body["results"]} == {
            new: "retried",
            old: "skipped",
        }
        assert (await _job(db_service, old))["status"] == "superseded"


class TestReplayStatus:
    def _retry(self, client: TestClient, job_id: int):
        return client.post(
            f"/dead-letter/{job_id}/retry", params={"workspace_id": WS}, headers=HEADERS
        )

    async def test_single_retry_refuses_a_deleted_document(self, api, db_service):
        doc = _doc_id()
        job = await _fail(db_service, doc)
        await db_service.delete_document(doc, WS)

        resp = self._retry(api, job)

        assert resp.status_code == 409
        assert "expired" in resp.json()["detail"]
        api.trigger.trigger_workflow_async.assert_not_awaited()

    async def test_job_whose_document_was_never_created_can_be_retried(self, api, db_service):
        doc = _doc_id()
        job = await _record_without_document(db_service, doc)

        assert self._retry(api, job).status_code == 200
        api.trigger.trigger_workflow_async.assert_awaited_once_with(
            _message(doc), supersede_running=False, dead_letter_job_id=job
        )
        assert (await _job(db_service, job))["status"] == "retrying"

    async def test_collision_never_reopens_a_row_resolved_meanwhile(self, api, db_service):
        doc = _doc_id()
        job = await _fail(db_service, doc)

        async def newer_run_finishes(*_args, **_kwargs):
            await db_service.resolve_dead_letter_jobs_for_document(doc)
            raise WorkflowAlreadyStartedError(f"ingest-{doc}", "DocumentIngestionWorkflow")

        api.trigger.trigger_workflow_async.side_effect = newer_run_finishes
        assert self._retry(api, job).status_code == 500
        assert (await _job(db_service, job))["status"] == "resolved"

    async def test_retrying_row_stays_retrying_while_its_run_is_open(self, api, db_service):
        doc = _doc_id()
        job = await _fail(db_service, doc)
        assert self._retry(api, job).status_code == 200
        api.trigger.trigger_workflow_async.side_effect = WorkflowAlreadyStartedError(
            f"ingest-{doc}", "DocumentIngestionWorkflow"
        )
        assert self._retry(api, job).status_code == 500
        assert (await _job(db_service, job))["status"] == "retrying"

    @pytest.mark.parametrize("status", ["pending", "retrying"])
    async def test_only_one_of_two_retries_that_read_the_same_row_wins(self, db_service, status):
        job_id = await _fail(db_service, _doc_id())
        await db_service.update_dead_letter_status(job_id, status)
        job = await _job(db_service, job_id)
        trigger = MagicMock()
        trigger.trigger_workflow_async = AsyncMock(return_value="wf")

        results = [await replay_dead_letter_job(db_service, trigger, dict(job)) for _ in range(2)]

        assert [r.outcome for r in results] == ["retried", "skipped"]
        trigger.trigger_workflow_async.assert_awaited_once()
        assert (await _job(db_service, job_id))["retry_count"] == 1

    @pytest.mark.parametrize("evidence", ["status", "ledger"])
    async def test_refused_when_a_newer_run_stored_the_document(self, api, db_service, evidence):
        """The newer run could not close the job, and one of its two traces is missing."""
        doc, newer = _doc_id(), f"run-{uuid.uuid4().hex}"
        job = await _fail(db_service, doc, "run-1")
        await _claim(db_service, doc, newer)
        if evidence == "status":
            _set_status(db_service, doc, "processed")
        else:  # for example: a later refresh could not be queued
            await db_service.update_workspace_stats(WS, 1, 1, 10, workflow_run_id=newer)
            _set_status(db_service, doc, "failed")

        resp = self._retry(api, job)

        assert resp.status_code == 409
        assert "newer run" in resp.json()["detail"]
        api.trigger.trigger_workflow_async.assert_not_awaited()

    async def test_allowed_when_the_newer_run_failed_too(self, api, db_service):
        """For example a retry whose own failure could not be recorded."""
        doc = _doc_id()
        job = await _fail(db_service, doc, "run-1")
        await _claim(db_service, doc, "run-2")
        _set_status(db_service, doc, "failed")
        assert self._retry(api, job).status_code == 200

    async def test_refused_when_the_id_now_belongs_to_another_workspace(self, api, db_service):
        doc = _doc_id()
        job = await _fail(db_service, doc)
        await db_service.delete_document(doc, WS)
        await _claim(db_service, doc, "run-2", workspace_id=OTHER_WS)

        resp = self._retry(api, job)

        assert resp.status_code == 409
        assert "another workspace" in resp.json()["detail"]
        api.trigger.trigger_workflow_async.assert_not_awaited()

    @pytest.mark.parametrize("change", ["added", "edited"])
    async def test_drain_keeps_chunks_written_by_a_user(self, api, db_service, change):
        doc = _doc_id()
        job = await _fail(db_service, doc)
        with db_service.get_session() as session:
            session.execute(
                text(
                    "INSERT INTO document_chunks (processed_document_id, document_id, "
                    "workspace_id, chunk_index, content, metadata, created_at, ingested_at) "
                    "SELECT id, document_id, workspace_id, 0, 'mine', CAST(:m AS jsonb), "
                    "NOW(), NOW() + CAST(:gap AS interval) "
                    "FROM processed_documents WHERE document_id = :d"
                ),
                {
                    "d": doc,
                    "m": json.dumps({"chunk_source": "manual_api"} if change == "added" else {}),
                    "gap": "0" if change == "added" else "1 minute",
                },
            )

        body = _drain(api)

        assert (body["retried"], body["skipped"]) == (0, 1)
        assert "by a user" in body["results"][0]["reason"]
        assert (await _job(db_service, job))["status"] == "pending"
        # An operator can still accept the loss for one job.
        assert self._retry(api, job).status_code == 200

    async def test_failed_retry_keeps_the_count_and_closes_the_old_row(self, api, db_service):
        from src.temporal.activities.dead_letter import record_dead_letter
        from src.temporal.models import RecordDeadLetterInput

        doc = _doc_id()
        old = await _fail(db_service, doc)
        assert self._retry(api, old).status_code == 200
        await record_dead_letter(
            RecordDeadLetterInput(
                document_id=doc,
                workspace_id=WS,
                user_id="test_user",
                workflow_run_id="run-2",
                original_message=_message(doc),
                error_message="boom again",
                error_type="storage_failed",
            )
        )
        pending = await db_service.get_dead_letter_jobs(WS)
        assert [(j["workflow_run_id"], j["retry_count"]) for j in pending] == [("run-2", 1)]
        assert (await _job(db_service, old))["status"] == "superseded"


class TestReconcile:
    async def test_document_repaired_by_a_later_run_is_resolved(self, db_service):
        doc = _doc_id()
        job = await _fail(db_service, doc, "run-1")
        run = f"run-{uuid.uuid4().hex}"
        await _claim(db_service, doc, run)
        _set_status(db_service, doc, "processed")

        # 'processed' is set before the vectors are written: not proof yet.
        await db_service.reconcile_dead_letter_jobs(doc)
        assert (await _job(db_service, job))["status"] == "pending"

        await db_service.update_workspace_stats(WS, 1, 1, 10, workflow_run_id=run)
        assert await db_service.reconcile_dead_letter_jobs(doc) == {"resolved": 1}
        row = await _job(db_service, job)
        assert row["status"] == "resolved" and row["resolved_at"] is not None

    async def test_late_insert_does_not_outrank_a_newer_failure(self, db_service):
        """Run 1 failed first, but its row is written after that of run 2."""
        doc = _doc_id()
        failed_at = datetime.now(UTC)
        newer = await _fail(db_service, doc, "run-2")
        older = await _fail(db_service, doc, "run-1", failed_at=failed_at)
        assert older > newer

        await db_service.reconcile_dead_letter_jobs(doc)

        assert (await _job(db_service, newer))["status"] == "pending"
        assert (await _job(db_service, older))["status"] == "superseded"

    async def test_failure_after_an_earlier_success_stays_pending(self, db_service):
        """A re-index that fails before its claim leaves the old success in place."""
        doc = _doc_id()
        good = f"run-{uuid.uuid4().hex}"
        await _claim(db_service, doc, good)
        _set_status(db_service, doc, "processed")
        await db_service.update_workspace_stats(WS, 1, 1, 10, workflow_run_id=good)
        with db_service.get_session() as session:
            session.execute(
                text(
                    "UPDATE workspace_stats_ledger SET applied_at = :t WHERE workflow_run_id = :r"
                ),
                {"t": datetime.now(UTC) - timedelta(hours=1), "r": good},
            )
        job = await db_service.add_dead_letter_job(
            document_id=doc,
            workspace_id=WS,
            user_id="test_user",
            workflow_run_id="run-bad",
            original_message=_message(doc),
            error_message="boom",
            error_type="storage_failed",
        )
        await db_service.reconcile_dead_letter_jobs(doc)
        assert (await _job(db_service, job))["status"] == "pending"

    async def test_deleted_document_expires_but_conversation_stays(self, db_service):
        doc = _doc_id()
        job = await _fail(db_service, doc)
        await db_service.delete_document(doc, WS)
        conversation_doc = _doc_id()
        conversation = await _fail(
            db_service,
            conversation_doc,
            original_message={"turn_ids": ["t1"]},
            error_type="conversation_flush_store_failed",
        )
        await db_service.delete_document(conversation_doc, WS)

        await db_service.reconcile_dead_letter_jobs()

        assert (await _job(db_service, job))["status"] == "expired"
        assert (await _job(db_service, conversation))["status"] == "pending"

    async def test_document_that_was_never_created_stays_pending(self, db_service):
        """The row is also missing after a database outage at the start of a run."""
        never_created = await _record_without_document(db_service, _doc_id())

        await db_service.reconcile_dead_letter_jobs()

        assert (await _job(db_service, never_created))["status"] == "pending"

    async def test_row_from_an_older_version_is_not_expired(self, db_service):
        doc = _doc_id()
        job = await _fail(db_service, doc)
        with db_service.get_session() as session:  # older versions recorded no proof
            session.execute(
                text(
                    "UPDATE dead_letter_jobs SET original_message = CAST(:m AS jsonb) WHERE id = :i"
                ),
                {"m": json.dumps(_message(doc)), "i": job},
            )
        await db_service.delete_document(doc, WS)

        await db_service.reconcile_dead_letter_jobs()

        assert (await _job(db_service, job))["status"] == "pending"

    async def test_abandoned_rows_and_single_open_failures_are_untouched(self, db_service):
        abandoned = await _fail(db_service, _doc_id())
        await db_service.update_dead_letter_status(abandoned, "abandoned")
        open_failure = await _fail(db_service, _doc_id())

        await db_service.reconcile_dead_letter_jobs()

        assert (await _job(db_service, abandoned))["status"] == "abandoned"
        assert (await _job(db_service, open_failure))["status"] == "pending"


class TestMaintenance:
    async def _run_once(self, db_service) -> None:
        from src.temporal.worker import _maintain_dead_letters

        with patch("src.temporal.shared_services.get_db_service", return_value=db_service):
            await _maintain_dead_letters()

    async def test_backlog_gauge_counts_by_status_and_kind_only(self, db_service):
        from src.services.metrics import DEAD_LETTER_JOBS, get_metrics

        def value(status: str, kind: str) -> float:
            return DEAD_LETTER_JOBS.labels(status=status, kind=kind)._value.get()

        await self._run_once(db_service)
        documents, conversations = value("pending", "document"), value("pending", "conversation")

        job = await _fail(db_service, _doc_id())
        await _fail(db_service, _doc_id(), workspace_id=OTHER_WS)
        await _fail(db_service, _doc_id(), error_type="conversation_flush_store_failed")
        await self._run_once(db_service)
        assert value("pending", "document") == documents + 2
        assert value("pending", "conversation") == conversations + 1
        assert WS not in get_metrics().decode()

        await db_service.update_dead_letter_status(job, "abandoned")
        await self._run_once(db_service)
        assert value("pending", "document") == documents + 1

    async def test_outdated_rows_are_closed_before_counting(self, db_service):
        doc = _doc_id()
        job = await _fail(db_service, doc)
        await db_service.delete_document(doc, WS)

        await self._run_once(db_service)

        assert (await _job(db_service, job))["status"] == "expired"
        assert await db_service.get_dead_letter_jobs(WS) == []

    async def test_database_error_does_not_stop_the_loop(self):
        from src.temporal.worker import _periodic_dead_letter_maintenance

        db = MagicMock()
        db.reconcile_dead_letter_jobs = AsyncMock(return_value={})
        db.count_unresolved_dead_letter_jobs = AsyncMock(side_effect=RuntimeError("db down"))
        with patch("src.temporal.shared_services.get_db_service", return_value=db):
            task = asyncio.create_task(_periodic_dead_letter_maintenance(interval_seconds=0.01))
            await asyncio.sleep(0.1)
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert db.count_unresolved_dead_letter_jobs.await_count >= 2
