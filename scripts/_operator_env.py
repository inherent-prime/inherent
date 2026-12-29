"""Environment for operator scripts that run on the host, not in a container."""

from __future__ import annotations

import os
import re
import socket
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Compose service address -> the host port docker-compose.yml (and the release
# file) publishes for it. tests/test_operator_env.py checks these stay in step.
_COMPOSE_ADDRESSES = {
    "DATABASE_URL": ("postgres:5432", "localhost:15432"),
    "WEAVIATE_URL": ("weaviate:8080", "localhost:18080"),
    "MONGODB_URI": ("mongodb:27017", "localhost:27018"),
    "EMBEDDING_SERVICE_URL": ("text-embeddings-inference:80", "localhost:18088"),
}
_WEAVIATE_HOST_GRPC_PORT = "15051"


def _resolves(host: str) -> bool:
    try:
        socket.getaddrinfo(host, None)
    except OSError:
        return False
    return True


def load_operator_env(env_path: Path = REPO_ROOT / ".env") -> None:
    """Load ``.env`` into ``os.environ`` before any service import.

    Service settings are read at import time, so call this first. Variables
    already exported win. ``.env`` names Compose services (``weaviate:8080``),
    which only containers can resolve; from the host those addresses are
    switched to the ports Compose publishes.
    """
    from dotenv import load_dotenv

    exported_grpc_port = "WEAVIATE_GRPC_PORT" in os.environ
    load_dotenv(env_path)
    for name, (service, published) in _COMPOSE_ADDRESSES.items():
        value = os.environ.get(name, "")
        # The address sits right after "//" or the credentials' "@".
        address = re.compile(rf"(?<=[/@]){re.escape(service)}(?=/|\?|$)")
        if not address.search(value) or _resolves(service.split(":")[0]):
            continue
        os.environ[name] = address.sub(published, value)
        print(f"{name}: using {published} instead of {service} (running on the host)")
        if name == "WEAVIATE_URL" and not exported_grpc_port:
            os.environ["WEAVIATE_GRPC_PORT"] = _WEAVIATE_HOST_GRPC_PORT
