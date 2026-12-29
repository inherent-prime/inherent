"""Integration tests for the workspace-purge DatabaseService methods (inherent#395).

Runs against the local Postgres the repo's `db_service` fixture already
uses (see tests/conftest.py) -- these are NOT mocked, they exercise the
real SQL each purge activity runs.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from datetime import UTC, datetime

import pytest

from src.models.document import DocumentUploadMessage
from src.services.database import DatabaseService, WorkspacePurgedError


def _ws(suffix: str) -> str:
    """Every workspace id here starts with 'test_' so conftest's cleanup fixture reaches it."""
    return f"test_purge_ws_{suffix}"


class TestWorkspacePurgeStatus:
    @pytest.mark.asyncio
    async def test_unset_workspace_has_no_purge_status(self, db_service: DatabaseService):
        assert await db_service.get_workspace_purge_status(_ws("unset")) is None

    @pytest.mark.asyncio
    async def test_set_then_get_purge_status(self, db_service: DatabaseService):
        workspace_id = _ws("set")

        await db_service.set_workspace_purge_status(workspace_id, "purging")
        assert await db_service.get_workspace_purge_status(workspace_id) == "purging"

        await db_service.set_workspace_purge_status(workspace_id, "purged")
        assert await db_service.get_workspace_purge_status(workspace_id) == "purged"

    @pytest.mark.asyncio
    async def test_set_purge_status_is_idempotent(self, db_service: DatabaseService):
        """Setting the SAME status twice must not raise (upsert, not insert)."""
        workspace_id = _ws("idempotent")

        await db_service.set_workspace_purge_status(workspace_id, "purging")
        await db_service.set_workspace_purge_status(workspace_id, "purging")

        assert await db_service.get_workspace_purge_status(workspace_id) == "purging"

    @pytest.mark.asyncio
    async def test_rejects_invalid_status(self, db_service: DatabaseService):
        with pytest.raises(ValueError, match="Invalid purge status"):
            await db_service.set_workspace_purge_status(_ws("bad"), "deleted")


def _message(workspace_id: str) -> DocumentUploadMessage:
    return DocumentUploadMessage(
        document_id=f"test_doc_{workspace_id}",
        workspace_id=workspace_id,
        user_id="test_user",
        filename="f.txt",
        original_filename="f.txt",
        content_type="text/plain",
        size_bytes=1,
        storage_backend="local",
        storage_path="p",
        timestamp="2026-01-01T00:00:00Z",
        event_type="document.uploaded",
    )


async def _store(db: DatabaseService, workspace_id: str) -> int | None:
    tenant_id = await db.upsert_tenant("test_user")
    return await db.store_processed_document(
        _message(workspace_id), [], 1, 1, "test_run", tenant_id=tenant_id
    )


class TestUploadsOutsideBucket:
    @pytest.mark.asyncio
    async def test_counts_only_public_api_uploads_in_another_bucket(
        self, db_service: DatabaseService
    ):
        ws, upload = _ws("bucket"), f"{uuid.uuid4()}/f.txt"

        async def add(name: str, bucket: str | None, path: str, backend: str = "s3") -> None:
            await db_service.create_pending_document(
                document_id=f"test_doc_bucket_{name}",
                workspace_id=ws,
                user_id="test_user",
                filename="f.txt",
                original_filename="f.txt",
                content_type="text/plain",
                size_bytes=1,
                storage_backend=backend,
                storage_bucket=bucket,
                storage_path=path,
                workflow_run_id="test_run",
                workflow_start_time=datetime.now(UTC),
            )

        await add("ours", "main", f"{ws}/{upload}")
        await add("no_bucket", None, f"{ws}/{upload}")
        # Files of a connector or customer: not the purge's business.
        await add("connector", "theirs", f"workspaces/{ws}/1-f.txt")
        await add("customer", "theirs", f"{ws}/reports/2026/f.txt")
        await add("unsanitised", "theirs", f"{ws}/{uuid.uuid4()}/Q1 report.pdf")
        await add("local", "theirs", f"{ws}/{upload}", backend="local")
        assert await db_service.count_uploads_outside_bucket(ws, "main") == 0

        await add("moved", "old", f"{ws}/{upload}")
        await add("moved_long", "old", f"{ws}/{uuid.uuid4()}/{'a' * 255}")
        assert await db_service.count_uploads_outside_bucket(ws, "main") == 2


