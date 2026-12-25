"""Only the two services may take APP_DATABASE_URL (#335).

Migrations and bootstrap need the admin user: moving them onto the
least-privilege role would break the next upgrade. Compose itself resolves the
files, because a nested default is easy to get wrong.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_SERVICES = {"inh-ingestion-svc", "inh-public-api-svc"}
ADMIN_URL = "postgresql://postgres:pg-secret@postgres:5432/knowledge_base"
APP_URL = "postgresql://inherent_app:p%40ss@postgres:5432/knowledge_base"

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None and not os.environ.get("CI"), reason="needs docker compose"
)


def _database_urls(name: str, **env: str) -> dict[str, str]:
    """DATABASE_URL of every service that has one, as Compose resolves it."""
    result = subprocess.run(
        ["docker", "compose", "--env-file", os.devnull, "--profile", "*", "-f", name]
        + ["config", "--format", "json"],
        cwd=REPO_ROOT,
        env={
            "PATH": os.environ["PATH"],
            "HOME": os.environ.get("HOME", "/"),
            "POSTGRES_PASSWORD": "pg-secret",
            "WEAVIATE_API_KEY": "x",
            "INGESTION_API_KEY": "x",
            "INHERENT_API_KEY": "x",
        }
        | env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    return {
        svc: body["environment"]["DATABASE_URL"]
        for svc, body in services.items()
        if "DATABASE_URL" in (body.get("environment") or {})
    }


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.release.yml"])
def test_only_the_services_use_the_app_role(name: str) -> None:
    default = _database_urls(name)
    assert APP_SERVICES <= default.keys()
    assert {default[svc] for svc in APP_SERVICES} == {ADMIN_URL}

    overridden = _database_urls(name, APP_DATABASE_URL=APP_URL)
    assert overridden == default | dict.fromkeys(APP_SERVICES, APP_URL)
