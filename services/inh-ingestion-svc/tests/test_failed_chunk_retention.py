"""Retention of the stored chunks of failed runs, on real PostgreSQL (#454).

Deleting cannot be undone, so most tests here prove that chunks are KEPT.
"""

from __future__ import annotations

import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from src.config.settings import Settings
from src.models.document import DocumentChunk, DocumentUploadMessage
from src.services.database import DatabaseService, DocumentStatus
from src.services.migrations import run_migrations
from src.services.reindex_from_postgres import reindex_document_from_postgres
from src.services.weaviate import WeaviateService
from src.temporal.worker import _delete_expired_failed_chunks

WS = "test_ws_retention"
DAYS = 30


@pytest.fixture(autouse=True)
def clean_tables(db_service: DatabaseService):
    def wipe() -> None:
        with db_service.get_session() as session:
            for table in ("dead_letter_jobs", "workspace_stats_ledger", "ingestion_events"):
                session.execute(text(f"DELETE FROM {table} WHERE workspace_id = :w"), {"w": WS})

    wipe()
    yield
    wipe()


class Store:
    """Drives the same database calls a workflow run makes."""

    def __init__(self, db: DatabaseService) -> None:
        self.db = db

    async def start(self, doc: str) -> str:
        run = f"run-{uuid.uuid4().hex}"
        await self.db.create_pending_document(
            document_id=doc,
            workspace_id=WS,
            user_id="test_user",
            filename="a.txt",
            original_filename="a.txt",
            content_type="text/plain",
            size_bytes=10,
            storage_backend="local",
            storage_path=f"{WS}/a.txt",
            workflow_run_id=run,
            workflow_start_time=datetime.now(UTC),
        )
        await self._status(doc, DocumentStatus.PROCESSING, run)
        return run

    async def write_chunks(self, doc: str, run: str | None, **kwargs) -> None:
        await self.db.store_processed_document(
            message=DocumentUploadMessage(
                event_type="document.uploaded",
                document_id=doc,
                workspace_id=WS,
                user_id="test_user",
                filename="a.txt",
                original_filename="a.txt",
                content_type="text/plain",
                size_bytes=10,
                storage_backend="local",
                storage_path=f"{WS}/a.txt",
                timestamp="2026-01-01T00:00:00Z",
            ),
            chunks=[DocumentChunk(document_id=doc, content=f"c{i}", chunk_index=i) for i in (0, 1)],
            text_length=4,
            processing_time_ms=1,
            workflow_run_id=run,
            **kwargs,
        )

    async def _status(self, doc: str, status: DocumentStatus, run: str) -> None:
        await self.db.update_document_status(doc, status, workflow_run_id=run)

    async def fail(self, doc: str, run: str) -> None:
        await self._status(doc, DocumentStatus.FAILED, run)

    async def succeed(self, doc: str, run: str) -> None:
        await self.db.record_ingestion_event(run, doc, WS, "stored_weaviate", "succeeded")
        await self.db.update_workspace_stats(WS, 1, 2, 10, workflow_run_id=run)

    async def failed_document(self, age_days: int = DAYS + 1) -> str:
        """A document whose only run stored its chunks and then failed on the vectors."""
        doc = f"test_{uuid.uuid4().hex}"
        run = await self.start(doc)
        await self.write_chunks(doc, run)
        await self.fail(doc, run)
        self.age(doc, age_days)
        return doc

    def age(self, doc: str, days: int = DAYS + 1) -> None:
        with self.db.get_session() as session:
            # A trigger sets updated_at to now on every update; switch it off here.
            session.execute(text("SET LOCAL session_replication_role = replica"))
            session.execute(
                text(
                    "UPDATE processed_documents SET updated_at = NOW() - make_interval(days => :n) "
                    "WHERE document_id = :d"
                ),
                {"n": days, "d": doc},
            )

    def sql(self, statement: str, **params) -> None:
        with self.db.get_session() as session:
            session.execute(text(statement), params)

    async def chunks(self, doc: str) -> int:
        return len(await self.db.get_document_chunks(doc))


@pytest.fixture()
def store(db_service: DatabaseService) -> Store:
    return Store(db_service)


