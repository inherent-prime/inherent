"""Extraction runs off the event loop; transcriptions run one at a time (#128)."""

import asyncio
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from src.temporal.activities import extract as extract_module
from src.temporal.models import ExtractTextInput


@pytest.fixture(autouse=True)
async def cleanup_test_data():
    """Override the conftest fixture that needs a real database."""
    yield


def _input(filename: str, content_type: str) -> ExtractTextInput:
    return ExtractTextInput(
        workflow_run_id="wf",
        storage_backend="local",
        storage_path=filename,
        content_type=content_type,
        original_filename=filename,
    )


@pytest.fixture(autouse=True)
def _stub_services():
    with (
        patch("src.temporal.shared_services.get_storage_service", return_value=MagicMock()) as s,
        patch("src.temporal.shared_services.get_staging_service"),
    ):
        s.return_value.read_file.return_value = b"hello"
        yield


@pytest.mark.parametrize(
    "key,filename,content_type",
    [("text_passthrough", "a.txt", "text/plain"), ("audio_asr", "a.mp3", "audio/mpeg")],
)
async def test_event_loop_stays_responsive(monkeypatch, key, filename, content_type):
    release = threading.Event()

    def blocking(_content, _filename):
        # Only the event loop sets `release`; if it is blocked this times out.
        assert release.wait(timeout=5), "event loop was blocked by extraction"
        return "text"

    monkeypatch.setitem(extract_module.EXTRACTORS, key, blocking)
    task = asyncio.create_task(extract_module._extract_text_inner(_input(filename, content_type)))
    await asyncio.sleep(0.05)
    release.set()
    assert (await task).text_length == 4


async def test_transcriptions_run_one_at_a_time(monkeypatch):
    running, peak = 0, 0

    def fake(_content, _filename):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        time.sleep(0.05)
        running -= 1
        return "text"

    monkeypatch.setitem(extract_module.EXTRACTORS, "audio_asr", fake)
    await asyncio.gather(
        *(extract_module._extract_text_inner(_input("a.mp3", "audio/mpeg")) for _ in range(3))
    )
    assert peak == 1
