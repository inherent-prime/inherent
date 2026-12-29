"""Streamable HTTP transport for the MCP tool registry (#220).

The MCP server (``src/mcp_server/server.py``) was reachable only over stdio,
which serves self-hosters and internal development but no SaaS customer (no
production database credentials to run it locally under any packaging). This
module mounts the SAME ``_TOOLS`` registry on Streamable HTTP at ``POST /mcp``
inside this service's existing FastAPI app -- same process, same port as REST
-- so a customer connects with one line and nothing but an API key:

    claude mcp add --transport http inherent https://api.inherent.sh/mcp \\
      --header "X-API-Key: ink_..."

One registry, two transports
-----------------------------
Every tool still lives exactly once, in ``server.py``'s ``_TOOLS``. Nothing in
this module declares a tool description, schema, or handler a second time:

- The advertised surface is ``_TOOLS`` filtered to ``ToolDef.http_exposed``
  (``_http_tools`` below) -- excluding ``verify_claim`` / ``search_memory`` /
  ``get_citations`` (and, pending a follow-up decision, ``report_feedback``;
  see the comments on those ``ToolDef`` entries in ``server.py`` for why each
  is excluded). The exposed subset is therefore DATA on the registry, not a second
  hardcoded name list that could drift from it.
- Every exposed schema is the registry's OWN schema with ``api_key`` stripped
  (``_strip_api_key`` below) -- computed, not hand-duplicated. On HTTP the key
  comes from the ``X-API-Key`` / ``Authorization: Bearer`` header instead (see
  ``mount_mcp_http``'s ASGI auth gate); an agent that sees ``api_key`` in a
  schema will hunt for the secret and may echo it into context, logs, or
  transcripts (the issue's own rationale).
- Every handler is the SAME async function stdio calls. This module never
  reimplements retrieval, document, or upload logic.

stdio (``server.py::run_mcp_server``) is completely unaffected: same
registry, same handlers, same ``api_key``-in-schema contract, same
``list[TextContent]`` / ``isError=False`` convention it has always had.

OAuth 2.1 resource-server support (#295)
-----------------------------------------
Flag-gated by ``settings.oauth_enabled`` (default False -- see
``src/config/settings.py``). ``mount_mcp_http``'s ASGI auth gate now
dispatches on credential SHAPE: an ``X-API-Key`` header or an
``Authorization: Bearer ink_...`` value still resolves through the
UNCHANGED ``get_api_key_info`` path above; only an ``Authorization: Bearer
<non-ink_ token>`` value, and only while OAuth is enabled, is verified as an
OAuth access token instead (``src.services.auth.verify_oauth_token``). With
the flag off, this module's behavior -- including every 401's
``WWW-Authenticate`` header -- is byte-identical to before #295; see
``tests/unit/test_oauth_config_gate.py``. See ``src/services/auth.py``'s
"OAuth 2.1 resource-server support" section for the ``Principal`` /
``TokenValidationError`` / challenge-building pieces this module wires in.

Per-identity entitlements and quotas (#309)
--------------------------------------------
Between the permission/scope check and ``tool.handler`` dispatch in both
``call_tool`` and ``_call_tool_oauth``, ``quotas.check_quota`` is given the
same ``Principal`` #295 already resolved and answers "has this identity got
budget left". A denial short-circuits BEFORE the handler runs, in the same
``isError=True`` ``CallToolResult`` shape (``structuredContent.error_class``)
every other rejection on this transport already uses -- see
``_quota_exceeded_result`` and ``FAILURE_CLASS_QUOTA_EXCEEDED`` below, and
``src/mcp_server/quotas.py`` for the enforcement logic, its fail-open (infra
failure) vs. fail-closed (genuine exhaustion) split, and why an identity
with no entitlements configured touches neither the rate limiter nor the
database (default-open, unchanged behavior for every caller today).
"""

from __future__ import annotations

import copy
from contextvars import ContextVar
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, status
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import CallToolResult, TextContent, Tool
from starlette.requests import Request
from starlette.types import Receive, Scope, Send

from src.config import settings
from src.mcp_server.audit import (
    audit_denied,
    audit_denied_unresolved_oauth,
    dispatch_and_audit,
)
from src.mcp_server.quotas import QuotaDenial, check_quota, publish_usage_event
from src.mcp_server.server import (
    _TOOLS,
    ToolDef,
    _resolve_single_workspace_for_upload,
    current_mcp_endpoint,
    standalone_memory_conversation_id,
    structured_content_of,
)
from src.mcp_server.tool_profiles import resolve_profile_tools
from src.models.api_key import APIKeyInfo
from src.services.auth import (
    PERMISSION_SCOPE_MAP,
    OAuthIdentityLookupError,
    Principal,
    TokenValidationError,
    build_www_authenticate,
    get_api_key_info,
    get_authorized_workspace_ids,
    permissions_from_scopes,
    verify_oauth_token,
)
from src.services.database import get_database
from src.utils import get_logger

logger = get_logger(__name__)

# Carries the header-authenticated key from the ASGI auth gate
# (``mount_mcp_http``'s ``mcp_asgi_app``) into the low-level ``Server``'s
# ``call_tool`` dispatcher below. In stateless mode the MCP SDK's session
# manager processes each request in a task IT spawns
# (``StreamableHTTPSessionManager._handle_stateless_request`` ->
# ``task_group.start(run_stateless_server)``) rather than the coroutine that
# awaits ``handle_request`` directly -- but asyncio copies the current
# ``contextvars`` Context when a task is created, so a ``.set()`` in the
# awaiting coroutine (below) IS visible inside the spawned task. Same idiom
# ``src/middleware/request_context.py`` already uses for request-scoped state
# across this app's own middleware stack.
_current_key_info: ContextVar[APIKeyInfo | None] = ContextVar("mcp_http_key_info", default=None)

