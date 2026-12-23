"""Only the two services may take APP_DATABASE_URL (#335).

Migrations and bootstrap need the admin user: moving them onto the
least-privilege role would break the next upgrade.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_SERVICES = {"inh-ingestion-svc", "inh-public-api-svc"}


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.release.yml"])
def test_only_the_services_use_the_app_role(name: str) -> None:
    text = (REPO_ROOT / name).read_text().split("\nservices:\n")[-1]
    blocks = re.split(r"(?m)^  ([a-z0-9-]+):$", text)
    services = dict(zip(blocks[1::2], blocks[2::2]))

    using = {svc for svc, body in services.items() if "${APP_DATABASE_URL:-postgresql://" in body}
    assert using == APP_SERVICES
