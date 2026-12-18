"""Live E2E for the USER-scoped API key fan-out (#261).

``get_authorized_workspace_ids`` gives a key with ``workspace_id`` NULL access
to every workspace its user owns, and to nothing else. Every other live test
uses workspace-scoped keys, so that branch was never exercised against real
Postgres + Mongo. ``scripts/dev/bootstrap.sh`` seeds principal C: a user-scoped
key whose user owns ``ws_local_003`` and ``ws_local_004``.

Marked ``compose``; run against a live stack (``make dev``)::

    uv run pytest tests/integration/test_compose_user_scoped_key.py -v --no-cov

Env: PUBLIC_API_URL, INTEGRATION_API_KEY_C, INTEGRATION_WORKSPACE_ID_C1/C2,
INTEGRATION_WORKSPACE_ID (a workspace C does NOT own, default ws_local_001).
"""

from __future__ import annotations

import os

import httpx
import pytest

pytestmark = [pytest.mark.compose, pytest.mark.integration]

API_URL = os.environ.get("PUBLIC_API_URL", "http://localhost:18000").rstrip("/")
API_KEY_C = os.environ.get("INTEGRATION_API_KEY_C", "ink_dev_local_key_003")
OWNED = [
    os.environ.get("INTEGRATION_WORKSPACE_ID_C1", "ws_local_003"),
    os.environ.get("INTEGRATION_WORKSPACE_ID_C2", "ws_local_004"),
]
NOT_OWNED = os.environ.get("INTEGRATION_WORKSPACE_ID", "ws_local_001")


@pytest.fixture(scope="module")
def client():
    with httpx.Client(timeout=30) as c:
        try:
            resp = c.get(f"{API_URL}/health", timeout=5)
        except httpx.HTTPError as exc:
            pytest.skip(f"public API not reachable at {API_URL}: {exc}")
        if resp.status_code != 200:
            pytest.skip(f"public API unhealthy: HTTP {resp.status_code}")
        yield c


def _list(client: httpx.Client, workspace_id: str) -> httpx.Response:
    return client.get(
        f"{API_URL}/v1/documents",
        headers={"X-API-Key": API_KEY_C, "X-Workspace-Id": workspace_id},
    )


@pytest.mark.parametrize("workspace_id", OWNED)
def test_user_scoped_key_reaches_every_owned_workspace(
    client: httpx.Client, workspace_id: str
) -> None:
    resp = _list(client, workspace_id)
    # A failure here (not a skip) means principal C was not seeded: run `make bootstrap`.
    assert resp.status_code == 200, (
        f"user-scoped key {API_KEY_C[:12]}... denied for owned workspace {workspace_id}: "
        f"HTTP {resp.status_code} {resp.text}"
    )


def test_user_scoped_key_cannot_reach_a_workspace_it_does_not_own(client: httpx.Client) -> None:
    resp = _list(client, NOT_OWNED)
    assert resp.status_code == 403, resp.text