# Carries an OAuth-authenticated caller (#295) alongside `_current_key_info`
# above -- a SEPARATE contextvar rather than widening `_current_key_info`'s
# type, so every existing test that sets `_current_key_info` directly to a
# plain `APIKeyInfo` (see tests/contract/test_mcp_http_transport.py's
# `_call_http_tool` helper) keeps working completely unedited. Exactly one
# of the two is ever set on an authenticated request; `call_tool` below
# checks `_current_key_info` first (unchanged code path) and falls back to
# this one only when that is None.
_current_oauth_principal: ContextVar[Principal | None] = ContextVar(
    "mcp_http_oauth_principal", default=None
)

# Branchable failure classes surfaced in ``CallToolResult.structuredContent``
# (#216: "errors must set isError=True with a branchable failure class").
# Deliberately a small, flat set of strings rather than an exception
# hierarchy: every failure this dispatcher produces already exists as plain
# ``"Error: ..."`` text from the SAME shared handlers stdio calls (see
# ``_classify_handler_error`` below), so the class is metadata ABOUT that
# text, not a new source of truth to keep in sync with it.
FAILURE_CLASS_AUTHENTICATION = "authentication_failed"
FAILURE_CLASS_AUTHORIZATION = "authorization_failed"
FAILURE_CLASS_VALIDATION = "validation_error"
FAILURE_CLASS_UNKNOWN_TOOL = "unknown_tool"
FAILURE_CLASS_NOT_FOUND = "not_found"
FAILURE_CLASS_INTERNAL = "internal_error"
FAILURE_CLASS_TOOL_ERROR = "tool_error"
# A principal is over one of its per-identity entitlements/quotas (#309) --
# see quotas.py's module docstring for the fail-open/fail-closed split this
# class is only ever emitted on the fail-CLOSED (genuine exhaustion) side of.
FAILURE_CLASS_QUOTA_EXCEEDED = "quota_exceeded"


def _strip_api_key(schema: dict) -> dict:
    """Return a copy of ``schema`` with ``api_key`` removed from
    ``properties`` and ``required`` (#220).

    HTTP callers authenticate via the ``X-API-Key`` / ``Authorization``
    header (the ASGI auth gate in ``mount_mcp_http``), never a tool argument.
    Deep-copied so this NEVER mutates the dict object ``server.py``'s
    ``_TOOLS`` shares with stdio's ``list_tools`` -- an in-place ``pop`` here
    would silently remove ``api_key`` from stdio's advertised schema too,
    since both transports read the exact same registry entries.
    """
    stripped = copy.deepcopy(schema)
    properties = stripped.get("properties")
    if properties is not None:
        properties.pop("api_key", None)
    required = stripped.get("required")
    if required:
        stripped["required"] = [field for field in required if field != "api_key"]
    return stripped


def _http_tools() -> dict[str, ToolDef]:
    """The ``_TOOLS`` subset advertised on HTTP (#220).

    The ONLY place this filter is applied: both ``list_tools`` and
    ``call_tool`` in ``create_http_mcp_server`` below call this, so the
    advertised and enforced HTTP surfaces cannot drift from each other --
    mirroring the same guarantee ``server.py``'s ``_TOOLS`` registry already
    gives stdio (#100).
    """
    return {name: tool for name, tool in _TOOLS.items() if tool.http_exposed}


def _classify_handler_error(text: str) -> str:
    """Best-effort failure class for a handler's ``"Error: ..."`` text (#216).

    Every error path across every handler in ``src/mcp_server/server.py``
    returns a single ``TextContent`` whose text starts with the literal
    ``"Error: "`` prefix (a convention already consistent across that entire
    module) -- there is no richer typed error already flowing out of the
    shared handlers to branch on without rewriting every one of them, which
    stdio does not need and this issue does not ask for. This classifier
    reads that SAME prefix convention: "not found" -> not_found; the
    workspace/permission-denial wordings shared via
    ``describe_workspace_denial`` (and the "does not have '<perm>'
    permission" wording used at the top-level dispatch layer) ->
    authorization_failed; the "required" / "must be" / "cannot be empty"
    family of input-validation messages -> validation_error. Anything else
    still gets ``isError=True`` (the important, tested part of #216) under
    the generic ``tool_error`` class rather than silently falling through.
    """
    lowered = text.lower()
    if "not found" in lowered:
        return FAILURE_CLASS_NOT_FOUND
    if (
        "does not have" in lowered
        or "scoped to workspace" in lowered
        or "don't have access" in lowered
        or "no longer accessible" in lowered
    ):
        return FAILURE_CLASS_AUTHORIZATION
    if "required" in lowered or "must be" in lowered or "cannot be empty" in lowered:
        return FAILURE_CLASS_VALIDATION
    return FAILURE_CLASS_TOOL_ERROR


def _error_result(text: str, failure_class: str) -> CallToolResult:
    """Build an ``isError=True`` result carrying a branchable failure class.

    This is the defect #216 closes for HTTP: stdio's ``call_tool`` returns a
    plain ``list[TextContent]``, which the SDK's own wrapper sets
    ``isError=False`` on regardless of content (unchanged there on purpose --
    see ``server.py``'s module docstring; stdio behavior is out of scope for
    this issue). HTTP callers instead get ``isError=True`` plus the class in
    ``structuredContent`` so an agent can branch programmatically instead of
    string-matching the human-readable text.
    """
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structuredContent={"error_class": failure_class},
        isError=True,
    )