class TestWritesAfterAPurgeStarted:
    """Work that was already queued or running must not write data back (#450)."""

    @pytest.mark.parametrize("status", ["purging", "purged"])
    @pytest.mark.asyncio
    async def test_no_write_leaves_a_row(self, db_service: DatabaseService, status):
        ws = _ws(f"late_{status}")
        await db_service.set_workspace_purge_status(ws, status)

        with pytest.raises(WorkspacePurgedError):
            await _store(db_service, ws)
        with pytest.raises(WorkspacePurgedError):
            await db_service.upsert_workspace_metadata(ws, "test_user")
        with pytest.raises(WorkspacePurgedError):
            await db_service.create_pending_document(
                document_id="test_doc_late",
                workspace_id=ws,
                user_id="test_user",
                filename="f",
                original_filename="f",
                content_type="text/plain",
                size_bytes=1,
                storage_backend="local",
                storage_path="p",
                workflow_run_id="test_run",
                workflow_start_time=datetime.now(UTC),
            )
        # Bookkeeping is skipped, not refused: it must not hide the real error.
        await db_service.record_ingestion_event(
            "test_run", "test_doc_late", ws, "tenant_ready", "failed"
        )
        await db_service.add_dead_letter_job(
            "test_doc_late", ws, "test_user", "test_run", {}, "boom", "ValueError"
        )
        await db_service.record_redaction_failure(
            "test_turn", "jwt", "ValueError", None, workspace_id=ws
        )
        assert not await db_service.update_workspace_stats(ws, 1, workflow_run_id="test_run_late")

        residue = await db_service.count_workspace_residue(ws)
        assert not any(residue.values()), residue

    @pytest.mark.asyncio
    async def test_marker_waits_for_a_write_in_progress(self, db_service: DatabaseService):
        """Otherwise that write commits after the purge deleted everything."""
        ws = _ws("race")
        marker = threading.Thread(
            target=lambda: asyncio.run(db_service.set_workspace_purge_status(ws, "purging"))
        )
        with db_service.get_session() as session:
            assert db_service._workspace_is_purged(session, ws) is False
            marker.start()
            marker.join(timeout=1)
            assert marker.is_alive()
        marker.join(timeout=10)

        assert not marker.is_alive()
        assert await db_service.get_workspace_purge_status(ws) == "purging"


class TestDeleteWorkspaceSideTables:
    @pytest.mark.asyncio
    async def test_deletes_dead_letter_and_ingestion_events(self, db_service: DatabaseService):
        workspace_id = _ws("side_tables")

        await db_service.add_dead_letter_job(
            document_id="test_doc_dl",
            workspace_id=workspace_id,
            user_id="test_user",
            workflow_run_id="test_run",
            original_message={},
            error_message="boom",
            error_type="ValueError",
        )
        await db_service.record_ingestion_event(
            workflow_run_id="test_run",
            document_id="test_doc_dl",
            event_type="fetch",
            status="failed",
            workspace_id=workspace_id,
        )

        before = await db_service.count_workspace_residue(workspace_id)
        assert before["dead_letter_jobs"] == 1
        assert before["ingestion_events"] == 1

        deleted = await db_service.delete_workspace_side_tables(workspace_id)
        assert deleted["dead_letter_jobs"] == 1
        assert deleted["ingestion_events"] == 1

        after = await db_service.count_workspace_residue(workspace_id)
        assert after["dead_letter_jobs"] == 0
        assert after["ingestion_events"] == 0

    @pytest.mark.asyncio
    async def test_delete_side_tables_is_idempotent(self, db_service: DatabaseService):
        workspace_id = _ws("side_tables_repeat")

        await db_service.add_dead_letter_job(
            document_id="test_doc_dl2",
            workspace_id=workspace_id,
            user_id="test_user",
            workflow_run_id="test_run2",
            original_message={},
            error_message="boom",
            error_type="ValueError",
        )

        first = await db_service.delete_workspace_side_tables(workspace_id)
        second = await db_service.delete_workspace_side_tables(workspace_id)

        assert first["dead_letter_jobs"] == 1
        assert second["dead_letter_jobs"] == 0


class TestRevokeWorkspaceApiKeys:
    @pytest.mark.asyncio
    async def test_revokes_active_keys_only(self, db_service: DatabaseService):
        workspace_id = _ws("keys")

        with db_service.get_session() as session:
            session.execute(
                db_service.api_keys.insert().values(
                    key_id="test_key_active",
                    key_hash="hash1",
                    key_prefix="abcd1234",
                    user_id="test_user",
                    workspace_id=workspace_id,
                    name="active key",
                    status="active",
                    permissions=["read"],
                )
            )
            session.execute(
                db_service.api_keys.insert().values(
                    key_id="test_key_already_revoked",
                    key_hash="hash2",
                    key_prefix="efgh5678",
                    user_id="test_user",
                    workspace_id=workspace_id,
                    name="already revoked",
                    status="revoked",
                    permissions=["read"],
                )
            )

        revoked = await db_service.revoke_workspace_api_keys(workspace_id)
        assert revoked == 1  # only the one that was still active

        # Idempotent: nothing left to revoke on a second run.
        assert await db_service.revoke_workspace_api_keys(workspace_id) == 0

        residue = await db_service.count_workspace_residue(workspace_id)
        assert residue["api_keys_active"] == 0


