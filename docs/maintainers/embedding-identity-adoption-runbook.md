---
search:
  exclude: true
---

# Runbook: Adopt Collections Without an Embedding Identity (#408)

Each Weaviate collection stores the model that wrote its vectors (the
[model-identity guard](../reference/configuration.md#embedding-provider-model-identity-guard),
#311). Collections created before that guard have no such stamp. Uploads into
them fail with `EmbeddingIdentityAdoptionRequiredError` and end up in
`dead_letter_jobs`. Search still works.

## 1. Detect

Ingestion logs this warning when it starts:

```text
embedding_identity_unstamped_collections count=3 examples=[...]
```

## 2. Check

A dry run is the default. It writes nothing to the collections.

```bash
make adopt-embedding-identity ALL_WORKSPACES=1
make adopt-embedding-identity WORKSPACE_ID=<workspace_id>

# Without a checkout (release images, Kubernetes): in the ingestion container
python -m src.services.embedding_adoption --all-workspaces
```

| Result | Meaning |
|---|---|
| `OK` | Already stamped with the configured model |
| `ADOPTABLE` | No stamp; every tenant's vectors have the configured dimension |
| `REFUSED` | Not stamped by this command; the line says why |

A collection name is `Workspace_` plus the workspace id in base32. To decode it:

```bash
python -c 'import base64,sys; n=sys.argv[1]; print(base64.b32decode(n+"="*(-len(n)%8)).decode())' <part after Workspace_>
```

Exit code is `1` when anything was refused, else `0`.

The check reads up to 10 objects per tenant. Weaviate wakes an inactive tenant
to read it.

## 3. Apply

⚠️ The dimension cannot tell two models of the same size apart. Apply only when
you know that `EMBEDDING_MODEL_ID` is the model that wrote the existing
vectors. If you changed models since, stop: those collections need a re-embed.

```bash
make adopt-embedding-identity ALL_WORKSPACES=1 APPLY=1
# or: python -m src.services.embedding_adoption --all-workspaces --apply
```

Only the value `1` turns on `APPLY` or `ALL_WORKSPACES`; `APPLY=0` is a dry run.

This stamps each `ADOPTABLE` collection and adds chunk properties that older
collections lack. It is safe to run again. Uploads work right away. If the
legacy `DocumentChunk` collection was unstamped, ingestion could not connect to
Weaviate at all; it reconnects on the next document. The public API applies the
guard to an adopted collection after its next restart.

## 4. Handle refusals

- **Another vector dimension, or stamped with another model** — the configured
  model did not write these vectors. Fix `EMBEDDING_MODEL_ID` /
  `EMBEDDING_DIM`, or re-embed the workspace.
- **No vector to check** — the sampled objects were stored without vectors.
  Re-ingest them.
- **Missing properties could not be added** — a Weaviate error, printed above
  the result. Nothing was stamped; run the command again.
- **Could not be checked** — Weaviate returned an error; the line includes it.

## 5. Recover failed uploads

Resubmit the documents that failed before adoption, for example with
`POST /v1/documents/{id}/refresh`.

`scripts/adopt_embedding_identity.py` is the same command, run on the host from
a checkout. See
[Running from the host](index-consistency-runbook.md#running-from-the-host).
