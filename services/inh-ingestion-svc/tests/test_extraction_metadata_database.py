"""Extraction metadata reaches processed_documents.metadata (#191).

Runs the real extract and store activities against a live PostgreSQL
(``db_service``); only object storage and the staging table are faked.
"""

from __future__ import annotations

import uuid
from email.message import EmailMessage
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text

from src.services.database import DatabaseService
from src.temporal.activities.extract import _extract_text_inner
from src.temporal.activities.store import store_in_postgresql
from src.temporal.models import ExtractTextInput, StoreDocumentInput


@pytest.fixture
def doc_id() -> str:
    """A fresh id per test, so rows left by an earlier run cannot matter."""
    return f"test_{uuid.uuid4()}"


def _eml(*names: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["Subject"] = "Files"
    msg.set_content("See attached.")
    for name in names:
        msg.add_attachment(b"x", maintype="application", subtype="octet-stream", filename=name)
    return bytes(msg)


async def _ingest(
    db: DatabaseService, doc_id: str, content: bytes, content_type: str = "message/rfc822"
):
    storage, staging = MagicMock(), MagicMock()
    storage.read_file.return_value = content
    staging.read_chunks.return_value = []
    with (
        patch("src.temporal.shared_services.get_storage_service", return_value=storage),
        patch("src.temporal.shared_services.get_staging_service", return_value=staging),
        patch("src.temporal.shared_services.get_db_service", return_value=db),
    ):
        extracted = await _extract_text_inner(
            ExtractTextInput(
                workflow_run_id="run-1",
                storage_backend="local",
                storage_path="f",
                content_type=content_type,
                original_filename="f",
            )
        )
        stored = await store_in_postgresql(
            StoreDocumentInput(
                workflow_run_id="run-1",
                document_id=doc_id,
                workspace_id="test_ws_extraction_metadata",
                user_id="test_user",
                filename="f",
                original_filename="f",
                content_type=content_type,
                size_bytes=len(content),
                storage_backend="local",
                storage_path="f",
                text_length=extracted.text_length,
                processing_time_ms=1,
                metadata=extracted.metadata,
            )
        )
    assert stored.success, stored.error


def _stored_metadata(db: DatabaseService, doc_id: str):
    with db.get_session() as session:
        return session.execute(
            text("SELECT metadata FROM processed_documents WHERE document_id = :d"), {"d": doc_id}
        ).scalar_one()


def _set_metadata(db: DatabaseService, doc_id: str, value: str | None) -> None:
    with db.get_session() as session:
        session.execute(
            text(
                "UPDATE processed_documents SET metadata = CAST(:m AS JSONB) WHERE document_id = :d"
            ),
            {"m": value, "d": doc_id},
        )
        session.commit()


async def test_attachment_names_are_stored_and_replaced_on_reingest(
    db_service: DatabaseService, doc_id: str
):
    await _ingest(db_service, doc_id, _eml("a.pdf", "b\x01.pdf"))
    assert _stored_metadata(db_service, doc_id) == {
        "attachments": {"count": 2, "names": ["a.pdf", "b.pdf"]}
    }
    await _ingest(db_service, doc_id, _eml())
    assert _stored_metadata(db_service, doc_id) == {"attachments": {"count": 0, "names": []}}


async def test_keys_written_by_others_survive(db_service: DatabaseService, doc_id: str):
    await _ingest(db_service, doc_id, _eml("a.pdf"))
    _set_metadata(db_service, doc_id, '{"owner": "legal", "attachments": {"count": 9}}')
    await _ingest(db_service, doc_id, _eml("b.pdf"))
    assert _stored_metadata(db_service, doc_id) == {
        "owner": "legal",
        "attachments": {"count": 1, "names": ["b.pdf"]},
    }


# The public API writes SQL NULL on every upload; JSON null is a value, not NULL.
@pytest.mark.parametrize("stored", [None, "null"])
async def test_null_metadata_counts_as_empty(db_service: DatabaseService, doc_id: str, stored):
    await _ingest(db_service, doc_id, _eml("a.pdf"))
    _set_metadata(db_service, doc_id, stored)
    await _ingest(db_service, doc_id, _eml("b.pdf"))
    assert _stored_metadata(db_service, doc_id) == {"attachments": {"count": 1, "names": ["b.pdf"]}}


async def test_formats_without_metadata_leave_the_column_alone(
    db_service: DatabaseService, doc_id: str
):
    await _ingest(db_service, doc_id, b"hello", "text/plain")
    _set_metadata(db_service, doc_id, '{"owner": "legal"}')
    await _ingest(db_service, doc_id, b"hello again", "text/plain")
    assert _stored_metadata(db_service, doc_id) == {"owner": "legal"}
