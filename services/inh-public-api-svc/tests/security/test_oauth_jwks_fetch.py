"""OAuth token checks against a real JWKS fetch.

The other OAuth tests replace PyJWT's JWKS client with a fake, so they cannot
notice when a PyJWT upgrade changes how keys are fetched. These run the real
client against a local HTTP server.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

import src.services.auth as auth
from src.config import settings

ISSUER = "https://auth.test.inherent.example"
RESOURCE = "https://api.test.inherent.example/mcp"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
JWKS = json.dumps(
    {"keys": [{**json.loads(RSAAlgorithm.to_jwk(KEY.public_key())), "kid": "k1", "use": "sig"}]}
).encode()


class _JWKSHandler(BaseHTTPRequestHandler):
    """Serves the key set at /jwks.json and redirects /moved to it."""

    def do_GET(self) -> None:  # noqa: N802 - name set by BaseHTTPRequestHandler
        if self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/jwks.json")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(JWKS)))
        self.end_headers()
        self.wfile.write(JWKS)

    def log_message(self, *args: object) -> None:
        """Keep test output quiet."""


@pytest.fixture
def jwks_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _JWKSHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "oauth_enabled", True)
    monkeypatch.setattr(settings, "oauth_authorization_server", ISSUER)
    monkeypatch.setattr(settings, "oauth_resource_identifier", RESOURCE)
    # The client is cached per process; start each test without one.
    monkeypatch.setattr(auth, "_jwks_client", None)
    monkeypatch.setattr(auth, "_jwks_client_url", None)
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _token() -> str:
    claims = {"iss": ISSUER, "aud": RESOURCE, "sub": "user-1", "exp": int(time.time()) + 300}
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "k1"})


@pytest.mark.asyncio
async def test_token_is_accepted_when_the_jwks_url_answers_directly(
    jwks_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oauth_jwks_url", f"{jwks_server}/jwks.json")
    assert (await auth.verify_oauth_token(_token())).subject == "user-1"


@pytest.mark.asyncio
async def test_redirecting_jwks_url_is_refused(
    jwks_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Documented in docs/reference/mcp-tools.md: operators must set the final URL."""
    monkeypatch.setattr(settings, "oauth_jwks_url", f"{jwks_server}/moved")
    with pytest.raises(auth.TokenValidationError, match="jwks_unavailable"):
        await auth.verify_oauth_token(_token())
