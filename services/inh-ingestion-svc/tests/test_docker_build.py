"""Guard the ingestion image build order and runtime boundary."""

import re
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def cleanup_test_data() -> None:
    """Dockerfile checks have no database state to clean up."""


DOCKERFILE = (Path(__file__).parents[1] / "Dockerfile").read_text()


def test_source_changes_reuse_locked_dependencies() -> None:
    """Source changes should only rebuild the application package."""
    before_install, _, after_install = DOCKERFILE.partition("uv export --frozen")
    # Any other file copied before the install would invalidate the dependency layer.
    assert re.findall(r"(?m)^(?:COPY|ADD) (?!--from=)(.+)$", before_install) == [
        "services/inh-contracts /app/services/inh-contracts",
        "services/inh-ingestion-svc/pyproject.toml services/inh-ingestion-svc/uv.lock ./",
    ]
    assert after_install.index("COPY services/inh-ingestion-svc/src") < after_install.index(
        "uv pip install --no-deps ."
    )


def test_runtime_source_modes_do_not_depend_on_the_checkout() -> None:
    """The service user must read, but never change, source and migrations."""
    # Without this first line, older Docker releases reject or ignore symbolic modes.
    assert DOCKERFILE.startswith("# syntax=docker/dockerfile:1\n")
    runtime = DOCKERFILE.rpartition("\nFROM ")[2]
    for path in ("src", "scripts/migrations"):
        assert f"COPY --chmod=u=rwX,go=rX services/inh-ingestion-svc/{path} ./{path}" in runtime


def test_runtime_excludes_build_tools_and_stale_port() -> None:
    """Keep the builder separate from the final image."""
    builder, _, runtime = DOCKERFILE.rpartition("\nFROM ")
    # The tag shows the version. The digest fixes the exact image.
    assert re.search(r"ghcr\.io/astral-sh/uv:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", builder)
    assert "uv pip install" not in runtime
    assert "EXPOSE 8080" not in runtime
