"""UploadSizeLimitMiddleware: key check first, and always a 400 (#487)."""

from __future__ import annotations

from typing import Any

from src.config.constants import MAX_UPLOAD_REQUEST_BYTES
from src.main import create_app
from src.middleware.upload_size import UploadSizeLimitMiddleware

MULTIPART = b"multipart/form-data; boundary=b"


def _scope(headers: list[tuple[bytes, bytes]]) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/documents",
        "raw_path": b"/v1/documents",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }


def _io(chunks: list[bytes]):
    reads = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal reads
        if reads >= len(chunks):
            return {"type": "http.disconnect"}
        reads += 1
        return {"type": "http.request", "body": chunks[reads - 1], "more_body": reads < len(chunks)}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    return receive, send, sent, lambda: reads


async def test_oversized_upload_without_key_gets_401_not_400():
    """The key check still comes before the size refusal, with no body read."""
    app = create_app()
    receive, send, sent, reads = _io([b"x" * 1024] * 3)
    headers = [
        (b"content-type", MULTIPART),
        (b"content-length", str(MAX_UPLOAD_REQUEST_BYTES * 4).encode()),
    ]

    await app(_scope(headers), receive, send)

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 401
    assert reads() == 0


async def test_refusal_that_escapes_the_route_is_still_a_400():
    """If nothing inside renders the refusal, the middleware does, not a 500."""

    async def inner(scope, receive, send):
        await receive()  # no handler around this, unlike FastAPI's body read

    receive, send, sent, _ = _io([b"x"])
    headers = [(b"content-length", str(MAX_UPLOAD_REQUEST_BYTES + 1).encode())]

    await UploadSizeLimitMiddleware(inner)(_scope(headers), receive, send)

    assert sent[0]["status"] == 400
    assert b"exceeds the 50 MB limit" in sent[1]["body"]
