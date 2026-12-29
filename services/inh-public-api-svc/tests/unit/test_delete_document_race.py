"""Concurrent deletes pick a single winner (#406).

Two callers both passing the existence check used to both decrement the
workspace counters and both publish ``document.deleted``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.database import DatabaseService

pytestmark = pytest.mark.asyncio


def _db_with_session(session):
    class _Ctx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *args):
            return False

    db = DatabaseService.__new__(DatabaseService)
    db.session = MagicMock(return_value=_Ctx())
    return db


def _row():
    row = MagicMock()
    row.chunk_count = 3
    row.size_bytes = 30
    return row


async def test_lookup_locks_the_row_so_a_concurrent_delete_waits():
    session = AsyncMock()
    result = MagicMock()
    result.fetchone = MagicMock(return_value=None)
    session.execute = AsyncMock(return_value=result)

    await _db_with_session(session).delete_document("doc-1", "ws-1")

    select_sql = str(session.execute.await_args_list[0].args[0])
    assert "FOR UPDATE" in select_sql


async def test_lost_race_rowcount_zero_rolls_back_without_decrement():
    session = AsyncMock()
    select = MagicMock()
    select.fetchone = MagicMock(return_value=_row())
    chunks = MagicMock()
    doc_delete = MagicMock()
    doc_delete.rowcount = 0
    session.execute = AsyncMock(side_effect=[select, chunks, doc_delete])

    assert await _db_with_session(session).delete_document("doc-1", "ws-1") is None

    assert session.execute.await_count == 3  # no workspace_metadata UPDATE
    session.rollback.assert_awaited()
    session.commit.assert_not_awaited()


async def test_two_sequential_deletes_only_first_returns_result():
    session = AsyncMock()
    select_hit = MagicMock()
    select_hit.fetchone = MagicMock(return_value=_row())
    chunks = MagicMock()
    doc_delete = MagicMock()
    doc_delete.rowcount = 1
    stats = MagicMock()
    select_miss = MagicMock()
    select_miss.fetchone = MagicMock(return_value=None)
    session.execute = AsyncMock(side_effect=[select_hit, chunks, doc_delete, stats, select_miss])
    db = _db_with_session(session)

    first = await db.delete_document("doc-1", "ws-1")
    second = await db.delete_document("doc-1", "ws-1")

    assert first == {"document_id": "doc-1", "chunk_count": 3, "size_bytes": 30}
    assert second is None
    assert session.commit.await_count == 1