class Sweep:
    """Runs one retention pass; only Temporal and Weaviate are faked."""

    def __init__(self, db: DatabaseService) -> None:
        self.db = db
        self.weaviate = MagicMock()
        self.weaviate.count_document_chunks = MagicMock(return_value=0)
        self.describe = AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus.FAILED)
        )

    async def __call__(self, days: int = DAYS) -> None:
        client = MagicMock()
        client.get_workflow_handle.return_value.describe = self.describe
        with (
            patch("src.temporal.shared_services.get_db_service", return_value=self.db),
            patch("src.temporal.shared_services.get_weaviate_service", return_value=self.weaviate),
        ):
            await _delete_expired_failed_chunks(
                SimpleNamespace(failed_chunk_retention_days=days), client
            )


@pytest.fixture()
def sweep(db_service: DatabaseService) -> Sweep:
    return Sweep(db_service)


def test_setting_is_off_by_default(monkeypatch):
    monkeypatch.delenv("FAILED_CHUNK_RETENTION_DAYS", raising=False)
    base = {"DATABASE_URL": "postgresql://x", "WEAVIATE_URL": "http://x", "_env_file": None}
    assert Settings(**base).failed_chunk_retention_days == 0
    assert Settings(**base, FAILED_CHUNK_RETENTION_DAYS=30).failed_chunk_retention_days == 30


class TestDeletes:
    async def test_only_failed_runs_older_than_the_limit(self, store, sweep, db_service):
        old, recent = await store.failed_document(), await store.failed_document(DAYS - 1)
        good = f"test_{uuid.uuid4().hex}"
        run = await store.start(good)
        await store.write_chunks(good, run)
        await store.succeed(good, run)
        store.age(good)

        await sweep()

        assert await store.chunks(old) == 0
        assert await store.chunks(recent) == 2
        assert await store.chunks(good) == 2
        # The document itself stays, and its count is true again.
        row = await db_service.get_document_status(old)
        assert (row["status"], row["chunk_count"]) == ("failed", 0)

    async def test_chunks_of_an_earlier_failed_run(self, store, sweep):
        """The retry failed before it stored anything: both runs failed."""
        doc = await store.failed_document()
        await store.fail(doc, await store.start(doc))
        store.age(doc)

        await sweep()

        assert await store.chunks(doc) == 0

    async def test_chunks_that_a_retry_of_the_same_run_wrote_again(self, store, sweep):
        doc = f"test_{uuid.uuid4().hex}"
        run = await store.start(doc)
        await store.write_chunks(doc, run)
        await store.write_chunks(doc, run)
        await store.fail(doc, run)
        store.age(doc)

        await sweep()

        assert await store.chunks(doc) == 0

    async def test_run_that_temporal_no_longer_knows(self, store, sweep):
        doc = await store.failed_document()
        sweep.describe.side_effect = RPCError("not found", RPCStatusCode.NOT_FOUND, b"")

        await sweep()

        assert await store.chunks(doc) == 0


