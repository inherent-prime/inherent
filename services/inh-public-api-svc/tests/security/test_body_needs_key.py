"""No ``/v1`` request body is read before the API key check passes.

These tests drive the real ``create_app()`` stack over raw ASGI and count how
many body chunks the app takes, because the status code alone does not show it.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI

from src.main import create_app
from src.models.api_key import APIKeyInfo

pytestmark = pytest.mark.security

JSON = "application/json"
MULTIPART = "multipart/form-data; boundary=b"


async def _send(
    app: FastAPI, method: str, path: str, *, content_type: str = JSON, key: str | None = None
) -> tuple[int, dict[str, str], dict[str, Any], int]:
    """Send a three-chunk body; return status, headers, JSON body and chunks read."""
    chunks = [b'{"query":', b' "refund policy"', b"}"]
    reads = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal reads
        if reads >= len(chunks):
            return {"type": "http.disconnect"}
        chunk = chunks[reads]
        reads += 1
        return {"type": "http.request", "body": chunk, "more_body": reads < len(chunks)}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    headers = [(b"host", b"test"), (b"content-type", content_type.encode())]
    if key:
        headers.append((b"x-api-key", key.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("203.0.113.7", 1234),
        "server": ("test", 80),
    }
    await app(scope, receive, send)

    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    response_headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    return start["status"], response_headers, json.loads(body), reads


def _auth_service(**kwargs: Any) -> Any:
    """Patch key validation for both the middleware and the route's own check."""
    from src.services.auth import AuthService

    database = AsyncMock()
    database.validate_api_key = AsyncMock(**kwargs)
    return patch(
        "src.services.auth.get_auth_service", AsyncMock(return_value=AuthService(database))
    )


@pytest.mark.parametrize(
    ("method", "path", "content_type"),
    [
        ("POST", "/v1/documents", MULTIPART),
        ("POST", "/v1/search", JSON),
        ("POST", "/v1/verify-claim", JSON),
        ("PATCH", "/v1/chunks/doc-1/index/0", JSON),
    ],
)
async def test_no_key_is_refused_before_the_body_is_read(
    method: str, path: str, content_type: str
) -> None:
    status, headers, body, reads = await _send(
        create_app(), method, path, content_type=content_type
    )

    assert status == 401
    assert reads == 0
    assert headers["www-authenticate"] == "ApiKey"
    assert headers["content-type"] == "application/problem+json"
    assert body["detail"].startswith("API key required")


async def test_unknown_key_is_refused_before_the_body_is_read() -> None:
    with _auth_service(return_value=None):
        status, _, body, reads = await _send(create_app(), "POST", "/v1/search", key="ink_wrong")

    assert (status, reads) == (401, 0)
    assert body["detail"] == "Invalid or expired API key"


async def test_auth_backend_failure_refuses_without_reading_or_blaming_the_caller() -> None:
    with _auth_service(side_effect=RuntimeError("db down")):
        status, _, body, reads = await _send(create_app(), "POST", "/v1/search", key="ink_any")

    assert (status, reads) == (503, 0)
    assert "db down" not in json.dumps(body)


async def test_valid_key_reads_the_body() -> None:
    key = APIKeyInfo(key_id="k", user_id="u", workspace_id="ws", permissions=["read"])
    with _auth_service(return_value=key):
        status, _, _, reads = await _send(create_app(), "POST", "/v1/search", key="ink_ok")

    # 403: the key has no "search" permission. The body was read, so the check
    # let a valid key through.
    assert (status, reads) == (403, 3)


async def test_unknown_path_and_wrong_method_answers_are_unchanged() -> None:
    app = create_app()

    assert (await _send(app, "POST", "/v1/no-such-route"))[0] == 404
    assert (await _send(app, "PUT", "/v1/search"))[0] == 405


async def test_refused_request_still_counts_against_the_ip_rate_limit() -> None:
    _, headers, _, _ = await _send(create_app(), "POST", "/v1/search")

    assert int(headers["x-ratelimit-remaining"]) == int(headers["x-ratelimit-limit"]) - 1
