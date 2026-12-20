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


def test_format_transcript_stops_between_segments_when_cancelled():
    seen = []

    class Seg:
        def __init__(self, i):
            self.start = self.end = float(i)
            self.text = f"s{i}"

    flag = threading.Event()

    def gen():
        for i in range(10):
            seen.append(i)
            yield Seg(i)

    def on_segment(_end):
        if len(seen) == 2:
            flag.set()

    extract_module._format_asr_transcript(gen(), on_segment=on_segment, should_stop=flag.is_set)
    assert seen == [0, 1, 2]


async def test_cancel_sets_flag_seen_by_running_extractor(monkeypatch):
    executor = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(extract_module, "_asr_executor", executor)
    started = threading.Event()
    stopped = threading.Event()

    def extractor(content, filename):
        progress = extract_module._asr_progress_var.get()
        started.set()
        if progress.cancel_event.wait(5):
            stopped.set()
        return ""

    task = asyncio.create_task(extract_module._run_asr_with_heartbeat(extractor, b"x", "a.mp3"))
    await asyncio.get_running_loop().run_in_executor(None, started.wait, 5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    executor.shutdown(wait=True)
    assert stopped.is_set()
