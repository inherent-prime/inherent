"""Audit/trace fields must not be attacker-spoofable (#16).

client_ip / request_id feed every audit event. X-Forwarded-For / X-Real-IP must
only be trusted from a configured proxy, and a client-supplied request id must
be sanitized (no control chars / unbounded length) before it's logged or echoed.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from src.middleware.request_context import _get_client_ip, _sanitize_request_id


class _Headers:
    """Minimal Starlette-Headers stand-in: values may be a list (repeated fields)."""

    def __init__(self, raw: dict):
        self._raw = {k: v if isinstance(v, list) else [v] for k, v in raw.items()}

    def get(self, key, default=None):
        values = self._raw.get(key)
        return values[0] if values else default

    def getlist(self, key):
        return list(self._raw.get(key, []))


def _req(peer: str | None, headers: dict):
    return SimpleNamespace(
        client=SimpleNamespace(host=peer) if peer else None,
        headers=_Headers(headers),
    )


def test_forwarded_header_ignored_from_untrusted_peer():
    req = _req("203.0.113.9", {"X-Forwarded-For": "1.2.3.4"})
    with patch("src.middleware.request_context.settings") as s:
        s.trusted_proxies = []
        assert _get_client_ip(req) == "203.0.113.9"  # the real peer, not the spoof


def test_forwarded_header_honored_from_trusted_peer():
    req = _req("10.0.0.1", {"X-Forwarded-For": "1.2.3.4, 10.0.0.1"})
    with patch("src.middleware.request_context.settings") as s:
        s.trusted_proxies = ["10.0.0.1"]
        assert _get_client_ip(req) == "1.2.3.4"


def test_real_ip_ignored_from_untrusted_peer():
    req = _req("203.0.113.9", {"X-Real-IP": "9.9.9.9"})
    with patch("src.middleware.request_context.settings") as s:
        s.trusted_proxies = []
        assert _get_client_ip(req) == "203.0.113.9"


def test_sanitize_request_id_strips_control_chars_and_markup():
    assert _sanitize_request_id("abc\n\r<script>") == "abcscript"


def test_sanitize_request_id_caps_length():
    assert len(_sanitize_request_id("x" * 500)) == 128


# --- CIDR support (#336) ---------------------------------------------------


def _ip_with(peer: str, entries: list[str]):
    req = _req(peer, {"X-Forwarded-For": "1.2.3.4"})
    with patch("src.middleware.request_context.settings") as s:
        s.trusted_proxies = entries
        return _get_client_ip(req)


def test_cidr_entry_trusts_peer_inside_range():
    assert _ip_with("10.1.2.3", ["10.0.0.0/8"]) == "1.2.3.4"


def test_cidr_entry_ignores_peer_outside_range():
    assert _ip_with("11.1.2.3", ["10.0.0.0/8"]) == "11.1.2.3"


def test_ipv6_cidr_and_exact():
    assert _ip_with("fd00::5", ["fd00::/64"]) == "1.2.3.4"
    assert _ip_with("fd00::5", ["fd00::5"]) == "1.2.3.4"
    assert _ip_with("fd01::5", ["fd00::/64"]) == "fd01::5"


def test_ipv4_peer_not_matched_by_ipv6_range():
    assert _ip_with("10.0.0.1", ["fd00::/8"]) == "10.0.0.1"


def test_settings_accept_comma_separated_and_json():
    from src.config.settings import Settings

    s = Settings.model_validate({"trusted_proxies": "10.0.0.1, 192.168.0.0/16 ,fd00::/8"})
    assert s.trusted_proxies == ["10.0.0.1", "192.168.0.0/16", "fd00::/8"]
    s = Settings.model_validate({"trusted_proxies": '["10.0.0.0/8"]'})
    assert s.trusted_proxies == ["10.0.0.0/8"]


def test_settings_reject_invalid_proxy_entry():
    import pytest
    from pydantic import ValidationError

    from src.config.settings import Settings

    with pytest.raises(ValidationError):
        Settings.model_validate({"trusted_proxies": "10.0.0.1,not-an-ip"})


# --- right-to-left X-Forwarded-For walk (#336) -----------------------------


def _xff(peer: str, header: str, entries: list[str]):
    req = _req(peer, {"X-Forwarded-For": header})
    with patch("src.middleware.request_context.settings") as s:
        s.trusted_proxies = entries
        return _get_client_ip(req)


def test_appending_ingress_ignores_client_forged_leftmost():
    # client forged 192.0.2.5; ingress appended the real peer 203.0.113.9
    assert _xff("10.0.0.1", "192.0.2.5, 203.0.113.9", ["10.0.0.0/8"]) == "203.0.113.9"


def test_trusted_hops_in_chain_are_skipped():
    assert _xff("10.0.0.1", "192.0.2.5, 203.0.113.9, 10.0.0.7", ["10.0.0.0/8"]) == "203.0.113.9"


def test_malformed_entry_falls_back_to_peer():
    assert _xff("10.0.0.1", "1.2.3.4, garbage", ["10.0.0.0/8"]) == "10.0.0.1"


def test_multiple_xff_fields_are_joined_in_wire_order():
    # Client forged field 1; the ingress appended its own field 2.
    req = _req("10.0.0.1", {"X-Forwarded-For": ["192.0.2.5", "203.0.113.9"]})
    with patch("src.middleware.request_context.settings") as s:
        s.trusted_proxies = ["10.0.0.0/8"]
        assert _get_client_ip(req) == "203.0.113.9"


def test_xff_entry_with_ipv4_port_is_normalized():
    # Azure App Gateway appends "IP:port".
    assert _xff("10.0.0.1", "192.0.2.5, 203.0.113.9:52311", ["10.0.0.0/8"]) == "203.0.113.9"


def test_xff_bracketed_ipv6_with_and_without_port():
    assert _xff("10.0.0.1", "[2001:db8::1]:443", ["10.0.0.0/8"]) == "2001:db8::1"
    assert _xff("10.0.0.1", "[2001:db8::1]", ["10.0.0.0/8"]) == "2001:db8::1"


def test_xff_bare_ipv6_is_left_intact():
    assert _xff("10.0.0.1", "2001:db8::1", ["10.0.0.0/8"]) == "2001:db8::1"


def test_xff_all_trusted_chain_returns_leftmost():
    assert _xff("10.0.0.1", "10.0.0.5:99, 10.0.0.7", ["10.0.0.0/8"]) == "10.0.0.5"


def test_xff_unknown_entry_falls_back_to_peer():
    assert _xff("10.0.0.1", "203.0.113.9, unknown", ["10.0.0.0/8"]) == "10.0.0.1"
