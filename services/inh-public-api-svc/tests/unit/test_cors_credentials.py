"""A wildcard CORS origin must never be advertised with credentials (#36).

allow_origins=["*"] together with allow_credentials=True lets any site make
credentialed cross-origin calls (and is spec-invalid). In development
cors_origins_list returns ["*"], so credentials must be forced off.
"""

from __future__ import annotations

from src.config.settings import Settings

_DEV_DEFAULT_ORIGINS = [
    "https://app.inherent.sh",
    "https://inherent.sh",
    "https://dev-api.inherent.sh",
    "https://api.inherent.sh",
]


def test_wildcard_origin_forces_credentials_off():
    s = Settings.model_construct(
        environment="development",
        cors_origins=_DEV_DEFAULT_ORIGINS,
        cors_allow_credentials=True,
    )
    assert s.cors_origins_list == ["*"]  # dev wildcard
    assert s.cors_allow_credentials_effective is False


def test_explicit_origins_keep_credentials():
    s = Settings.model_construct(
        environment="production",
        cors_origins=["https://app.inherent.sh"],
        cors_allow_credentials=True,
    )
    assert "*" not in s.cors_origins_list
    assert s.cors_allow_credentials_effective is True


def test_credentials_default_off():
    assert Settings.model_fields["cors_allow_credentials"].default is False


def test_security_headers_app_by_default_and_off_sets_none():
    import asyncio
    from unittest.mock import patch

    from starlette.responses import Response

    from src.middleware.security_headers import SecurityHeadersMiddleware

    async def call_next(_req):
        return Response("ok")

    mw = SecurityHeadersMiddleware(app=None)  # type: ignore[arg-type]  # app unused by dispatch
    with patch("src.middleware.security_headers.settings") as s:
        s.security_headers = "app"
        s.is_production = True
        s.enable_hsts = True
        r = asyncio.run(mw.dispatch(None, call_next))  # type: ignore[arg-type]  # request unused
        assert r.headers["X-Frame-Options"] == "DENY"
        assert "Strict-Transport-Security" in r.headers
        s.security_headers = "off"
        r = asyncio.run(mw.dispatch(None, call_next))  # type: ignore[arg-type]  # request unused
        assert "X-Frame-Options" not in r.headers
        assert "Strict-Transport-Security" not in r.headers
