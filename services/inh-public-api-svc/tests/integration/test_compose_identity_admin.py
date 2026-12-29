"""Live local-stack identity/admin smoke contract (#278, #279)."""

import os

import httpx
import pytest

pytestmark = [pytest.mark.compose, pytest.mark.integration]

API_URL = os.environ.get("PUBLIC_API_URL", "http://localhost:18000").rstrip("/")
API_KEY = os.environ.get("INTEGRATION_API_KEY", "ink_dev_local_key_001")


def test_live_identity_and_admin_surfaces() -> None:
    """The seeded workspace key can identify itself but cannot list the whole stack."""
    try:
        health = httpx.get(f"{API_URL}/health", timeout=5)
    except httpx.HTTPError as exc:
        pytest.skip(f"public API not reachable at {API_URL}: {exc}")
    if health.status_code != 200:
        pytest.skip(f"public API unhealthy at {API_URL}: HTTP {health.status_code}")

    headers = {"X-API-Key": API_KEY}
    whoami = httpx.get(f"{API_URL}/v1/whoami", headers=headers, timeout=10)
    assert whoami.status_code == 200
    identity = whoami.json()
    assert identity["workspace_id"]
    assert identity["workspace_ids"] == [identity["workspace_id"]]

    # Compose enables both routes. A disabled route would return 404.
    for path in ("/v1/admin/workspaces", "/v1/admin/keys"):
        response = httpx.get(f"{API_URL}{path}", headers=headers, timeout=10)
        assert response.status_code == 403, f"{path} returned {response.status_code}"
        assert "key_hash" not in response.text
