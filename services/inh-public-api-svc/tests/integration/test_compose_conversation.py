"""Live conversation E2E: append, delete, then save the same turn again.

Every other conversation test fakes either Temporal or PostgreSQL. This one runs
the real path: REST -> Redis -> Temporal workflow -> PostgreSQL/Weaviate.

With the default settings all turns land in one workflow run. To also cover the
hand-over to a new run (#444), start the stack with
``CONVERSATION_CONTINUE_AS_NEW_TURNS=2`` on ``inh-ingestion-svc``.

Configuration matches test_compose_lifecycle.py.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator

import httpx
import pytest

pytestmark = [pytest.mark.compose, pytest.mark.integration, pytest.mark.slow]

API_URL = os.environ.get("PUBLIC_API_URL", "http://localhost:18000").rstrip("/")
API_KEY = os.environ.get("INTEGRATION_API_KEY", "ink_dev_local_key_001")
WORKSPACE_ID = os.environ.get("INTEGRATION_WORKSPACE_ID", "ws_local_001")
TIMEOUT = int(os.environ.get("INTEGRATION_TIMEOUT", "180"))


@pytest.fixture
def client() -> Iterator[httpx.Client]:
    headers = {"X-API-Key": API_KEY, "X-Workspace-Id": WORKSPACE_ID}
    with httpx.Client(base_url=API_URL, headers=headers, timeout=30) as c:
        try:
            c.get("/health").raise_for_status()
        except httpx.HTTPError as exc:
            pytest.skip(f"compose stack not reachable at {API_URL}: {exc}")
        yield c


def _add_turn(client: httpx.Client, path: str, turn_id: str) -> None:
    # Longer than CONVERSATION_FLUSH_CHAR_THRESHOLD (4000), so the turn is
    # stored right away instead of after the 90s idle wait.
    text = f"{turn_id} " + "The quarterly review moved to Friday. " * 120
    turn = {"turn_id": turn_id, "role": "user", "text": text, "ts": "2026-12-24T10:00:00Z"}
    response = client.post(f"{path}/turns", json={"turns": [turn]})
    assert response.status_code == 202, response.text


def _wait_for_turn_count(client: httpx.Client, path: str, expected: int) -> None:
    deadline = time.monotonic() + TIMEOUT
    last = None
    while time.monotonic() < deadline:
        last = client.get(path)
        if last.status_code == 200 and last.json()["turn_count"] == expected:
            assert last.json()["chunk_count"] > 0
            return
        time.sleep(1)
    pytest.fail(f"turn_count never reached {expected} within {TIMEOUT}s: {last.text}")


def test_turns_accumulate_and_a_deleted_turn_can_be_saved_again(client: httpx.Client) -> None:
    path = f"/v1/conversations/e2e-{uuid.uuid4().hex}"
    try:
        for count, turn_id in enumerate(("t1", "t2", "t3", "t4", "t5"), start=1):
            _add_turn(client, path, turn_id)
            _wait_for_turn_count(client, path, count)

        assert client.delete(path).status_code == 204
        assert client.get(path).status_code == 404

        # The workflow is still running and has already seen t5 (#445).
        _add_turn(client, path, "t5")
        deadline = time.monotonic() + TIMEOUT
        while client.get(path).status_code != 200:
            assert time.monotonic() < deadline, "the re-sent turn was never stored"
            time.sleep(1)
    finally:
        client.delete(path)
