#!/usr/bin/env python3
"""Operator entry point: stamp Weaviate collections that have no embedding
identity (#408).

Same command as ``python -m src.services.embedding_adoption`` inside the
ingestion container, for deployments operated from a checkout. Needs Weaviate's
HTTP address in ``WEAVIATE_URL`` and its gRPC port 50051 on the same host, so
for Docker Compose use ``make adopt-embedding-identity`` instead.

Dry run by default. Run from the repository root:

    uv --project services/inh-ingestion-svc run python \\
        scripts/adopt_embedding_identity.py --all-workspaces

    uv --project services/inh-ingestion-svc run python \\
        scripts/adopt_embedding_identity.py --workspace-id ws_abc123 --apply

Exit code is 1 when any collection was refused, 0 otherwise.
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

if __name__ == "__main__":
    from dotenv import load_dotenv

    # Exported variables win over .env, as in the other operator scripts.
    load_dotenv(REPO_ROOT / ".env")
    sys.path.insert(0, str(REPO_ROOT / "services" / "inh-ingestion-svc"))

    from src.services.embedding_adoption import main

    sys.exit(main())
