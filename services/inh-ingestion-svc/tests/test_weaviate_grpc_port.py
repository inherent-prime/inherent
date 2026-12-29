"""The Weaviate gRPC port is configurable (#223); Compose publishes 15051."""

from unittest.mock import MagicMock

import pytest

from src.config.settings import Settings
from src.services.weaviate import WeaviateService


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database needed: override the package-level autouse fixture."""
    yield


@pytest.mark.parametrize("api_key", [None, "key"])
@pytest.mark.parametrize(
    ("configured", "expected"), [({}, 50051), ({"WEAVIATE_GRPC_PORT": 15051}, 15051)]
)
def test_connect_uses_the_configured_grpc_port(monkeypatch, api_key, configured, expected) -> None:
    monkeypatch.delenv("WEAVIATE_GRPC_PORT", raising=False)
    connect = MagicMock()
    monkeypatch.setattr("weaviate.connect_to_custom", connect)
    settings = Settings(
        DATABASE_URL="postgresql://x/y",
        WEAVIATE_URL="http://localhost:18080",
        WEAVIATE_API_KEY=api_key,
        **configured,
    )

    WeaviateService(settings).connect(prepare=False)

    assert connect.call_args.kwargs["grpc_port"] == expected
