"""The staging sweep keeps rows of runs that are still open (#370, real PostgreSQL)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from temporalio.client import WorkflowExecutionStatus

from src.services.staging import StagingService
from src.temporal.worker import _cleanup_stale_staging

HOUR = 60
DAY = 24 * HOUR


class _FakeTemporal:
    """Answers list_workflows by run id, like Temporal's visibility API."""

    def __init__(self, statuses: dict[str, WorkflowExecutionStatus]) -> None:
        self._statuses = statuses

    async def list_workflows(self, query: str):
        for run_id, status in self._statuses.items():
            if query == f'RunId = "{run_id}"':
                yield SimpleNamespace(status=status)


class _UnreachableTemporal:
    async def list_workflows(self, query: str):
        raise RuntimeError("temporal unavailable")
        yield  # makes this an async generator


@pytest.fixture()
def staging(test_settings, db_service):
    service = StagingService(test_settings)
    service.connect()
    yield service
    with db_service.get_session() as session:
        session.execute(text("DELETE FROM ingestion_staging WHERE workflow_run_id LIKE 'test_%'"))
    service.disconnect()


@pytest.fixture()
def add_run(staging, db_service):
    def add(age_minutes: int) -> str:
        run_id = f"test_{uuid.uuid4().hex}"
        staging.write_chunks(run_id, [{"content": "a"}])
        with db_service.get_session() as session:
            session.execute(
                text(
                    "UPDATE ingestion_staging SET created_at = NOW() - make_interval(mins => :m) "
                    "WHERE workflow_run_id = :r"
                ),
                {"m": age_minutes, "r": run_id},
            )
        return run_id

    return add


def _exists(staging: StagingService, run_id: str) -> bool:
    try:
        staging.read_chunks(run_id)
    except RuntimeError:
        return False
    return True


async def test_open_run_keeps_its_rows_whatever_their_age(staging, add_run, test_settings):
    long_store, long_queue_wait = add_run(2 * HOUR), add_run(30 * DAY)
    client = _FakeTemporal(
        dict.fromkeys((long_store, long_queue_wait), WorkflowExecutionStatus.RUNNING)
    )

    await _cleanup_stale_staging(test_settings, client)

    assert _exists(staging, long_store)
    assert _exists(staging, long_queue_wait)


async def test_rows_of_ended_runs_are_deleted(staging, add_run, test_settings):
    """A terminated run never runs its own cleanup (#110)."""
    terminated, failed = add_run(2 * HOUR), add_run(2 * HOUR)
    client = _FakeTemporal(
        {
            terminated: WorkflowExecutionStatus.TERMINATED,
            failed: WorkflowExecutionStatus.FAILED,
        }
    )

    await _cleanup_stale_staging(test_settings, client)

    assert not _exists(staging, terminated)
    assert not _exists(staging, failed)


async def test_run_unknown_to_temporal_is_deleted_only_after_a_week(
    staging, add_run, test_settings
):
    recent, old = add_run(6 * DAY), add_run(8 * DAY)

    await _cleanup_stale_staging(test_settings, _FakeTemporal({}))

    assert _exists(staging, recent)
    assert not _exists(staging, old)


async def test_nothing_is_deleted_when_temporal_is_unreachable(staging, add_run, test_settings):
    run_id = add_run(30 * DAY)

    await _cleanup_stale_staging(test_settings, _UnreachableTemporal())

    assert _exists(staging, run_id)
