"""Refuse an oversized document upload before its body is read.

FastAPI parses the whole multipart body (``request.form()``) before it runs the
route, and Starlette's ``UploadFile.size`` is only the count of bytes it wrote
while parsing. A size check in the route therefore always comes after the
whole upload has been received. This checks the size while the body arrives.
"""

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.config.constants import MAX_UPLOAD_REQUEST_BYTES, MAX_UPLOAD_SIZE_BYTES
from src.core.problem_details import create_problem_detail

UPLOAD_PATH = "/v1/documents"
_MAX_MB = MAX_UPLOAD_SIZE_BYTES // (1024 * 1024)
_DETAIL = f"File size exceeds the {_MAX_MB} MB limit."


class UploadTooLargeError(HTTPException):
    """Raised from ``receive`` once the upload passes the cap.

    An ``HTTPException``, so when FastAPI's body read hits it, FastAPI re-raises
    it unchanged and the app's ``HTTPException`` handler renders the 400.
    If it ever escapes that path, ``UploadSizeLimitMiddleware`` renders the
    same 400 itself instead of letting it become a 500.
    """

    def __init__(self) -> None:
        super().__init__(status_code=400, detail=_DETAIL)


class UploadSizeLimitMiddleware:
    """Caps the body of ``POST /v1/documents`` at ``MAX_UPLOAD_REQUEST_BYTES``.

    A declared ``Content-Length`` over the cap is refused on the first read,
    after at most one body chunk. Without one (chunked encoding), bytes
    are counted as they arrive and the request is refused once the count
    passes the cap. The cap allows for multipart overhead; the route still
    checks the file itself against ``MAX_UPLOAD_SIZE_BYTES`` exactly.

    ``BodyAuthMiddleware`` wraps this one and runs the key check inside the
    ``receive`` it hands down, so every check here calls ``receive()`` first:
    a request with no valid key still gets 401 with no body read, and a
    keyed request is refused after at most one chunk. 404/405 are unchanged.
    Plain ASGI, because it has to wrap ``receive``.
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

        response_started = False

        async def capped_receive() -> Message:
            nonlocal received
            # receive() first: the key check of the outer BodyAuthMiddleware
            # runs inside it, and must come before any refusal here.
            message = await receive()
            if declared is not None and declared > MAX_UPLOAD_REQUEST_BYTES:
                raise UploadTooLargeError()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_UPLOAD_REQUEST_BYTES:
                    raise UploadTooLargeError()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, capped_receive, tracking_send)
        except UploadTooLargeError:
            if response_started:
                raise
            response = JSONResponse(
                status_code=400,
                content=create_problem_detail(
                    error_key="bad_request",
                    status=400,
                    detail=_DETAIL,
                    instance=scope["path"],
                ),
                media_type="application/problem+json",
            )
            await response(scope, receive, send)
