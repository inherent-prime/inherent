"""Only one ASR worker per process (#429): the ASR executor is single-thread."""

from unittest.mock import MagicMock, patch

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
