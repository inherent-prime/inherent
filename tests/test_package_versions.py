"""Guard (#410, #385): ingestion, public-api and cli share one package version.

See "Versioning" in docs/maintainers/releasing.md. inh-contracts is versioned
independently and deliberately excluded.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCKSTEP = ("inh-ingestion-svc", "inh-public-api-svc", "inh-cli")


def _version(package: str) -> str:
    data = tomllib.loads((REPO_ROOT / "services" / package / "pyproject.toml").read_text())
    return data["project"]["version"]


def test_service_and_cli_versions_are_in_lockstep() -> None:
    versions = {pkg: _version(pkg) for pkg in LOCKSTEP}
    assert len(set(versions.values())) == 1, (
        f"service/cli package versions drifted: {versions}. They share one version "
        "(docs/maintainers/releasing.md#versioning); bump all three and re-lock."
    )
