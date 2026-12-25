"""Only one set of ASR/OCR workers per process: their limits are per process (#429, #446)."""

from unittest.mock import AsyncMock, MagicMock, patch

from src.temporal import worker as worker_mod


def test_second_set_of_media_workers_in_same_process_is_not_created():
    settings = MagicMock(temporal_task_queue="q", ocr_max_concurrency=3)
    worker_mod._release_media_workers_claim()
    try:
        with patch.object(worker_mod, "Worker") as w:
            first = worker_mod._create_media_workers(MagicMock(), settings)
            second = worker_mod._create_media_workers(MagicMock(), settings)
            assert len(first) == 2
            assert second == []
            assert {
                c.kwargs["task_queue"]: c.kwargs["max_concurrent_activities"]
                for c in w.call_args_list
            } == {"q-asr": 1, "q-ocr": 3}
            worker_mod._release_media_workers_claim()
            assert len(worker_mod._create_media_workers(MagicMock(), settings)) == 2
    finally:
        worker_mod._release_media_workers_claim()


def test_failed_media_worker_construction_does_not_strand_claim():
    settings = MagicMock(temporal_task_queue="q")
    worker_mod._release_media_workers_claim()
    try:
        with patch.object(worker_mod, "Worker", side_effect=RuntimeError("boom")):
            try:
                worker_mod._create_media_workers(MagicMock(), settings)
            except RuntimeError:
                pass
        with patch.object(worker_mod, "Worker"):
            assert len(worker_mod._create_media_workers(MagicMock(), settings)) == 2
    finally:
        worker_mod._release_media_workers_claim()


async def test_manager_start_failure_after_media_workers_releases_claim():
    import pytest

    settings = MagicMock(temporal_task_queue="q", temporal_audit_task_queue="aq")
    worker_mod._release_media_workers_claim()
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
        assert worker_mod._media_workers_claimed is False
    finally:
        worker_mod._release_media_workers_claim()