class TestKeeps:
    async def test_everything_when_the_setting_is_off(self, store, sweep):
        doc = await store.failed_document(age_days=4000)
        await sweep(days=0)
        assert await store.chunks(doc) == 2

    @pytest.mark.parametrize("refresh_replaced_the_chunks", [False, True])
    async def test_document_that_was_indexed_before_a_failed_refresh(
        self, store, sweep, refresh_replaced_the_chunks
    ):
        doc = f"test_{uuid.uuid4().hex}"
        good = await store.start(doc)
        await store.write_chunks(doc, good)
        await store.succeed(doc, good)
        refresh = await store.start(doc)
        if refresh_replaced_the_chunks:
            await store.write_chunks(doc, refresh)
        await store.fail(doc, refresh)
        store.age(doc)

        await sweep()

        assert await store.chunks(doc) == 2

    async def test_good_version_when_its_success_event_was_lost(self, store, sweep):
        """Lineage events are best-effort; the stats ledger alone must be enough."""
        doc = f"test_{uuid.uuid4().hex}"
        good = await store.start(doc)
        await store.write_chunks(doc, good)
        await store.db.update_workspace_stats(WS, 1, 2, 10, workflow_run_id=good)
        await store.fail(doc, await store.start(doc))
        store.age(doc)

        await sweep()

        assert await store.chunks(doc) == 2

    async def test_run_that_stored_vectors_but_failed_afterwards(self, store, sweep):
        doc = f"test_{uuid.uuid4().hex}"
        run = await store.start(doc)
        await store.write_chunks(doc, run)
        await store.db.record_ingestion_event(run, doc, WS, "stored_weaviate", "succeeded")
        await store.fail(doc, run)
        store.age(doc)

        await sweep()

        assert await store.chunks(doc) == 2

    async def test_replaced_version_whose_success_left_no_trace(self, store, sweep):
        """Neither the lineage event nor the ledger row of the good run was written."""
        doc = f"test_{uuid.uuid4().hex}"
        await store.write_chunks(doc, await store.start(doc))
        refresh = await store.start(doc)
        await store.write_chunks(doc, refresh)
        await store.write_chunks(doc, refresh)  # an activity retry must not hide it
        await store.fail(doc, refresh)
        store.age(doc)

        await sweep()

        assert await store.chunks(doc) == 2

    async def test_chunks_without_a_recorded_run(self, store, sweep):
        old = await store.failed_document()
        store.sql("UPDATE document_chunks SET workflow_run_id = NULL WHERE document_id = :d", d=old)
        mixed = await store.failed_document()  # one chunk added by hand
        store.sql(
            "UPDATE document_chunks SET workflow_run_id = NULL "
            "WHERE document_id = :d AND chunk_index = 1",
            d=mixed,
        )

        await sweep()

        assert await store.chunks(old) == 2
        assert await store.chunks(mixed) == 2

    async def test_document_of_an_open_run(self, store, sweep):
        doc = await store.failed_document()
        sweep.describe.return_value = SimpleNamespace(status=WorkflowExecutionStatus.RUNNING)
        await sweep()
        assert await store.chunks(doc) == 2

        # A new run marks the document 'processing'; PostgreSQL alone must be enough.
        sweep.describe.return_value = SimpleNamespace(status=WorkflowExecutionStatus.FAILED)
        await store.start(doc)
        store.age(doc)
        await sweep()
        assert await store.chunks(doc) == 2

    async def test_document_that_still_has_vectors(self, store, sweep):
        """A partial write or a manual reindex: search can still return it."""
        doc = await store.failed_document()
        sweep.weaviate.count_document_chunks.return_value = 1
        await sweep()
        assert await store.chunks(doc) == 2

    async def test_when_temporal_or_weaviate_cannot_answer(self, store, sweep):
        doc = await store.failed_document()
        sweep.weaviate.count_document_chunks.side_effect = RuntimeError("weaviate down")
        await sweep()
        assert await store.chunks(doc) == 2

        sweep.weaviate.count_document_chunks.side_effect = None
        sweep.describe.side_effect = RPCError("down", RPCStatusCode.UNAVAILABLE, b"")
        await sweep()
        assert await store.chunks(doc) == 2

    async def test_edited_chunk(self, store, sweep, db_service):
        from src.temporal.activities.chunk_edit import update_chunk_postgresql
        from src.temporal.models import ChunkEditInput

        doc = await store.failed_document()
        with patch("src.temporal.shared_services.get_db_service", return_value=db_service):
            await update_chunk_postgresql(
                ChunkEditInput(
                    document_id=doc,
                    chunk_index=0,
                    content="edited",
                    workspace_id=WS,
                    user_id="test_user",
                )
            )
        store.age(doc)

        await sweep()

        assert await store.chunks(doc) == 2

    async def test_document_with_a_waiting_dead_letter_job(self, store, sweep, db_service):
        doc = await store.failed_document()
        job = await db_service.add_dead_letter_job(
            document_id=doc,
            workspace_id=WS,
            user_id="test_user",
            workflow_run_id="run-1",
            original_message={},
            error_message="boom",
            error_type="storage_failed",
        )
        await sweep()
        assert await store.chunks(doc) == 2

        await db_service.update_dead_letter_status(job, "abandoned")
        await sweep()
        assert await store.chunks(doc) == 0

    async def test_conversation(self, store, sweep):
        doc = f"test_{uuid.uuid4().hex}"
        run = await store.start(doc)
        await store.write_chunks(doc, run, append=True, document_type="conversation")
        await store.fail(doc, run)
        store.age(doc)

        await sweep()

        assert await store.chunks(doc) == 2

    async def test_reindex_that_starts_after_the_document_was_listed(
        self, store, sweep, db_service, monkeypatch
    ):
        """The reindex reads the chunks first and writes the vectors much later."""
        monkeypatch.setattr(
            "src.services.reindex_from_postgres.embed_texts_with_progress", AsyncMock()
        )
        doc = await store.failed_document()
        weaviate = AsyncMock()
        weaviate.delete_document_chunks_graceful.return_value = (True, 0)
        weaviate.store_chunks_with_tenant.return_value = 2

        async def reindex_starts_now():
            await reindex_document_from_postgres(
                database=db_service, weaviate=weaviate, document_id=doc
            )
            return SimpleNamespace(status=WorkflowExecutionStatus.FAILED)

        sweep.describe.side_effect = reindex_starts_now
        await sweep()

        weaviate.store_chunks_with_tenant.assert_awaited_once()
        assert await store.chunks(doc) == 2

    async def test_chunk_locked_by_another_write(self, store, sweep, db_service):
        doc = await store.failed_document()
        with db_service.get_session() as session:
            session.execute(
                text("SELECT id FROM document_chunks WHERE document_id = :d FOR UPDATE"),
                {"d": doc},
            )
            await sweep()  # must neither wait nor delete
        assert await store.chunks(doc) == 2