def _success_result(content: list) -> CallToolResult:
    """``isError=False`` result for a successful handler call (#409).

    The text ``content`` is passed through unchanged (older clients parse the
    JSON block embedded in it); when the handler produced a structured payload
    (``server._structured``) that payload is ALSO returned as
    ``structuredContent`` -- e.g. ``search_documents``' ``results``,
    ``workspaces_searched`` and ``event_id``. Before #409 only error results
    set ``structuredContent``. Shared by both dispatchers (API key and OAuth)
    so the success shape cannot drift between them.
    """
    return CallToolResult(
        content=content, structuredContent=structured_content_of(content), isError=False
    )


def _quota_exceeded_result(denial: QuotaDenial) -> CallToolResult:
    """``isError=True`` result for a per-identity quota rejection (#309).

    Deliberately the SAME shape ``_call_tool_oauth``'s ``insufficient_scope``
    result already uses (design constraint #3: "Follow whatever error shape
    http_transport.py already uses; do not invent a second one") --
    ``isError=True`` at HTTP 200 (see ``_call_tool_oauth``'s docstring for
    why no other HTTP status is reachable from inside ``tools/call``: the
    same ``StreamableHTTPSessionManager(json_response=True)`` constraint
    applies here, not just to OAuth scope denial), a human-readable
    ``content`` message, and a branchable ``structuredContent`` naming the
    limit, its value, when it resets (``None``/omitted for ``max_documents``,
    which has no time window -- see ``QuotaDenial``'s docstring), and the
    operator's upgrade URL when configured -- everything #309's "Behaviour on
    exhaustion" section asks for.
    """
    message = f"Error: '{denial.limit_name}' limit exceeded (limit: {denial.limit})"
    if denial.reset_at is not None:
        reset_iso = datetime.fromtimestamp(denial.reset_at, tz=timezone.utc).isoformat()
        message += f"; resets at {reset_iso}"
    if denial.upgrade_url:
        message += f". Raise this limit: {denial.upgrade_url}"

    structured: dict = {
        "error_class": FAILURE_CLASS_QUOTA_EXCEEDED,
        "limit": denial.limit_name,
        "limit_value": denial.limit,
        "reset_at": denial.reset_at,
    }
    if denial.upgrade_url:
        structured["upgrade_url"] = denial.upgrade_url

    return CallToolResult(
        content=[TextContent(type="text", text=message)],
        structuredContent=structured,
        isError=True,
    )


async def _workspace_ids_for_quota(key_info: APIKeyInfo) -> list[str]:
    """Lazily resolve the workspace set an API-key ``max_documents`` check
    should count against -- a small async helper (rather than inlining the
    two awaits at the ``check_quota`` call site) so it can be handed to
    ``check_quota`` as a zero-arg callable and only ever actually run when a
    ``max_documents`` limit is configured (see ``quotas._check_max_documents``'s
    docstring for why that laziness matters for the default-open path)."""
    database = await get_database()
    return await get_authorized_workspace_ids(key_info, database)


async def _creates_new_document(key_info: APIKeyInfo, arguments: dict) -> bool:
    """Whether a ``remember`` call would create a NEW conversation document (#308).

    Without a ``conversation_id`` the standalone id derived from the text is
    used. The conversation exists only
    once its first flush has written a row, so this looks it up in the target
    workspace (explicit ``workspace_id``, else the key's single workspace),
    authorized for writing first. A
    conversation whose first turn is still buffered reads as new, and an
    unresolvable workspace counts as new (conservative: never bypass the cap).
    """
    conversation_id = (arguments or {}).get("conversation_id")
    if not conversation_id:
        # A standalone memory has a fixed id derived from its text, so a retry
        # of the same text appends to the existing conversation (#308).
        text = (arguments or {}).get("text") or ""
        if not text.strip():
            return True
        conversation_id = standalone_memory_conversation_id(text)
    # Authorize the target workspace BEFORE looking the conversation up, with
    # the same resolution `remember` uses. An unauthorized or ambiguous
    # workspace counts as new without a query, so the answer cannot reveal
    # whether a conversation exists in someone else's workspace.
    workspace_id, error = await _resolve_single_workspace_for_upload(
        key_info, arguments.get("workspace_id")
    )
    if error or workspace_id is None:
        return True
    database = await get_database()
    return await database.get_conversation(workspace_id, conversation_id) is None


async def _resolve_profile_tools_safe(key_info: APIKeyInfo) -> dict[str, ToolDef]:
    """``tool_profiles.resolve_profile_tools``, fail-open on ANY error
    (inherent#392) -- one function, used by ``list_tools`` and BOTH
    ``call_tool`` dispatchers (API-key and OAuth), so this posture cannot
    drift between the three call sites. Fail-open mirrors
    ``resolve_workspace_pack``'s own "one broken pack/lookup must not break
    everyone else": this is also called INTERNALLY by the MCP SDK's own
    ``call_tool`` wrapper (``Server._get_cached_tool_definition``, on every
    cache miss for a tool name it hasn't seen yet) to fetch a schema for
    pre-dispatch ``jsonschema`` validation, so a DB failure while resolving
    profile tools must never bubble up and break a BUILT-IN tool call that
    has nothing to do with vertical packs.
    """
    try:
        database = await get_database()
        return await resolve_profile_tools(key_info, database)
    except Exception as exc:  # noqa: BLE001 - fail open, see docstring
        logger.error("Failed to resolve vertical-pack tool profiles", error=str(exc))
        return {}


