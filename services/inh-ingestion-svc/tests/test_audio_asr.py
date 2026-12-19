"""Tests for audio ASR extraction (#128 Sprint 2–3).

Mirrors ``test_image_ocr.py``: ASR is mocked so these run WITHOUT the
optional ``asr`` extra (``faster-whisper``) installed.

- ASR available  -> mocked segments become prose + ``[t=MM:SS]`` markers
- ASR not installed (``ImportError``) or empty output -> placeholder string
- ASR installed but failing (#428) -> model-load failure raises a retryable
  ``ApplicationError``; a transcription/decode error raises a non-retryable
  one, so the document is marked ``failed`` instead of ``processed``
- Duration over ``ASR_MAX_DURATION_SECONDS`` -> non-retryable ApplicationError
- ``MemoryError`` propagates (not reclassified as a soft placeholder)
"""

from __future__ import annotations

import builtins
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from temporalio.exceptions import ApplicationError

from src.temporal.activities import extract as extract_module
from src.temporal.activities.extract import (
    _extract_audio_text,
    _format_asr_transcript,
    _seconds_to_asr_marker,
)

AUDIO_BYTES = b"RIFF" + b"\x00\x00\x00\x00" + b"WAVE" + b"\x00" * 32
FILENAME = "meeting.mp3"
PLACEHOLDER = f"[audio: {FILENAME}, transcription unavailable]"


# The autouse fixture below stubs the probe; keep the real one for probe tests.
_REAL_PROBE = extract_module._probe_audio_duration_seconds


@pytest.fixture(autouse=True)
def cleanup_test_data(monkeypatch):
    """Keep these offline (no Postgres) and reset the ASR model singleton."""
    extract_module._asr_model = None
    extract_module._asr_model_key = None

    # Avoid requiring DATABASE_URL etc. when _get_asr_model reads settings.
    fake_settings = MagicMock()
    fake_settings.asr_model_size = "base"
    fake_settings.asr_device = "cpu"
    fake_settings.asr_compute_type = "int8"
    fake_settings.asr_max_duration_seconds = 7200
    monkeypatch.setattr(
        "src.config.settings.get_settings",
        lambda: fake_settings,
    )
    # extract.py imports get_settings locally in helpers — patch module attr too
    monkeypatch.setattr(extract_module, "_probe_audio_duration_seconds", lambda _p: None)

    yield
    extract_module._asr_model = None
    extract_module._asr_model_key = None


def _install_fake_faster_whisper(
    monkeypatch: pytest.MonkeyPatch,
    *,
    segment_texts: list[str] | None = None,
    segment_starts: list[float] | None = None,
    duration: float = 1.0,
    load_exc: BaseException | None = None,
    transcribe_exc: BaseException | None = None,
) -> MagicMock:
    """Install a fake ``faster_whisper`` package into ``sys.modules``."""
    if segment_texts is None:
        segment_texts = ["Hello from the meeting."]
    if segment_starts is None:
        segment_starts = [float(i) for i in range(len(segment_texts))]

    fake_pkg = types.ModuleType("faster_whisper")
    model_cls = MagicMock(name="WhisperModel")

    if load_exc is not None:

        def _raise_on_init(*_a, **_k):
            raise load_exc

        model_cls.side_effect = _raise_on_init
    else:
        instance = MagicMock(name="WhisperModelInstance")

        def _transcribe(_audio, **_kwargs):
            if transcribe_exc is not None:
                raise transcribe_exc
            segments = []
            for start, text in zip(segment_starts, segment_texts, strict=True):
                seg = MagicMock()
                seg.text = text
                seg.start = start
                segments.append(seg)
            info = MagicMock(language="en", duration=duration)
            return iter(segments), info

        instance.transcribe.side_effect = _transcribe
        model_cls.return_value = instance

    fake_pkg.WhisperModel = model_cls
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_pkg)
    return model_cls


