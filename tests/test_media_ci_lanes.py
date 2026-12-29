"""Pins the CI lanes that run real OCR and real speech-to-text (#433).

Before #433 the ingestion job installed only the `dev` extra, so every
real-tesseract test skipped, and no lane used docker-compose.asr.yml, so the
audio E2E skipped too. A skip is a green check: an OCR or ASR regression
(e.g. ignored EXIF orientation) passed CI. These tests read the workflows as
text (no YAML dependency), like the other root pins.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
INTEGRATION = REPO_ROOT / ".github" / "workflows" / "integration.yml"
E2E_SMOKE = REPO_ROOT / ".github" / "workflows" / "e2e-smoke.yml"
IMAGE_CHECK = "services/inh-ingestion-svc/scripts/test_docker_image.py"

# Each lane greps pytest's `-rs` report and fails on any SKIPPED line.
NO_SKIP_CHECK = "if grep -q '^SKIPPED' pytest.log; then"


def _job(name: str, workflow: str) -> str:
    match = re.search(rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  \S[^\n]*:\n|\Z)", workflow)
    assert match, f"missing job: {name}"
    return match.group(1)


def _step(name: str, job: str) -> str:
    match = re.search(rf"(?ms)^      - name: {re.escape(name)}\n(.*?)(?=^      - name: |\Z)", job)
    assert match, f"missing step: {name}"
    return match.group(1)


def test_ingestion_ci_installs_the_ocr_extra_and_tesseract() -> None:
    job = _job("service-checks", CI.read_text())
    assert re.search(
        r"- service: inh-ingestion-svc\n(?:\s+\S.*\n)*?\s+extras: --extra ocr\n", job
    ), "ingestion matrix row must set `extras: --extra ocr`"
    assert "run: uv sync --frozen --extra dev --group dev ${{ matrix.extras }}" in job

    tesseract = _step("Install Tesseract OCR (ingestion)", job)
    assert "if: ${{ matrix.service == 'inh-ingestion-svc' }}" in tesseract
    assert "tesseract-ocr" in tesseract


def test_ingestion_ci_runs_real_ocr_with_skips_forbidden() -> None:
    job = _job("service-checks", CI.read_text())
    step = _step("Real OCR tests (skips forbidden)", job)
    assert "if: ${{ matrix.service == 'inh-ingestion-svc' }}" in step
    assert "set -o pipefail" in step
    assert "tests/test_image_ocr.py" in step
    assert "-rs" in step
    assert NO_SKIP_CHECK in step
    # Must run after the tools it needs are installed.
    assert job.index("Install Tesseract OCR (ingestion)") < job.index(
        "Real OCR tests (skips forbidden)"
    )


def test_both_ingestion_images_are_checked_from_inside() -> None:
    default = _step("Check the ingestion image", E2E_SMOKE.read_text())
    assert f"python - < {IMAGE_CHECK}" in default

    asr = _step(
        "Check the ASR ingestion image", _job("asr-integration", INTEGRATION.read_text())
    )
    assert f"python - --asr < {IMAGE_CHECK}" in asr

    # An empty script exits 0, so each step must also require the final message.
    for step in (default, asr):
        assert "set -o pipefail" in step
        assert "| grep '^Image smoke checks passed'" in step


def test_asr_lane_runs_real_whisper_and_the_compose_audio_e2e() -> None:
    workflow = INTEGRATION.read_text()
    job = _job("asr-integration", workflow)

    # Off the PR path: integration.yml runs on main, nightly, and on demand.
    assert "pull_request" not in workflow.split("jobs:")[0]
    # Small model, cached between runs.
    assert 'ASR_MODEL_SIZE: "tiny"' in job
    assert "actions/cache@v4" in job
    assert "~/.cache/huggingface" in job

    whisper = _step("Real Whisper transcription (skips forbidden)", job)
    assert "uv sync --frozen --extra dev --extra asr --group dev" in job
    assert "TestRealWhisperTranscription" in whisper
    assert NO_SKIP_CHECK in whisper

    stack = _step("Start the Compose stack with the ASR overlay", job)
    assert "-f docker-compose.yml -f docker-compose.asr.yml up -d --build --wait" in stack

    e2e = _step("Compose audio E2E (skips forbidden)", job)
    assert 'INTEGRATION_EXPECT_ASR: "1"' in e2e
    assert "tests/integration/test_compose_audio.py" in e2e
    assert NO_SKIP_CHECK in e2e

    teardown = _step("Tear down", job)
    assert "if: always()" in teardown
    assert "docker compose -f docker-compose.yml -f docker-compose.asr.yml down -v" in teardown