def _api_key_info_for_oauth(principal: Principal, user_id: str) -> APIKeyInfo:
    """Synthesize the ``APIKeyInfo``-shaped identity every handler expects,
    for an OAuth caller whose token's subject resolved to an Inherent user
    (inherent#392 follow-up: ``principal.resolved_user_id``, from
    ``src.services.auth.resolve_oauth_user``).

    - ``workspace_id`` is always ``None`` (unscoped) -- the resolved user's
      own authorized workspaces come from ``get_authorized_workspace_ids``
      exactly as they would for any unscoped API key (#138); there is no
      separate, OAuth-specific workspace-scoping concept to invent.
    - ``permissions`` are derived from the token's OWN granted scopes
      (``permissions_from_scopes`` -- the inverse of ``PERMISSION_SCOPE_MAP``),
      never assumed: a read-only token cannot reach a write-permission tool
      through this identity, the same rule ``insufficient_scope`` already
      enforces before dispatch, expressed once instead of independently in
      two places.
    - ``key_id`` is prefixed ``"oauth:"`` -- a clear, greppable marker (per
      the #392 follow-up's audit requirement, #393) that this identity's
      calls came from an OAuth token, not an issued API key, wherever
      ``key_id`` is logged/audited downstream.

    Takes the resolved ``user_id`` as its OWN parameter (not read again off
    ``principal.resolved_user_id``) so the caller's own ``if
    principal.resolved_user_id:`` narrowing carries through to a plain
    ``str`` here -- no ``# type: ignore`` needed for what would otherwise be
    an ``str | None`` read on ``APIKeyInfo.user_id: str``.
    """
    return APIKeyInfo(
        key_id=f"oauth:{principal.principal_id}",
        user_id=user_id,
        workspace_id=None,
        permissions=permissions_from_scopes(principal.scopes),
        status="active",
    )


def create_http_mcp_server() -> Server:
    """Build the Streamable HTTP MCP server (#220).

    A SEPARATE ``mcp.server.Server`` instance from stdio's
    ``server.create_mcp_server`` -- different auth source (header vs. tool
    argument), different advertised surface, different
    error convention (``isError=True`` + failure class vs. stdio's unchanged
    plain-text errors) -- but built from the EXACT SAME ``_TOOLS`` registry
    via ``_http_tools`` / ``_strip_api_key``. There is no second tool
    declaration anywhere in this module.
    """
    server = Server("inherent-knowledge-base")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        """Advertise exactly the ``http_exposed`` subset of ``_TOOLS``,
        api_key-free (#220), plus -- for a caller whose workspace
        unambiguously resolves to a vertical pack -- that pack's own tool
        profiles (inherent#392; see ``tool_profiles.py``'s module docstring
        for why this is HTTP-only and for the workspace-resolution rule).

        Reads ``_current_key_info`` / ``_current_oauth_principal`` directly,
        the SAME contextvars ``call_tool`` below reads: the MCP SDK's
        stateless session manager spawns a task per request, but asyncio
        copies the current ``contextvars.Context`` into it, so a ``.set()``
        from the awaiting ASGI callable (``mount_mcp_http``) is visible here
        too (see those contextvars' own comments above). An OAuth caller
        whose token resolved to an Inherent user (inherent#392 follow-up:
        ``Principal.resolved_user_id``) is treated identically to an API-key
        caller from this point on -- same synthesized identity
        (``_api_key_info_for_oauth``), same workspace-resolution rule, same
        profile-tool lookup. An OAuth caller with NO resolved identity, or
        (defensively) no identity of any kind, gets exactly ``base``. A
        caller with no bound pack sees `base` completely unchanged, byte for
        byte, on every identity path.
        """
        base = [
            Tool(
                name=name,
                description=tool.description,
                inputSchema=_strip_api_key(tool.input_schema),
                annotations=tool.annotations,  # behaviour hints (#308)
            )
            for name, tool in _http_tools().items()
        ]
        key_info = _current_key_info.get()
        if key_info is None:
            oauth_principal = _current_oauth_principal.get()
            if oauth_principal is not None and oauth_principal.resolved_user_id:
                key_info = _api_key_info_for_oauth(
                    oauth_principal, oauth_principal.resolved_user_id
                )
        if key_info is None:
            return base
        profile_tools = await _resolve_profile_tools_safe(key_info)
        base.extend(
            Tool(
                name=name,
                description=tool.description,
                inputSchema=tool.input_schema,
                annotations=tool.annotations,
            )
            for name, tool in profile_tools.items()
        )
        return base

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> CallToolResult:
        """Enforce per-tool permission, dispatch, and classify failures.

        Connection-level authentication already happened in the ASGI auth
        gate (``mount_mcp_http``'s ``mcp_asgi_app``), which populates
        ``_current_key_info`` and rejects a missing/invalid/expired key with
        the SAME 401 REST returns -- before the MCP session manager, and
        therefore before any JSON-RPC framing, ever sees the request. The
        only auth-shaped check left here is PERMISSION, which is per-tool and
        so cannot be enforced any earlier than this (REST parity, #14): a key
        lacking the tool's permission is rejected BEFORE ``tool.handler``
        runs, exactly like stdio's dispatcher and REST's route dependencies.
        """
        key_info = _current_key_info.get()
        if key_info is None:
            # Not an API-key caller -- check the OAuth contextvar (#295)
            # before falling back to the "nothing authenticated" defensive
            # branch. Kept as a separate branch (not merged into the
            # code below) so the API-key path -- and every test pinned to
            # it -- is untouched byte-for-byte.
            oauth_principal = _current_oauth_principal.get()
            if oauth_principal is not None:
                return await _call_tool_oauth(name, arguments, oauth_principal)

            # pragma: no cover - defensive; the ASGI gate always sets one of
            # the two contextvars above before handle_request ever runs.
            logger.error("MCP HTTP call_tool invoked with no authenticated key in context")
            return _error_result(
                "Error: authentication context missing", FAILURE_CLASS_AUTHENTICATION
            )

        tool = _http_tools().get(name)
        if tool is None:
            # Not a built-in tool -- check this caller's own vertical-pack
            # tool profiles (inherent#392) before giving up. Re-resolved
            # here rather than threaded through from `list_tools` (a
            # separate JSON-RPC call, possibly against a since-changed
            # binding) -- the same "re-check on every call" posture #180
            # already applies to API-key validation itself on this
            # stateless transport.
            tool = (await _resolve_profile_tools_safe(key_info)).get(name)
        if tool is None:
            # Deliberately the SAME message whether the tool never existed or
            # exists but is HTTP-excluded -- distinguishing them would let a
            # caller probe which tools are hidden vs. absent, the same
            # undifferentiated-error principle
            # ``server.py::_resolve_document_for_user`` applies to
            # cross-workspace document existence (#138).
            return _error_result(f"Error: Unknown tool '{name}'", FAILURE_CLASS_UNKNOWN_TOOL)

        if not key_info.has_permission(tool.permission):
            # Attribution (#393): see dispatch_and_audit's call below and
            # audit.py's module docstring for why this is the ONE choke
            # point rather than a call inside every handler.
            audit_denied(tool, name, key_info, arguments, surface="mcp")
            return _error_result(
                f"Error: API key does not have '{tool.permission}' permission",
                FAILURE_CLASS_AUTHORIZATION,
            )

        # Per-identity entitlement/quota enforcement (#309), keyed off the
        # SAME Principal seam #295 introduced -- runs after permission (an
        # unauthorized call was never going anywhere near budget) and before
        # dispatch (a quota-exceeded call must never reach tool.handler).
        # See quotas.py's module docstring for the fail-open/fail-closed
        # split and why this costs an unlimited (default) principal nothing.
        principal = Principal.from_api_key(key_info)
        denial = await check_quota(
            principal,
            name,
            tool.permission,
            workspace_ids_for_max_documents=lambda: _workspace_ids_for_quota(key_info),
            creates_new_document=lambda: _creates_new_document(key_info, arguments),
        )
        if denial is not None:
            publish_usage_event(principal, name, allowed=False)
            audit_denied(tool, name, key_info, arguments, surface="mcp")
            return _quota_exceeded_result(denial)

        try:
            # Attribution (#393): the ONE choke point for HTTP API-key
            # calls -- see src/mcp_server/audit.py's module docstring.
            content = await dispatch_and_audit(tool, name, key_info, arguments, surface="mcp")
        except Exception as exc:  # noqa: BLE001 - must not crash the transport
            logger.error("MCP HTTP tool error", tool=name, error=str(exc))
            return _error_result(f"Error: {exc}", FAILURE_CLASS_INTERNAL)

        publish_usage_event(principal, name, allowed=True)

        if content and isinstance(content[0], TextContent) and content[0].text.startswith("Error:"):
            return _error_result(content[0].text, _classify_handler_error(content[0].text))

        return _success_result(content)

    return server


