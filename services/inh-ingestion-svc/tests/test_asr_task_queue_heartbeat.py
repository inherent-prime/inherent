"""Audio transcription heartbeats and runs on its own task queue (#429).

- ``extract_text`` heartbeats while an audio file waits for, and runs on, the
  ASR thread, with per-segment progress in the heartbeat details.
- The workflow schedules audio ``extract_text`` on ``<task_queue>-asr`` with a
  ``heartbeat_timeout``, so queued audio waits on the Temporal server instead
  of holding the main worker's activity slots and its own StartToClose clock.
  Histories recorded before this change (``workflow.patched`` False) keep the
  old options so they replay deterministically.
- The worker runs a second Temporal worker polling that queue, one
  transcription at a time.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.temporal.activities import extract as extract_module
from src.temporal.models import ExtractTextInput
from src.temporal.task_queues import ASR_WORKER_MAX_CONCURRENT_ACTIVITIES, asr_task_queue
from tests.test_workflow_completion import (
    HAPPY_OUTPUTS,
    FakeWorkflowModule,
    make_workflow_input,
)


@pytest.fixture(autouse=True)
async def cleanup_test_data():
    """Override the conftest fixture that needs a real database."""
    yield


# ---------------------------------------------------------------------------
# Activity: heartbeat while queued and transcribing
# ---------------------------------------------------------------------------


def _input(filename: str, content_type: str) -> ExtractTextInput:
    return ExtractTextInput(
        workflow_run_id="wf",
        storage_backend="local",
        storage_path=filename,
        content_type=content_type,
        original_filename=filename,
    )


@pytest.fixture
def stub_services():
    with (
        patch("src.temporal.shared_services.get_storage_service", return_value=MagicMock()) as s,
        patch("src.temporal.shared_services.get_staging_service"),
    ):
        s.return_value.read_file.return_value = b"audio-bytes"
        yield


@pytest.fixture
def heartbeats(monkeypatch):
    """Capture heartbeats instead of calling temporalio (no activity context)."""
    sent: list[dict] = []
    monkeypatch.setattr(extract_module, "_heartbeat", lambda details: sent.append(details))
    monkeypatch.setattr(extract_module, "_ASR_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    return sent


async def test_audio_extract_heartbeats_with_segment_progress(
    monkeypatch, stub_services, heartbeats
):
    release = threading.Event()

    def fake_asr(_content, _filename):
        # The real extractor reports each Whisper segment this way.
        progress = extract_module._asr_progress_var.get()
        progress.start_transcribing()
        progress.record_segment(12.5)
        progress.record_segment(30.0)
        assert release.wait(timeout=5)
        return "transcript"

    monkeypatch.setitem(extract_module.EXTRACTORS, "audio_asr", fake_asr)
    task = asyncio.create_task(extract_module._extract_text_inner(_input("a.mp3", "audio/mpeg")))
    for _ in range(200):
        if any(h["segments"] == 2 for h in heartbeats):
            break
        await asyncio.sleep(0.01)
    release.set()
    assert (await task).text_length == len("transcript")

    # First heartbeat goes out before the ASR thread picks the file up.
    assert heartbeats[0]["phase"] == "queued"
    assert {"phase": "transcribing", "segments": 2, "audio_seconds": 30.0} in heartbeats


async def test_audio_extract_heartbeats_while_waiting_for_asr_thread(
    monkeypatch, stub_services, heartbeats
):
    """A file queued behind another transcription still heartbeats (#429)."""
    first_running = threading.Event()
    release = threading.Event()

    def fake_asr(_content, filename):
        first_running.set()
        assert release.wait(timeout=5)
        return "transcript"

    monkeypatch.setitem(extract_module.EXTRACTORS, "audio_asr", fake_asr)
    first = asyncio.create_task(extract_module._extract_text_inner(_input("a.mp3", "audio/mpeg")))
    while not first_running.is_set():
        await asyncio.sleep(0.01)
    heartbeats.clear()
    second = asyncio.create_task(extract_module._extract_text_inner(_input("b.mp3", "audio/mpeg")))
    await asyncio.sleep(0.1)
    queued = [h for h in heartbeats if h["phase"] == "queued"]
    release.set()
    await asyncio.gather(first, second)
    assert len(queued) >= 2


async def test_non_audio_extract_does_not_heartbeat(monkeypatch, stub_services, heartbeats):
    monkeypatch.setitem(extract_module.EXTRACTORS, "text_passthrough", lambda _c, _f: "text")
    await extract_module._extract_text_inner(_input("a.txt", "text/plain"))
    assert heartbeats == []


def test_heartbeat_outside_activity_is_a_no_op():
    """Direct calls (tests, scripts) have no activity context; must not raise."""
    extract_module._heartbeat({"phase": "queued"})


def test_format_asr_transcript_reports_each_segment():
    segments = [
        SimpleNamespace(text="one", start=0.0, end=4.0),
        SimpleNamespace(text="two", start=4.0, end=9.5),
    ]
    ends: list[float] = []
    text = extract_module._format_asr_transcript(segments, on_segment=ends.append)
    assert text == "[t=00:00] one two"
    assert ends == [4.0, 9.5]


# ---------------------------------------------------------------------------
# Workflow: dedicated ASR task queue + heartbeat_timeout
# ---------------------------------------------------------------------------


class _FakeWorkflow(FakeWorkflowModule):
    """Adds the two workflow APIs the audio branch uses."""

    def __init__(self, outputs: dict, *, patched: bool = True):
        super().__init__(outputs)
        self._patched = patched
        self.patch_ids: list[str] = []

    def info(self):
        return SimpleNamespace(
            run_id="run-1", start_time=datetime.now(UTC), task_queue="document-ingestion"
        )

    def patched(self, patch_id: str) -> bool:
        self.patch_ids.append(patch_id)
        return self._patched


async def _run_workflow(content_type: str, *, patched: bool = True) -> _FakeWorkflow:
    from src.temporal.workflows import document_ingestion

    fake = _FakeWorkflow(dict(HAPPY_OUTPUTS), patched=patched)
    wf = document_ingestion.DocumentIngestionWorkflow()
    with patch.object(document_ingestion, "workflow", fake):
        result = await wf.run(make_workflow_input(content_type=content_type))
    assert result.success is True
    return fake


async def test_audio_extract_runs_on_asr_queue_with_heartbeat_timeout():
    fake = await _run_workflow("audio/mpeg")
    kwargs = fake.kwargs_for("extract_text")[0]
    assert kwargs["task_queue"] == "document-ingestion-asr"
    assert kwargs["heartbeat_timeout"] == timedelta(minutes=2)
    assert kwargs["heartbeat_timeout"] < kwargs["start_to_close_timeout"]
    assert kwargs["start_to_close_timeout"] == timedelta(minutes=60)


async def test_audio_extract_replaying_old_history_keeps_old_options():
    """``workflow.patched`` is False when replaying a pre-#429 history."""
    fake = await _run_workflow("audio/mpeg", patched=False)
    kwargs = fake.kwargs_for("extract_text")[0]
    assert kwargs["task_queue"] is None  # None = the workflow's own queue
    assert kwargs["heartbeat_timeout"] is None


async def test_non_audio_extract_stays_on_main_queue():
    fake = await _run_workflow("application/pdf")
    kwargs = fake.kwargs_for("extract_text")[0]
    assert kwargs["task_queue"] is None  # None = the workflow's own queue
    assert kwargs["heartbeat_timeout"] is None
    # Non-audio never consults the patch marker, so old histories are untouched.
    assert fake.patch_ids == []


# ---------------------------------------------------------------------------
# Worker: second Temporal worker polling the ASR queue
# ---------------------------------------------------------------------------


def test_asr_task_queue_name():
    assert asr_task_queue("document-ingestion") == "document-ingestion-asr"
    assert ASR_WORKER_MAX_CONCURRENT_ACTIVITIES == 1


async def test_worker_manager_starts_asr_worker():
    from src.temporal.activities.extract import extract_text
    from src.temporal.worker import TemporalWorkerManager

    settings = MagicMock()
    settings.temporal_task_queue = "document-ingestion"
    settings.temporal_audit_task_queue = "audit"
    settings.temporal_max_concurrent_activities = 10
    settings.temporal_max_concurrent_workflow_tasks = 10

    worker_cls = MagicMock()
    instance = worker_cls.return_value
    instance.__aenter__ = AsyncMock(return_value=instance)
    instance.__aexit__ = AsyncMock(return_value=False)

    manager = TemporalWorkerManager(settings)
    with (
        patch("src.temporal.shared_services.initialize", new=MagicMock()),
        patch("src.temporal.shared_services.get_weaviate_service", new=MagicMock()),
        patch("src.temporal.shared_services.shutdown", new=MagicMock()),
        patch("src.temporal.worker._cleanup_stale_staging", new=AsyncMock()),
        patch("src.temporal.worker.create_temporal_client", new=AsyncMock()),
        patch("src.temporal.worker.create_audit_temporal_client", new=AsyncMock()),
        patch("src.temporal.worker.Worker", new=worker_cls),
    ):
        await manager.start()
        await asyncio.sleep(0)  # let _run_with_shutdown enter the workers
        await manager.stop()

    asr_calls = [
        c
        for c in worker_cls.call_args_list
        if c.kwargs.get("task_queue") == "document-ingestion-asr"
    ]
    assert len(asr_calls) == 1
    assert asr_calls[0].kwargs["activities"] == [extract_text]
    assert asr_calls[0].kwargs["max_concurrent_activities"] == 1
    # All four workers (ingestion, ASR, OCR, audit) are entered and drained.
    assert instance.__aenter__.await_count == 4


async def test_audio_storage_read_heartbeats_and_does_not_block_loop(
    monkeypatch, stub_services, heartbeats
):
    """A slow storage download heartbeats before ASR starts, off the event loop (#429)."""
    import time as _time

    from src.temporal import shared_services

    storage = shared_services.get_storage_service()
    asr_started = threading.Event()

    def slow_read(**_kwargs):
        _time.sleep(0.15)
        assert not asr_started.is_set()
        return b"audio-bytes"

    storage.read_file.side_effect = slow_read

    def fake_asr(_content, _filename):
        asr_started.set()
        return "transcript"

    monkeypatch.setitem(extract_module.EXTRACTORS, "audio_asr", fake_asr)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    t = asyncio.create_task(ticker())
    try:
        result = await extract_module._extract_text_inner(_input("a.mp3", "audio/mpeg"))
    finally:
        t.cancel()
    assert result.text_length == len("transcript")
    assert ticks >= 5  # loop stayed responsive during the blocking read
    # Several heartbeats went out during the read, before the ASR thread started.
    assert heartbeats[0]["phase"] == "queued"
    assert len(heartbeats) >= 4


async def test_non_audio_storage_read_sends_no_heartbeat(monkeypatch, stub_services, heartbeats):
    result = await extract_module._extract_text_inner(_input("a.txt", "text/plain"))
    assert result.text_length == len("audio-bytes")
    assert heartbeats == []
