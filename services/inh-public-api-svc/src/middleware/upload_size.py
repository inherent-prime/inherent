"""Refuse an oversized document upload before its body is read.

FastAPI parses the whole multipart body (``request.form()``) before it runs the
route, and Starlette's ``UploadFile.size`` is only the count of bytes it wrote
while parsing. A size check in the route therefore always comes after the
whole upload has been received. This checks the size while the body arrives.
"""

from fastapi import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.config.constants import MAX_UPLOAD_REQUEST_BYTES, MAX_UPLOAD_SIZE_BYTES

UPLOAD_PATH = "/v1/documents"


def _too_large() -> HTTPException:
    max_mb = MAX_UPLOAD_SIZE_BYTES // (1024 * 1024)
    return HTTPException(status_code=400, detail=f"File size exceeds the {max_mb} MB limit.")


class UploadSizeLimitMiddleware:
    """Caps the body of ``POST /v1/documents`` at ``MAX_UPLOAD_REQUEST_BYTES``.

    A declared ``Content-Length`` over the cap is refused on the first read,
    before any body bytes are taken in. Without one (chunked encoding), bytes
    are counted as they arrive and the request is refused once the count
    passes the cap. The cap allows for multipart overhead; the route still
    checks the file itself against ``MAX_UPLOAD_SIZE_BYTES`` exactly.

    The check waits for the first read, so ``BodyAuthMiddleware`` (outside
    this one) still answers 401 first, and 404/405 are unchanged. Plain ASGI,
    because it has to wrap ``receive``. It raises ``HTTPException``, which
    FastAPI re-raises unchanged from its body read.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"].rstrip("/") != UPLOAD_PATH
        ):
            await self.app(scope, receive, send)
            return

        declared: int | None = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
                break

        received = 0

        async def capped_receive() -> Message:
            nonlocal received
            if declared is not None and declared > MAX_UPLOAD_REQUEST_BYTES:
                raise _too_large()
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_UPLOAD_REQUEST_BYTES:
                    raise _too_large()
            return message

        await self.app(scope, capped_receive, send)
