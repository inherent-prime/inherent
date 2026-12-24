"""Live rate limiting: the real API process, real Valkey, real PostgreSQL (#264).

Every Compose lane turns rate limiting off because its benchmarks exceed the
limit, so this is the only place the enforced path runs end to end. It starts
its own API process with tiny limits, in its own database.

Runs when both URLs are set (ci.yml sets them and forbids skips):

    RATE_LIMIT_E2E_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres \
    RATE_LIMIT_E2E_REDIS_URL=redis://localhost:6379 \
    uv run pytest tests/integration/test_rate_limit_live.py --no-cov
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import asyncpg
import httpx
import pytest
import redis

DATABASE_URL = os.environ.get("RATE_LIMIT_E2E_DATABASE_URL", "")
REDIS_URL = os.environ.get("RATE_LIMIT_E2E_REDIS_URL", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (DATABASE_URL and REDIS_URL),
        reason="needs RATE_LIMIT_E2E_DATABASE_URL and RATE_LIMIT_E2E_REDIS_URL",
    ),
]

SERVICE_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = SERVICE_ROOT.parent / "inh-ingestion-svc" / "scripts" / "migrations"

WINDOW_SECONDS = 5
KEY_LIMIT = 3
# All three limits differ, so the response headers show which one applied.
AUTH_ERROR_LIMIT = 4
UNAUTHENTICATED_LIMIT = 2


@dataclass
class LiveAPI:
    base_url: str
    database_url: str

    def call(self, api_key: str | None, client_ip: str = "198.51.100.1") -> httpx.Response:
        """One request to an endpoint that needs a valid key and nothing else."""
        headers = {"X-Forwarded-For": client_ip}
        if api_key:
            headers["X-API-Key"] = api_key
        return httpx.post(
            f"{self.base_url}/v1/verify-claim",
            json={"claim": "the sky is blue", "evidence": ["the sky is blue"]},
            headers=headers,
            timeout=30,
        )

    def new_key(self) -> tuple[str, str]:
        """Create an active key with its own small limit; return (key, key_id)."""
        key, key_id = f"ink_{uuid.uuid4().hex}", f"rl_{uuid.uuid4().hex}"

        async def insert(conn: asyncpg.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO api_keys (key_id, key_hash, key_prefix, user_id, name,
                                      status, permissions, rate_limit)
                VALUES ($1, $2, $3, 'rl_user', 'rate limit e2e', 'active', '["read"]', $4)
                """,
                key_id,
                hashlib.sha256(key.encode()).hexdigest(),
                key[:8],
                KEY_LIMIT,
            )

        _with_db(self.database_url, insert)
        return key, key_id


def _with_db(url: str, action: Callable[[asyncpg.Connection], Awaitable[None]]) -> None:
    async def run() -> None:
        conn = await asyncpg.connect(url)
        try:
            await action(conn)
        finally:
            await conn.close()

    asyncio.run(run())


def _execute(url: str, *statements: str) -> None:
    async def run(conn: asyncpg.Connection) -> None:
        for statement in statements:
            await conn.execute(statement)

    _with_db(url, run)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def api(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveAPI]:
    # An own database with the real schema: one test breaks api_keys on purpose.
    name = f"rate_limit_e2e_{uuid.uuid4().hex[:12]}"
    database_url = f"{DATABASE_URL.rsplit('/', 1)[0]}/{name}"
    _execute(DATABASE_URL, f"CREATE DATABASE {name}")
    log_path = tmp_path_factory.mktemp("rate_limit") / "api.log"
    process: subprocess.Popen[bytes] | None = None
    try:
        _execute(database_url, *(f.read_text() for f in sorted(MIGRATIONS.glob("*.sql"))))
        port = _free_port()
        env = os.environ | {
            "SERVICE_MODE": "api",
            "PORT": str(port),
            "API_PORT": str(port),
            "METRICS_ENABLED": "false",
            "DATABASE_URL": database_url,
            "USE_CLOUD_SQL_CONNECTOR": "false",
            "REDIS_URL": REDIS_URL,
            "RATE_LIMIT_ENABLED": "true",
            "RATE_LIMIT_WINDOW_SECONDS": str(WINDOW_SECONDS),
            "RATE_LIMIT_DEFAULT": str(AUTH_ERROR_LIMIT),
            "RATE_LIMIT_UNAUTHENTICATED": str(UNAUTHENTICATED_LIMIT),
            # Lets each test act as its own client IP.
            "TRUSTED_PROXIES": "127.0.0.1",
        }
        with log_path.open("wb") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "src.main"],
                cwd=SERVICE_ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        live = LiveAPI(f"http://127.0.0.1:{port}", database_url)
        _wait_until_up(live, process, log_path)
        yield live
    finally:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        _execute(DATABASE_URL, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _wait_until_up(live: LiveAPI, process: subprocess.Popen[bytes], log_path: Path) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and process.poll() is None:
        try:
            if httpx.get(f"{live.base_url}/health/live", timeout=2).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.2)
    pytest.fail(f"API did not start:\n{log_path.read_text()[-3000:]}")