class TestCountWorkspaceResidueDetectsRealData:
    @pytest.mark.asyncio
    async def test_zero_for_a_workspace_with_no_data(self, db_service: DatabaseService):
        residue = await db_service.count_workspace_residue(_ws("empty"))
        assert all(count == 0 for count in residue.values())

    @pytest.mark.asyncio
    async def test_nonzero_after_upserting_workspace_metadata(self, db_service: DatabaseService):
        """Verification must detect residue, not just always report zero."""
        workspace_id = _ws("residue")
        await db_service.upsert_tenant("test_user_residue")
        await db_service.upsert_workspace_metadata(workspace_id, "test_user_residue")

        residue = await db_service.count_workspace_residue(workspace_id)
        assert residue["workspace_metadata"] == 1

        await db_service.delete_workspace_data(workspace_id)

        residue_after = await db_service.count_workspace_residue(workspace_id)
        assert residue_after["workspace_metadata"] == 0


class TestPurgeReceipt:
    @pytest.mark.asyncio
    async def test_record_and_read_back_receipt(self, db_service: DatabaseService):
        workspace_id = _ws("receipt")
        purge_workflow_id = f"purge-{workspace_id}"

        await db_service.record_purge_receipt(
            purge_workflow_id=purge_workflow_id,
            workspace_id=workspace_id,
            operator="operator@example.com",
            retain_audit_logs=False,
            counts_before={"processed_documents": 3},
            counts_after={"processed_documents": 0},
            verified=True,
        )

        receipt = await db_service.get_purge_receipt(workspace_id)
        assert receipt is not None
        assert receipt["verified"] is True
        assert receipt["operator"] == "operator@example.com"
        # Content-free: every stored value is an id/flag/count, never document text.
        assert receipt["counts_before"] == {"processed_documents": 3}
        assert receipt["counts_after"] == {"processed_documents": 0}

    @pytest.mark.asyncio
    async def test_recording_twice_for_the_same_run_upserts(self, db_service: DatabaseService):
        """Re-running the receipt activity for the SAME purge workflow id must update, not duplicate."""
        workspace_id = _ws("receipt_upsert")
        purge_workflow_id = f"purge-{workspace_id}"

        await db_service.record_purge_receipt(
            purge_workflow_id=purge_workflow_id,
            workspace_id=workspace_id,
            operator="op1",
            retain_audit_logs=False,
            counts_before={"a": 1},
            counts_after={"a": 1},
            verified=False,
        )
        first = await db_service.get_purge_receipt_by_workflow_id(purge_workflow_id)
        await db_service.record_purge_receipt(
            purge_workflow_id=purge_workflow_id,
            workspace_id=workspace_id,
            operator="op2",
            retain_audit_logs=True,
            counts_before={"a": 1},
            counts_after={"a": 0},
            verified=True,
        )

        receipt = await db_service.get_purge_receipt_by_workflow_id(purge_workflow_id)
        assert receipt["verified"] is True
        assert receipt["counts_after"] == {"a": 0}
        # The receipt describes the rerun, not a mix of both runs.
        assert receipt["operator"] == "op2"
        assert receipt["retain_audit_logs"] is True
        assert receipt["requested_at"] > first["requested_at"]
        assert receipt["completed_at"] > first["completed_at"]

    @pytest.mark.asyncio
    async def test_receipt_names_the_checked_bucket_beside_the_counts(
        self, db_service: DatabaseService
    ):
        workspace_id = _ws("receipt_bucket")
        for bucket in ("uploads", None):  # None: a rerun that did not check files
            await db_service.record_purge_receipt(
                purge_workflow_id=f"purge-{workspace_id}",
                workspace_id=workspace_id,
                operator="op",
                retain_audit_logs=False,
                counts_before={},
                counts_after={"uploaded_files": 0},
                verified=True,
                uploaded_files_bucket=bucket,
            )

            receipt = await db_service.get_purge_receipt(workspace_id)
            assert receipt["uploaded_files_bucket"] == bucket
            assert receipt["counts_after"] == {"uploaded_files": 0}
            assert receipt["checked_stores"] == ["uploaded_files"]

    @pytest.mark.parametrize(
        ("counts_after", "not_checked"),
        [
            ({"audit_logs": 0, "uploaded_files": 0, "weaviate_objects": 0}, []),
            ({"uploaded_files": 0, "weaviate_objects": 0}, ["audit_logs"]),
            # Written before #464, or with a storage backend other than S3.
            ({"audit_logs": 0, "weaviate_objects": 0}, ["uploaded_files"]),
        ],
    )
    @pytest.mark.asyncio
    async def test_receipt_names_what_was_not_checked(
        self, db_service: DatabaseService, counts_after, not_checked
    ):
        workspace_id = _ws("receipt_coverage")
        await db_service.record_purge_receipt(
            purge_workflow_id=f"purge-{workspace_id}",
            workspace_id=workspace_id,
            operator="op",
            retain_audit_logs="audit_logs" not in counts_after,
            counts_before={},
            counts_after=counts_after,
            verified=True,
        )

        for receipt in (
            await db_service.get_purge_receipt(workspace_id),
            await db_service.get_purge_receipt_by_workflow_id(f"purge-{workspace_id}"),
        ):
            assert receipt["checked_stores"] == sorted(counts_after)
            assert receipt["not_checked"] == not_checked
