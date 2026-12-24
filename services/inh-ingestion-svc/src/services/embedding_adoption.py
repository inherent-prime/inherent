"""Bulk adoption of Weaviate collections that carry no embedding identity (#408).

Collections created before the embedding-identity guard (#311) have no stamp
naming the model that wrote their vectors, so new uploads into them fail with
``EmbeddingIdentityAdoptionRequiredError``. This command checks their vector
dimension against the configured model and writes the missing stamp.

Dry run by default. Runs inside the ingestion container, which already has the
right Weaviate and embedding settings:

    docker compose exec inh-ingestion-svc \\
        python -m src.services.embedding_adoption --all-workspaces [--apply]

The dimension is the only thing the stored vectors reveal. Two models with the
same dimension look identical, so ``--apply`` is the operator's statement that
the configured model is the one that wrote them.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from typing import Any

from inh_contracts.embedding.identity import decode_identity, encode_identity
from inh_contracts.embedding.provider import EmbeddingIdentity
from inh_contracts.naming import get_workspace_collection_name

from src.services.weaviate import WeaviateService

# Objects read per tenant. One vector is enough (Weaviate rejects a second
# dimension within a tenant); the rest cover objects stored without a vector.
_SAMPLE_SIZE = 10


@dataclass(frozen=True)
class AdoptionResult:
    """What was found, and done, for one collection."""

    collection: str
    # ok | adoptable | adopted | refused
    status: str
    detail: str


def _refusal(collection: Any, tenants: list[str] | None, dimension: int) -> str | None:
    """Why this collection must not be stamped, or None when every tenant agrees."""
    scopes: list[str | None] = [None] if tenants is None else [*tenants]
    for tenant in scopes:
        scope = collection if tenant is None else collection.with_tenant(tenant)
        where = "" if tenant is None else f" in tenant {tenant}"
        objects = scope.query.fetch_objects(
            limit=_SAMPLE_SIZE, include_vector=True, return_properties=[]
        ).objects
        found = {len(v) for obj in objects for v in obj.vector.values() if v}
        if objects and not found:
            return f"no vector to check among {len(objects)} sampled objects{where}"
        if found - {dimension}:
            return f"vector dimension {sorted(found)}{where}, configured model has {dimension}"
    return None


def adopt_collection(
    weaviate: WeaviateService, name: str, current: EmbeddingIdentity, *, apply: bool
) -> AdoptionResult:
    """Check one collection and, with ``apply``, stamp it. Never raises."""
    try:
        if weaviate.client is None:
            raise RuntimeError("Weaviate not connected")
        if not weaviate.client.collections.exists(name):
            return AdoptionResult(name, "refused", "collection does not exist")
        collection = weaviate.client.collections.get(name)
        config = collection.config.get()

        persisted = decode_identity(config.description)
        if persisted == current:
            return AdoptionResult(name, "ok", "already stamped")
        if persisted is not None:
            return AdoptionResult(
                name,
                "refused",
                f"stamped with {persisted.model_id} (dimension {persisted.dimension})",
            )

        multi_tenant = config.multi_tenancy_config is not None and (
            config.multi_tenancy_config.enabled
        )
        tenants = sorted(collection.tenants.get()) if multi_tenant else None
        reason = _refusal(collection, tenants, current.dimension)
        if reason:
            return AdoptionResult(name, "refused", reason)

        scope = "dimension matches" + ("" if tenants is None else f" in {len(tenants)} tenant(s)")
        if not apply:
            return AdoptionResult(name, "adoptable", scope)
        # Older collections also lack newer properties; add them in the same pass.
        # Stamping without them would report success while search still fails.
        if not weaviate._reconcile_collection_properties(name):
            return AdoptionResult(
                name, "refused", "missing properties could not be added; not stamped, run again"
            )
        collection.config.update(description=encode_identity(current))
        return AdoptionResult(name, "adopted", scope)
    except Exception as exc:  # noqa: BLE001 -- one bad collection must not stop the rest
        return AdoptionResult(name, "refused", f"could not be checked: {exc}")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="adopt_embedding_identity",
        description="Stamp Weaviate collections that have no embedding identity (#408).",
    )
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--workspace-id", action="append", metavar="ID", help="Repeatable.")
    scope.add_argument("--all-workspaces", action="store_true")
    parser.add_argument(
        "--apply", action="store_true", help="Write the stamps. Without it, only report."
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Command entry point. Exit code 1 when any collection was refused."""
    args = _parse_args(argv)

    from src.config.settings import get_settings
    from src.services.embedder import get_active_embedding_identity

    current = get_active_embedding_identity()
    weaviate = WeaviateService(get_settings())
    # Plain connection: a dry run must not create or stamp anything, and the
    # normal one refuses to start on an unstamped legacy collection.
    weaviate.connect(prepare=False)
    try:
        names = (
            weaviate.list_chunk_collections()
            if args.all_workspaces
            else [get_workspace_collection_name(w) for w in args.workspace_id]
        )
        print(f"Configured model: {current.model_id} (dimension {current.dimension})")
        results = [adopt_collection(weaviate, n, current, apply=args.apply) for n in names]
    finally:
        weaviate.disconnect()

    for result in results:
        print(f"{result.status.upper():<10} {result.collection}: {result.detail}")
    counts = {s: sum(r.status == s for r in results) for s in ("ok", "adoptable", "adopted")}
    refused = sum(r.status == "refused" for r in results)
    print(
        f"{len(results)} collection(s): {counts['ok']} ok, {counts['adoptable']} adoptable, "
        f"{counts['adopted']} adopted, {refused} refused"
    )
    if counts["adoptable"]:
        print(
            f"Dry run. If {current.model_id} wrote these vectors, run again with --apply. "
            "The dimension alone cannot prove that."
        )
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
