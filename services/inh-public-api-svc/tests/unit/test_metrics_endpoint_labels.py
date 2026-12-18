"""HTTP metrics never take label values from user input (#405).

Raw paths and method tokens are attacker-controlled: N distinct scanner probes
must not create N new series. And /metrics lives on its own listener, never
the public API app.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry, Counter
from starlette.responses import PlainTextResponse

from src.middleware.audit_logging import AuditLoggingMiddleware


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(AuditLoggingMiddleware)

    @app.get("/t405/items/{item_id}")
    async def get_item(item_id: str):
        return {"id": item_id}

    async def plain(_request):
        return PlainTextResponse("ok")

    # Plain Starlette route, the way /mcp is registered (no scope["route"]).
    app.add_route("/t405/plain", plain, methods=["POST"])
    return TestClient(app)


def test_labels_are_bounded_route_templates_and_methods():
    counter = Counter(
        "http_requests_total",
        "isolated",
        ["method", "endpoint", "status_code"],
        registry=CollectorRegistry(),
    )
    client = _client()
    with (
        patch("src.services.metrics.REQUEST_COUNT", counter),
        patch("src.middleware.audit_logging.settings") as s,
    ):
        s.audit_log_enabled = True
        for i in range(25):
            client.get(f"/t405/probe-{i}/.env")
            client.get(f"/t405/items/value-{i}")
        client.post("/t405/plain")
        client.get("/t405/plain")  # wrong method on a plain route
        client.request("FOO", "/t405/items/x")  # non-standard method token

    samples = {
        (x.labels["method"], x.labels["endpoint"], x.labels["status_code"]): x.value
        for family in counter.collect()
        for x in family.samples
        if x.name == "http_requests_total"
    }
    assert samples == {
        ("GET", "unmatched", "404"): 25,
        ("GET", "/t405/items/{item_id}", "200"): 25,
        ("POST", "/t405/plain", "200"): 1,
        ("GET", "/t405/plain", "405"): 1,
        ("OTHER", "/t405/items/{item_id}", "405"): 1,
    }


def test_public_app_serves_no_metrics_route():
    from src.main import create_app

    paths = {getattr(route, "path", None) for route in create_app().routes}
    assert "/metrics" not in paths


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_metrics_listener_starts_only_when_enabled(enabled):
    import src.main as main

    with (
        patch.object(main, "create_app"),
        patch.object(main.uvicorn.Server, "serve", new=AsyncMock()),
        patch("prometheus_client.start_http_server") as start,
        patch.object(main.settings, "metrics_enabled", enabled),
        patch.object(main.settings, "metrics_port", 9191),
    ):
        await main.run_api_server()

    if enabled:
        start.assert_called_once_with(9191)
    else:
        start.assert_not_called()