async def _call_tool_oauth(name: str, arguments: dict, principal: Principal) -> CallToolResult:
    """OAuth-authenticated `call_tool` dispatch (#295, executed since
    inherent#392 follow-up).

    Scope-checks the call against the token's granted scopes -- the same
    per-tool enforcement point the API-key path uses
    (`key_info.has_permission`), just keyed on `PERMISSION_SCOPE_MAP`
    instead. A token missing the tool's required scope gets the spec's
    `insufficient_scope` shape -- `structuredContent` carries
    `error="insufficient_scope"` and the `scope` a client would need to
    request on its next authorization attempt -- but as a JSON-RPC-level
    `CallToolResult(isError=True)` at HTTP 200, NOT a transport-level 403.

    That is a deliberate, unavoidable divergence from #295's literal
    acceptance-criteria wording ("returns 403 with error=insufficient_scope"),
    not an oversight: this function runs INSIDE the MCP SDK's low-level
    `Server`'s message dispatch, already deep in one JSON-RPC request/response
    cycle by the time it is called (the scope needed depends on `name`, which
    only exists inside the parsed `tools/call` body -- it cannot be known
    before that point). With this transport mounted `json_response=True`,
    `StreamableHTTPServerTransport._handle_post_request` always wraps the
    response to a parsed JSON-RPC request in HTTP 200 via
    `_create_json_response(response_message)` (no `status_code` override
    parameter is threaded through from a tool handler) -- and the low-level
    `Server`'s own request loop catches any exception raised from within a
    `call_tool` handler and folds it into a JSON-RPC error, never an ASGI
    response of its own. So this dispatcher has no mechanism to make the
    surrounding HTTP response anything other than 200, and raising instead of
    returning would only trade a clear `isError=True` result for a generic
    JSON-RPC INTERNAL_ERROR -- worse for the client, not better. A true
    RFC 6750 403 challenge stays reserved for CONNECTION-level rejection
    (missing/invalid/expired bearer -- see `_oauth_401` / `mcp_asgi_app`
    below), which runs before the session manager ever parses the body and
    can therefore still raise a real `HTTPException` the ASGI stack turns
    into a genuine HTTP status. Per-tool scope is not a connection property,
    so it cannot use that path. `docs/reference/mcp-tools.md` and
    `src/config/settings.py` describe this actual shape, not a 403 that never
    fires; see `tests/security/test_oauth_token_validation.py::
    TestInsufficientScope` for the pinned status/body/headers.

    Executes the tool (inherent#392 follow-up)
    -------------------------------------------
    #295 shipped this function stopping BEFORE `tool.handler`, unconditionally,
    because mapping an OAuth token's `sub` to an Inherent user/workspace was
    explicitly out of #295's scope ("the resource-server half only"). That
    made every OAuth caller -- which is how claude.ai's custom connectors
    ALWAYS connect -- unable to execute a single tool, unusable for #392's
    actual point. `src.services.auth.resolve_oauth_user` (called once, inside
    `Principal.from_oauth_claims`, so `principal.resolved_user_id` is already
    known by the time this function runs) closes that gap with a minimal,
    generic, CONFIG-FIRST identity link (`OAUTH_USER_ID_CLAIM` / Mongo subject lookup /
    `OAUTH_SUBJECT_USERS`) -- see that function's docstring.

    - `principal.resolved_user_id` set -> `_api_key_info_for_oauth` builds
      the SAME `APIKeyInfo` shape every handler already expects (unscoped
      `workspace_id`, permissions derived from the token's OWN granted
      scopes via `permissions_from_scopes`) and this function runs the tool
      exactly like the API-key path does below it, INCLUDING vertical-pack
      tool profiles (`_resolve_profile_tools_safe`, same rule: profile tools
      only when this identity's authorized-workspace set has exactly one
      member) and the SAME error-classification convention.
    - `principal.resolved_user_id` is `None` (no `OAUTH_USER_ID_CLAIM` claim
      on the token and no `OAUTH_SUBJECT_USERS` entry for its `sub` -- the
      default, unconfigured case) -> a clear, honest, DISTINCT rejection
      (see the dedicated error text below) once scope and quota checks have
      already passed, never a fabricated or guessed identity -- executing a
      tool against one would be the exact fail-OPEN issue #295's own
      comments warn against.
    """
    # Resolved once, up front: needed for BOTH the profile-tool lookup below
    # (a profile tool's mere EXISTENCE for this caller depends on identity)
    # and the eventual `tool.handler` dispatch, so there is exactly one
    # `_api_key_info_for_oauth` call per request, not two independently
    # (im)possible-to-drift ones.
    key_info: APIKeyInfo | None = None
    if principal.resolved_user_id:
        key_info = _api_key_info_for_oauth(principal, principal.resolved_user_id)

    tool = _http_tools().get(name)
    if tool is None and key_info is not None:
        tool = (await _resolve_profile_tools_safe(key_info)).get(name)
    if tool is None:
        # Same undifferentiated message as the API-key path (see the
        # comment on that branch above) -- whether the tool never existed,
        # is HTTP-excluded, or is a profile tool this identity cannot resolve
        # is not something a caller should be able to probe for. Note: an
        # UNRESOLVED identity (key_info is None) can therefore never reach a
        # profile tool by name here either -- it falls through to this same
        # "unknown tool" branch for any non-built-in name, and to the
        # dedicated "no identity link" rejection below for a BUILT-IN one.
        return _error_result(f"Error: Unknown tool '{name}'", FAILURE_CLASS_UNKNOWN_TOOL)

    required_scope = PERMISSION_SCOPE_MAP.get(tool.permission, tool.permission)
    if not principal.has_scope(required_scope):
        # Attribution (#393): logged even though no APIKeyInfo exists yet for
        # this principal -- audit_denied needs one (it derives
        # principal_type/id from `key_info.key_id`), so use the resolved one
        # when we have it and otherwise the bare-subject helper.
        if key_info is not None:
            audit_denied(tool, name, key_info, arguments, surface="mcp")
        else:
            audit_denied_unresolved_oauth(
                tool, name, principal.principal_id, arguments, surface="mcp"
            )
        return CallToolResult(
            content=[
                TextContent(
                    type="text",
                    text=f"Error: token missing required scope '{required_scope}'",
                )
            ],
            structuredContent={
                "error_class": FAILURE_CLASS_AUTHORIZATION,
                "error": "insufficient_scope",
                "scope": required_scope,
            },
            isError=True,
        )

    # Per-identity quota enforcement (#309) applies to the OAuth principal
    # exactly as it does to an API-key one -- both are the same `Principal`
    # seam. `workspace_ids_for_max_documents` is now available whenever
    # identity resolved (inherent#392 follow-up) -- the SAME
    # `_workspace_ids_for_quota` helper the API-key path uses, since
    # `key_info` is the same shape either way. An UNRESOLVED identity still
    # gets the other three limits (calls_per_minute/calls_per_month/
    # writes_per_day, which need no workspace context) fully enforced, and
    # `max_documents` fails OPEN with a loud log for that caller only (see
    # `quotas._check_max_documents`) -- unchanged from #295's shipped
    # behaviour for the still-possible "no identity link configured" case.
    denial = await check_quota(
        principal,
        name,
        tool.permission,
        workspace_ids_for_max_documents=(
            (lambda: _workspace_ids_for_quota(key_info)) if key_info is not None else None
        ),
        creates_new_document=(
            (lambda: _creates_new_document(key_info, arguments)) if key_info is not None else None
        ),
    )
    if denial is not None:
        publish_usage_event(principal, name, allowed=False)
        if key_info is not None:
            audit_denied(tool, name, key_info, arguments, surface="mcp")
        else:
            audit_denied_unresolved_oauth(
                tool, name, principal.principal_id, arguments, surface="mcp"
            )
        return _quota_exceeded_result(denial)

    if key_info is None:
        # Scope-authorized but UNRESOLVABLE identity (inherent#392
        # follow-up): distinct from `insufficient_scope` above -- the token
        # IS authorized for this tool, there is simply no Inherent
        # user/workspace configured to run it against yet. See
        # `resolve_oauth_user`'s docstring (src/services/auth.py) for the
        # ways an operator closes this: the Mongo lookup
        # (`OAUTH_SUBJECT_LOOKUP_*`), `OAUTH_USER_ID_CLAIM` or `OAUTH_SUBJECT_USERS`.
        #
        # Attribution (#393): logged as "denied" too -- a caller reading the
        # audit trail must be able to see this OAuth subject tried and was
        # rejected, not just silently missing.
        audit_denied_unresolved_oauth(tool, name, principal.principal_id, arguments, surface="mcp")
        return _error_result(
            "Error: no Inherent identity is linked to this token's subject -- "
            "this login has no Inherent user yet. Operator: make sure the user "
            "record carries the field named by OAUTH_SUBJECT_LOOKUP_FIELD, or "
            "set OAUTH_USER_ID_CLAIM or OAUTH_SUBJECT_USERS (see "
            "docs/reference/mcp-tools.md's 'Connecting claude.ai' section)",
            FAILURE_CLASS_AUTHENTICATION,
        )

    try:
        # Attribution (#393): the ONE choke point for HTTP OAuth calls -- see
        # src/mcp_server/audit.py's module docstring. key_info here is the
        # synthesized identity built above from principal.resolved_user_id,
        # so `dispatch_and_audit`'s key_id-prefix check correctly reports
        # principal_type="oauth".
        content = await dispatch_and_audit(tool, name, key_info, arguments, surface="mcp")
    except Exception as exc:  # noqa: BLE001 - must not crash the transport
        logger.error("MCP HTTP tool error (oauth)", tool=name, error=str(exc))
        return _error_result(f"Error: {exc}", FAILURE_CLASS_INTERNAL)

    publish_usage_event(principal, name, allowed=True)

    if content and isinstance(content[0], TextContent) and content[0].text.startswith("Error:"):
        return _error_result(content[0].text, _classify_handler_error(content[0].text))

    return _success_result(content)


