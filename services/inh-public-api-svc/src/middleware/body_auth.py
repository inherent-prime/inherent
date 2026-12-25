"""Check the API key before a request body is read.

FastAPI reads the body before it runs route dependencies, so the key check in
a dependency comes after it. This moves the check in front of the body read.
"""

from fastapi import HTTPException, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.utils import get_logger

logger = get_logger(__name__)

# Every /v1 route that takes a body needs an API key. /mcp is not covered: it
# also accepts OAuth tokens and checks them before it reads the body
# (src/mcp_server/http_transport.py).
PROTECTED_PREFIX = "/v1/"


class BodyAuthMiddleware:
    """Runs the route's own key check on the first read of a ``/v1`` body.

    The check waits for the first read, so unknown paths and wrong methods
    still answer 404 and 405. Plain ASGI, not ``BaseHTTPMiddleware``, because it
    has to wrap ``receive``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(PROTECTED_PREFIX):
            await self.app(scope, receive, send)
            return

        checked = False

        async def receive_after_key_check() -> Message:
            nonlocal checked
            if not checked:
                await _require_key(Request(scope))
                checked = True
            return await receive()

        await self.app(scope, receive_after_key_check, send)


async def _require_key(request: Request) -> None:
    """Raise the same 401 the route would, unless the key is already resolved."""
    if getattr(request.state, "api_key_info", None) is not None:
        return

    # Tests replace the key check, or one built on it, through FastAPI's
    # dependency_overrides. This runs outside that system, so it stands aside.
    # Nothing sets an override outside tests.
    if getattr(request.app, "dependency_overrides", None):
        return

    # Lazy import to avoid a circular import, as in authentication.py.
    from src.services.auth import get_api_key_info

    try:
        await get_api_key_info(
            request.headers.get("x-api-key"), request.headers.get("authorization")
        )
    except HTTPException:
        raise  # FastAPI re-raises this one from its body read
    except Exception as exc:
        # FastAPI turns any other error during the body read into a 400, which
        # would blame the caller for an auth backend failure.
        logger.warning("API key check failed before body read", exc_info=True)
        raise HTTPException(
            status_code=503, detail="API key could not be checked. Please try again later."
        ) from exc
