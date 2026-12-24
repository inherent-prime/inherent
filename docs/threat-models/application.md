# Threat model: the whole application

**Check every PR against this page and the [PR security checklist](pr-checklist.md).**

- **What we protect:** one workspace's documents, memories and keys from everyone else.
- **Core rule:** the workspace is the wall. Anything that crosses it without permission is the worst failure we have.
- **Default:** when a check cannot be made, refuse.

This page never lists an unfixed, exploitable flaw. Report those privately, see the
[security policy](../community/security.md).

## What an attacker wants

| Asset | Where it lives |
|---|---|
| Document and memory text | PostgreSQL, Weaviate, object storage, Temporal history, Valkey streams |
| API keys (stored as SHA-256 hashes) | PostgreSQL `api_keys` |
| Who may enter which workspace | MongoDB |
| Search queries and result snippets | MongoDB `audit_logs`, PostgreSQL `eval_query_events` |
| Service secrets | Environment variables |
| Published images and packages | GHCR, PyPI |

## Who attacks

| Actor | Starts with |
|---|---|
| Stranger | Network access to the public API |
| Tenant | A valid key for their own workspace |
| Viewer | Read-only access to a shared workspace |
| Content author | A file or conversation turn that someone else stores |
| Compromised agent | A real key and instructions from a poisoned document |
| Insider on the internal network | A path to the ingestion API or a datastore |
| Contributor or upstream package | Code that runs in CI or ships in an image |

## Where trust changes

```mermaid
flowchart LR
    C[Client or agent] -->|"B1: key or OAuth token"| P[Public API and MCP]
    P -->|"B2: events and files"| Q[Valkey, object storage]
    Q --> I[Ingestion]
    A[Operator] -->|"B3: shared service key"| I
    P --> D[(PostgreSQL, MongoDB, Weaviate)]
    I --> D
    P -->|"B4: retrieved text"| L[Caller's LLM]
    G[Pull request] -->|"B5: CI and release"| R[Images and packages]
```

| Boundary | Rule |
|---|---|
| B1 | Nothing from the caller is trusted. Identity comes only from the key or token |
| B2 | File content stays hostile after upload. Ingestion parses it as such |
| B3 | Internal only. The key proves "a trusted service", not "may use this workspace" |
| B4 | Retrieved text is data, never instructions |
| B5 | A PR's code is untrusted until reviewed and merged |

## Threats

Ids are permanent. Add new ones at the end and never reuse one.

### T1 — One tenant reaches another's data

- **How:** guessed ids, a missing workspace filter, or an id accepted from the request without a check.
- **Controls:** one scoping function for REST and MCP (`get_authorized_workspace_ids` in `src/services/auth.py`), viewers dropped from writes, the same 404 for "missing" and "not yours", a Weaviate tenant per workspace, ownership checks in ingestion (`src/api/ownership.py`).
- **Tests:** `services/inh-public-api-svc/tests/security/`, `services/inh-ingestion-svc/tests/test_ingestion_ownership.py`.
- **Accepted risk:** the ingestion key is not tied to a workspace. Whoever holds it can act on all of them, so B3 must stay internal.

### T2 — Stolen or over-powered credentials

- **How:** a leaked key, a read key that can write, a forged token, or a key that works after revocation.
- **Controls:** keys stored hashed, expiry and status checked on each use, permissions per route and tool, OAuth limited to RS256/ES256 with a required audience, constant-time comparison of the ingestion key.
- **Accepted risk:** an `ink_` key is a bearer secret. Whoever has it can use it until it is revoked.

### T3 — Secrets or private text leak

- **How:** text in logs, errors, metrics, workflow history, or credentials pasted into a conversation.
- **Controls:** conversation turns are redacted before storage as chunks, and a turn that fails redaction is dropped. Error bodies are generic. Metrics use route templates and run on their own port.
- **Accepted risk:** redaction matches patterns, so it misses some secrets. It covers conversations, not uploaded documents. Raw turns pass through Valkey and Temporal history first, so both must stay internal. Audit events keep query text on purpose.

### T4 — Deleted data survives

- **How:** a delete or purge misses a store, or reports success without checking.
- **Controls:** a document delete covers PostgreSQL, Weaviate and object storage. A workspace purge counts what is left in each store it covers, and ingestion refuses writes to that workspace.
- **Known gap:** a workspace purge does not delete the original uploads ([#464](https://github.com/inherent-prime/inherent/issues/464)).
- **Accepted risk:** backups and copies held by consumers are outside the engine.

### T5 — Hostile input breaks a parser, a query or the network edge

- **How:** a decompression bomb, an XML entity bomb, query injection, path traversal, or a URL that points at an internal host (SSRF).
- **Controls:** type and size checks at upload, `defusedxml`, limits on spreadsheets, slides and images, sanitized file names, bound SQL parameters, escaped GraphQL values and checked names, storage paths tied to the workspace. Fetching by URL is off by default and refuses internal addresses.

### T6 — Stored text steers an AI agent

- **How:** a document holds instructions or false facts that rank well.
- **Controls:** a `content_risk` signal on each result. Full analysis: [RAG poisoning](rag-poisoning-injection.md).
- **Accepted risk:** the signal does not block. The calling application must keep retrieved text apart from its instructions.

### T7 — One caller exhausts the service

- **How:** floods, huge requests, expensive files, or unlimited writes.
- **Controls:** rate limits per key and per IP, upload size limits, capped search fan-out, optional per-identity quotas, extraction timeouts.
- **Accepted risk:** without `REDIS_URL`, limits count per process. Quotas are unlimited by default and allow calls when their backend is down. The reverse proxy must limit request size.

### T8 — Tampered code or build

- **How:** a malicious dependency, action or base image, or a workflow that runs PR text as code.
- **Controls:** lockfiles, read-only workflow permissions by default, PyPI trusted publishing, Bandit, event values passed through `env:`.

### T9 — Unsafe deployment

- **How:** development defaults in production, an exposed datastore, or no TLS.
- **Controls:** the release stack requires its secrets, host ports bind to loopback, API docs exist only in development, the admin API is off by default.
- **Accepted risk:** the stack has no TLS, and its bundled MongoDB, Valkey and Temporal have no authentication. Follow [production hardening](../deploy/production.md).

### T10 — Abuse leaves no trace

- **How:** an action with no audit event, or a caller who fakes their IP address.
- **Controls:** a request log on every call, an [audit event](../reference/audit-log.md) for every retrieval including denied MCP calls, forwarded IP headers believed only from `TRUSTED_PROXIES`.
- **Accepted risk:** audit events are best effort and never block a request.

## Keep it current

Update this page in the same PR when a change adds an entry point, a datastore, an
external service or a new kind of credential, or when it changes a control or an accepted risk.
