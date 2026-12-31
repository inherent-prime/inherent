# MCP tools reference

The public API service ships an MCP server (`inherent-knowledge-base`) on
**two transports** — stdio and Streamable HTTP — exposing the same
capabilities as the REST API with matching permission enforcement and
failure behavior. Both transports derive from the exact same `_TOOLS`
registry (`src/mcp_server/server.py`), so the advertised surface cannot drift
from the enforced one on either transport.

## Transports

### Streamable HTTP (customer-facing, #220)

`POST /mcp` is mounted on the SAME app/port as the REST API
(`inh-public-api-svc`) — no separate process, no database credentials on
the client side. This is the transport SaaS customers use:

```bash
claude mcp add --transport http inherent https://api.inherent.sh/mcp \
  --header "X-API-Key: ink_..."
```

- **Auth: header, not schema.** The API key comes from the `X-API-Key` or
  `Authorization: Bearer` request header — the SAME dependency REST routes
  use (`get_api_key_info` in `src/services/auth.py`) — and **`api_key` is
  removed from every tool's schema** on this transport. An agent that sees
  `api_key` in a schema will hunt for the secret and may echo it into
  context, logs, or transcripts; routing auth through the header instead of
  a tool argument removes that surface entirely. Missing/invalid/expired
  keys get the same 401 REST returns, before any JSON-RPC request is even
  parsed.
