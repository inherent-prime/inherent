"""Bulk adoption of unstamped collections (#408): what gets stamped, what is refused."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from inh_contracts.embedding.identity import encode_identity
from inh_contracts.embedding.provider import EmbeddingIdentity

from src.config.settings import Settings
from src.services import embedding_adoption
from src.services import weaviate as weaviate_module
from src.services.embedding_adoption import adopt_collection
from src.services.weaviate import WeaviateService

CURRENT = EmbeddingIdentity(model_id="BAAI/bge-small-en-v1.5", dimension=3)
OTHER = EmbeddingIdentity(model_id="other-model", dimension=3)


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database needed: override the package-level autouse fixture."""
    yield


def _objects(*dimensions: int) -> MagicMock:
    """Sampled objects; dimension 0 is an object stored without a vector."""
    return MagicMock(
        objects=[MagicMock(vector={"default": [0.1] * d} if d else {}) for d in dimensions]
    )


def _service(tenants: dict[str, MagicMock] | None, description: str | None = None):
    """A service with one collection. ``tenants=None`` means not multi-tenant."""
    service = WeaviateService(
        Settings(DATABASE_URL="postgresql://x/y", WEAVIATE_URL="http://localhost:8080")
    )
    service.client = MagicMock()
    collection = service.client.collections.get.return_value
    collection.config.get.return_value = MagicMock(
        description=description,
        multi_tenancy_config=MagicMock(enabled=tenants is not None),
        properties=[],
    )
    if tenants is not None:
        collection.tenants.get.return_value = dict.fromkeys(tenants)

        def with_tenant(name):
            scope = MagicMock()
            scope.query.fetch_objects.return_value = tenants[name]
            return scope

        collection.with_tenant.side_effect = with_tenant
    return service, collection


def test_dry_run_reports_and_writes_nothing() -> None:
    service, collection = _service({"a": _objects(3), "b": _objects(3)})

    result = adopt_collection(service, "Workspace_x", CURRENT, apply=False)

    assert (result.status, result.detail) == ("adoptable", "dimension matches in 2 tenant(s)")
    collection.config.update.assert_not_called()
    collection.config.add_property.assert_not_called()


def test_apply_stamps_and_adds_missing_properties() -> None:
    service, collection = _service({"a": _objects(3)})

    assert adopt_collection(service, "Workspace_x", CURRENT, apply=True).status == "adopted"

    collection.config.update.assert_called_once_with(description=encode_identity(CURRENT))
    collection.config.add_property.assert_called()


def test_not_stamped_when_a_missing_property_cannot_be_added() -> None:
    """A stamp would make every later run say OK while search still fails."""
    service, collection = _service({"a": _objects(3)})
    collection.config.add_property.side_effect = RuntimeError("timeout")

    result = adopt_collection(service, "Workspace_x", CURRENT, apply=True)

    assert result.status == "refused"
    assert "properties could not be added" in result.detail
    collection.config.update.assert_not_called()


def test_second_run_changes_nothing() -> None:
    service, collection = _service({"a": _objects(3)}, encode_identity(CURRENT))

    assert adopt_collection(service, "Workspace_x", CURRENT, apply=True).status == "ok"
    collection.config.update.assert_not_called()


@pytest.mark.parametrize(
    ("tenants", "description", "detail"),
    [
        ({"a": _objects(3), "b": _objects(4)}, None, "vector dimension [4] in tenant b"),
        ({"a": _objects(0, 0)}, None, "no vector to check among 2 sampled objects"),
        ({"a": _objects(3)}, encode_identity(OTHER), "stamped with other-model"),
    ],
    ids=["one tenant has another dimension", "no vectors", "stamped with another model"],
)
def test_refuses_what_it_cannot_confirm(tenants, description, detail) -> None:
    service, collection = _service(tenants, description)

    result = adopt_collection(service, "Workspace_x", CURRENT, apply=True)

    assert result.status == "refused"
    assert detail in result.detail
    collection.config.update.assert_not_called()


