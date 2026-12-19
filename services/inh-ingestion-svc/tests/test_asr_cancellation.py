"""Cancelling the ASR activity must drop queued executor work (#429)."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

from src.temporal.activities import extract as extract_module


async def test_cancel_removes_queued_transcription(monkeypatch):
    executor = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(extract_module, "_asr_executor", executor)
    release = threading.Event()
    executor.submit(release.wait)  # occupy the single ASR thread
    extractor = MagicMock(return_value="text")

    task = asyncio.create_task(extract_module._run_asr_with_heartbeat(extractor, b"x", "a.mp3"))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    release.set()
    executor.shutdown(wait=True)
    extractor.assert_not_called()