- **Tool surface: 17 of 21.** `verify_claim`, `search_memory`,
  `get_citations`, and `report_feedback` are not advertised and cannot be
  called by name over HTTP
  (see [Surface difference](#surface-difference-http-vs-stdio) below) —
  unchanged on stdio.
- Rides the REST app's existing middleware stack — CORS, security headers,
  request-level audit logging, and **rate limiting** all apply to `/mcp` the
  same way they apply to `/v1/*`, by construction (no second copy to keep in
  sync). Separately, every retrieval-returning tool call (both API-key and
  OAuth callers, stdio and HTTP alike) also publishes its own query-level
  audit event — see [Audit log](audit-log.md) (#393).
- Stateless: every call (`initialize`, `tools/list`, `tools/call`) is one
  independent HTTP request; the key is re-validated on every call.
- Tool errors set `isError: true` with a machine-branchable `error_class` in
  `structuredContent` (e.g. `authorization_failed`, `not_found`,
  `validation_error`, `unknown_tool`, `internal_error`, `quota_exceeded`)
  instead of the plain prose stdio still returns.
- A successful call whose text embeds a fenced ```json `structured` block
  also returns that same object as `structuredContent`, on both transports
  (#409). The text content is unchanged. `get_document`, `upload_document`,
  `report_feedback` and `get_retrieval_health` return JSON text only.

### Per-identity entitlements and quotas (#309)

Permission (`read`/`search`/`write`) answers "can this key ever call this
tool"; entitlements answer "has this identity got budget left today" — a
separate question, checked after permission and before the tool handler
runs, for **both** the API-key and the OAuth (#295) call paths. Limits are
read from the resolved identity (`Principal.principal_type` +
`principal_id`, not from a second identity notion), via a pluggable
`EntitlementsProvider` (`src/services/entitlements.py`) — this repo ships
only `NullEntitlementsProvider`, which returns *unlimited* for every
principal. **No plan names or tier values live in this repo**; a
deployment that wants enforcement wires its own provider in
(`set_entitlements_provider`) reading a local table or an external billing
service. An API-key caller with no entitlement record configured — the
default for every self-hosted deployment and every SaaS caller until an
operator configures one — is completely unaffected: no rate-limiter or
database call happens at all.

Four limits, all optional (absent = unlimited):

| Limit | Meaning | Checked on |
| --- | --- | --- |
| `calls_per_minute` | Burst ceiling | every tool call |
| `calls_per_month` | Total tool calls | every tool call |
| `writes_per_day` | Calls to `permission: "write"` tools | write tools only |
| `max_documents` | Existing-document cap | `upload_document`, and `remember` when it starts a new conversation |

`max_documents` is deliberately checked only against the tools that can
increase a workspace's document count — `upload_document`, and `remember`
when it creates a new conversation (no `conversation_id`, or one with no
stored conversation yet; appending to an existing one is not counted) — never
against `delete_document` or `refresh_stale_source`. Both of those also
carry `permission: "write"` (so `writes_per_day` still counts them), but
blocking `delete_document` at the cap would trap a caller with no way back
under it.

A denial is the SAME `isError: true` / `structuredContent.error_class`
shape every other rejection on this transport uses (`error_class:
"quota_exceeded"`), naming the limit hit (`limit`), its configured value
(`limit_value`), the Unix-timestamp reset time (`reset_at` — `null` for
`max_documents`, which has no time window), and an operator-configured
`upgrade_url` when one is set. Like `insufficient_scope` above, this is a
JSON-RPC-level result at HTTP **200**, not a transport-level 429 — the same
`StreamableHTTPSessionManager(json_response=True)` constraint applies.

**Fail-open vs. fail-closed.** A genuinely-observed over-limit is rejected
(fail closed). An *infrastructure* failure while checking a limit — the
entitlements provider raising, the rate-limiter's backend (Redis or
in-memory) raising, the `max_documents` document-count query raising — is
logged loudly (`logger.error`, not swallowed) and the call is **allowed**
(fail open): a metering-store blip must never lock out every caller on the
box, which would be worse than the abuse the feature prevents.

**Metering.** Per-call usage is published via a fire-and-forget
`asyncio.create_task` (`quotas.publish_usage_event`) after the quota
decision — never awaited by the dispatcher, so a slow or failing metering
sink adds no latency to, and can never fail, a tool call. The three
time-windowed limits above reuse #213's own `TokenBucketRateLimiter`
(Redis-backed when `REDIS_URL` is set, in-memory otherwise) as their
enforcement counter — that check-and-consume call IS synchronous (the
decision cannot be made without it), the same tradeoff #213's
`RateLimitingMiddleware` already makes for every request on this app, on
the same sub-millisecond backend operation.

### OAuth 2.1 resource-server discovery (hosted only, #295)

`/mcp`'s auth is `X-API-Key` / `Bearer ink_...` only, by default -- nothing
below changes unless `OAUTH_ENABLED=true` is set (default **false**). A
self-hosted deployment should leave this off: turning it on advertises
`OAUTH_AUTHORIZATION_SERVER` as a trusted issuer for this resource, so it
must only ever be set to an authorization server the operator actually
runs (or, for the hosted SaaS deployment, Clerk).

With `OAUTH_ENABLED=true`:

- `GET /.well-known/oauth-protected-resource` serves an
  [RFC 9728](https://datatracker.ietf.org/doc/html/rfc9728)
  protected-resource metadata document naming `OAUTH_AUTHORIZATION_SERVER`
  and the minimal `OAUTH_SCOPES_SUPPORTED` catalogue (default `["kb:read",
  "kb:search"]` -- write access is never advertised upfront; it arrives via
  an `insufficient_scope` step-up on the specific tool that needs it,
  returned as a JSON-RPC `tools/call` result -- `isError: true`,
  `structuredContent.error: "insufficient_scope"`, `structuredContent.scope`
  naming what is missing -- at HTTP **200**, not a transport-level 403: the
  Streamable HTTP transport always answers a parsed `tools/call` with 200,
  so a per-tool scope check, which only runs once the request body has been
  parsed, has no way to change the surrounding HTTP status. A true HTTP 403
  challenge is reserved for connection-level rejection below, which runs
  before the body is parsed at all).
  This route does not exist at all when OAuth is disabled (a request 404s
  exactly as if the route were never registered, because it wasn't).
- An unauthenticated `/mcp` request's 401 carries a combined
  `WWW-Authenticate` header advertising BOTH schemes --
  `ApiKey, Bearer resource_metadata="...", scope="kb:read kb:search"` --
  never silently dropping the `ApiKey` challenge existing clients rely on.
- `Authorization: Bearer <token>` is treated as an OAuth access token only
  when the token does NOT start with the `ink_` API-key prefix; a `Bearer
  ink_...` value keeps resolving through the unchanged API-key path.
  Presented tokens are verified against `OAUTH_AUTHORIZATION_SERVER`'s
  published JWKS: signature, `iss`, `exp`, and -- non-negotiably, per
  [RFC 8707 Sec 2](https://datatracker.ietf.org/doc/html/rfc8707#section-2)
  -- that `aud` contains `OAUTH_RESOURCE_IDENTIFIER`. A token for any other
  resource is rejected outright, not merely logged about. An expired token
  always comes back as 401 (never 403), so a client's silent-refresh path
  can key off status code alone.
- Config: `OAUTH_ENABLED`, `OAUTH_AUTHORIZATION_SERVER`,
  `OAUTH_RESOURCE_IDENTIFIER`, `OAUTH_SCOPES_SUPPORTED`, `OAUTH_JWKS_URL`
  (optional override; defaults to
  `<OAUTH_AUTHORIZATION_SERVER>/.well-known/jwks.json`),
  `OAUTH_JWKS_CACHE_SECONDS` -- see `src/config/settings.py` for the full
  field docs.
- **Scope of #295**: this issue is the resource-server contract only
  (discovery + the 401 challenge shape + the insufficient-scope JSON-RPC
  shape + token verification) -- it deliberately shipped with NO way for a
  verified OAuth caller to execute a tool, since mapping the token's `sub`
  to an Inherent user/workspace was explicitly out of scope ("the identity
  link the commercial platform owns, not this repo"). The inherent#392
  follow-up below closes that gap with a minimal, generic, config-first
  version in the engine, so read that section before assuming `tools/call`
  is still a permanent "not yet available" for every OAuth caller -- it no
  longer is, once an operator links an identity.

### Per-workspace tool profiles (#392)

A caller whose request resolves to EXACTLY ONE authorized workspace, and
that workspace is bound to a vertical pack declaring `tools:` (see
[vertical-packs.md](./vertical-packs.md#mcp-tool-profiles-inherent392)), gets
those tool profiles listed and callable alongside the built-in surface above
-- HTTP only, never on stdio (no per-connection caller identity there to
resolve a workspace from). This applies to BOTH an API-key caller and an
OAuth caller whose token resolved to an Inherent user (see "OAuth callers
can execute tools" below) -- identical rule, identical workspace resolution,
once identity is known. A caller with no bound pack, authorized for
zero/several workspaces, or (for OAuth) with no resolved identity, sees the
built-in list completely unchanged, byte for byte. See that page for the
full workspace-resolution rule, the name-collision policy, and the
friendly-error contract for an invalid filter.

### OAuth callers can execute tools (inherent#392 follow-up)

#295 left every OAuth-authenticated `tools/call` permanently rejected with
"not yet available", since it deliberately deferred the identity link
("mapping the token's `sub` to an Inherent user/workspace") to "the
commercial platform". That made an OAuth caller -- which is how claude.ai's
custom connectors ALWAYS connect -- unable to execute a single tool,
unusable for #392's actual point. Three GENERIC, config-first identity links
(a claim, a Mongo lookup, a static map) close this in the engine, with a clean seam for the platform to take over
later without any further engine change:

| Setting | Env var | Checked | Value |
| --- | --- | --- | --- |
| Claim carrying the Inherent user id | `OAUTH_USER_ID_CLAIM` | first | e.g. `inherent_user_id` -- if the verified token itself carries a non-empty string under this claim name, it is used directly. This is the seam: the day the authorization server is configured to mint tokens carrying the platform's own user id under this claim, resolution needs no further engine change at all. |
| Mongo user lookup (prime#329) | `OAUTH_SUBJECT_LOOKUP_COLLECTION` + `OAUTH_SUBJECT_LOOKUP_FIELD` (+ `OAUTH_SUBJECT_LOOKUP_ID_FIELD`, default `_id`; `OAUTH_SUBJECT_LOOKUP_DELETED_FIELD`, default `deleted_at`) | if (1) didn't resolve | e.g. `users` / `clerk_id` / `_id`: finds the user document in the same Mongo database (`MONGODB_DB_NAME`) whose field equals the token's `sub` and uses its id (an ObjectId is stringified). See the rules below. All unset = step skipped. |
| Static subject -> user mapping | `OAUTH_SUBJECT_USERS` | if (1) and (2) didn't decide | `"sub_1=user_1,sub_2=user_2"` -- a hand-onboarded pilot's operator-maintained mapping, the same shape as `WORKSPACE_VERTICAL_PACKS` (#390). Malformed values fail the service to start, like that setting. |

Rules of the Mongo lookup (step 2):

- **Exactly one live match resolves.** No match at all falls through to the
  static map. More than one live match is ambiguous and does NOT resolve (and
  the static map is not consulted -- an identity is never guessed).
- **Soft-deleted users never resolve.** A user document whose
  `OAUTH_SUBJECT_LOOKUP_DELETED_FIELD` (default `deleted_at`, matching the
  platform's user model) is set to a non-null value is treated as deleted;
  if that is the only match, the caller resolves to nothing and the static map
  is not consulted, so a deleted account cannot come back through it. Set the
  variable to an empty string to disable the check. A cancelled subscription
  is not a deletion.
- **No cache.** One indexed read per `/mcp` request, so a user deleted (or a
  `clerk_id` changed) in Mongo stops resolving on the very next request. The
  platform must keep the lookup field indexed (`users.clerk_id` is
  `index: true, unique, sparse`).
- **Fails closed.** If Mongo cannot be reached the request gets `503` (the
  token is fine; retry) -- it does NOT fall through to the static map, because
  during an outage the map could name a different user than the lookup would.
  A token that carries `OAUTH_USER_ID_CLAIM` never needs Mongo.
- **Names are validated at startup**: collection and field names must be
  simple identifiers (letters, digits, `_`); the collection and field must be
  set together.

> **Security:** `OAUTH_USER_ID_CLAIM` grants that user's full data access to
> whoever holds the token. Only point it at a claim the authorization server
> sets from **server-controlled** data (e.g. an admin-set user attribute). Never
> use a claim the end user can edit themselves (e.g. self-service profile
> metadata), or any user could impersonate any other.

Both default empty, so an unconfigured deployment is completely unaffected
-- every OAuth caller resolves to no identity, byte-for-byte the
pre-follow-up "not yet available" behaviour.

Once a token's subject resolves to an Inherent `user_id`, that caller runs
through the exact same shape a request from an API key does:

- **Workspace access**: unscoped (like a user-scoped API key) --
  `get_authorized_workspace_ids` for the resolved user_id, never a
  workspace baked into the token itself. The user's workspace **role**
  applies too: a viewer's token cannot reach a write tool on that
  workspace even with `kb:write` (see `docs/access-control.md`).
- **Permissions**: derived from the token's OWN granted scopes
  (`kb:read`/`kb:search`/`kb:write` -> `read`/`search`/`write`, the inverse
  of the scope map above) -- a read-only token cannot reach a
  write-permission tool through this identity, the exact same rule the
  `insufficient_scope` gate already enforces before dispatch, never a
  second, independently-maintained rule.
- **Tool profiles**: the same single-authorized-workspace rule "Per-workspace
  tool profiles" above describes, using the resolved user's authorized
  workspaces.

An authorized-but-unresolvable token (scope check passes, no
`OAUTH_USER_ID_CLAIM`/`OAUTH_SUBJECT_USERS` match) still gets a clear,
honest rejection -- distinct from `insufficient_scope` -- naming the two
settings that would close the gap, never a fabricated or guessed identity.

### Connecting claude.ai (remote MCP connector)

A claude.ai custom connector speaks the MCP authorization spec
(2025-06-18) end to end -- discovery via RFC 9728, then a browser
OAuth 2.1 sign-in against the discovered authorization server. Everything
below is configuration on THIS repo's side; the authorization server itself
(Clerk, for the hosted deployment) is configured on the platform side and is
out of scope here. To add `https://<your-deployment>/mcp` as a connector in
claude.ai, the operator sets, before pointing claude.ai at it:

| Setting | Env var | Value |
| --- | --- | --- |
| Turn OAuth on | `OAUTH_ENABLED` | `true` |
| This resource's own identifier | `OAUTH_RESOURCE_IDENTIFIER` | `https://<your-deployment>/mcp` -- must equal what every issued token's `aud` claim carries (RFC 8707); checked with exact-match, never merely logged about on mismatch |
| The trusted authorization server | `OAUTH_AUTHORIZATION_SERVER` | the AS's issuer URL (e.g. your Clerk instance) -- published verbatim in `authorization_servers` and checked against every token's `iss` |
| Advertised scopes | `OAUTH_SCOPES_SUPPORTED` | default `["kb:read", "kb:search"]` is fine for most deployments; write access arrives via a per-tool `insufficient_scope` step-up, never advertised upfront |
| JWKS override (optional) | `OAUTH_JWKS_URL` | only if the AS does not publish JWKS at `<OAUTH_AUTHORIZATION_SERVER>/.well-known/jwks.json`, or if that address redirects. The URL must answer `200` directly: redirects are refused and every token gets `401`. After a key fetch, a newly published signing key can be refused for up to 30 seconds, so publish new keys before signing with them |
| **Identity link** (required to execute tools) | `OAUTH_USER_ID_CLAIM`, the `OAUTH_SUBJECT_LOOKUP_*` Mongo lookup (e.g. `users` / `clerk_id` for Clerk `sub`), or `OAUTH_SUBJECT_USERS` | see "OAuth callers can execute tools" above -- first one that resolves wins; without any, claude.ai can authenticate and list tools but every `tools/call` is rejected |

With that set, claude.ai's discovery handshake finds:

- `GET /.well-known/oauth-protected-resource` (and the path-suffixed
  `GET /.well-known/oauth-protected-resource/mcp`, served identically --
  some clients probe the resource-path-suffixed form directly per RFC 9728
  sec 3.1 / the MCP spec, without waiting to be told) -- the RFC 9728
  protected-resource metadata document naming the authorization server and
  the minimal scope catalogue.
- A `401` on `/mcp` with no credential carries
  `WWW-Authenticate: ApiKey, Bearer resource_metadata="...", scope="..."` --
  claude.ai's client follows the `Bearer` challenge's `resource_metadata`
  URL to the document above, then runs its own OAuth 2.1 flow against
  `OAUTH_AUTHORIZATION_SERVER`.
- The resulting access token is verified against the AS's JWKS (signature,
  `iss`, `exp`, and non-negotiably `aud == OAUTH_RESOURCE_IDENTIFIER` per RFC
  8707) before any tool call is dispatched; an expired token comes back as
  `401` (never `403`) so claude.ai's silent-refresh path works unmodified.

`tools/list` needs no identity link at all. `tools/call` DOES -- see "OAuth
callers can execute tools" above for `OAUTH_USER_ID_CLAIM` /
`OAUTH_SUBJECT_LOOKUP_*` / `OAUTH_SUBJECT_USERS`; without one of those configured (and matching this
caller's token), every `tools/call` still gets a clear, honest rejection
naming the two settings, never a fabricated identity.

### stdio (self-hosters / internal development)

- Start the service with `SERVICE_MODE=mcp`; the MCP server runs as its own
  process (not mounted on the REST app), for self-hosters and internal dev
  running the full stack with production-shaped credentials.
- Every tool call carries the API key as a schema argument (`api_key`) —
  there are no transport headers on stdio (no `X-Workspace-Id`; use the
  `workspace_id` schema argument instead). The key is validated and the
  tool's permission checked **before** the handler runs, mirroring REST
  401/403 behavior. Handlers additionally enforce workspace scoping via
  the same rule REST uses (`get_authorized_workspace_ids` in
  `src/services/auth.py`, #138): a workspace-scoped key is bound to
  exactly its one workspace — a `workspace_id` naming any other workspace
  is rejected, even one the key's owner also owns. A user-scoped key
  (`workspace_id` unset on the key) may use any workspace its owner owns.
- **All 22 tools** are advertised and callable, including the 4 excluded
  from HTTP (below) — unaffected by the HTTP transport's existence.

## Surface difference: HTTP vs stdio

| | stdio | Streamable HTTP |
| --- | --- | --- |
| Tool count | 20 | 16 |
| API key | `api_key` schema argument | `X-API-Key` / `Authorization` header |
| `verify_claim` | ✅ | ❌ excluded |
| `search_memory` | ✅ | ❌ excluded |
| `get_citations` | ✅ | ❌ excluded |
| `report_feedback` | ✅ | ❌ excluded |
| Tool error shape | prose `TextContent`, `isError: false` | `isError: true` + `error_class` |

Four tools are excluded from HTTP (`ToolDef.http_exposed = False` in the
registry — the exclusion is data on the tool's own entry, not a second
name list maintained separately):

- **`verify_claim`** — `src/services/verify.py` is an offline lexical
  token-overlap counter with no LLM and no negation handling. Against the
  source sentence *"Either party may cancel this Agreement at any time,"*
  it scores the claim *"**Neither** party may cancel this Agreement at any
  time"* as `strong, 0.833` support — the opposite of the truth. Sound as an
  internal pre-filter; unsafe under a tool name an HTTP agent reads as
  entailment. Still on stdio and REST; will return to HTTP once it is NLI-
  or LLM-backed.
- **`search_memory`** — identical behavior to `search_documents`; two tools
  doing one job costs every HTTP agent permanent context overhead for no
  added capability.
- **`get_citations`** — same parameters and endpoint as `search_documents`,
  whose results already carry a full `citation` object per result
  (`chunk_id`, `document_name`, `content`, `start_char`, `end_char`).
- **`report_feedback`** — stdio/REST-only, not part of issue #220's original
  original HTTP list; a pending decision, not a permanent exclusion.

## Tools

The full, stdio-side catalogue (all 22 tools). The **HTTP** column marks
whether a tool is also on the Streamable HTTP surface (see
[Surface difference](#surface-difference-http-vs-stdio) above). On
stdio every tool requires `api_key` (string) as a schema argument; on HTTP
the key is a header and `api_key` never appears in the schema. Additional
parameters below.

### Behaviour annotations (#308)

Every tool advertises MCP `annotations` on `tools/list` (both transports).
Clients use them to decide which calls need a confirmation. All tools set
`openWorldHint: false`: they act only on this deployment's knowledge base.

| Kind | Hints | Tools |
| --- | --- | --- |
| Read-only | `readOnlyHint: true` | `search_documents`, `search_memory`, `get_citations`, `list_documents`, `get_document`, `list_chunks`, `get_document_context`, `explain_lineage`, `verify_claim`, `get_retrieval_health`, `list_workspaces`, `whoami`, vertical-pack profile tools |
| Write, idempotent | `readOnlyHint: false`, `destructiveHint: false`, `idempotentHint: true` | `remember`, `append_conversation_turns`, `report_feedback` |
| Write, additive | `readOnlyHint: false`, `destructiveHint: false`, `idempotentHint: false` | `create_chunk`, `create_workspace` |
| Destructive | `readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: true` | `delete_document`, `delete_chunk`, `edit_chunk`, `upload_document` (filename dedup replaces content) |
| Destructive, not idempotent | `readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: false` | `refresh_stale_source` (replaces chunks, discarding manual edits) |

`ToolDef.annotations` has no default, and
`tests/contract/test_mcp_tool_annotations.py` pins every tool's hints, so a
new tool cannot ship without them.

### Search (`search` permission)

| Tool | HTTP | Parameters | Purpose | REST twin |
| --- | --- | --- | --- | --- |
| `search_documents` | ✅ | `query` (required); `workspace_id`, `limit` (10), `min_score` (0.0), `document_ids[]`, `user_tags[]` (only memories and turns with one of these [tags](rest-api.md#turn-tags)), `search_mode` (`semantic`/`hybrid`/`keyword`), `alpha` (0.7) | Search chunks; with no `workspace_id`, fans out across every workspace the key is authorized for (its one bound workspace if scoped, otherwise every workspace its owner owns). A single-workspace call also mints an eval capture event and returns its id as `event_id` (#241) — pass it to `report_feedback` | `POST /v1/search` |
| `search_memory` | ❌ | same as `search_documents` | Memory-primitive alias — identical behavior, including `event_id` capture | `POST /v1/search` |
| `get_citations` | ❌ | same as `search_documents` | Search returning claim-level citation objects (spans, score, provenance, freshness). Retrieves through the same shared path as `search_documents`, but does NOT mint an eval capture event — capture is opt-in at that call site (#241 review), and get_citations has never returned an `event_id` an agent could give feedback against | `POST /v1/search` |
| `report_feedback` | ❌ | `event_id`, `verdict` (`answered`/`partial`/`not_relevant`) required; `useful_chunk_ids[]`, `note` | Record a verdict on a captured search event (the `event_id` from `search_documents` / `search_memory`, or from `POST /v1/search`); builds the workspace eval set | `POST /v1/evals/feedback` |
| `get_retrieval_health` | ✅ | `workspace_id` (required) | Workspace retrieval scorecard | `GET /v1/evals/scorecard` |

### Read (`read` permission)

| Tool | HTTP | Parameters | Purpose | REST twin |
| --- | --- | --- | --- | --- |
| `whoami` | ✅ | none | Return the authenticated key's identity, binding, authoritative workspace set, engine version, and endpoint | `GET /v1/whoami` |
| `list_workspaces` | ✅ | (none — uses authorized workspaces only) | List caller's authorized workspaces with metadata. Response includes top-level `is_scoped_binding` flag (true for workspace-scoped keys, false for user-scoped) and array of workspaces, each with `workspace_id`, `name` (the workspace's name from the control plane, falling back to the metadata name; null only if neither is set), and `document_count`. A workspace-scoped key sees exactly its bound workspace; a user-scoped key sees every workspace its owner owns | No direct REST twin; closest: `GET /v1/documents` |
| `list_documents` | ✅ | `workspace_id`, `page` (1), `page_size` (20) | Paginated document listing | `GET /v1/documents` |
| `get_document` | ✅ | `document_id` (required) | Single document's metadata | `GET /v1/documents/{id}` |
| `list_chunks` | ✅ | `document_id` (required) | All chunks for a document. `chunk_index` may have gaps after deletes (#133 Option A) | `GET /v1/chunks/{document_id}` |
| `get_document_context` | ✅ | `document_id` (required); `max_chars` (default 20,000, capped at 100,000), `offset` (default 0) | Bounded window of chunk text + metadata header, capped at `max_chars` (#219: an uncapped call used to be able to exhaust an agent's own context window). Structured JSON block carries `truncated`, `total_chars`, `offset`, `next_offset` — if `truncated` is `true`, re-call with `offset=next_offset` for the rest | `GET /v1/chunks/{document_id}/context` |
| `verify_claim` | ❌ | `claim` (required); `evidence[]` | Offline lexical claim-vs-evidence support scoring | `POST /v1/verify-claim` |
| `explain_lineage` | ✅ | `document_id` (required); `chunk_id` | Provenance + freshness for a document or chunk | `GET /v1/documents/{id}/lineage` |

### Write (`write` permission)

| Tool | HTTP | Parameters | Purpose | REST twin |
| --- | --- | --- | --- | --- |
| `upload_document` | ✅ | `filename`, `content` (required); `content_type` (optional — omit it: derived from `filename`'s extension, see below), `workspace_id`, `chunking_strategy` (optional: `tokens` / `sentences` / `paragraphs`, same as REST) | **Text-only** ingestion sharing REST's validate/dedup/store/enqueue pipeline. Binary formats (PDF/DOCX/PNG) and JSON are REST-only — use `POST /v1/documents`. If the key owns several workspaces, `workspace_id` is required | `POST /v1/documents` |
| `remember` | ✅ | `text` (required); `conversation_id`, `workspace_id`, `tags[]` | Save a short memory (fact, decision, note). Publishes it as one turn through the conversation ingestion path (same service as REST), so it is redacted, chunked and stored like any conversation and is searchable after the workflow's idle flush. `conversation_id` appends to that conversation; omitted, the memory gets its own conversation `memory-<sha256(text)[:32]>`. Idempotent: `turn_id` hashes (conversation, text), so a retry is dropped as a duplicate; after its conversation is deleted, the same text is saved again. Workspace and role rules match `upload_document` (a viewer is refused; with several writable workspaces, `workspace_id` is required). Returns `workspace_id`, `conversation_id`, `turn_id`, `accepted`. `tags`: up to 10, found with `user_tags` in search; saving the same text in the same conversation with other tags replaces them (see [Turn tags](rest-api.md#turn-tags)) | `POST /v1/conversations/{id}/turns` |
| `append_conversation_turns` | ✅ | `conversation_id`, `turns[]` (required; each `turn_id`, `role` = `user`/`assistant`, `text`, `ts`, optional `client` and [`tags[]`](rest-api.md#turn-tags)); `workspace_id` | Save real conversation turns with their roles. Same service and turn shape as REST. Over HTTP it also has the same quota checks as REST: `calls_per_*` and `writes_per_day` apply, `max_documents` does not. Over stdio no tool is checked against quotas. A `turn_id` already saved in the conversation is ignored, except that its `tags` replace the saved ones, so a retry is safe. One invalid turn rejects the whole call. Workspace and role rules match `remember`. Searchable after the workflow's idle flush. Returns `workspace_id`, `conversation_id`, `accepted` | `POST /v1/conversations/{id}/turns` |
| `create_workspace` | ✅ | `name` (required); `description` | Create a workspace owned by the signed-in user. **OAuth only** (needs the user's Clerk id, the token `sub`) and `kb:write`; workspace-scoped keys and plain API keys are refused. Delegates to the host app (`POST $INTG_SVC_URL/internal/workspaces`, `X-Service-Secret`) because ownership and plan limits live there. Returns `workspace_id`, `name`, `description`, `role: "owner"`. Host plan-limit/entitlement messages pass through; an unknown user, invalid input, or host outage return a plain error (outage: "try again later"). Unset `INTG_SVC_URL`/`ENGINE_SERVICE_SECRET` = "not available on this deployment" | None (host-app feature) |
| `create_chunk` | ✅ | `document_id`, `content` (required) | Append a chunk at `max(chunk_index)+1`; PG then Weaviate (compensated on vector failure) | `POST /v1/chunks/{document_id}` |
| `edit_chunk` | ✅ | `document_id`, `chunk_index`, `content` (required) | Edit by stable `chunk_index`; re-embeds. Vector failure restores prior PG content | `PATCH /v1/chunks/{document_id}/index/{chunk_index}` |
| `delete_chunk` | ✅ | `document_id`, `chunk_index` (required) | Hard-delete one chunk (vector first); leaves gaps | `DELETE /v1/chunks/{document_id}/index/{chunk_index}` |
| `delete_document` | ✅ | `document_id` (required) | Permanently delete document + vectors + chunks + stored bytes; publishes `document.deleted` like REST | `DELETE /v1/documents/{id}` |
| `refresh_stale_source` | ✅ | `document_id` (required) | Re-enqueue an uploaded document to clear staleness; on MQ failure a retried best-effort compensation marks it `failed`, matching REST (see the REST reference for exhaustion behavior) | `POST /v1/documents/{id}/refresh` |

**`content_type`: omit it.** The `upload_document` accepted `content_type`
set is the `surfaces` field of the [file-type registry](file-types.md)
entries that include `mcp` — see that page for the full list, and for which
formats are REST-only (binary). When `content_type` is omitted, it is
**derived from `filename`'s extension** when recognized (`.py` ->
`text/x-python`, `.md` -> `text/markdown`, `.csv` -> `text/csv`, `.yaml` ->
`application/yaml`, `.sql` -> `application/sql`, and more — see the registry
link above for the full extension list), falling back to `text/plain`
only for an unrecognized or absent extension (#117, #208 — e.g. `Dockerfile`,
`Makefile`, `README`, `.gitignore`, `archive.tar.gz`; `text/plain` is the
honest generic for "a text file whose format we did not recognize," not a
`text/markdown` guess). For an extension whose
registry entry covers several distinct languages (source code — `.py`,
`.go`, `.java`, ...), the derived type resolves to that specific extension's
own MIME type, not a fixed first entry (#197: a `.go` upload with
`content_type` omitted resolves to `text/x-go`, not `text/x-python`).

If you DO declare `content_type` explicitly, it is always honored exactly as
given and never re-derived from the filename — except `application/json` for an
`.ipynb` file, stored as a notebook (#123), and `text/plain` for an `.eml` file,
refused because email is REST-only (#191) — so an explicit
`content_type` that disagrees with the extension (e.g. declaring
`text/markdown` for a `.go` file) is accepted as declared, not silently
corrected. This is why the tool schema carries no `default` for
`content_type`: several real MCP clients pre-fill an omitted argument from
its schema-advertised default before the server ever observes an omission,
which would turn every upload into an explicit `text/markdown` declaration
and defeat the extension-derivation above (#197's exact defect,
reintroduced through the schema). Omit the field; do not pass
`"text/markdown"` explicitly unless you actually mean it.

## Notes

- `list_workspaces` (#297) returns only workspaces the caller's API key is
  authorized for — a workspace-scoped key sees exactly one, its bound workspace,
  while a user-scoped key sees every workspace its owner owns. Returns an
  empty list (not an error) if the caller is authorized for zero workspaces.
  Each workspace object includes `workspace_id`, `name` (null if not set in
  metadata), and `document_count`. The response also carries a top-level
  `is_scoped_binding` flag (always `true` for a workspace-scoped key; always
  `false` for a user-scoped key) describing the caller's key type. Use
  `list_workspaces` to discover valid `workspace_id` values before calling
  workspace-targeted tools like `upload_document`.
- Search tools do not take `include_context` / `context_window` — use
  `get_document_context` for surrounding text.
- Permissions are exact membership, same as REST: `write` does not imply
  `read` or `search`.
- Document-scoped tools (`get_document`, `list_chunks`, `explain_lineage`,
  `create_chunk`, `edit_chunk`, `delete_chunk`, `delete_document`,
  `refresh_stale_source`, `get_document_context`) answer a
  document id that doesn't exist and one that exists in a workspace you
  aren't authorized for with the SAME `Error: Document '<id>' not found` —
  matching REST's undifferentiated `404` (#138). Do not rely on distinguishing
  these two cases; neither surface tells them apart.
- `search_documents` / `search_memory` / `get_citations` / `list_documents`
  carry a `workspaces_searched` field in their structured JSON payload (the
  fenced ```json block after the summary) listing the workspace ids the call
  actually covered — check it rather than assuming the prose summary means
  every workspace you own was searched, which is only true for a user-scoped
  key with no narrower request.
- `search_documents` / `search_memory`'s structured payload also carries
  `event_id` (#241); read it from `structuredContent.event_id` (#409) — the same handle `POST /v1/search`'s `SearchResponse`
  returns, minted and recorded through the same shared capture path as REST.
  It is `null` for a multi-workspace search (no single response to attribute
  one event to, matching REST's own single-workspace-only capture scope) and
  whenever eval capture is disabled for the workspace or the write failed.
  Pass a non-null `event_id` to `report_feedback` to close the loop; see
  [ADR 0003](../adr/0003-traffic-mined-retrieval-evals.md) for the flywheel
  this feeds.
- `search_documents`, `search_memory` and the vertical-pack search tools return
  `quality_verdict` (#407), the same object as REST. When its `reason_code` is
  `no_relevant_results`, nothing returned is about the query: treat it as "not
  found" instead of citing the results. See
  [Search ranking](search-ranking.md#when-nothing-is-relevant-407). MCP never runs
  REST's fallback retry.
- **Capture is opt-in at the shared retrieval call site, not implicit for
  every caller of it (#241 review).** `search_documents` / `search_memory`
  request capture explicitly; `get_citations` shares the identical retrieval
  code path (`_run_search`) but does not, so it never mints an
  `eval_query_events` row — an event get_citations could never surface an
  `event_id` for, and that no agent could therefore ever attach feedback to,
  would just double-count that query in MCP analytics.
- **`quality_verdict` is always `NULL` on `transport='mcp'` captured rows.**
  REST's `POST /v1/search` runs an adaptive retrieval quality gate and a
  single bounded fallback retry before capturing (`quality_verdict` populated,
  and the captured results/latency are the fallback's when one ran, see
  `docs/developer/search-sequence.md`); MCP's `search_documents` /
  `search_memory` capture before they compute the verdict they return, and
  never run a fallback. The two transports therefore capture different
  *inputs* for the same query even though they write through the identical
  `capture_search_event` helper and record field list. Segmenting eval
  analytics by `quality_verdict` must account for this — every `mcp` row will
  read as ungated, never as a fallback.