def test_legacy_collection_without_tenants_is_checked_too() -> None:
    service, collection = _service(None)
    collection.query.fetch_objects.return_value = _objects(4)

    assert adopt_collection(service, "DocumentChunk", CURRENT, apply=True).status == "refused"


def test_empty_collection_is_adoptable() -> None:
    service, _ = _service({"a": _objects()})

    assert adopt_collection(service, "Workspace_x", CURRENT, apply=False).status == "adoptable"


def test_unreadable_or_missing_collection_is_refused_not_raised() -> None:
    service, collection = _service({})
    collection.config.get.side_effect = RuntimeError("boom")
    assert adopt_collection(service, "Workspace_x", CURRENT, apply=True).status == "refused"

    service.client.collections.exists.return_value = False
    assert "does not exist" in adopt_collection(service, "W", CURRENT, apply=True).detail


@pytest.fixture
def command(monkeypatch):
    """Run main() against a mocked Weaviate."""
    unstamped = MagicMock(description=None)
    service, collection = _service({"a": _objects(3)})
    service.client.collections.list_all.return_value = {
        "Workspace_A": unstamped,
        "DocumentChunk": unstamped,
        "SomeoneElses": unstamped,
    }
    service.connect = MagicMock()
    monkeypatch.setattr(embedding_adoption, "WeaviateService", lambda settings: service)
    monkeypatch.setattr("src.config.settings.get_settings", lambda: service.settings)
    monkeypatch.setattr("src.services.embedder.get_active_embedding_identity", lambda: CURRENT)
    return service, collection


def test_command_defaults_to_dry_run_over_chunk_collections(command, capsys) -> None:
    service, collection = command

    assert embedding_adoption.main(["--all-workspaces"]) == 0

    out = capsys.readouterr().out
    assert "2 collection(s): 0 ok, 2 adoptable, 0 adopted, 0 refused" in out
    assert "--apply" in out
    assert "SomeoneElses" not in out
    collection.config.update.assert_not_called()
    service.connect.assert_called_once_with(prepare=False)


def test_command_exits_1_when_something_is_refused(command) -> None:
    service, _ = command
    service.client.collections.exists.return_value = False

    assert embedding_adoption.main(["--workspace-id", "ws-1", "--apply"]) == 1


def test_command_needs_an_explicit_scope() -> None:
    with pytest.raises(SystemExit):
        embedding_adoption.main(["--apply"])


def _warnings(monkeypatch, service) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        weaviate_module.logger, "warning", lambda event, **kw: seen.append((event, kw))
    )
    monkeypatch.setattr("weaviate.connect_to_custom", lambda **kw: service.client)
    monkeypatch.setattr(service, "_ensure_legacy_collection_exists", MagicMock())
    return seen


def test_connect_warns_about_unstamped_collections(monkeypatch) -> None:
    service, _ = _service({})
    service.client.collections.list_all.return_value = {
        "Workspace_A": MagicMock(description=None),
        "Workspace_B": MagicMock(description=encode_identity(CURRENT)),
        "SomeoneElses": MagicMock(description=None),
    }
    seen = _warnings(monkeypatch, service)

    service.connect()

    [(event, fields)] = seen
    assert event == "embedding_identity_unstamped_collections"
    assert (fields["count"], fields["examples"]) == (1, ["Workspace_A"])


def test_connect_survives_a_failed_check(monkeypatch) -> None:
    service, _ = _service({})
    service.client.collections.list_all.side_effect = RuntimeError("schema unavailable")
    _warnings(monkeypatch, service)

    service.connect()

    service._ensure_legacy_collection_exists.assert_called_once()


def test_plain_connection_prepares_nothing(monkeypatch) -> None:
    service, _ = _service({})
    _warnings(monkeypatch, service)

    service.connect(prepare=False)

    service.client.collections.list_all.assert_not_called()
    service._ensure_legacy_collection_exists.assert_not_called()
