"""Host-run operator scripts must reach a Compose stack through .env (#223)."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent

ENV = {
    "DATABASE_URL": "postgresql://postgres:5432@postgres:5432/knowledge_base",
    "WEAVIATE_URL": "http://weaviate:8080",
    "MONGODB_URI": "mongodb://mongodb:27017",
    "EMBEDDING_SERVICE_URL": "http://text-embeddings-inference:80",
}


@pytest.fixture
def operator_env(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "_operator_env", ROOT / "scripts" / "_operator_env.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # CI runs these tests in a bare pytest environment, without python-dotenv.
    dotenv = ModuleType("dotenv")
    dotenv.load_dotenv = lambda path: None
    monkeypatch.setitem(sys.modules, "dotenv", dotenv)
    monkeypatch.setattr(module, "_resolves", lambda host: False)
    environ = dict(ENV)
    # Only this module's view: pytest writes its own keys to the real one.
    monkeypatch.setattr(module, "os", SimpleNamespace(environ=environ))
    return module, environ


def test_compose_addresses_become_published_ports(operator_env) -> None:
    module, environ = operator_env
    module.load_operator_env()
    assert environ == {
        "DATABASE_URL": "postgresql://postgres:5432@localhost:15432/knowledge_base",
        "WEAVIATE_URL": "http://localhost:18080",
        "MONGODB_URI": "mongodb://localhost:27018",
        "EMBEDDING_SERVICE_URL": "http://localhost:18088",
        "WEAVIATE_GRPC_PORT": "15051",
    }


def test_other_deployments_and_containers_are_left_alone(operator_env, monkeypatch) -> None:
    module, environ = operator_env
    monkeypatch.setattr(module, "_resolves", lambda host: True)  # inside the network
    module.load_operator_env()
    assert environ == ENV

    monkeypatch.setattr(module, "_resolves", lambda host: False)
    remote = {"WEAVIATE_URL": "https://weaviate:8080.example.com", "DATABASE_URL": "postgresql://db/x"}
    environ.clear()
    environ.update(remote)
    module.load_operator_env()
    assert environ == remote


def test_exported_grpc_port_wins(operator_env) -> None:
    module, environ = operator_env
    environ["WEAVIATE_GRPC_PORT"] = "6000"
    module.load_operator_env()
    assert environ["WEAVIATE_GRPC_PORT"] == "6000"


@pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.release.yml"])
def test_ports_match_compose(operator_env, compose) -> None:
    module, _ = operator_env
    published = dict(
        re.findall(r'"127\.0\.0\.1:(\d+):(\d+)"', (ROOT / compose).read_text())
    )
    for service, host in module._COMPOSE_ADDRESSES.values():
        assert published[host.split(":")[1]] == service.split(":")[1]
    assert published[module._WEAVIATE_HOST_GRPC_PORT] == "50051"
