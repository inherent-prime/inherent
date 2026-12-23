"""Both ways to start the workers must warn about unstamped collections (#408).

``run_worker`` serves SERVICE_MODE=worker; ``TemporalWorkerManager.start`` serves
the standalone API.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.config.settings import Settings
from src.services import weaviate as weaviate_module
from src.temporal import shared_services, worker


class _StopHereError(Exception):
    """Ends startup right after the part under test."""


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database needed: override the package-level autouse fixture."""
    yield


@pytest.fixture
def warnings(monkeypatch):
    client = MagicMock()
    client.collections.list_all.return_value = {"Workspace_A": MagicMock(description=None)}
    monkeypatch.setattr("weaviate.connect_to_custom", lambda **kw: client)
    monkeypatch.setattr(
        weaviate_module.WeaviateService, "_ensure_legacy_collection_exists", lambda self: None
    )
    seen: list[str] = []
    monkeypatch.setattr(weaviate_module.logger, "warning", lambda event, **kw: seen.append(event))
    monkeypatch.setattr(shared_services, "_weaviate_service", None)
    monkeypatch.setattr(worker, "_cleanup_stale_staging", AsyncMock(side_effect=_StopHereError))
    yield seen
    shared_services.shutdown()


@pytest.mark.parametrize("entry", ["run_worker", "standalone API"])
async def test_startup_warns(warnings, entry) -> None:
    settings = Settings(DATABASE_URL="postgresql://x/y", WEAVIATE_URL="http://localhost:8080")
    start = (
        worker.run_worker(settings)
        if entry == "run_worker"
        else worker.TemporalWorkerManager(settings).start()
    )
    with pytest.raises(_StopHereError):
        await start

    assert warnings == ["embedding_identity_unstamped_collections"]