class _StreamableHTTPEndpoint:
    """Adapts the raw ``mcp_asgi_app`` coroutine (defined inside
    ``mount_mcp_http`` below) into an object Starlette's ``Route`` recognizes
    as an ASGI app rather than a ``func(request) -> Response`` endpoint.

    ``Route.__init__`` inspects its ``endpoint``: a plain function or method
    is always wrapped via ``request_response()`` (which expects a
    ``Response`` return); only a callable that is NEITHER -- e.g. an instance
    of this class -- is used AS THE ASGI APP DIRECTLY, unwrapped. That is
    what gives the session manager the real ``send`` callable it needs to
    write its own response (see ``mount_mcp_http``'s ``add_route`` call).
    """

    def __init__(self, handler):
        self._handler = handler

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._handler(scope, receive, send)


def _looks_like_oauth_bearer(authorization: str | None) -> bool:
    """True for an `Authorization: Bearer <token>` header whose token is NOT
    an Inherent API key (#295's credential-shape dispatch).

    API keys are always issued with the `ink_` prefix (see
    `Makefile`'s `DEV_API_KEY`); a client is free to send one via either
    `X-API-Key` or `Authorization: Bearer ink_...` and both must keep
    resolving through the unchanged `get_api_key_info` path -- only a
    `Bearer` credential that does NOT start with `ink_` is treated as an
    OAuth access token.
    """
    if not authorization or not authorization.startswith("Bearer "):
        return False
    token = authorization[len("Bearer ") :]
    return not token.startswith("ink_")