class TestVectorCount:
    """The count decides about a delete, so it must never read too low."""

    def _service(self, found: dict[str, list[str] | Exception]):
        service = WeaviateService(MagicMock())
        service.client = MagicMock()
        collection = service.client.collections.get.return_value
        collection.tenants.get.return_value = dict.fromkeys(found)

        def tenant(name: str) -> MagicMock:
            value, scoped = found[name], MagicMock()
            scoped.query.fetch_objects.side_effect = (
                value
                if isinstance(value, Exception)
                else [
                    SimpleNamespace(
                        objects=[
                            SimpleNamespace(uuid=i, properties={"document_id": d})
                            for i, d in enumerate(value)
                        ]
                    )
                ]
            )
            return scoped

        collection.with_tenant.side_effect = tenant
        return service

    def test_vectors_in_a_previous_owners_tenant_are_counted(self):
        service = self._service({"User_current": [], "User_previous": ["d", "d", "d"]})
        assert service.count_document_chunks(workspace_id=WS, document_id="d") == 3

    def test_vectors_of_a_document_with_a_similar_id_are_not_counted(self):
        """Older collections match ids word by word (#223)."""
        service = self._service({"User_current": ["d-2", "d-2"]})
        assert service.count_document_chunks(workspace_id=WS, document_id="d") == 0

    def test_a_tenant_that_cannot_be_counted_is_an_error(self):
        service = self._service(
            {"User_current": [], "User_previous": RuntimeError("tenant offloaded")}
        )
        with pytest.raises(RuntimeError):
            service.count_document_chunks(workspace_id=WS, document_id="d")


def test_migration_upgrades_a_database_with_existing_chunks(
    test_settings, db_service, monkeypatch, tmp_path: Path
):
    """Old chunks survive the upgrade with an unknown run, and a re-run is a no-op."""
    name = f"test_upgrade_{uuid.uuid4().hex[:12]}"
    url = make_url(test_settings.database_url)
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    settings = SimpleNamespace(
        database_url=url.set(database=name).render_as_string(hide_password=False)
    )
    engine = create_engine(settings.database_url)
    try:
        source = Path(__file__).parents[1] / "scripts" / "migrations"
        for path in source.glob("*.sql"):
            if path.name < "027":
                shutil.copy(path, tmp_path)
        monkeypatch.setenv("MIGRATIONS_DIR", str(tmp_path))
        run_migrations(settings)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO processed_documents (document_id, workspace_id, user_id, "
                    "filename, original_filename, content_type, size_bytes, storage_backend, "
                    "storage_path, status) "
                    "VALUES ('d', 'w', 'u', 'f', 'f', 'text/plain', 1, 'local', 'p', 'failed')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO document_chunks (processed_document_id, document_id, "
                    "workspace_id, chunk_index, content) "
                    "SELECT id, 'd', 'w', 0, 'old text' FROM processed_documents"
                )
            )

        monkeypatch.setenv("MIGRATIONS_DIR", str(source))
        run_migrations(settings)
        run_migrations(settings)

        with engine.connect() as conn:
            rows = conn.execute(text("SELECT content, workflow_run_id FROM document_chunks")).all()
        assert [tuple(r) for r in rows] == [("old text", None)]
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()