def _block_asr_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force ImportError for ``faster_whisper`` (extra not installed)."""
    real_import = builtins.__import__

    def _fake_import(name, *args, **kwargs):
        if name == "faster_whisper" or name.startswith("faster_whisper."):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)


class TestAsrMarkers:
    def test_seconds_to_marker_folds_hours(self):
        assert _seconds_to_asr_marker(0) == "[t=00:00]"
        assert _seconds_to_asr_marker(65) == "[t=01:05]"
        assert _seconds_to_asr_marker(90 * 60) == "[t=90:00]"

    def test_format_inserts_marker_every_30s_bucket(self):
        segs = []
        for start, text in ((0.0, "A"), (10.0, "B"), (35.0, "C"), (70.0, "D")):
            seg = MagicMock()
            seg.start = start
            seg.text = text
            segs.append(seg)
        text = _format_asr_transcript(segs)
        assert text.startswith("[t=00:00] A B")
        assert "[t=00:35] C" in text
        assert "[t=01:10] D" in text


class TestExtractAudioText:
    def test_asr_available_returns_transcript_with_marker(self, monkeypatch):
        _install_fake_faster_whisper(
            monkeypatch,
            segment_texts=["Hello from the meeting.", "Next topic."],
            segment_starts=[0.0, 5.0],
        )
        text = _extract_audio_text(AUDIO_BYTES, FILENAME)
        assert "[t=00:00]" in text
        assert "Hello from the meeting." in text
        assert "Next topic." in text
        assert PLACEHOLDER not in text

    def test_asr_extra_missing_returns_placeholder(self, monkeypatch):
        _block_asr_imports(monkeypatch)
        text = _extract_audio_text(AUDIO_BYTES, FILENAME)
        assert text == PLACEHOLDER

    def test_model_load_failure_fails_retryably(self, monkeypatch):
        """#428: a model that cannot load (e.g. weights download failed) fails
        the attempt; retryable because the next attempt may succeed."""
        _install_fake_faster_whisper(
            monkeypatch, load_exc=RuntimeError("simulated model download failure")
        )
        with pytest.raises(ApplicationError, match="model download failure") as exc_info:
            _extract_audio_text(AUDIO_BYTES, FILENAME)
        assert exc_info.value.type == "AsrModelLoadFailed"
        assert exc_info.value.non_retryable is False

    def test_empty_transcript_returns_placeholder(self, monkeypatch):
        _install_fake_faster_whisper(monkeypatch, segment_texts=["  ", ""])
        text = _extract_audio_text(AUDIO_BYTES, FILENAME)
        assert text == PLACEHOLDER

    def test_transcribe_error_fails_document(self, monkeypatch):
        """#428: a corrupt/undecodable file fails the document (non-retryable:
        the same bytes fail the same way on every attempt)."""
        _install_fake_faster_whisper(
            monkeypatch, transcribe_exc=ValueError("simulated decode failure")
        )
        with pytest.raises(ApplicationError, match="extraction failed") as exc_info:
            _extract_audio_text(AUDIO_BYTES, FILENAME)
        assert exc_info.value.type == "AudioTranscriptionFailed"
        assert exc_info.value.non_retryable is True
        assert "simulated decode failure" in str(exc_info.value)
        assert PLACEHOLDER not in str(exc_info.value)

    def test_memory_error_propagates(self, monkeypatch):
        """OOM must not be softened into a successful placeholder (#206)."""
        _install_fake_faster_whisper(monkeypatch, transcribe_exc=MemoryError("oom"))
        with pytest.raises(MemoryError):
            _extract_audio_text(AUDIO_BYTES, FILENAME)

    def test_duration_over_cap_raises_non_retryable(self, monkeypatch):
        _install_fake_faster_whisper(
            monkeypatch,
            segment_texts=["too long"],
            duration=7201.0,
        )
        with pytest.raises(ApplicationError, match="7200") as exc_info:
            _extract_audio_text(AUDIO_BYTES, FILENAME)
        assert exc_info.value.non_retryable is True
        assert exc_info.value.type == "AudioDurationExceeded"

    def test_probe_duration_over_cap_raises_before_transcribe(self, monkeypatch):
        model_cls = _install_fake_faster_whisper(monkeypatch, duration=1.0)
        monkeypatch.setattr(extract_module, "_probe_audio_duration_seconds", lambda _p: 8000.0)
        with pytest.raises(ApplicationError, match="8000") as exc_info:
            _extract_audio_text(AUDIO_BYTES, FILENAME)
        assert exc_info.value.non_retryable is True
        # transcribe must not have been reached
        instance = model_cls.return_value
        instance.transcribe.assert_not_called()

    def test_probe_memory_error_propagates(self, monkeypatch, tmp_path):
        """An OOM inside the PyAV duration probe is not swallowed as None (#206)."""
        fake_av = types.ModuleType("av")
        fake_av.time_base = 1_000_000

        def _open(_path):
            raise MemoryError("oom")

        fake_av.open = _open
        monkeypatch.setitem(sys.modules, "av", fake_av)
        with pytest.raises(MemoryError):
            _REAL_PROBE(str(tmp_path / "a.wav"))

    def test_probe_other_errors_return_none(self, monkeypatch, tmp_path):
        fake_av = types.ModuleType("av")
        fake_av.time_base = 1_000_000
        fake_av.open = MagicMock(side_effect=ValueError("bad container"))
        monkeypatch.setitem(sys.modules, "av", fake_av)
        assert _REAL_PROBE(str(tmp_path / "a.wav")) is None

    def test_duration_cap_not_enforced_without_asr_extra(self, monkeypatch):
        """Contract: the cap guards ASR compute; without the extra, any length
        degrades to the placeholder (nothing is decoded)."""
        _block_asr_imports(monkeypatch)
        monkeypatch.setattr(extract_module, "_probe_audio_duration_seconds", lambda _p: 99999.0)
        assert _extract_audio_text(AUDIO_BYTES, FILENAME) == PLACEHOLDER

    def test_placeholder_string_is_stable(self):
        """Pin the exact issue-#128 placeholder shape agents can grep for."""
        assert PLACEHOLDER == "[audio: meeting.mp3, transcription unavailable]"


class TestExtractTimeoutHelper:
    """Pin the workflow's audio vs non-audio timeout split (#128 Sprint 3)."""

    def test_audio_mime_gets_60_minute_timeout(self):
        from datetime import timedelta

        from src.temporal.workflows.document_ingestion import _extract_timeout_for_content_type

        assert _extract_timeout_for_content_type("audio/mpeg") == timedelta(minutes=60)
        assert _extract_timeout_for_content_type("audio/wav; charset=binary") == timedelta(
            minutes=60
        )

    def test_non_audio_stays_at_5_minutes(self):
        from datetime import timedelta

        from src.temporal.workflows.document_ingestion import _extract_timeout_for_content_type

        assert _extract_timeout_for_content_type("application/pdf") == timedelta(minutes=5)
        assert _extract_timeout_for_content_type("text/plain") == timedelta(minutes=5)


# The 11 s public-domain speech excerpt the Compose audio E2E also uploads.
SPEECH_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "docs"
    / "examples"
    / "sample-documents"
    / "e2e-speech.mp3"
)


