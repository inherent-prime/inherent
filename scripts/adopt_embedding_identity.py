#!/usr/bin/env python3
"""Operator entry point: stamp Weaviate collections that have no embedding
identity (#408).

Same command as ``python -m src.services.embedding_adoption`` inside the
ingestion container (``make adopt-embedding-identity``), run from a checkout.
Reads ``REPO_ROOT/.env`` and works against a local Compose stack as is. For any
other Weaviate, export ``WEAVIATE_URL`` and, unless its gRPC port is 50051,
``WEAVIATE_GRPC_PORT``.

Dry run by default. Run from the repository root:

    uv --project services/inh-ingestion-svc run python \\
        scripts/adopt_embedding_identity.py --all-workspaces

    uv --project services/inh-ingestion-svc run python \\
        scripts/adopt_embedding_identity.py --workspace-id ws_abc123 --apply

Exit code is 1 when any collection was refused, 0 otherwise.
"""

import sys
from pathlib import Path

from _operator_env import load_operator_env

REPO_ROOT = Path(__file__).resolve().parent.parent

if __name__ == "__main__":
    load_operator_env()
    sys.path.insert(0, str(REPO_ROOT / "services" / "inh-ingestion-svc"))

    from src.services.embedding_adoption import main

    sys.exit(main())
