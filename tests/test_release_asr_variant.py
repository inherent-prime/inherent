"""Pins the opt-in ASR ingestion image for release installs (#430).

Before #430 speech-to-text needed a source build (docker-compose.asr.yml).
The release lane now publishes an `ingestion-svc:<tag>-asr` variant built with
`WITH_ASR=1`, and docker-compose.release.yml selects it when `INHERENT_ASR`
is non-empty (`inherent up --asr` sets it). These tests read the files as text
(no YAML dependency), like the other root pins.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE_COMPOSE = REPO_ROOT / "docker-compose.release.yml"
PUBLISH = REPO_ROOT / ".github" / "workflows" / "publish.yml"

# Compose's `${VAR:+word}` expands to `word` only when VAR is set and
# non-empty, so the default (unset) keeps the plain OCR-only tag.
ASR_SUFFIX = "${INHERENT_ASR:+-asr}"
INGESTION_IMAGE = (
    "image: ${INHERENT_REGISTRY:-ghcr.io/inherent-prime}/ingestion-svc:"
    "${INHERENT_VERSION:-latest}" + ASR_SUFFIX
)


def _service(name: str, compose: str) -> str:
    """Return one top-level service block without requiring a YAML dependency."""
    match = re.search(rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  \S[^\n]*:\n|^\S|\Z)", compose)
    assert match, f"missing service: {name}"
    return match.group(1)


def _job(name: str, workflow: str) -> str:
    match = re.search(rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  \S[^\n]*:\n|\Z)", workflow)
    assert match, f"missing job: {name}"
    return match.group(1)


def test_every_ingestion_image_reference_selects_the_asr_variant() -> None:
    # postgres-init and bootstrap run the same image as the worker; giving
    # them the same tag means an ASR stack pulls one ingestion image, not two.
    compose = RELEASE_COMPOSE.read_text()
    refs = re.findall(r"image: \S*/ingestion-svc:\S*", compose)
    assert len(refs) == 3
    assert all(ref == INGESTION_IMAGE for ref in refs)
    for name in ("postgres-init", "bootstrap", "inh-ingestion-svc"):
        assert INGESTION_IMAGE in _service(name, compose)


def test_public_api_image_has_no_asr_variant() -> None:
    public_api = _service("inh-public-api-svc", RELEASE_COMPOSE.read_text())
    assert "INHERENT_ASR" not in public_api


def test_release_ingestion_worker_carries_asr_settings_and_model_cache() -> None:
    compose = RELEASE_COMPOSE.read_text()
    worker = _service("inh-ingestion-svc", compose)
    for setting in (
        "ASR_MODEL_SIZE: ${ASR_MODEL_SIZE:-base}",
        "ASR_DEVICE: ${ASR_DEVICE:-cpu}",
        "ASR_COMPUTE_TYPE: ${ASR_COMPUTE_TYPE:-int8}",
        "ASR_MAX_DURATION_SECONDS: ${ASR_MAX_DURATION_SECONDS:-7200}",
        "HF_HOME: /var/cache/huggingface",
    ):
        assert setting in worker
    # Whisper weights download on first use; a named volume keeps them across
    # restarts instead of re-downloading on every `up`.
    assert "- asr_hf_cache:/var/cache/huggingface" in worker
    assert re.search(r"(?m)^volumes:\n(?:  \S+:\n)*  asr_hf_cache:", compose)


def test_publish_builds_and_pushes_an_asr_ingestion_variant() -> None:
    workflow = PUBLISH.read_text()
    for job_name in ("build", "publish"):
        job = _job(job_name, workflow)
        # The variant is a third matrix row: same Dockerfile, WITH_ASR=1.
        assert re.search(
            r"- image: ingestion-svc\n\s+suffix: \"-asr\"\n"
            r"\s+dockerfile: services/inh-ingestion-svc/Dockerfile\n"
            r"\s+build-args: WITH_ASR=1",
            job,
        ), f"{job_name} is missing the ASR matrix row"
        assert "build-args: ${{ matrix.build-args }}" in job
        # Separate cache scopes: rows sharing one gha scope overwrite each
        # other's cache, so the publish stage would rebuild from cold.
        assert "scope=${{ matrix.image }}${{ matrix.suffix }}" in job

    publish = _job("publish", workflow)
    # Every tag of the variant carries the suffix (0.9.0-asr, 0.9-asr,
    # sha-<sha>-asr), and :latest-asr moves only on final releases.
    assert "suffix=${{ matrix.suffix }}" in publish
    assert ":latest${{ matrix.suffix }}" in publish


def test_latest_promotion_requires_tag_ref_and_strict_semver() -> None:
    # #430: a branch such as `vnext` (manual dispatch) must never move :latest.
    publish = (Path(__file__).resolve().parents[1] / ".github/workflows/publish.yml").read_text()
    assert '"${GITHUB_REF_TYPE}" == "tag"' in publish
    assert r"=~ ^v[0-9]+\.[0-9]+\.[0-9]+$" in publish


def test_branch_derived_tags_cannot_equal_latest() -> None:
    # A branch named `latest` must not publish :latest / :latest-asr.
    publish = (Path(__file__).resolve().parents[1] / ".github/workflows/publish.yml").read_text()
    assert "type=ref,event=branch,prefix=branch-" in publish
    assert "type=ref,event=branch\n" not in publish