def _resource_metadata_url(request: Request) -> str:
    """Absolute URL of this deployment's RFC 9728 metadata document,
    derived from the live request's own scheme+host rather than a fixed
    setting -- so the SAME challenge is correct in dev/staging/prod without
    a second base-URL knob that could drift from `error_base_url` (#222) or
    from whatever host the client actually reached."""
    return f"{str(request.base_url).rstrip('/')}/.well-known/oauth-protected-resource"


def _oauth_401(request: Request, *, error: str) -> HTTPException:
    """401 for a rejected OAuth bearer credential (#295).

    `detail` is a generic message -- never anything derived from the
    token or from a PyJWT exception's own text (see
    `verify_oauth_token`'s docstring on why that's never safe to surface).
    """
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired bearer token",
        headers={
            "WWW-Authenticate": build_www_authenticate(_resource_metadata_url(request), error=error)
        },
    )


def mount_mcp_http(app: FastAPI) -> StreamableHTTPSessionManager:
    """Mount the Streamable HTTP MCP transport at ``POST /mcp`` (#220).

    Design choices, each pinned by a test in
    ``tests/contract/test_mcp_http_transport.py``:

    - ``stateless=True``: every JSON-RPC call (initialize, tools/list,
      tools/call) is one independent HTTP request with no server-held session
      between them. A SaaS customer's key is re-validated on every call
      (immediate effect for revocation/expiry, #180) and the server holds no
      per-client session state that could leak across tenants or grow
      unbounded over a long-lived connection.
    - ``json_response=True``: ``POST /mcp`` returns a single JSON body
      instead of an SSE stream. This app's middleware stack
      (``AuthenticationMiddleware``, ``RateLimitingMiddleware``,
      ``AuditLoggingMiddleware``, ...) is built on Starlette's
      ``BaseHTTPMiddleware``, which is documented to interfere with
      long-lived streaming ASGI responses; a plain JSON response is not
      streaming and is unaffected by that. None of these tools send
      server-initiated notifications, so SSE buys nothing on this surface.
    - Auth is a plain HTTP gate (``mcp_asgi_app`` below), routed through the
      EXACT SAME ``src.services.auth.get_api_key_info`` REST's routes depend
      on, so a missing/invalid/expired key gets the SAME 401 REST returns --
      before the MCP session manager, and therefore before any JSON-RPC
      framing, ever sees the request. Tool-level PERMISSION denial (per-tool,
      not per-connection) is instead an ``isError=True`` ``CallToolResult``
      from ``call_tool`` above.
    - Mounted on the SAME app/port as REST (NOT ``settings.mcp_port``, which
      stays unused): the whole point of #220 is that MCP rides the same ASGI
      middleware stack REST does, so rate limiting (#213), audit logging,
      CORS, and security headers all apply to ``/mcp`` BY CONSTRUCTION rather
      than by a second, hand-maintained copy of each.

    Returns the ``StreamableHTTPSessionManager`` so ``src/main.py``'s
    lifespan can enter its ``.run()`` context -- required before
    ``handle_request`` will accept any request (its task group is ``None``
    until ``.run()`` has been entered).
    """
    http_server = create_http_mcp_server()
    session_manager = StreamableHTTPSessionManager(
        app=http_server,
        json_response=True,
        stateless=True,
    )

    async def mcp_asgi_app(scope: Scope, receive: Receive, send: Send) -> None:
        """Raw ASGI endpoint for ``/mcp``: header auth, then hand off.

        A raw ASGI callable (wrapped as ``_StreamableHTTPEndpoint`` and
        registered via ``add_route`` below, not a FastAPI ``@app.post``
        route) because the session manager needs the actual ``send``
        callable to write its own response -- a normal FastAPI endpoint only
        ever returns a ``Response`` object for Starlette's routing to send on
        its behalf, and cannot itself stream or hold the connection open the
        way the MCP transport controls its own framing.
        """
        request = Request(scope, receive)
        x_api_key = request.headers.get("x-api-key")
        authorization = request.headers.get("authorization")

        key_info: APIKeyInfo | None = None
        oauth_principal: Principal | None = None

        # Dispatch on credential SHAPE (#295, design constraint #5):
        # `X-API-Key` / `Authorization: Bearer ink_...` -> the existing
        # path, byte-for-byte unchanged below; `Authorization: Bearer
        # <anything else>`, only when OAuth is enabled -> the new OAuth
        # path. Everything else (including EVERY case when
        # `settings.oauth_enabled` is False) falls through to the original
        # `get_api_key_info` call unchanged -- this `if` is the ENTIRE
        # surface through which OAuth can affect behavior, so "oauth
        # disabled" really is "this module behaves exactly as it did before
        # #295" by construction, not by care taken elsewhere.
        if settings.oauth_enabled and _looks_like_oauth_bearer(authorization):
            assert authorization is not None  # narrowed by _looks_like_oauth_bearer
            token_str = authorization[len("Bearer ") :]
            try:
                claims = await verify_oauth_token(token_str)
            except TokenValidationError as exc:
                # `exc.reason` (e.g. "token_expired", "invalid_audience") is
                # for server-side diagnosis only -- see
                # `TokenValidationError`'s docstring for why it never reaches
                # the client. Logged as a bare reason code, never with the
                # token or any exception message that might echo it.
                logger.warning("oauth_token_rejected", reason=exc.reason)
                raise _oauth_401(request, error="invalid_token") from None
            try:
                oauth_principal = await Principal.from_oauth_claims(claims)
            except OAuthIdentityLookupError:
                # Fail closed (prime#329): the identity store is down, so we
                # cannot say who this token is. 503 (not 401): the token is
                # fine and a retry will work once Mongo is back.
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Identity lookup is temporarily unavailable. Retry shortly.",
                ) from None
        else:
            # Reuses REST's OWN dependency function directly (not "equivalent
            # logic re-implemented here") -- called as a plain coroutine with the
            # header values instead of through FastAPI's DI, which is exactly how
            # `Depends(get_api_key_info)` already resolves it on every REST
            # route. This is what makes #138 (workspace-scoped key binding) and
            # #180 (expiry) closed BY CONSTRUCTION for MCP: any future fix to
            # `require_api_key` / `get_api_key_info` applies to both surfaces the
            # moment it lands, with nothing in this module to keep in sync.
            # Raises `fastapi.HTTPException` on a missing/invalid/expired key,
            # which propagates out of this ASGI callable exactly like it would
            # out of a REST route handler -- Starlette's `ExceptionMiddleware`
            # (the SAME handler `setup_exception_handlers` registers for REST)
            # converts it to the SAME RFC 7807 401 response REST returns.
            try:
                key_info = await get_api_key_info(
                    x_api_key=x_api_key,
                    authorization=authorization,
                )
            except HTTPException as exc:
                # Advertise BOTH supported schemes on a 401 when OAuth is
                # enabled (#295, design constraint #1) -- never silently
                # replacing the `ApiKey` challenge REST/stdio clients
                # already rely on, just adding `Bearer` alongside it. `detail`
                # (the human-readable message) is untouched; only the
                # `WWW-Authenticate` header value changes, and only when
                # OAuth is enabled -- with it disabled this `except` block
                # re-raises `exc` completely unmodified, so the 401 stays
                # byte-identical to pre-#295 behavior.
                if settings.oauth_enabled and exc.status_code == status.HTTP_401_UNAUTHORIZED:
                    exc.headers = {
                        **(exc.headers or {}),
                        "WWW-Authenticate": build_www_authenticate(_resource_metadata_url(request)),
                    }
                raise

        token = _current_key_info.set(key_info)
        oauth_token = _current_oauth_principal.set(oauth_principal)
        endpoint_token = current_mcp_endpoint.set(str(request.base_url).rstrip("/"))
        try:
            await session_manager.handle_request(scope, receive, send)
        finally:
            current_mcp_endpoint.reset(endpoint_token)
            _current_key_info.reset(token)
            _current_oauth_principal.reset(oauth_token)

    # `add_route`, NOT `app.mount("/mcp", mcp_asgi_app)` -- tried and
    # reverted. `Mount`'s path regex requires a `/` (or more) AFTER the mount
    # path to match, so the BARE path the issue's install line requires
    # (`POST /mcp`, no trailing slash) never matches a `Mount("/mcp", ...)`;
    # only `/mcp/...` does, and Starlette's router 307-redirects `/mcp` to
    # `/mcp/` to compensate. Most HTTP clients follow a 307 (which preserves
    # method+body), but the issue asks for `/mcp` to work directly, not via
    # an extra redirect round trip. `add_route` matches `/mcp` exactly with
    # no such redirect (see `_StreamableHTTPEndpoint`'s docstring for why the
    # endpoint must be wrapped in a class instance to get there unwrapped).
    app.add_route("/mcp", _StreamableHTTPEndpoint(mcp_asgi_app), methods=["GET", "POST", "DELETE"])
    return session_manager