def test_key_gets_its_limit_then_429_until_the_window_resets(api: LiveAPI) -> None:
    key, key_id = api.new_key()

    allowed = [api.call(key) for _ in range(KEY_LIMIT)]
    assert [r.status_code for r in allowed] == [200] * KEY_LIMIT, allowed[-1].text
    assert [r.headers["X-RateLimit-Limit"] for r in allowed] == [str(KEY_LIMIT)] * KEY_LIMIT
    assert [r.headers["X-RateLimit-Remaining"] for r in allowed] == ["2", "1", "0"]
    # Counted in Valkey, not in the in-memory fallback.
    counter = f"ratelimit:key:{key_id}:{WINDOW_SECONDS}"
    valkey = redis.Redis.from_url(REDIS_URL)
    assert valkey.get(counter) == str(KEY_LIMIT).encode()
    window_end = valkey.pexpiretime(counter) / 1000

    # Ask when a bit more than a whole number of seconds is left: there, a wait
    # rounded down or to the nearest second is always too short.
    while not 200 <= (left_ms := valkey.pttl(counter)) % 1000 <= 400:
        assert left_ms > 1000, f"the window ended too early (PTTL {left_ms})"
        time.sleep(0.02)
    blocked = api.call(key)
    answered = time.time()
    assert blocked.status_code == 429
    assert blocked.headers["content-type"].startswith("application/problem+json")
    assert blocked.headers["X-RateLimit-Limit"] == str(KEY_LIMIT)
    assert blocked.headers["X-RateLimit-Remaining"] == "0"
    retry_after = int(blocked.headers["Retry-After"])
    assert 1 <= retry_after <= WINDOW_SECONDS
    assert window_end <= answered + retry_after < window_end + 1.5
    assert window_end - 0.005 <= int(blocked.headers["X-RateLimit-Reset"]) < window_end + 1.5

    # A client that waits exactly as long as it was told must get through.
    time.sleep(retry_after)
    after = api.call(key)
    assert after.status_code == 200, after.text
    assert after.headers["X-RateLimit-Remaining"] == str(KEY_LIMIT - 1)


def test_one_key_at_its_limit_does_not_block_another(api: LiveAPI) -> None:
    (busy, _), (quiet, _) = api.new_key(), api.new_key()
    assert [api.call(busy).status_code for _ in range(KEY_LIMIT + 1)][-1] == 429

    # Same client IP, different key.
    response = api.call(quiet)
    assert response.status_code == 200
    assert response.headers["X-RateLimit-Remaining"] == str(KEY_LIMIT - 1)


def test_callers_without_a_valid_key_share_a_small_limit_per_ip(api: LiveAPI) -> None:
    statuses = [api.call(None, "203.0.113.1").status_code]
    statuses.append(api.call("ink_not_a_real_key", "203.0.113.1").status_code)
    assert statuses == [401] * UNAUTHENTICATED_LIMIT

    blocked = api.call(None, "203.0.113.1")
    assert blocked.status_code == 429
    assert blocked.headers["X-RateLimit-Limit"] == str(UNAUTHENTICATED_LIMIT)
    assert api.call(None, "203.0.113.2").status_code == 401


def test_auth_database_error_uses_the_default_limit_not_the_anonymous_one(api: LiveAPI) -> None:
    """#149: a database error must not throttle a key holder like an anonymous caller."""
    key, _ = api.new_key()
    _execute(api.database_url, "ALTER TABLE api_keys RENAME TO api_keys_broken")
    try:
        during = [api.call(key, "203.0.113.3") for _ in range(AUTH_ERROR_LIMIT + 1)]
    finally:
        _execute(api.database_url, "ALTER TABLE api_keys_broken RENAME TO api_keys")

    # The key cannot be checked, so the call fails, but not with 429 ...
    assert all(r.status_code >= 500 for r in during[:-1]), [r.status_code for r in during]
    # ... until the default per-IP limit: limiting is never switched off.
    assert during[-1].status_code == 429
    assert during[-1].headers["X-RateLimit-Limit"] == str(AUTH_ERROR_LIMIT)

    # Back to the key's own limit, with nothing spent from it.
    recovered = api.call(key, "203.0.113.3")
    assert recovered.status_code == 200
    assert recovered.headers["X-RateLimit-Limit"] == str(KEY_LIMIT)
    assert recovered.headers["X-RateLimit-Remaining"] == str(KEY_LIMIT - 1)
