"""Only one ASR worker per process (#429): the ASR executor is single-thread."""

from unittest.mock import AsyncMock, MagicMock, patch

from src.temporal import worker as worker_mod


def test_second_asr_worker_in_same_process_is_not_created():
    settings = MagicMock(temporal_task_queue="q")
    worker_mod._release_asr_worker_claim()
    try:
        with patch.object(worker_mod, "Worker") as w:
            first = worker_mod._create_asr_worker(MagicMock(), settings)
            second = worker_mod._create_asr_worker(MagicMock(), settings)
            assert first is w.return_value
            assert second is None
            assert w.call_count == 1
            worker_mod._release_asr_worker_claim()
            assert worker_mod._create_asr_worker(MagicMock(), settings) is not None
    finally:
        worker_mod._release_asr_worker_claim()


def test_failed_asr_worker_construction_does_not_strand_claim():
    settings = MagicMock(temporal_task_queue="q")
    worker_mod._release_asr_worker_claim()
    try:
        with patch.object(worker_mod, "Worker", side_effect=RuntimeError("boom")):
            try:
                worker_mod._create_asr_worker(MagicMock(), settings)
            except RuntimeError:
                pass
        with patch.object(worker_mod, "Worker") as w:
            assert worker_mod._create_asr_worker(MagicMock(), settings) is w.return_value
    finally:
        worker_mod._release_asr_worker_claim()


async def test_manager_start_failure_after_asr_worker_releases_claim():
    import pytest

    settings = MagicMock(temporal_task_queue="q", temporal_audit_task_queue="aq")
    worker_mod._release_asr_worker_claim()
    mgr = worker_mod.TemporalWorkerManager(settings)
    calls = {"n": 0}

    def fake_worker(*a, **k):
        calls["n"] += 1
        if k.get("task_queue") == "aq":
            raise RuntimeError("audit boom")
        return MagicMock()

    try:
        with (
            patch.object(worker_mod, "Worker", side_effect=fake_worker),
            patch.object(worker_mod, "_cleanup_stale_staging", new=AsyncMock()),
            patch.object(worker_mod, "_periodic_staging_cleanup", new=AsyncMock()),
            patch.object(worker_mod, "create_temporal_client", new=AsyncMock()),
            patch.object(worker_mod, "create_audit_temporal_client", new=AsyncMock()),
            patch("src.temporal.shared_services.set_temporal_client"),
        ):
            with pytest.raises(RuntimeError):
                await mgr.start()
        assert worker_mod._asr_worker_claimed is False
    finally:
        worker_mod._release_asr_worker_claim()