@pytest.mark.slow
class TestRealWhisperTranscription:
    """Real faster-whisper on a real MP3 (#433).

    Every other test here fakes ``faster_whisper``, so a broken decode path
    (PyAV), model load or segment format would pass them all. This one runs
    the real library and skips without the ``asr`` extra. CI's ASR lane
    (.github/workflows/integration.yml) installs the extra and fails on any
    skip. The model defaults to ``tiny`` (~75 MB) to keep downloads small;
    override with ``ASR_MODEL_SIZE``.
    """

    def test_speech_fixture_is_transcribed(self, monkeypatch):
        pytest.importorskip("faster_whisper")
        from src.config import settings as settings_module

        # get_settings() returns the autouse fixture's fake (base/cpu/int8);
        # only the model size changes here.
        settings_module.get_settings().asr_model_size = os.environ.get("ASR_MODEL_SIZE", "tiny")
        # The autouse fixture stubs the duration probe; use the real one.
        monkeypatch.setattr(extract_module, "_probe_audio_duration_seconds", _REAL_PROBE)

        text = _extract_audio_text(SPEECH_FIXTURE.read_bytes(), "e2e-speech.mp3")

        assert "transcription unavailable" not in text
        assert text.startswith("[t=00:00]")
        assert "country" in text.lower(), text


class TestGenericMimeAudioClassification:
    """application/octet-stream + audio extension routes like audio (#429)."""

    def test_generic_mime_with_audio_filename_is_audio(self):
        from datetime import timedelta

        from src.temporal.workflows.document_ingestion import (
            _extract_timeout_for_content_type,
            _is_audio_content_type,
        )

        assert _is_audio_content_type("application/octet-stream", "meeting.mp3")
        assert _extract_timeout_for_content_type(
            "application/octet-stream", "meeting.mp3"
        ) == timedelta(minutes=60)

    def test_generic_mime_with_non_audio_filename_is_not_audio(self):
        from datetime import timedelta

        from src.temporal.workflows.document_ingestion import (
            _extract_timeout_for_content_type,
            _is_audio_content_type,
        )

        assert not _is_audio_content_type("application/octet-stream", "report.pdf")
        assert not _is_audio_content_type("application/octet-stream", "")
        assert _extract_timeout_for_content_type(
            "application/octet-stream", "report.pdf"
        ) == timedelta(minutes=5)
