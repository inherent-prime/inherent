"""The purge event's topic can be changed, or turned off, from .env (#450)."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.release.yml"])
def test_topic_reaches_ingestion_and_can_be_empty(name: str) -> None:
    text = (REPO_ROOT / name).read_text()
    ingestion = text.split("container_name: inherent-oss-ingestion\n")[1].split(
        "\n  inh-"
    )[0]

    # `-`, not `:-`: with `:-` an empty value would fall back to the default.
    assert (
        "MQ_WORKSPACE_PURGED_TOPIC: ${MQ_WORKSPACE_PURGED_TOPIC-core.workspace.purged.v1}"
        in ingestion
    )
