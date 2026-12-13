"""Live audio upload-to-transcript E2E (#128).

Skips when no stack is reachable, or when the stack's ingestion service lacks
the ``asr`` extra (the document indexes as a placeholder). Run with::

    docker compose -f docker-compose.yml -f docker-compose.asr.yml up --build -d
    INTEGRATION_EXPECT_ASR=1 uv run pytest tests/integration/test_compose_audio.py -v --no-cov

``INTEGRATION_EXPECT_ASR=1`` turns the placeholder skip into a failure.
The fixture is an 11 s excerpt of J. F. Kennedy's 1961 inaugural address
(US government work, public domain).
"""

from __future__ import annotations

import os
import uuid

import httpx
import pytest

from tests.integration.test_compose_lifecycle import (
    API_URL,
    HEADERS,
    SAMPLE_DIR,
    _await_status,
    _delete,
    _require_stack,
    _upload_bytes,
)

pytestmark = [pytest.mark.compose, pytest.mark.integration, pytest.mark.slow]


def test_speech_upload_is_transcribed() -> None:
    # An ID3v1 trailer makes the bytes unique, so content dedup cannot hand
    # back a placeholder document from an earlier non-ASR run.
    audio = (SAMPLE_DIR / "e2e-speech.mp3").read_bytes()
    audio += b"TAG" + uuid.uuid4().hex.encode().ljust(125, b"\0")

    with httpx.Client(timeout=30) as client:
        _require_stack(client)
        name = f"speech-{uuid.uuid4().hex}.mp3"
        document_id = _upload_bytes(client, audio, name, "audio/mpeg")
        try:
            _await_status(client, document_id, "processed", "speech fixture")
            resp = client.get(f"{API_URL}/v1/chunks/{document_id}", headers=HEADERS)
            assert resp.status_code == 200, f"chunk fetch failed: {resp.text}"
            text = " ".join(c["content"] for c in resp.json()).lower()
            if "transcription unavailable" in text and not os.environ.get("INTEGRATION_EXPECT_ASR"):
                pytest.skip("ingestion service has no working `asr` extra")
            assert "country" in text and "[t=00:00]" in text, text
        finally:
            _delete(client, document_id)
