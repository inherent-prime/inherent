"""MCP Server implementation for AI agent integration.

Tool registry (#100)
--------------------
Every tool is declared exactly once, in the ``_TOOLS`` registry at the bottom
of this module: name -> ToolDef(description, input_schema, permission,
handler). ``list_tools`` and the ``call_tool`` dispatcher both iterate the
registry, so a tool cannot be advertised without being callable, callable
without being advertised, or dispatched without a permission — the four
previously disjoint registration points (permission map, Tool() entry,
dispatch elif, schema) cannot drift.

Permission parity (#14)
-----------------------
Every tool validates the supplied API key and then checks that the key carries
the permission the equivalent REST route requires (see ``src/services/auth.py``
and the per-route dependencies). A key missing the required permission gets a
clear ``Error: ...`` response and the tool body NEVER runs — exactly like the
REST 403 path. Each tool's permission lives on its ``_TOOLS`` entry.

Expiry parity (#180)
---------------------
``call_tool`` calls ``key_info.is_expired()`` itself, immediately after
``validate_api_key`` returns and before any registry/permission lookup —
mirroring REST's ``require_api_key`` (``src/services/auth.py``), which
likewise re-checks expiry rather than trusting the DB layer alone. Do not
remove this check on the assumption that "the DB query already filters
``expires_at``" — that is true of the current Postgres-backed
``DatabaseService`` but is not a contract every implementation is guaranteed
to uphold, and REST does not make that assumption either.

Search-feature parity (#14)
---------------------------
``search_documents`` / ``search_memory`` expose the same knobs as POST
/v1/search (search_mode, document_ids, include_context, context_window,
min_score, alpha) and build the SearchRequest through the shared
``build_search_request`` helper so the two surfaces never drift.

Output convention (#40, #409)
-----------------------------
Tools return ``list[TextContent]`` (existing convention). For the memory
primitives the text payload embeds a JSON ``structured`` block so agents can
parse the result deterministically while humans still get a readable summary.
Since #409 both dispatchers (stdio here, HTTP in ``http_transport.py``) also
return that same payload as MCP ``CallToolResult.structuredContent`` on
success (see ``StructuredTextContent``); the text is unchanged for clients
that still parse the embedded block.

Behaviour annotations (#308)
----------------------------
Every ``ToolDef`` carries MCP ``ToolAnnotations`` (read-only / write,
destructive, idempotent) that both transports advertise on ``tools/list``.
The field has no default, so a new tool must choose one of ``_READ_ONLY`` /
``_WRITE_IDEMPOTENT`` / ``_WRITE_ADDITIVE`` / ``_DESTRUCTIVE``;
``tests/contract/test_mcp_tool_annotations.py`` pins the choice per tool.

Workspace scoping parity (#138)
--------------------------------
Every tool that needs "which workspaces can this key touch" calls
``src.services.auth.get_authorized_workspace_ids`` — the SAME rule REST's
``_resolve_workspace`` enforces: a workspace-scoped key (``APIKeyInfo.
workspace_id`` set) is bound to exactly that one workspace, never the
owning user's full workspace set. Do NOT call
``database.get_user_workspace_ids`` directly from a tool handler — that was
the #138 defect (a scoped key could reach any workspace its owner owned via
MCP, while REST correctly rejected the identical request with 403).

HTTP transport parity (#220)
-----------------------------
This module is the ONLY place a tool is declared. ``src/mcp_server/http_transport.py``
mounts a Streamable HTTP transport (``POST /mcp`` inside ``inh-public-api-svc``)
that derives its advertised surface from ``_TOOLS`` programmatically — filtering
on ``ToolDef.http_exposed`` and stripping ``api_key`` from every schema (the key
comes from the ``X-API-Key`` / ``Authorization`` header on HTTP, never a tool
argument) — rather than declaring a second copy of any tool. stdio (this
module's ``run_mcp_server``) is completely unaffected by the HTTP transport:
same registry, same handlers, same ``api_key``-in-schema contract. See
``http_transport.py`` for the HTTP-specific auth/permission/error wiring.

Upload parity (#87 Task 3)
---------------------------
``upload_document`` is the MCP counterpart of POST /v1/documents, but TEXT
content only: the tool accepts ``content`` as a UTF-8 string (not raw bytes),
so ``content_type`` must be one of the MCP-eligible types in
``inh_contracts.file_types.FILE_TYPE_REGISTRY`` — every spec whose
``surfaces`` includes ``"mcp"`` (see ``SUPPORTED_TEXT_MIME_TYPES`` below for
the live set derived from it, and ``docs/reference/file-types.md`` for the
generated, exhaustive list; #193 review: do not hardcode a type list here
again — this docstring is a plain string literal, not an f-string, so it
CANNOT be regenerated at import time the way ``SUPPORTED_TEXT_MIME_TYPES``
and the schema description below are; some MCP-eligible types are not
``text/*`` MIME types at all, per the registry's ``surfaces`` field, so
"TEXT content" describes the wire transport, not the declared MIME type).
Omitting ``content_type`` derives it from ``filename``'s
extension when recognized as MCP-eligible, falling back to
``text/plain`` otherwise (see ``_default_upload_content_type``; #208 --
was ``text/markdown`` until #208, which mislabelled Dockerfile/Makefile/
README/.gitignore/archive.tar.gz as markdown). Binary
uploads (PDF, DOCX, PNG, ...) remain REST-only by design — the tool rejects
an unsupported ``content_type`` with a message pointing the caller at
POST /v1/documents. Both surfaces share the exact same
validate/dedup/store/enqueue pipeline via ``src.services.document_intake``.
"""

import hashlib
import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone

from inh_contracts.events import CHUNKING_STRATEGIES
from inh_contracts.file_types import (
    explicitly_unsupported_message_for_extension,
    explicitly_unsupported_message_for_mime,
    get_narrower_spec,
    get_spec_for_extension,
    junk_file_message,
    legacy_format_hint_for_mime,
    mcp_mime_types,
    mime_type_for_extension,
)
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool, ToolAnnotations
from pydantic import ValidationError
from sqlalchemy import text

from src.api.v1.whoami import build_whoami
from src.config.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from src.config.settings import settings
from src.core.exceptions import BadRequestError, ServiceUnavailableError
from src.mcp_server.audit import (
    audit_denied,
    dispatch_and_audit,
    record_returned_chunk_ids,
    record_workspace_ids,
)
from src.middleware.request_context import current_correlation_id
from src.models.api_key import APIKeyInfo
from src.models.conversation import ConversationTurnBatchRequest, ConversationTurnIn
from src.models.document import (
    DEFAULT_MAX_CHARS,
    MAX_CHUNK_CONTENT_CHARS,
    MAX_MAX_CHARS,
    MIN_MAX_CHARS,
    chunk_content_error,
    windowed_document_context,
)
from src.models.evals import FeedbackRequest
from src.models.search import SearchResult
from src.services.auth import (
    describe_workspace_denial,
    get_authorized_workspace_ids,
    viewer_write_denial,
)
from src.services.compensation import mark_document_failed_with_retry
from src.services.conversation_intake import intake_turns
from src.services.data_plane import data_plane_user_id
from src.services.database import get_database
from src.services.document_intake import intake_document
from src.services.eval_capture import capture_enabled, capture_search_event, purge_expired_events
from src.services.eval_feedback import EventNotFoundError, submit_feedback
from src.services.eval_scorecard import build_scorecard
from src.services.lineage import build_lineage
from src.services.quality_gate import evaluate as evaluate_quality
from src.services.search import (
    SearchService,
    TagFilterError,
    build_search_request,
    get_search_service,
    merge_page,
)
from src.services.verify import verify_claim
from src.services.workspace_provisioning import (
    WorkspaceProvisioningError,
    create_workspace_via_host,
)
from src.utils import get_logger

logger = get_logger(__name__)

# A tool handler receives the already-authenticated key and the raw arguments.
ToolHandler = Callable[["APIKeyInfo", dict], Awaitable[list[TextContent]]]

# The text MIME types upload_document accepts, derived from the single
# FILE_TYPE_REGISTRY (#117) instead of a `.startswith("text/")` guess over
# ALLOWED_MIME_TYPES. The registry's explicit `surfaces` field is what marks
# a type MCP-eligible, so this can never drift from intake_document's own
# understanding of the allow-list, and a future type can be text/*-shaped
# without being (or not being) MCP-safe without the two disagreeing.
# Binary types (PDF/DOCX/PNG) stay REST-only by design.
SUPPORTED_TEXT_MIME_TYPES = mcp_mime_types()

# Human-readable rendering of the same list, used ONCE below on the
# `content_type` schema property's description (#193) -- previously a
# hand-typed "text/plain, text/markdown (default), text/csv, text/html"
# string that stopped matching SUPPORTED_TEXT_MIME_TYPES the moment #121/#122/
# #127 added YAML/TOML/XML/code/SRT/VTT (30 types today, several of them not
# text/*-prefixed at all -- e.g. application/typescript, application/x-sh).
# `list_tools` is the surface an MCP agent actually reads before ever opening
# docs/, so this string must be regenerated from the registry, not restated.
# Deliberately NOT also inlined into the tool-level `description` (review
# follow-up, coordinator adversarial pass): both descriptions ship on every
# `list_tools` response, so a second full copy there was ~640 duplicated
# characters of pure context cost with no reader who couldn't already see the
# property description in the same payload.
#
# Deliberately NOT a JSON Schema `enum` either (#193 coordinator review, item
# 6 -- tried and reverted): the MCP SDK's `call_tool` wrapper validates
# arguments against `inputSchema` via jsonschema BEFORE the handler ever
# runs (`validate_input=True` by default, see
# `mcp.server.lowlevel.server.Server.call_tool`). An `enum` restricted to
# SUPPORTED_TEXT_MIME_TYPES would make the framework reject any
# EXPLICITLY-declared out-of-set value -- including the ones this tool
# deliberately accepts at the schema level so its OWN handler can give
# actionable guidance (a legacy `.doc` gets a "convert to .docx" message; a
# binary type like `application/pdf` gets "use POST /v1/documents instead")
# -- with a generic "'application/pdf' is not one of [...]" error instead,
# silently deleting that guidance. Proven by running the existing contract
# suite with `enum` added: `test_legacy_doc_rejected_with_explicit_content_type`,
# `test_binary_content_type_rejected_with_rest_only_message`, and
# `test_unsupported_text_content_type_rejected_at_mcp_boundary` all failed
# this way. A prose list costs the same bytes but does not intercept calls
# before the handler runs.
_SUPPORTED_TEXT_MIME_TYPES_TEXT = ", ".join(SUPPORTED_TEXT_MIME_TYPES)


@dataclass(frozen=True)
class ToolDef:
    """Everything the server needs to know about one MCP tool (#100).

    Declared once in the ``_TOOLS`` registry (bottom of this module, after the
    handlers it references). ``list_tools`` and ``call_tool`` both iterate the
    registry, so advertisement, dispatch, schema, and permission can't drift.
    """

    description: str
    input_schema: dict
    permission: str  # mirrors the REST per-route dependency (#14)
    handler: ToolHandler
    # MCP behaviour hints (#308): read-only vs. write, destructive or not,
    # idempotent or not. Advertised on ``tools/list`` by both transports so
    # agents know which calls need a confirmation. Deliberately NO default:
    # a new tool must pick one of the constants below (``_READ_ONLY`` etc.)
    # or the registry entry does not construct.
    annotations: ToolAnnotations
    # Whether this tool is advertised on the Streamable HTTP transport (#220).
    # Default True: a tool is on HTTP unless explicitly opted out here, so
    # exclusion is DATA on the registry entry itself (see http_transport.py's
    # ``list_tools``), not a second hardcoded name list that could drift from
    # this one. stdio (this module) ignores the flag entirely -- every tool
    # stays reachable over stdio regardless of its HTTP exposure.
    http_exposed: bool = True
    # Whether this tool returns retrieved chunk content, and so must be
    # attributed in the audit trail (inherent#393). Default False: most
    # tools (whoami, upload_document, delete_document, ...) never surface
    # evidence and are audited exactly as before this change -- no event at
    # all. True for search_documents/search_memory/get_citations/
    # get_document_context/list_chunks and every vertical-pack profile tool
    # (``tool_profiles.build_profile_tools``). ``src/mcp_server/audit.py``'s
    # ``dispatch_and_audit``/``audit_denied`` are the ONE choke point that
    # reads this flag; nothing else in this module checks it.
    returns_chunk_content: bool = False


# Behaviour annotations (#308), one per kind of tool. Every tool works only on
# this deployment's own knowledge base, so openWorldHint is False throughout.
# destructive/idempotent hints are left unset on read-only tools: the MCP
# spec says they only mean something when readOnlyHint is false.
_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
# Adds data; repeating the same call changes nothing (content-hash dedup,
# turn_id dedup, re-ingest of the same bytes, last-write-wins upsert).
_WRITE_IDEMPOTENT = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
)
# Adds data; repeating the call adds it again (a new chunk, a new workspace).
_WRITE_ADDITIVE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
)
# Removes or overwrites stored data; repeating it has no further effect.
_DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
)
# Overwrites stored data and each call re-runs the work (refresh re-chunks the
# document, discarding manual chunk edits), so a retry is not a no-op (#308).
_DESTRUCTIVE_NON_IDEMPOTENT = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False
)


# Schema shared by the two search-shaped tools so they stay identical (#14/#40).
_SEARCH_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "api_key": {"type": "string", "description": "Your Inherent API key"},
        "query": {"type": "string", "description": "The search query"},
        "workspace_id": {
            "type": "string",
            "description": "Optional: specific workspace to search. If omitted, searches every "
            "workspace your key is authorized for (a workspace-scoped key: exactly its bound "
            "workspace; a key with no fixed workspace: every workspace you own).",
        },
        "limit": {
            "type": "integer",
            "description": "Maximum number of results (1-100, default 10)",
            "default": 10,
        },
        "min_score": {
            "type": "number",
            "description": "Minimum similarity score in [0,1] (default 0.0)",
            "default": 0.0,
        },
        "document_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional: restrict the search to these document IDs",
        },
        "search_mode": {
            "type": "string",
            "enum": ["semantic", "hybrid", "keyword"],
            "description": "Retrieval strategy (default semantic)",
            "default": "semantic",
        },
        "alpha": {
            "type": "number",
            "description": "Hybrid fusion weight in [0,1] (1.0=vector-heavy, 0.0=keyword-heavy); only used when search_mode=hybrid",
            "default": 0.7,
        },
        # Vertical pack tag filters (inherent#392) -- same shape REST's
        # SearchRequest.filters has had since #390: {field: value} or
        # {field: [values]} (any-of). Only valid for a workspace bound to a
        # vertical pack; an unbound workspace or an unknown field name gets a
        # friendly "Error: ..." message (TagFilterError), never a traceback
        # -- see _run_search's try/except below.
        "filters": {
            "type": "object",
            "description": "Optional: vertical pack tag filters, {field: value} or "
            "{field: [values]} (any-of). Requires the (single) searched workspace to be "
            "bound to a vertical pack; an unknown field name is rejected with a message "
            "naming the pack's actual fields.",
        },
        "user_tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional: only return memories and conversation turns that have at "
            "least one of these tags (the `tags` given to remember or "
            "append_conversation_turns). Matches whole tags, ignoring case.",
        },
        # include_context / context_window were advertised but never honored by
        # _run_search (a silent no-op). Use the dedicated get_document_context
        # tool for surrounding chunks instead (#29).
    },
    "required": ["api_key", "query"],
}

# Schema for report_feedback (evals v1): an agent's verdict on one captured
# search event (see src/models/evals.py FeedbackRequest).
_FEEDBACK_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "api_key": {"type": "string", "description": "Your Inherent API key"},
        "event_id": {
            "type": "string",
            "description": "The event_id returned on the search response you are judging",
        },
        "verdict": {
            "type": "string",
            "enum": ["answered", "partial", "not_relevant"],
            "description": "Did the returned evidence answer the query?",
        },
        "useful_chunk_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "chunk_ids from the results that actually answered it",
        },
        "note": {"type": "string", "description": "Optional short explanation"},
    },
    "required": ["api_key", "event_id", "verdict"],
}

# Schema for get_retrieval_health (evals v1): the workspace scorecard.
_HEALTH_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "api_key": {"type": "string", "description": "Your Inherent API key"},
        "workspace_id": {"type": "string", "description": "Workspace to report on"},
    },
    "required": ["api_key", "workspace_id"],
}


def create_mcp_server() -> Server:
    """Create and configure the MCP server."""
    server = Server("inherent-knowledge-base")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        """List available MCP tools straight from the registry (#100)."""
        return [
            Tool(
                name=name,
                description=tool.description,
                inputSchema=tool.input_schema,
                annotations=tool.annotations,
            )
            for name, tool in _TOOLS.items()
        ]

    @server.call_tool()
    async def call_tool(
        name: str, arguments: dict
    ) -> list[TextContent] | tuple[list[TextContent], dict]:
        """Handle tool calls: authenticate, enforce permission, then dispatch.

        A successful handler result that carries a structured payload
        (``_structured``, #409) is returned as a ``(content, structured)``
        tuple, which the MCP SDK turns into ``CallToolResult`` with the text
        unchanged in ``content`` and the payload in ``structuredContent``.
        Every error path still returns plain text, exactly as before.
        """
        try:
            api_key = arguments.get("api_key")
            if not api_key:
                return [TextContent(type="text", text="Error: API key is required")]

            # Validate API key
            database = await get_database()
            key_info = await database.validate_api_key(api_key)

            if not key_info:
                return [TextContent(type="text", text="Error: Invalid or expired API key")]

            # Expiry parity with REST (#180): require_api_key
            # (src/services/auth.py) calls key_info.is_expired() itself after
            # validate_api_key returns, rather than trusting the DB layer
            # alone to have filtered an expired row. The real Postgres-backed
            # DatabaseService.validate_api_key happens to filter expiry too
            # (so this was not exploitable through it), but MCP's dispatcher
            # previously had no check of its own — any alternate
            # DatabaseService implementation that returned an already-expired
            # key_info would be silently accepted here while REST rejected
            # the identical key. Checked before the registry lookup so an
            # expired key never reaches permission checks or a tool handler.
            if key_info.is_expired():
                return [TextContent(type="text", text="Error: API key has expired")]

            # Registry lookup (#100): advertisement, permission, and dispatch
            # all come from the same ToolDef, so they cannot disagree.
            tool = _TOOLS.get(name)
            if tool is None:
                return [TextContent(type="text", text=f"Error: Unknown tool '{name}'")]

            # Permission parity with REST (#14): check BEFORE executing the body
            # so a denied key never reaches the search/db/verify services.
            if not key_info.has_permission(tool.permission):
                # Attribution (#393): a permission-denied call to a
                # retrieval-returning tool is still logged, with
                # outcome="denied" and no returned ids -- see audit.py's
                # docstring for why this is a no-op for every other tool.
                audit_denied(tool, name, key_info, arguments, surface="mcp")
                return [
                    TextContent(
                        type="text",
                        text=f"Error: API key does not have '{tool.permission}' permission",
                    )
                ]

            # Attribution (#393): the ONE choke point for stdio -- see
            # src/mcp_server/audit.py's module docstring.
            content = await dispatch_and_audit(tool, name, key_info, arguments, surface="mcp")
            structured = structured_content_of(content)
            if structured is not None:
                return content, structured
            return content

        except Exception as e:
            logger.error("MCP tool error", tool=name, error=str(e))
            return [TextContent(type="text", text=f"Error: {str(e)}")]

    return server


class StructuredTextContent(list[TextContent]):
    """A handler's ``list[TextContent]`` that also carries its payload (#409).

    Handlers keep returning a plain list of ``TextContent`` (the #40
    convention every dispatcher, the audit choke point and every existing test
    relies on), so this is a ``list`` subclass rather than a new return type:
    anything that only reads the text is unaffected. The two dispatchers read
    ``.structured`` back via ``structured_content_of`` and return it as MCP
    ``CallToolResult.structuredContent`` -- the field MCP clients actually
    read -- so an agent no longer has to dig ``event_id`` out of a JSON block
    embedded in prose.
    """

    def __init__(self, content: list[TextContent], structured: object) -> None:
        super().__init__(content)
        self.structured = structured


def structured_content_of(content: list[TextContent]) -> dict | None:
    """The payload to return as ``structuredContent`` for a handler result,
    or ``None`` when there is none (#409).

    Only a JSON *object* qualifies: the MCP spec types ``structuredContent``
    as an object, so a handler whose payload is not a dict keeps returning
    text only, exactly as before.
    """
    structured = getattr(content, "structured", None)
    return structured if isinstance(structured, dict) else None


def _structured(summary: str, payload: object) -> StructuredTextContent:
    """Wrap a human summary plus a machine-parseable JSON block (#40).

    The text content keeps the existing list[TextContent] convention while
    embedding a ``structured`` JSON object agents can parse deterministically.
    Since #409 the same payload also rides along on the returned list (see
    ``StructuredTextContent``) so the dispatchers can return it as MCP
    ``structuredContent``. It is the JSON round-trip of the embedded block
    (``default=str`` applied once), so ``structuredContent`` and the text
    block can never disagree and never hold a non-JSON value (datetime, ...).
    """
    block = json.dumps({"structured": payload}, default=str)
    return StructuredTextContent(
        [TextContent(type="text", text=f"{summary}\n\n```json\n{block}\n```")],
        json.loads(block)["structured"],
    )


async def _get_workspace_ids(
    key_info: APIKeyInfo, requested_workspace_id: str | None, *, permission: str = "read"
) -> tuple[list[str], str | None]:
    """
    Determine which workspace IDs to use for a query.

    Authorisation comes from ``get_authorized_workspace_ids`` — the SAME rule
    REST's ``_resolve_workspace`` enforces (#138): a workspace-scoped key is
    bound to exactly its one workspace (never the user's full owned set),
    while a user-scoped key may use any workspace the user owns. Before the
    #138 fix this function called ``database.get_user_workspace_ids``
    directly, which only ever reflected the user's full owned set and ignored
    ``key_info.workspace_id`` entirely — a scoped key could reach any
    workspace its owner owned via MCP even though REST rejected that same
    request with 403.

    The rejection text comes from ``describe_workspace_denial`` — the SAME
    wording REST's ``_resolve_workspace`` raises (#138 follow-up). A generic
    "you don't have access" reads to an agent as "that workspace doesn't
    exist" and invites it to guess other ids or give up; naming a scoped
    key's own bound workspace costs nothing (it's the caller's own grant) and
    lets the caller retry immediately with the right id.

    ``permission="write"`` (prime#331) applies the workspace role rule: a
    workspace where the caller is only a viewer is not authorised, and the
    rejection says so. Write tools pass it; read/search tools keep the default.

    Returns:
        tuple of (workspace_ids list, error message or None)
    """
    database = await get_database()
    authorized = await get_authorized_workspace_ids(key_info, database, permission=permission)

    if requested_workspace_id:
        # User specified a workspace - verify it is in the key's authorised set.
        if requested_workspace_id not in authorized:
            viewer_detail = (
                await viewer_write_denial(key_info, requested_workspace_id, database)
                if permission == "write"
                else None
            )
            return (
                [],
                f"Error: {viewer_detail or describe_workspace_denial(key_info, requested_workspace_id)}",
            )
        return [requested_workspace_id], None
    else:
        # No workspace specified - use every workspace the key is authorised
        # for (exactly one, for a scoped key; every owned workspace otherwise).
        if not authorized:
            return [], "No workspaces found. Upload documents to create a workspace."
        return authorized, None


async def _run_search(
    key_info: APIKeyInfo,
    arguments: dict,
    *,
    capture: bool = False,
) -> tuple[list, list[str], str | None, str | None]:
    """Shared retrieval used by search_documents/search_memory/get_citations.

    Builds the SearchRequest via the shared ``build_search_request`` helper (so
    it matches REST exactly, #14), fans out over the authorised workspaces, and
    returns (results, workspaces_searched, error, event_id). ``results`` items
    are ``(workspace_id, SearchResult)`` tuples sorted by score and truncated to
    the requested limit. ``workspaces_searched`` is the ACTUAL set queried —
    not the caller's ``workspace_id`` argument, which is often absent — so
    callers can state real coverage instead of assuming "all workspaces" (#138
    follow-up: a workspace-scoped key silently narrows this to one, and the
    caller must be able to see that, not just guess it from an unqualified
    "across all workspaces" claim).

    Evals capture (#241, and #241 review finding 1): capture is OPT-IN via the
    ``capture`` keyword-only parameter, default ``False`` — it is never an
    implicit side effect of calling this shared retrieval helper. Only when a
    SINGLE-workspace search is run with ``capture=True`` does it mint an eval
    capture event through ``capture_search_event`` — the exact same shared
    helper ``src/api/v1/search.py`` calls for REST — so the two transports
    capture through one code path instead of two independently-written ones
    that could drift. ``_handle_search`` (search_documents / search_memory)
    passes ``capture=True`` explicitly: report_feedback's schema promises an
    event_id "from the search response you are judging", and that promise is
    a search a caller can give feedback on. ``_handle_get_citations`` does
    NOT set it — get_citations is a citation *view* over the same retrieval,
    not a user-facing search result an agent judges, and it has never
    returned an event_id, so a minted event would be an orphan no agent could
    ever submit feedback against (before this fix, capture ran unconditionally
    here and get_citations silently double-counted every MCP query in
    analytics while depressing MCP feedback-rate metrics). A multi-workspace
    fan-out never mints an event regardless of ``capture``, matching REST
    (which only ever captures its own single-workspace branch): there is no
    one response to attribute a multi-workspace event to. ``event_id`` is
    ``None`` whenever capture wasn't requested, wasn't single-workspace,
    capture is disabled, or the write failed — the caller decides
    whether/how to surface it.
    """
    requested_workspace_id = arguments.get("workspace_id")
    query = arguments.get("query", "")
    if not query:
        return [], [], "Error: Query is required", None

    workspace_ids, error = await _get_workspace_ids(key_info, requested_workspace_id)
    if error:
        return [], [], error, None

    try:
        request = build_search_request(arguments)
    except ValidationError as exc:
        # Names the bad fields only, like append_conversation_turns.
        return [], workspace_ids, f"Error: invalid search: {_validation_problems(exc)}", None
    search_service: SearchService = await get_search_service()

    tagged: list[tuple[str, SearchResult]] = []
    event_id: str | None = None
    single_workspace = len(workspace_ids) == 1
    for workspace_id in workspace_ids:
        # Friendly errors (inherent#392): TagFilterError (an unbound
        # workspace, or a filter field the pack's tag schema doesn't
        # declare) must surface as a normal "Error: ..." tool result, never
        # an unhandled exception -- the stdio dispatcher's outer try/except
        # would already turn this into text, but doing it here gives the
        # SAME message on both transports and lets http_transport.py
        # classify it as a `tool_error`/`validation_error` instead of the
        # generic `internal_error` an uncaught exception gets there.
        try:
            # Search the workspace OWNER's tenant so a member sees the whole
            # workspace (prime#331); capture below keeps the real caller.
            tenant_user_id = await data_plane_user_id(
                await get_database(), workspace_id, key_info.user_id
            )
            response = await search_service.search(workspace_id, tenant_user_id, request)
        except TagFilterError as exc:
            return [], workspace_ids, f"Error: {exc}", None
        for result in response.results:
            tagged.append((workspace_id, result))

        if capture and single_workspace and capture_enabled(workspace_id):
            event_id = await capture_search_event(
                transport="mcp",
                workspace_id=workspace_id,
                user_id=key_info.user_id,
                request=request,
                response=response,
            )
            # Retention purge is the slow half of capture (#240) and MCP has
            # no BackgroundTasks-style queue to defer it onto the way REST
            # does — awaited here rather than fired-and-forgotten so there is
            # no unmanaged task whose exceptions/lifecycle nothing owns.
            # purge_expired_events never raises (best-effort by contract), so
            # this cannot turn into a search failure.
            await purge_expired_events(workspace_id)

    page = merge_page(tagged, request.limit)
    return page, workspace_ids, None, event_id


def _coverage_note(workspace_ids: list[str]) -> str:
    """Describe the ACTUAL set of workspaces a call covered, for use in both
    the human summary and (as ``workspaces_searched``) the structured JSON
    payload (#138 follow-up).

    Never says "all workspaces" — that phrase is only true for a user-scoped
    key with no narrower request, and reads as false coverage for a
    workspace-scoped key (which is authorised for exactly one, regardless of
    how many its owner owns) or for an explicit single-workspace request.
    Stating the real, named set costs nothing and lets an agent verify
    coverage instead of trusting prose.
    """
    if len(workspace_ids) == 1:
        return f" in workspace '{workspace_ids[0]}'"
    if not workspace_ids:
        return ""
    return f" across your {len(workspace_ids)} authorized workspaces ({', '.join(workspace_ids)})"


async def _handle_search(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle search_documents / search_memory tools (#14/#40).

    The summary states the ACTUAL set of workspaces searched via
    ``_coverage_note``, and the structured payload carries the same set as
    ``workspaces_searched`` (#138 follow-up) — narrowing to a scoped key's one
    workspace is correct behavior, but claiming "across all workspaces" while
    only one was searched is a false affirmation an agent has no way to catch
    from prose alone. ``workspaces_searched`` gives it a programmatic check.

    ``event_id`` (#241) is the capture handle ``report_feedback``'s schema
    promises: "pass the event_id from the search response." It is ``None``
    for a multi-workspace search or when capture is disabled/failed — the
    same shape REST's ``SearchResponse.event_id`` already has, so an agent
    reading either transport's payload sees the identical contract.
    ``_run_search`` is called with ``capture=True`` explicitly (#241 review
    finding 1) — this is the tool that makes capture's opt-in decision, not
    a default any caller inherits silently.
    """
    tagged, workspace_ids, error, event_id = await _run_search(key_info, arguments, capture=True)
    if error:
        return [TextContent(type="text", text=error)]

    # Attribution (#393): report the actually-returned chunk ids and searched
    # workspaces to the audit choke point (src/mcp_server/audit.py). A no-op
    # when this handler isn't running inside an audited dispatch (e.g. a unit
    # test calling it directly).
    record_returned_chunk_ids([result.chunk_id for _, result in tagged if result.chunk_id])
    record_workspace_ids(workspace_ids)

    query = arguments.get("query", "")
    note = _coverage_note(workspace_ids)
    # Same verdict REST returns (#407), but no fallback retry runs here.
    verdict = evaluate_quality(
        [result for _, result in tagged], build_search_request(arguments)
    ).model_dump()
    if not tagged:
        return _structured(
            f"No results found for: {query}{note}",
            {
                "query": query,
                "results": [],
                "quality_verdict": verdict,
                "workspaces_searched": workspace_ids,
                "event_id": event_id,
            },
        )

    summary = f"Found {len(tagged)} results for '{query}'{note}:\n\n"
    structured_results = []
    for i, (workspace_id, result) in enumerate(tagged, 1):
        summary += f"**{i}. {result.document_name}** (score: {result.score:.2f})\n"
        summary += f"Document ID: {result.document_id} | Workspace: {workspace_id}\n"
        content = result.content
        summary += f"```\n{content[:500]}{'...' if len(content) > 500 else ''}\n```\n\n"
        structured_results.append(
            {
                "workspace_id": workspace_id,
                "chunk_id": result.chunk_id,
                "document_id": result.document_id,
                "document_name": result.document_name,
                "content": result.content,
                "score": result.score,
                "score_source": result.score_source,
                "is_stale": result.is_stale,
                "source_uri": result.source_uri,
                # Source link (inherent#391): the connector's link to the
                # original file, distinct from source_uri above.
                "source_url": result.source_url,
                "content_hash": result.content_hash,
                "user_tags": result.user_tags,
            }
        )

    return _structured(
        summary.rstrip(),
        {
            "query": query,
            "results": structured_results,
            "quality_verdict": verdict,
            "workspaces_searched": workspace_ids,
            "event_id": event_id,
        },
    )


async def _handle_get_citations(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle get_citations: run a search and return the Citation objects (#40).

    Carries ``workspaces_searched`` in the structured payload for the same
    reason ``_handle_search`` does (#138 follow-up): the caller must be able
    to verify actual coverage, not infer it from result count alone.

    ``_run_search`` is called WITHOUT ``capture=True`` (#241 review finding 1):
    get_citations is a citation *view* over the same retrieval, not a
    user-facing search an agent can judge, and it has never returned an
    ``event_id``. report_feedback is documented as judging a *search you got
    back an event_id for* — minting one here that this tool never surfaces
    would be an orphan `eval_query_events` row no agent could ever attach
    feedback to, double-counting this query in MCP analytics for nothing.
    (Before this fix, capture ran unconditionally inside ``_run_search`` and
    every get_citations call silently did exactly that.) Returning an
    ``event_id`` from get_citations at all remains a separate, undiscussed
    product decision, not part of #241's scope (only search_documents /
    search_memory's payload is in the issue's DoD).
    """
    tagged, workspace_ids, error, _event_id = await _run_search(key_info, arguments)
    if error:
        return [TextContent(type="text", text=error)]

    query = arguments.get("query", "")
    citations = []
    for workspace_id, result in tagged:
        if result.citation is not None:
            citations.append({"workspace_id": workspace_id, **result.citation.model_dump()})

    # Attribution (#393): see _handle_search's comment above.
    record_returned_chunk_ids([cit["chunk_id"] for cit in citations if cit.get("chunk_id")])
    record_workspace_ids(workspace_ids)

    if not citations:
        return _structured(
            f"No citations found for: {query}",
            {"query": query, "citations": [], "workspaces_searched": workspace_ids},
        )

    note = _coverage_note(workspace_ids)
    summary = f"Found {len(citations)} citations for '{query}'{note}:\n\n"
    for i, cit in enumerate(citations, 1):
        summary += (
            f"**{i}. {cit['document_name']}** (score: {cit['score']:.2f}) chunk {cit['chunk_id']}\n"
        )

    return _structured(
        summary.rstrip(),
        {"query": query, "citations": citations, "workspaces_searched": workspace_ids},
    )


async def _handle_get_context(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle get_document_context tool.

    Delegates lookup + authorization to ``_resolve_document_for_user`` — the
    SAME check every other document-scoped tool uses — instead of duplicating
    it inline. Before #138 follow-up this handler had its own copy of the
    check with its own distinguishable "you don't have access" message,
    which was a cross-workspace existence oracle REST doesn't have; routing
    through the shared helper means the undifferentiated-not-found rule is
    expressed in exactly one place and this handler cannot drift from it.

    Bounded via ``windowed_document_context`` (#219) — the SAME function and
    the SAME ``DEFAULT_MAX_CHARS`` default REST's ``GET
    /v1/chunks/{document_id}/context`` uses, so this tool (the surface the
    issue calls out as most at risk: an agent can blow its own context window
    with a single call) cannot silently drift to a different bound. Optional
    ``max_chars`` / ``offset`` arguments let an agent ask for less, or page
    through the rest, exactly like REST's query params.
    """
    document_id = arguments.get("document_id", "")

    if not document_id:
        return [TextContent(type="text", text="Error: Document ID is required")]

    document, _, error = await _resolve_document_for_user(key_info, document_id)
    if error:
        return [TextContent(type="text", text=error)]

    # Clamp malformed/out-of-range arguments to the nearest valid value
    # instead of raising — same style as list_documents' page/page_size
    # clamp above (an agent's tool-call arguments are free-form, unlike a
    # typed REST query param that FastAPI validates for us).
    try:
        max_chars = min(
            MAX_MAX_CHARS, max(MIN_MAX_CHARS, int(arguments.get("max_chars", DEFAULT_MAX_CHARS)))
        )
    except (TypeError, ValueError):
        max_chars = DEFAULT_MAX_CHARS
    try:
        offset = max(0, int(arguments.get("offset", 0)))
    except (TypeError, ValueError):
        offset = 0

    database = await get_database()
    chunks = await database.get_document_chunks_by_doc_id(document_id)
    window = windowed_document_context(chunks, offset=offset, max_chars=max_chars)

    result_text = f"# {document.name}\n\n"
    result_text += f"**Source:** {document.source_type}\n"
    result_text += f"**Size:** {document.size_bytes:,} bytes\n"
    result_text += f"**Chunks in this page:** {len(window.chunks)} of {len(chunks)}\n"
    result_text += f"**Workspace:** {document.workspace_id}\n\n"
    result_text += "---\n\n"
    result_text += window.full_text

    payload = {
        "document_id": document.id,
        "truncated": window.truncated,
        "total_chars": window.total_chars,
        "offset": window.offset,
        "next_offset": window.next_offset,
    }
    # Attribution (#393): see _handle_search's comment for the mechanism.
    record_returned_chunk_ids([chunk.id for chunk in window.chunks])
    record_workspace_ids([document.workspace_id])
    return _structured(result_text, payload)


async def _handle_list_documents(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle list_documents tool.

    States the ACTUAL set of workspaces listed via ``_coverage_note`` and
    carries it as ``workspaces_searched`` in a trailing structured JSON block
    (#138 follow-up) — this handler previously said "across all workspaces"
    even when a scoped key narrowed the listing to exactly one.
    """
    # Clamp to the same bounds the REST route enforces (page>=1,
    # 1<=page_size<=MAX_PAGE_SIZE) so an agent can't request a negative SQL
    # OFFSET or dump the whole tenant in one call (#13).
    try:
        page = max(1, int(arguments.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(MAX_PAGE_SIZE, max(1, int(arguments.get("page_size", DEFAULT_PAGE_SIZE))))
    except (TypeError, ValueError):
        page_size = DEFAULT_PAGE_SIZE
    requested_workspace_id = arguments.get("workspace_id")

    # Get workspace IDs to list from
    workspace_ids, error = await _get_workspace_ids(key_info, requested_workspace_id)
    if error:
        return [TextContent(type="text", text=error)]

    database = await get_database()

    if requested_workspace_id:
        # Single workspace
        documents, total = await database.get_documents(requested_workspace_id, page, page_size)
    else:
        # Multiple workspaces
        documents, total = await database.get_documents_multi_workspace(
            workspace_ids, page, page_size
        )

    if not documents:
        return _structured(
            f"No documents found{_coverage_note(workspace_ids)}",
            {"total": 0, "page": page, "workspaces_searched": workspace_ids},
        )

    result_text = (
        f"Found {total} documents{_coverage_note(workspace_ids)} (showing page {page}):\n\n"
    )
    for doc in documents:
        result_text += f"- **{doc.name}**\n"
        result_text += f"  ID: `{doc.id}`\n"
        result_text += f"  Type: {doc.source_type} | Size: {doc.size_bytes:,} bytes\n"
        result_text += f"  Chunks: {doc.chunk_count} | Status: {doc.status} | Workspace: {doc.workspace_id}\n\n"

    return _structured(
        result_text.rstrip(),
        {"total": total, "page": page, "workspaces_searched": workspace_ids},
    )


async def _handle_verify_claim(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle verify_claim tool — reuses src/services/verify.verify_claim (#40)."""
    claim = arguments.get("claim", "")
    evidence = arguments.get("evidence") or []

    if not claim:
        return [TextContent(type="text", text="Error: Claim is required")]
    if not isinstance(evidence, list):
        return [TextContent(type="text", text="Error: Evidence must be a list of strings")]

    verdict = verify_claim(claim, [str(e) for e in evidence])
    summary = (
        f"Claim support: **{verdict.support_level}** (score: {verdict.score:.2f})\n{verdict.reason}"
    )
    return _structured(summary, verdict.model_dump())


async def _resolve_document_for_user(
    key_info: APIKeyInfo, document_id: str, *, permission: str = "read"
):
    """Fetch a document by id and verify the key is authorised for its workspace.

    Authorisation via ``get_authorized_workspace_ids`` (#138): a
    workspace-scoped key must own the document's exact workspace, not merely
    any workspace its owning user has.

    Returns an UNDIFFERENTIATED "not found" for both a missing document and
    one that exists but is in a workspace the key isn't authorised for (#138
    follow-up) — matching REST's ``GET /v1/documents/{id}``
    (``src/api/v1/documents.py``), whose workspace-scoped query returns
    ``None`` in both cases and so always answers `404`. A distinct "you
    don't have access" message here would be a cross-workspace EXISTENCE
    ORACLE: a caller could iterate document ids and learn exactly which ones
    exist in a workspace it cannot read (e.g. a contractor key scoped to
    ``ws_tier1`` probing which ids exist in ``ws_tier2``) — precisely what
    REST's undifferentiated 404 exists to prevent. Do not reintroduce a
    distinguishable message for the unauthorized branch.

    ``permission="write"`` (prime#331) is passed by every document-scoped
    write tool: a viewer of the document's workspace is refused with a
    role-specific message (safe: they can already read the document, so it
    is not an existence oracle). Everyone else still gets the undifferentiated
    "not found".

    Returns (document, workspace_ids, error_text). On any access failure the
    error_text is set and the document is None, so callers return without
    ever reading further data.
    """
    database = await get_database()
    document = await database.get_document_by_id(document_id)
    not_found = f"Error: Document '{document_id}' not found"
    if not document:
        return None, [], not_found
    authorized = await get_authorized_workspace_ids(key_info, database, permission=permission)
    if document.workspace_id not in authorized:
        if permission == "write":
            viewer_detail = await viewer_write_denial(key_info, document.workspace_id, database)
            if viewer_detail:
                return None, authorized, f"Error: {viewer_detail}"
        return None, authorized, not_found
    return document, authorized, None


async def _handle_explain_lineage(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle explain_lineage: return provenance + freshness for a doc/chunk (#40).

    Reuses already-ingested data only (no new business logic): the document row
    and its chunks, with provenance fields (``source_uri``, ``source_url``,
    ``content_hash``, ``ingested_at``) read from chunk/document metadata.
    ``is_stale`` is computed
    with the SAME freshness logic the search path uses
    (``SearchService._compute_is_stale``), so lineage and search agree.
    """
    document_id = arguments.get("document_id", "")
    chunk_id = arguments.get("chunk_id")
    if not document_id:
        return [TextContent(type="text", text="Error: Document ID is required")]

    document, _, error = await _resolve_document_for_user(key_info, document_id)
    if error:
        return [TextContent(type="text", text=error)]

    database = await get_database()
    chunks = await database.get_document_chunks_by_doc_id(document_id)

    try:
        lineage = build_lineage(document, chunks, chunk_id=chunk_id)
    except KeyError:
        return [
            TextContent(
                type="text",
                text=f"Error: Chunk '{chunk_id}' not found in document '{document_id}'",
            )
        ]

    summary = (
        f"Lineage for **{lineage.document_name}** ({lineage.document_id})\n"
        f"Source: {lineage.source_uri or 'unknown'} | "
        f"Stale: {lineage.is_stale} | Ingested: {lineage.ingested_at or 'unknown'}"
    )
    return _structured(summary, lineage.model_dump())


async def _handle_refresh_stale_source(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle refresh_stale_source: re-trigger ingestion for a document (#40).

    Mirrors POST /v1/documents/{id}/refresh: rebuild the stored upload event and
    re-publish it to the ingestion MQ topic so existing chunks are replaced and
    their ``ingested_at`` reset (clearing ``is_stale``). Reuses the same database
    + MQ services; no new business logic.
    """
    document_id = arguments.get("document_id", "")
    if not document_id:
        return [TextContent(type="text", text="Error: Document ID is required")]

    document, _, error = await _resolve_document_for_user(key_info, document_id, permission="write")
    if error:
        return [TextContent(type="text", text=error)]

    database = await get_database()
    workspace_id = document.workspace_id
    fields = await database.get_document_upload_fields(document_id, workspace_id)
    if not fields:
        return [TextContent(type="text", text=f"Error: Document '{document_id}' not found")]

    from datetime import datetime, timezone

    from src.config import settings
    from src.services.mq import get_mq_service

    await database.create_or_reset_pending_document(
        document_id=fields["document_id"],
        workspace_id=fields["workspace_id"],
        user_id=fields["user_id"],
        uploaded_by=fields.get("uploaded_by"),  # preserved on refresh
        filename=fields["filename"],
        original_filename=fields["original_filename"],
        content_type=fields["content_type"],
        size_bytes=fields["size_bytes"] or 0,
        storage_backend=fields["storage_backend"],
        storage_path=fields["storage_path"],
        storage_bucket=fields.get("storage_bucket"),
        storage_url=fields.get("storage_url"),
        chunking_strategy=fields.get("chunking_strategy"),  # keep #198 override
        keep_metadata=True,
    )

    now_iso = datetime.now(timezone.utc).isoformat()
    mq_message = {
        "event_type": "document.uploaded",
        "document_id": fields["document_id"],
        "workspace_id": fields["workspace_id"],
        "user_id": fields["user_id"],
        "uploaded_by": fields.get("uploaded_by"),
        "filename": fields["filename"],
        "original_filename": fields["original_filename"],
        "content_type": fields["content_type"],
        "size_bytes": fields["size_bytes"],
        "storage_backend": fields["storage_backend"],
        "storage_path": fields["storage_path"],
        "storage_bucket": fields.get("storage_bucket"),
        "storage_url": fields.get("storage_url"),
        "chunking_strategy": fields.get("chunking_strategy"),
        "timestamp": now_iso,
        "contract_version": "1.0.0",
        # Trace id of THIS refresh request, as on REST refresh (#411).
        "correlation_id": current_correlation_id(),
    }

    mq = await get_mq_service()
    try:
        await mq.publish(settings.mq_topic_document_uploaded, mq_message)
    except Exception as exc:
        # Compensate the pending reset above (#98). The document was just moved
        # to 'pending'; if the enqueue fails it will never be re-ingested, so we
        # must mark it failed — exactly as the REST twin
        # (POST /v1/documents/{id}/refresh) does — instead of stranding it as
        # permanently 'pending'. Both surfaces must leave the SAME state on an MQ
        # outage (dual-surface failure parity, CLAUDE.md). The mark is retried
        # with backoff; on exhaustion the helper emits the CRITICAL log + metric
        # that flag the orphaned 'pending' row (#99).
        logger.error(
            "MQ publish failed during refresh — re-ingestion not enqueued",
            error=str(exc),
            document_id=document_id,
        )
        await mark_document_failed_with_retry(
            database,
            document_id,
            workspace_id,
            "refresh enqueue failed",
            operation="refresh_enqueue",
        )
        return [
            TextContent(
                type="text",
                text=(
                    "Error: failed to queue the document for re-processing. Please try again later."
                ),
            )
        ]

    payload = {
        "document_id": fields["document_id"],
        "workspace_id": fields["workspace_id"],
        "status": "pending",
    }
    return _structured(
        f"Document '{document.name}' ({document_id}) queued for re-ingestion (refresh).",
        payload,
    )


async def _handle_report_feedback(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Record agent feedback on a captured search event (evals v1).

    Delegates to the shared ``submit_feedback`` service (same promotion rules
    REST uses at POST /v1/evals/feedback) so the two surfaces never drift.
    ``workspace_ids`` comes from ``get_authorized_workspace_ids`` (#138) so a
    workspace-scoped key can only promote/attach feedback within its own
    workspace, matching REST's ``[auth.workspace_id]`` (src/api/v1/evals.py).
    """
    database = await get_database()
    # Feedback is an eval write: viewer workspaces are excluded (role rule).
    workspace_ids = await get_authorized_workspace_ids(key_info, database, permission="write")
    if not workspace_ids:
        return [TextContent(type="text", text="Error: your role does not allow eval writes")]
    req = FeedbackRequest(
        event_id=arguments["event_id"],
        verdict=arguments["verdict"],
        useful_chunk_ids=arguments.get("useful_chunk_ids"),
        note=arguments.get("note"),
    )
    try:
        result = await submit_feedback(database, workspace_ids=workspace_ids, req=req)
    except EventNotFoundError:
        return [
            TextContent(
                type="text",
                text=f"Error: unknown or expired event_id '{req.event_id}'",
            )
        ]
    return [TextContent(type="text", text=result.model_dump_json())]


async def _handle_get_retrieval_health(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Return the workspace scorecard so agents can calibrate trust (evals v1).

    Enforces the same authorised-workspace check every other tool uses (#138:
    ``get_authorized_workspace_ids`` — key binding, not the user's full owned
    set) before handing the workspace_id to ``build_scorecard``. The
    rejection uses ``describe_workspace_denial`` — the same wording every
    other workspace-argument rejection uses (#138 follow-up: this used to be
    a THIRD distinct wording, "workspace not accessible with this key",
    alongside REST's and ``_get_workspace_ids``'s).
    """
    database = await get_database()
    workspace_ids = await get_authorized_workspace_ids(key_info, database)
    workspace_id = arguments["workspace_id"]
    if workspace_id not in workspace_ids:
        return [
            TextContent(
                type="text", text=f"Error: {describe_workspace_denial(key_info, workspace_id)}"
            )
        ]
    scorecard = await build_scorecard(database, workspace_id=workspace_id)
    return [TextContent(type="text", text=scorecard.model_dump_json())]


async def _handle_delete_document(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle delete_document: retract a document from every store (#87).

    Mirrors DELETE /v1/documents/{id}: same access check as the other
    document-scoped tools (the caller must own the document's workspace), then
    the shared deletion orchestrator removes vectors, the database row +
    chunks, and best-effort the stored bytes. A vector-store failure raises
    into the dispatcher's error path, leaving the document intact (retryable).
    """
    document_id = arguments.get("document_id", "")
    if not document_id:
        return [TextContent(type="text", text="Error: Document ID is required")]

    document, _, error = await _resolve_document_for_user(key_info, document_id, permission="write")
    if error:
        return [TextContent(type="text", text=error)]

    from src.services.deletion import delete_document_everywhere

    database = await get_database()
    outcome = await delete_document_everywhere(database, document_id, document.workspace_id)
    if not outcome.found:
        return [TextContent(type="text", text=f"Error: Document '{document_id}' not found")]

    payload = {
        "document_id": document_id,
        "workspace_id": document.workspace_id,
        "deleted": True,
        "chunks_deleted": outcome.chunks_deleted,
        "vectors_deleted": outcome.vectors_deleted,
        "storage_deleted": outcome.storage_deleted,
    }
    return _structured(
        f"Document '{document.name}' ({document_id}) permanently deleted "
        f"({outcome.chunks_deleted} chunks, {outcome.vectors_deleted} vectors removed).",
        payload,
    )


async def _handle_get_document(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle get_document: return one document's metadata as JSON (#87 parity).

    Same access check as ``_handle_get_context`` / ``_resolve_document_for_user``
    (get_document_by_id then verify the caller owns the workspace) but skips
    fetching chunks/full_text — this is the metadata-only counterpart of GET
    /v1/documents/{id}.
    """
    document_id = arguments.get("document_id", "")
    if not document_id:
        return [TextContent(type="text", text="Error: Document ID is required")]

    document, _, error = await _resolve_document_for_user(key_info, document_id)
    if error:
        return [TextContent(type="text", text=error)]

    return [TextContent(type="text", text=document.model_dump_json())]


async def _handle_list_chunks(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle list_chunks: return a document's chunks as JSON (#87 parity).

    Same access check as ``get_document`` (the caller must own the document's
    workspace) — same data as GET /v1/chunks/{document_id}.
    """
    document_id = arguments.get("document_id", "")
    if not document_id:
        return [TextContent(type="text", text="Error: Document ID is required")]

    document, _, error = await _resolve_document_for_user(key_info, document_id)
    if error:
        return [TextContent(type="text", text=error)]

    database = await get_database()
    chunks = await database.get_document_chunks_by_doc_id(document.id)
    payload = [chunk.model_dump() for chunk in chunks]
    # Attribution (#393): see _handle_search's comment for the mechanism.
    record_returned_chunk_ids([chunk.id for chunk in chunks])
    record_workspace_ids([document.workspace_id])
    return _structured(f"{len(chunks)} chunks for document '{document.id}'", payload)


async def _handle_create_chunk(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Append a chunk — same as POST /v1/chunks/{document_id} (#133)."""
    document_id = arguments.get("document_id", "")
    content = arguments.get("content")
    if not document_id:
        return [TextContent(type="text", text="Error: Document ID is required")]
    content_err = chunk_content_error(content)
    if content_err:
        return [TextContent(type="text", text=content_err)]

    document, _, error = await _resolve_document_for_user(key_info, document_id, permission="write")
    if error:
        return [TextContent(type="text", text=error)]

    from src.services.chunk_writes import create_chunk_everywhere

    database = await get_database()
    try:
        outcome = await create_chunk_everywhere(
            database, document_id, document.workspace_id, str(content)
        )
    except Exception as exc:
        logger.error(
            "Chunk create failed after compensation attempt",
            document_id=document_id,
            workspace_id=document.workspace_id,
            error=str(exc),
        )
        return [
            TextContent(
                type="text", text="Error: Failed to create the chunk. Please try again later."
            )
        ]
    if not outcome.found or outcome.chunk is None:
        return [TextContent(type="text", text=f"Error: Document '{document_id}' not found")]

    return _structured(
        f"Created chunk {outcome.chunk.chunk_index} on document '{document_id}'.",
        outcome.chunk.model_dump(),
    )


async def _handle_edit_chunk(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Edit a chunk by chunk_index — same as PATCH /v1/chunks/.../index/... (#133)."""
    document_id = arguments.get("document_id", "")
    content = arguments.get("content")
    chunk_index = arguments.get("chunk_index")
    if not document_id:
        return [TextContent(type="text", text="Error: Document ID is required")]
    if chunk_index is None:
        return [TextContent(type="text", text="Error: chunk_index is required")]
    content_err = chunk_content_error(content)
    if content_err:
        return [TextContent(type="text", text=content_err)]

    try:
        chunk_index_int = int(chunk_index)
    except (TypeError, ValueError):
        return [TextContent(type="text", text="Error: chunk_index must be an integer")]

    document, _, error = await _resolve_document_for_user(key_info, document_id, permission="write")
    if error:
        return [TextContent(type="text", text=error)]

    from src.services.chunk_writes import update_chunk_everywhere

    database = await get_database()
    try:
        outcome = await update_chunk_everywhere(
            database, document_id, document.workspace_id, chunk_index_int, str(content)
        )
    except Exception as exc:
        logger.error(
            "Chunk update failed after compensation attempt",
            document_id=document_id,
            workspace_id=document.workspace_id,
            chunk_index=chunk_index_int,
            error=str(exc),
        )
        return [
            TextContent(
                type="text", text="Error: Failed to update the chunk. Please try again later."
            )
        ]
    if not outcome.found or outcome.chunk is None:
        return [TextContent(type="text", text="Error: Chunk not found")]

    return _structured(
        f"Updated chunk {chunk_index_int} on document '{document_id}'.",
        outcome.chunk.model_dump(),
    )


async def _handle_delete_chunk(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Hard-delete a chunk — same as DELETE /v1/chunks/.../index/... (#133 Option A)."""
    document_id = arguments.get("document_id", "")
    chunk_index = arguments.get("chunk_index")
    if not document_id:
        return [TextContent(type="text", text="Error: Document ID is required")]
    if chunk_index is None:
        return [TextContent(type="text", text="Error: chunk_index is required")]

    try:
        chunk_index_int = int(chunk_index)
    except (TypeError, ValueError):
        return [TextContent(type="text", text="Error: chunk_index must be an integer")]

    document, _, error = await _resolve_document_for_user(key_info, document_id, permission="write")
    if error:
        return [TextContent(type="text", text=error)]

    from src.services.chunk_writes import delete_chunk_everywhere

    database = await get_database()
    try:
        outcome = await delete_chunk_everywhere(
            database, document_id, document.workspace_id, chunk_index_int
        )
    except Exception as exc:
        logger.error(
            "Chunk deletion failed; chunk left intact",
            document_id=document_id,
            workspace_id=document.workspace_id,
            chunk_index=chunk_index_int,
            error=str(exc),
        )
        return [
            TextContent(
                type="text", text="Error: Failed to delete the chunk. Please try again later."
            )
        ]
    if not outcome.found:
        return [TextContent(type="text", text="Error: Chunk not found")]

    payload = {
        "document_id": document_id,
        "chunk_index": chunk_index_int,
        "deleted": True,
    }
    return _structured(
        f"Deleted chunk {chunk_index_int} from document '{document_id}'.",
        payload,
    )


async def _resolve_single_workspace_for_upload(
    key_info: APIKeyInfo, requested_workspace_id: str | None
) -> tuple[str | None, str | None]:
    """Resolve exactly one target workspace for an upload.

    Unlike read/search tools (which fan out over every owned workspace) or
    the document-scoped write tools (delete_document / refresh_stale_source,
    which resolve their workspace FROM the existing document), upload has no
    document yet and must write to exactly one workspace. So:

    - ``requested_workspace_id`` given: validate ownership via the same
      ``_get_workspace_ids`` check every other tool uses (tenant scoping),
      then use it.
    - omitted: the caller must own EXACTLY one workspace, or the call is
      rejected asking them to disambiguate with ``workspace_id`` — silently
      picking one of several owned workspaces would be a surprising place to
      write data.

    Returns (workspace_id, error_text); on error workspace_id is None.
    """
    if requested_workspace_id:
        workspace_ids, error = await _get_workspace_ids(
            key_info, requested_workspace_id, permission="write"
        )
        if error:
            return None, error
        return workspace_ids[0], None

    # #138: authorised set, not the user's full owned set — a scoped key
    # narrows to its one workspace here too (len(owned) == 1), never forcing
    # disambiguation among workspaces the key isn't even bound to.
    database = await get_database()
    owned = await get_authorized_workspace_ids(key_info, database, permission="write")
    if not owned:
        return None, "Error: No workspaces found. Upload documents to create a workspace."
    if len(owned) > 1:
        return None, (
            "Error: You have access to multiple workspaces; pass 'workspace_id' to "
            "specify which one to upload to."
        )
    return owned[0], None


def _default_upload_content_type(filename: str) -> str:
    """The ``content_type`` ``upload_document`` uses when the caller omits
    it. This is a SERVER-side fallback only -- it is documented in the
    ``content_type`` property's description text, not advertised as a JSON
    Schema ``default`` (#193 coordinator review BLOCKER: the schema used to
    carry ``"default": "text/markdown"``, which many MCP clients auto-fill
    onto an omitted argument before the server ever sees the omission,
    turning every upload into an explicit "text/markdown" declaration and
    short-circuiting the extension derivation below for every caller whose
    client does that -- removed for that reason; see the ``content_type``
    property's description in ``_TOOLS["upload_document"]`` for the honest,
    client-visible explanation of this fallback).

    Derived from `filename`'s extension when the registry recognizes it AND
    that type is MCP-eligible (e.g. ``notes.txt`` -> ``text/plain``,
    ``data.csv`` -> ``text/csv``) -- falls back to ``text/plain`` only for an
    unrecognized or absent extension (#208: was ``text/markdown`` until
    #208 -- confidently mislabelling ``Dockerfile``, ``Makefile``,
    ``README``, ``.gitignore``, and ``archive.tar.gz`` as markdown, which
    none of them are. ``text/plain`` is the honest generic for "a text file
    whose format we did not recognize," not a guess dressed up as a real
    answer). Historically (#117 review BLOCKER 2) the default was a flat
    ``"text/markdown"`` regardless of filename, which meant the tool's own
    documented default broke itself the moment #117's extension-consistency
    check landed: calling ``upload_document(filename="notes.txt", ...)`` and
    omitting the optional `content_type` got ``notes.txt`` defaulted to
    ``text/markdown`` and then rejected as a mismatch against its own
    ``.txt`` extension.

    #197 fix: resolving the spec's ``mime_types[0]`` unconditionally was
    correct only by accident, because every spec registered at the time
    described exactly ONE format. The "code" spec (#122) pools 22 MIME
    aliases across 21 distinct languages under one registry entry sharing an
    extractor -- ``mime_types[0]`` for THAT spec is just "text/x-python",
    the first entry in the pool, not a stand-in for "whichever language this
    file actually is". Every code file uploaded with `content_type` omitted
    was therefore mislabelled identically regardless of its real extension
    (a .go file stored as "text/x-python"). ``mime_type_for_extension``
    (inh_contracts) consults the spec's per-extension override when one
    exists and only falls back to ``mime_types[0]`` when it doesn't -- for
    every pre-#197 spec (one override-free format each), behavior is
    unchanged.
    """
    if "." not in filename:
        return "text/plain"
    extension = "." + filename.rsplit(".", 1)[-1]
    spec = get_spec_for_extension(extension)
    if spec is not None and "mcp" in spec.surfaces:
        return mime_type_for_extension(spec, extension)
    return "text/plain"


async def _handle_upload_document(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle upload_document: text-only counterpart of POST /v1/documents (#87).

    Rejects empty content and non-``text/*`` content types up front (binary
    uploads are REST-only by design — the tool has no way to accept raw
    bytes). Resolves a single target workspace (see
    ``_resolve_single_workspace_for_upload``) then UTF-8 encodes the text and
    delegates validation/dedup/storage/enqueue to the shared
    ``intake_document`` service — the exact same pipeline POST /v1/documents
    uses, so the two surfaces cannot drift.
    """
    filename = arguments.get("filename", "")
    content = arguments.get("content", "")
    declared_content_type = arguments.get("content_type")
    # Optional per-document chunking override (#198), same values REST
    # accepts (shared CHUNKING_STRATEGIES). Rejected up front, before any
    # storage or publish, exactly like REST's 422.
    chunking_strategy = arguments.get("chunking_strategy")

    if not filename:
        return [TextContent(type="text", text="Error: filename is required")]
    if not content:
        return [TextContent(type="text", text="Error: content is required and cannot be empty")]
    if chunking_strategy is not None and chunking_strategy not in CHUNKING_STRATEGIES:
        return [
            TextContent(
                type="text",
                text=f"Error: chunking_strategy must be one of "
                f"{', '.join(CHUNKING_STRATEGIES)} (got {chunking_strategy!r})",
            )
        ]

    # Explicitly-unsupported formats (#124/#126 review blocker 3) -- checked
    # BEFORE the content_type default is resolved below, against BOTH the
    # declared content_type (if the caller passed one) and the filename
    # extension. The extension check is what closes the actual hole: this
    # tool's content_type is OPTIONAL and defaults from the filename
    # extension when omitted (see `_default_upload_content_type`), and
    # '.doc'/'.msg' have no FILE_TYPE_REGISTRY entry to derive a content
    # type from -- so a caller who omits content_type for "report.doc" used
    # to silently default to "text/markdown" (MCP-eligible) and sail
    # straight through as if it were prose, the exact accept-then-garble
    # outcome both issues forbid. Sourced from the SAME
    # inh_contracts.EXPLICITLY_UNSUPPORTED table REST's intake_document
    # reads, so the two surfaces cannot drift on which formats this covers.
    # Junk names (#162) go first, as in intake_document, so both surfaces give
    # the same reason whatever content_type was declared.
    rejection_message = (
        junk_file_message(filename)
        or (
            declared_content_type and explicitly_unsupported_message_for_mime(declared_content_type)
        )
        or explicitly_unsupported_message_for_extension(filename)
    )
    if rejection_message is not None:
        return [TextContent(type="text", text=f"Error: {rejection_message}")]

    content_type = declared_content_type or _default_upload_content_type(filename)
    # A notebook declared as plain JSON is still a notebook (#123), and an email
    # declared as plain text is still an email, which only REST accepts (#191).
    # Same rule REST applies in resolve_upload_spec; applied here so the check
    # below judges the real type.
    narrower_spec = get_narrower_spec(content_type, filename)
    if narrower_spec is not None:
        content_type = narrower_spec.mime_types[0]

    if content_type not in SUPPORTED_TEXT_MIME_TYPES:
        message = (
            f"Error: upload_document accepts only these text content types: "
            f"{', '.join(SUPPORTED_TEXT_MIME_TYPES)} (got '{content_type}'). "
            f"Other formats (PDF, DOCX, PNG, ...) are REST-only by design — use "
            f"POST /v1/documents instead."
        )
        # #192: additive, not a replacement -- same treatment as REST's
        # document_intake (see that module for the shared helper). A
        # declared legacy MIME (currently .xls/.ppt) gets one more sentence
        # naming its modern replacement on top of this message, same as
        # REST -- #211 is the open cross-surface divergence defect, so both
        # surfaces call the same `legacy_format_hint_for_mime` rather than
        # each hand-rolling their own wording.
        legacy_hint = legacy_format_hint_for_mime(content_type)
        if legacy_hint is not None:
            message = f"{message} {legacy_hint}"
        return [TextContent(type="text", text=message)]

    workspace_id, error = await _resolve_single_workspace_for_upload(
        key_info, arguments.get("workspace_id")
    )
    if error:
        return [TextContent(type="text", text=error)]
    assert workspace_id is not None  # narrowed by the error check above

    database = await get_database()
    result = await intake_document(
        database=database,
        workspace_id=workspace_id,
        user_id=key_info.user_id,
        content_bytes=content.encode("utf-8"),
        filename=filename,
        content_type=content_type,
        chunking_strategy=chunking_strategy,
    )
    return [TextContent(type="text", text=result.model_dump_json())]


async def _handle_list_workspaces(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle list_workspaces tool.

    Returns the caller's authorized workspaces with their metadata, using the
    same authorization rule as every other tool (#138): a workspace-scoped key
    sees exactly its one bound workspace; a user-scoped key sees every workspace
    the user owns. Returns only ``workspace_id``, ``name`` (from metadata JSONB
    if present), and ``document_count`` to match the existing tool surface
    constraints (#297). Top-level ``is_scoped_binding`` flag indicates whether
    the key is workspace-scoped (always identical across all workspaces since it
    describes the caller's key, not individual workspaces).
    """
    database = await get_database()
    authorized = await get_authorized_workspace_ids(key_info, database)

    if not authorized:
        # No workspaces found — return empty list, not an error (#297)
        return _structured(
            "No workspaces found.",
            {
                "is_scoped_binding": bool(key_info.workspace_id),
                "workspaces": [],
            },
        )

    # Fetch workspace metadata for all authorized workspaces in a single query
    # (not N+1 per-workspace queries, #297).
    async with database.session() as session:
        result = await session.execute(
            text(
                """
                SELECT workspace_id, document_count, metadata
                FROM workspace_metadata
                WHERE workspace_id = ANY(:workspace_ids)
                """
            ),
            {"workspace_ids": authorized},
        )
        rows = result.fetchall()

    # Mongo ``workspaces.name`` is the canonical name; the metadata JSONB is
    # usually empty, which made callers see bare UUIDs.
    mongo_names = await database.get_workspace_names_in_mongo(authorized)
    if not isinstance(mongo_names, dict):
        mongo_names = {}

    # Build a lookup map from query results
    metadata_by_ws = {
        row.workspace_id: {
            "document_count": row.document_count or 0,
            "name": (row.metadata.get("name") if isinstance(row.metadata, dict) else None),
        }
        for row in rows
    }
    for ws_id, ws_name in mongo_names.items():
        if ws_id in metadata_by_ws:
            metadata_by_ws[ws_id]["name"] = ws_name

    # Build workspaces list, preserving order from authorized list and handling
    # missing workspace_metadata rows (include them with count=0, name=null).
    workspaces = []
    for workspace_id in authorized:
        if workspace_id in metadata_by_ws:
            ws_meta = metadata_by_ws[workspace_id]
            workspaces.append(
                {
                    "workspace_id": workspace_id,
                    "name": ws_meta["name"],
                    "document_count": ws_meta["document_count"],
                }
            )
        else:
            # Workspace in authorized set but no metadata row yet (new workspace).
            workspaces.append(
                {
                    "workspace_id": workspace_id,
                    "name": mongo_names.get(workspace_id),
                    "document_count": 0,
                }
            )

    # Build human-readable summary
    summary_parts = [f"Found {len(workspaces)} workspace(s):\n"]
    for ws in workspaces:
        summary_parts.append(f"- **{ws['workspace_id']}**")
        if ws["name"]:
            summary_parts.append(f" ({ws['name']})")
        summary_parts.append(f" — {ws['document_count']} documents\n")

    summary = "".join(summary_parts).rstrip()
    is_scoped = bool(key_info.workspace_id)
    return _structured(
        summary,
        {
            "is_scoped_binding": is_scoped,
            "workspaces": workspaces,
        },
    )


# Prefix `http_transport._api_key_info_for_oauth` puts on `APIKeyInfo.key_id` for
# an OAuth caller; the remainder is the token's `sub` (the Clerk user id).
_OAUTH_KEY_ID_PREFIX = "oauth:"


async def _handle_create_workspace(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle create_workspace: ask the host app to create a workspace.

    The engine owns no workspace-creation logic (ownership and plan limits
    live in the host app), so this validates the caller and delegates to
    ``create_workspace_via_host``. The 'write' permission (OAuth: kb:write) is
    already enforced by the dispatcher before this runs.

    Identity: the workspace must belong to a real user, so only a user-scoped
    OAuth caller qualifies -- its Clerk user id is the token ``sub``, carried
    on ``key_info.key_id`` as ``oauth:<sub>``. A workspace-scoped key is bound
    to one workspace and must not mint new ones; a plain API key has no Clerk
    identity to hand the host.
    """
    if key_info.workspace_id:
        return [
            TextContent(
                type="text",
                text="Error: a workspace-scoped API key cannot create workspaces; "
                "sign in with OAuth (user-scoped access) instead",
            )
        ]
    if not key_info.key_id.startswith(_OAUTH_KEY_ID_PREFIX):
        return [
            TextContent(
                type="text",
                text="Error: create_workspace requires signing in with OAuth "
                "(for example from Claude); API keys have no user identity to own a workspace",
            )
        ]
    clerk_user_id = key_info.key_id[len(_OAUTH_KEY_ID_PREFIX) :]

    name = arguments.get("name")
    if not isinstance(name, str) or not name.strip():
        return [TextContent(type="text", text="Error: name is required (a non-empty string)")]
    description = arguments.get("description")
    if description is not None and not isinstance(description, str):
        return [TextContent(type="text", text="Error: description must be a string")]

    try:
        created = await create_workspace_via_host(
            clerk_user_id, name.strip(), description.strip() if description else None
        )
    except WorkspaceProvisioningError as exc:
        return [TextContent(type="text", text=exc.message)]

    # Audit trail for the write: who created what. Ids only -- never the
    # service secret, never the workspace description.
    logger.info(
        "workspace_created_via_mcp",
        user_id=key_info.user_id,
        principal_id=clerk_user_id,
        workspace_id=created["workspace_id"],
    )
    return _structured(
        f"Created workspace **{created['name']}** ({created['workspace_id']}).", created
    )


# Set by the HTTP transport per request so `whoami` can echo the URL the caller
# actually reached. A ContextVar, not a tool argument: an argument would have to
# be smuggled past the tool's own input_schema and would put a tool NAME back
# into the transport's dispatch, which this registry exists to prevent.
current_mcp_endpoint: ContextVar[str | None] = ContextVar("mcp_endpoint", default=None)


async def _handle_whoami(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Return the same safe identity shape as ``GET /v1/whoami``."""
    database = await get_database()
    endpoint = current_mcp_endpoint.get() or f"http://localhost:{settings.effective_api_port}"
    identity = await build_whoami(key_info, database, endpoint)
    return _structured("Authenticated identity", identity.model_dump(mode="json"))


# Prefix of the conversation id a standalone memory (no ``conversation_id``)
# is stored under; the rest is a hash of the text (see ``_handle_remember``).
_STANDALONE_MEMORY_PREFIX = "memory-"


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def standalone_memory_conversation_id(text: str) -> str:
    """Conversation id a standalone ``remember`` (no ``conversation_id``) uses."""
    return f"{_STANDALONE_MEMORY_PREFIX}{_sha256_hex(text)[:32]}"


def _validation_problems(exc: ValidationError) -> str:
    """Name the bad fields only; the message must not echo the caller's text."""
    return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])


async def _handle_remember(key_info: APIKeyInfo, arguments: dict) -> list[TextContent]:
    """Handle remember: save a short memory into the caller's workspace (#308).

    Reuses the conversation ingestion path unchanged -- ``intake_turns``, the
    same service ``POST /v1/conversations/{external_id}/turns`` calls (#306)
    -- by sending the memory as ONE conversation turn. It therefore gets the
    same redaction, chunking, storage and tenant rules as any conversation,
    and becomes searchable once the conversation workflow flushes (idle
    debounce, ``CONVERSATION_FLUSH_IDLE_SECONDS`` in inh-ingestion-svc).

    - ``conversation_id`` given: the memory appends to that conversation.
    - omitted: a standalone memory, stored as its own conversation whose id
      is derived from the text (``memory-<sha256(text)[:32]>``).

    Idempotent on retry: ``turn_id`` is a hash of (conversation id, text), so
    a retried call publishes the identical turn and the workflow drops it as
    a duplicate (``ConversationMemoryWorkflow.add_turn``). The flip side, by
    design: remembering the exact same text twice in one conversation stores
    it once. ``tags`` are not part of the id: saving the text again with other
    tags replaces the tags of the stored memory (#449).

    Workspace auth and role rules are the ones ``upload_document`` uses
    (``_resolve_single_workspace_for_upload``): an explicit ``workspace_id``
    must be writable by the caller (a viewer is refused), and an omitted one
    must resolve to exactly one writable workspace.
    """
    text = arguments.get("text") or ""
    if not text.strip():
        return [TextContent(type="text", text="Error: text is required and cannot be empty")]

    workspace_id, error = await _resolve_single_workspace_for_upload(
        key_info, arguments.get("workspace_id")
    )
    if error:
        return [TextContent(type="text", text=error)]
    assert workspace_id is not None  # narrowed by the error check above

    conversation_id = arguments.get("conversation_id") or standalone_memory_conversation_id(text)
    # Same (conversation, text) -> same turn_id -> a retry is a no-op downstream.
    turn_key = f"{conversation_id}\n{text}"
    try:
        turn = ConversationTurnIn(
            turn_id=f"remember-{_sha256_hex(turn_key)[:32]}",
            # The memory is a statement made for the user, so it is stored as the
            # user's turn; ConversationTurnIn allows only "user" / "assistant".
            role="user",
            text=text,
            ts=datetime.now(timezone.utc).isoformat(),
            client="mcp:remember",
            tags=arguments.get("tags"),
        )
    except ValidationError as exc:
        return [
            TextContent(type="text", text=f"Error: memory not saved: {_validation_problems(exc)}")
        ]
    try:
        accepted = await intake_turns(
            workspace_id=workspace_id,
            user_id=key_info.user_id,
            external_id=conversation_id,
            turns=[turn],
        )
    except BadRequestError as exc:
        return [TextContent(type="text", text=f"Error: memory not saved: {exc.detail}")]
    except ServiceUnavailableError as exc:
        # intake_turns' own message already says a retry is safe.
        return [TextContent(type="text", text=f"Error: memory not saved: {exc.detail}")]

    return _structured(
        f"Memory saved to workspace '{workspace_id}' (conversation '{conversation_id}'). "
        "It becomes searchable after a short processing delay.",
        {
            "workspace_id": accepted.workspace_id,
            "conversation_id": accepted.external_id,
            "turn_id": turn.turn_id,
            "accepted": accepted.accepted,
        },
    )


async def _handle_append_conversation_turns(
    key_info: APIKeyInfo, arguments: dict
) -> list[TextContent]:
    """Handle append_conversation_turns: save real conversation turns (#436).

    The MCP twin of ``POST /v1/conversations/{external_id}/turns``: same
    request model and same ``intake_turns`` service. Workspace and role rules
    are those of ``remember``.
    """
    conversation_id = arguments.get("conversation_id")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return [TextContent(type="text", text="Error: conversation_id is required")]
    try:
        batch = ConversationTurnBatchRequest(turns=arguments.get("turns"))  # type: ignore[arg-type]
    except ValidationError as exc:
        problems = _validation_problems(exc)
        return [
            TextContent(type="text", text=f"Error: turns must be a list of valid turns: {problems}")
        ]

    workspace_id, error = await _resolve_single_workspace_for_upload(
        key_info, arguments.get("workspace_id")
    )
    if error:
        return [TextContent(type="text", text=error)]
    assert workspace_id is not None  # narrowed by the error check above

    try:
        accepted = await intake_turns(
            workspace_id=workspace_id,
            user_id=key_info.user_id,
            external_id=conversation_id,
            turns=batch.turns,
        )
    except (BadRequestError, ServiceUnavailableError) as exc:
        return [TextContent(type="text", text=f"Error: turns not saved: {exc.detail}")]

    return _structured(
        f"Accepted {accepted.accepted} turn(s) for conversation '{conversation_id}' in "
        f"workspace '{workspace_id}'. They become searchable after a short processing delay.",
        {
            "workspace_id": accepted.workspace_id,
            "conversation_id": accepted.external_id,
            "accepted": accepted.accepted,
        },
    )


# =============================================================================
# Tool registry — THE single place a tool exists (#100)
# =============================================================================
# Adding a tool = adding one entry here (plus its handler above). list_tools,
# permission enforcement, and dispatch all derive from this dict, so a tool can
# never be advertised-but-unusable or callable-but-hidden. Defined after the
# handlers so the entries can reference them directly.

_TAGS_DESCRIPTION = (
    "Optional: tags to find it by later, with user_tags in search_documents. At most 10, "
    "each up to 64 characters; case is ignored. {what} again with other tags replaces them."
)

_TOOLS: dict[str, ToolDef] = {
    "whoami": ToolDef(
        description="Identify the authenticated key, its binding, and every workspace it is "
        "authorized to access. Requires 'read' permission.",
        input_schema={
            "type": "object",
            "properties": {"api_key": {"type": "string", "description": "Your Inherent API key"}},
            "required": ["api_key"],
        },
        # ToolDef requires a permission; CLI-created keys always carry read.
        permission="read",
        handler=_handle_whoami,
        annotations=_READ_ONLY,
    ),
    "search_documents": ToolDef(
        description="Search for relevant documents and chunks using semantic, hybrid, or "
        "keyword search. Omit workspace_id to search every workspace your key is authorized "
        "for (a workspace-scoped key: exactly its bound workspace). A single-workspace search "
        "returns an event_id in the structured result -- pass it to report_feedback afterwards. "
        "Check quality_verdict before citing results: insufficient_evidence means they may not "
        "answer the query. "
        "Requires 'search' permission.",
        input_schema=_SEARCH_INPUT_SCHEMA,
        permission="search",
        handler=_handle_search,
        annotations=_READ_ONLY,
        returns_chunk_content=True,
    ),
    "search_memory": ToolDef(
        description="Memory primitive: retrieve evidence chunks for a query (canonical "
        "agent search). Same parameters and behaviour as search_documents; returns "
        "structured results with scores, provenance, and (for a single-workspace search) "
        "an event_id for report_feedback. Check quality_verdict before citing results: "
        "insufficient_evidence means they may not answer the query. "
        "Requires 'search' permission.",
        input_schema=_SEARCH_INPUT_SCHEMA,
        permission="search",
        handler=_handle_search,
        annotations=_READ_ONLY,
        # Excluded from HTTP (#220): identical behavior to search_documents --
        # two tools doing one job costs every HTTP agent permanent context
        # overhead with no capability gained. Unchanged on stdio.
        http_exposed=False,
        returns_chunk_content=True,
    ),
    "get_citations": ToolDef(
        description="Run a search and return the claim-level Citation objects attached to "
        "each result (chunk_id, document, character spans, score, provenance, freshness) "
        "so an answer can cite its evidence. Requires 'search' permission.",
        input_schema=_SEARCH_INPUT_SCHEMA,
        permission="search",
        handler=_handle_get_citations,
        annotations=_READ_ONLY,
        # Excluded from HTTP (#220): same params/endpoint as search_documents,
        # whose results already carry a full `citation` object per result
        # (chunk_id, document_name, content, start_char, end_char). Unchanged
        # on stdio.
        http_exposed=False,
        returns_chunk_content=True,
    ),
    "get_document_context": ToolDef(
        description="Get a bounded window of a document's content for context. Response is "
        "capped by max_chars (default 20,000 chars, ~5,000 tokens) so one call can't exhaust "
        "your context window; check the structured `truncated` flag and, if true, re-call with "
        "offset=next_offset for the rest. Requires 'read' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "document_id": {
                    "type": "string",
                    "description": "The document ID to retrieve",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Max characters of text to return in this call "
                    "(default 20,000; capped at 100,000). Ask for less if you only need a "
                    "preview.",
                    "default": 20000,
                },
                "offset": {
                    "type": "integer",
                    "description": "Character offset to resume from. Use the previous call's "
                    "structured `next_offset` to page through a truncated document.",
                    "default": 0,
                },
            },
            "required": ["api_key", "document_id"],
        },
        permission="read",
        handler=_handle_get_context,
        annotations=_READ_ONLY,
        returns_chunk_content=True,
    ),
    "list_documents": ToolDef(
        description="List all documents. Omit workspace_id to list from every workspace "
        "your key is authorized for (a workspace-scoped key: exactly its bound workspace). "
        "Requires 'read' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "workspace_id": {
                    "type": "string",
                    "description": "Optional: specific workspace. If omitted, lists from every "
                    "workspace your key is authorized for (a workspace-scoped key: exactly its "
                    "bound workspace).",
                },
                "page": {
                    "type": "integer",
                    "description": "Page number (default 1)",
                    "default": 1,
                },
                "page_size": {
                    "type": "integer",
                    "description": "Items per page (default 20)",
                    "default": 20,
                },
            },
            "required": ["api_key"],
        },
        permission="read",
        handler=_handle_list_documents,
        annotations=_READ_ONLY,
    ),
    "verify_claim": ToolDef(
        description="Memory primitive: verify how well a list of evidence passages "
        "supports a claim (offline lexical strategy). Returns support_level "
        "(strong/weak/none), score and reason. Requires 'read' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "claim": {
                    "type": "string",
                    "description": "The natural-language claim to verify",
                },
                "evidence": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Candidate supporting passages (e.g. retrieved chunk contents)",
                },
            },
            "required": ["api_key", "claim"],
        },
        permission="read",
        handler=_handle_verify_claim,
        annotations=_READ_ONLY,
        # Excluded from HTTP (#220): src/services/verify.py is an offline
        # lexical token-overlap counter with no LLM and no negation handling
        # -- it scores "Neither party may cancel this Agreement at any time"
        # as strong support (0.833) for the claim "Either party may cancel
        # this Agreement at any time" against that exact sentence as
        # evidence. Sound as an internal pre-filter; unsafe under a tool name
        # ("verify_claim") an HTTP agent reads as entailment. Kept on stdio
        # (self-hosters/internal dev, who read this docstring) and REST;
        # restore to HTTP once it is NLI- or LLM-backed.
        http_exposed=False,
    ),
    "explain_lineage": ToolDef(
        description="Memory primitive: explain a document's (or chunk's) provenance and "
        "freshness — source_uri, source_url, content_hash, ingested_at, is_stale and "
        "document_name — from already-ingested data. Requires 'read' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "document_id": {
                    "type": "string",
                    "description": "The document ID to explain",
                },
                "chunk_id": {
                    "type": "string",
                    "description": "Optional: a specific chunk ID for chunk-level provenance",
                },
            },
            "required": ["api_key", "document_id"],
        },
        permission="read",
        handler=_handle_explain_lineage,
        annotations=_READ_ONLY,
    ),
    "refresh_stale_source": ToolDef(
        description="Memory primitive: re-ingest an already-uploaded document to clear "
        "stale evidence (same logic as POST /v1/documents/{id}/refresh). Requires "
        "'write' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "document_id": {
                    "type": "string",
                    "description": "The document ID to refresh (re-ingest)",
                },
            },
            "required": ["api_key", "document_id"],
        },
        permission="write",
        handler=_handle_refresh_stale_source,
        annotations=_DESTRUCTIVE_NON_IDEMPOTENT,
    ),
    "report_feedback": ToolDef(
        description="ALWAYS call this after using search results: report whether the "
        "returned evidence answered your query. Your feedback builds this workspace's "
        "retrieval eval set and improves future quality measurement. Pass the "
        "event_id from the search response. Requires 'search' permission.",
        input_schema=_FEEDBACK_INPUT_SCHEMA,
        permission="search",
        handler=_handle_report_feedback,
        # Idempotent: upserts the caller's verdict on one event (last write wins).
        annotations=_WRITE_IDEMPOTENT,
        # Excluded from HTTP (#220): the issue's "10, not 13" acceptance list
        # enumerates exactly search_documents/list_documents/get_document/
        # list_chunks/get_document_context/explain_lineage/upload_document/
        # delete_document/refresh_stale_source/get_retrieval_health --
        # report_feedback (added by evals v1, after #220 was filed) is not
        # among them and not among the 3 tools the issue explicitly excludes
        # either. Left off HTTP for now rather than silently growing the
        # "10" to 11 on judgment call; file a follow-up issue if it should
        # ship on HTTP. Unchanged on stdio.
        http_exposed=False,
    ),
    "get_retrieval_health": ToolDef(
        description="Get the retrieval-quality scorecard for a workspace: answer rate, "
        "verdict distribution, corpus gaps, labeled-case count, and last eval run. Use "
        "it to calibrate how much to trust search results from this corpus. Requires "
        "'search' permission.",
        input_schema=_HEALTH_INPUT_SCHEMA,
        permission="search",
        handler=_handle_get_retrieval_health,
        annotations=_READ_ONLY,
    ),
    "delete_document": ToolDef(
        description="Memory primitive: permanently delete a document and all of its "
        "derived data — vectors, chunks, and stored bytes (same logic as DELETE "
        "/v1/documents/{id}). Use to retract knowledge that should no longer be "
        "retrievable. Requires 'write' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "document_id": {
                    "type": "string",
                    "description": "The document ID to delete",
                },
            },
            "required": ["api_key", "document_id"],
        },
        permission="write",
        handler=_handle_delete_document,
        annotations=_DESTRUCTIVE,
    ),
    "get_document": ToolDef(
        description="Get a single document's metadata (name, source_type, mime_type, "
        "size, chunk_count, status, timestamps) — same data as GET "
        "/v1/documents/{id}. Requires 'read' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "document_id": {
                    "type": "string",
                    "description": "The document ID to retrieve",
                },
            },
            "required": ["api_key", "document_id"],
        },
        permission="read",
        handler=_handle_get_document,
        annotations=_READ_ONLY,
    ),
    "list_chunks": ToolDef(
        description="List all chunks belonging to a document (id, content, chunk_index, "
        "token_count) — same data as GET /v1/chunks/{document_id}. chunk_index may have "
        "gaps after deletes (#133 Option A). Requires 'read' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "document_id": {
                    "type": "string",
                    "description": "The document ID whose chunks to list",
                },
            },
            "required": ["api_key", "document_id"],
        },
        permission="read",
        handler=_handle_list_chunks,
        annotations=_READ_ONLY,
        returns_chunk_content=True,
    ),
    "create_chunk": ToolDef(
        description="Append a chunk to a document at max(chunk_index)+1 (#133 Option A) — "
        "same as POST /v1/chunks/{document_id}. Writes PostgreSQL then Weaviate with a "
        "fresh embedding; vector failure rolls the PG row back. chunk_index is a stable "
        "id (gaps allowed after deletes). Requires 'write' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "document_id": {
                    "type": "string",
                    "description": "The document ID to append a chunk to",
                },
                "content": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_CHUNK_CONTENT_CHARS,
                    "description": "Chunk text content",
                },
            },
            "required": ["api_key", "document_id", "content"],
        },
        permission="write",
        handler=_handle_create_chunk,
        annotations=_WRITE_ADDITIVE,
    ),
    "edit_chunk": ToolDef(
        description="Edit one chunk by stable chunk_index (#133) — same as PATCH "
        "/v1/chunks/{document_id}/index/{chunk_index}. Recomputes content_hash/token_count "
        "and re-embeds in Weaviate; vector failure restores prior PG content if this "
        "request's hash is still on the row. Requires 'write' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "document_id": {
                    "type": "string",
                    "description": "The document ID that owns the chunk",
                },
                "chunk_index": {
                    "type": "integer",
                    "description": "Stable chunk_index (not the BIGSERIAL id; gaps OK)",
                },
                "content": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_CHUNK_CONTENT_CHARS,
                    "description": "Replacement chunk text",
                },
            },
            "required": ["api_key", "document_id", "chunk_index", "content"],
        },
        permission="write",
        handler=_handle_edit_chunk,
        # Destructive: replaces the chunk's previous content in place.
        annotations=_DESTRUCTIVE,
    ),
    "delete_chunk": ToolDef(
        description="Hard-delete one chunk by stable chunk_index (#133 Option A) — same "
        "as DELETE /v1/chunks/{document_id}/index/{chunk_index}. Deletes the Weaviate "
        "object first, then the PG row (gaps left; no sibling re-index). Vector failure "
        "leaves the row intact. Requires 'write' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "document_id": {
                    "type": "string",
                    "description": "The document ID that owns the chunk",
                },
                "chunk_index": {
                    "type": "integer",
                    "description": "Stable chunk_index to delete (gaps OK)",
                },
            },
            "required": ["api_key", "document_id", "chunk_index"],
        },
        permission="write",
        handler=_handle_delete_chunk,
        annotations=_DESTRUCTIVE,
    ),
    "upload_document": ToolDef(
        # Deliberately does NOT repeat the full type list here (that copy
        # lives once, below, on the `content_type` property) -- restating it
        # in both places doubled ~640 chars of every `list_tools` response
        # for no benefit, since a client reading this tool's schema sees the
        # property description in the same payload. Recommends omission
        # rather than an explicit declaration because that's the one path
        # #197 guarantees gets the RIGHT type from the filename automatically
        # (see the `content_type` property's description for why an explicit
        # value must never be second-guessed against the filename).
        description="Upload TEXT content for ingestion (same pipeline as POST "
        "/v1/documents, minus binary files — PDF/DOCX/PNG uploads are REST-only by "
        "design). Content is UTF-8 text. Omit content_type — the server derives it "
        "from filename's extension (.py -> text/x-python, .md -> text/markdown, "
        ".csv -> text/csv, .yaml -> application/yaml, .sql -> application/sql, and "
        "more; full list: docs/reference/file-types.md). See the content_type "
        "parameter below only if you need to declare a type explicitly. Requires "
        "'write' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "filename": {
                    "type": "string",
                    "description": "Name to store the document under",
                },
                "content": {
                    "type": "string",
                    "description": "The document's text content (UTF-8)",
                },
                "content_type": {
                    "type": "string",
                    "description": "MIME type of the content. Must be one of the "
                    f"{len(SUPPORTED_TEXT_MIME_TYPES)} MCP-eligible types: "
                    f"{_SUPPORTED_TEXT_MIME_TYPES_TEXT}. Binary types are rejected — "
                    "use POST /v1/documents for binary uploads. RECOMMENDED: omit "
                    "this field. When omitted, the type is derived from filename's "
                    "extension when recognized (e.g. main.go -> text/x-go), falling "
                    "back to text/plain only for an unrecognized/absent "
                    "extension (e.g. Dockerfile, Makefile, README, .gitignore, "
                    "archive.tar.gz). There is deliberately no schema `default` here: "
                    "many MCP clients auto-fill an omitted argument from its "
                    "advertised default BEFORE the server ever sees the call, which "
                    "would turn every filename-based derivation into the same fixed "
                    "value regardless of the real extension. A value YOU declare "
                    "explicitly is always honored as-is and never re-derived from "
                    "the filename, except application/json for an .ipynb file, "
                    "which is stored as a notebook, and text/plain for an .eml "
                    "file, which is refused (email is REST-only).",
                },
                "workspace_id": {
                    "type": "string",
                    "description": "Optional: target workspace. Required if your key "
                    "has access to more than one workspace.",
                },
                # #198: no schema `default`, for the same auto-fill reason
                # as content_type above.
                "chunking_strategy": {
                    "type": "string",
                    "enum": list(CHUNKING_STRATEGIES),
                    "description": "Optional: force one chunking strategy for this "
                    "document. Omit to use the format's default.",
                },
            },
            "required": ["api_key", "filename", "content"],
        },
        permission="write",
        handler=_handle_upload_document,
        annotations=_DESTRUCTIVE,
    ),
    "list_workspaces": ToolDef(
        description="List the caller's authorized workspaces with their metadata "
        "(workspace_id, name, document_count, is_scoped_binding). A workspace-scoped "
        "API key sees exactly its bound workspace; a user-scoped key sees every workspace "
        "the user owns. Requires 'read' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
            },
            "required": ["api_key"],
        },
        permission="read",
        handler=_handle_list_workspaces,
        annotations=_READ_ONLY,
    ),
    "create_workspace": ToolDef(
        description="Create a new workspace owned by the signed-in user. Requires "
        "OAuth sign-in (a user-scoped identity) and 'write' permission (kb:write "
        "scope); workspace-scoped API keys and plain API keys are refused. Plan "
        "limits are enforced by the host app and reported in the error. Returns "
        "workspace_id, name, description, role.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "name": {"type": "string", "description": "Workspace name"},
                "description": {
                    "type": "string",
                    "description": "Optional: what the workspace is for",
                },
            },
            "required": ["api_key", "name"],
        },
        permission="write",
        handler=_handle_create_workspace,
        annotations=_WRITE_ADDITIVE,
    ),
    "remember": ToolDef(
        description="Save a short fact, decision or note to long-term memory in your "
        "workspace. Call it when the user asks you to remember something, or when you "
        "learn something worth recalling in a later session; use upload_document for "
        "whole files instead. Pass conversation_id to add the memory to that "
        "conversation; omit it for a standalone memory. Memories are searchable with "
        "search_documents after a short processing delay. Safe to retry: the same "
        "text is stored once. Requires 'write' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "text": {
                    "type": "string",
                    "minLength": 1,
                    "description": "The memory to save, as a self-contained statement",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional: id of the conversation to add this memory "
                    "to (same id as POST /v1/conversations/{id}/turns). Omit for a "
                    "standalone memory.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": _TAGS_DESCRIPTION.format(what="Saving the same text"),
                },
                "workspace_id": {
                    "type": "string",
                    "description": "Optional: target workspace. Required if your key "
                    "can write to more than one workspace.",
                },
            },
            "required": ["api_key", "text"],
        },
        permission="write",
        handler=_handle_remember,
        annotations=_WRITE_IDEMPOTENT,
    ),
    "append_conversation_turns": ToolDef(
        description="Save turns of a conversation, with who said what, so it can be "
        "searched in later sessions. Use remember instead for a single fact or note. "
        "Reuse the same conversation_id for the whole conversation. Safe to retry: a "
        "turn_id that was already saved is ignored, except for its tags, so give every "
        "turn its own stable turn_id. Turns are searchable with search_documents after a short processing "
        "delay. Requires 'write' permission.",
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "description": "Your Inherent API key"},
                "conversation_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Your id for this conversation (same id as "
                    "POST /v1/conversations/{id}/turns)",
                },
                "turns": {
                    "type": "array",
                    "minItems": 1,
                    "description": "The turns to add, oldest first",
                    "items": {
                        "type": "object",
                        "properties": {
                            "turn_id": {
                                "type": "string",
                                "minLength": 1,
                                "description": "Unique within the conversation",
                            },
                            "role": {"type": "string", "enum": ["user", "assistant"]},
                            "text": {"type": "string", "minLength": 1},
                            "ts": {
                                "type": "string",
                                "description": "When the turn was produced (ISO 8601)",
                            },
                            "client": {
                                "type": "string",
                                "description": "Optional: name of the application",
                            },
                            "tags": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": _TAGS_DESCRIPTION.format(
                                    what="Sending the same turn_id"
                                ),
                            },
                        },
                        "required": ["turn_id", "role", "text", "ts"],
                    },
                },
                "workspace_id": {
                    "type": "string",
                    "description": "Optional: target workspace. Required if your key "
                    "can write to more than one workspace.",
                },
            },
            "required": ["api_key", "conversation_id", "turns"],
        },
        permission="write",
        handler=_handle_append_conversation_turns,
        annotations=_WRITE_IDEMPOTENT,
    ),
}

# Derived view kept for callers/tests that only need the permission map.
_TOOL_PERMISSIONS: dict[str, str] = {name: tool.permission for name, tool in _TOOLS.items()}


async def run_mcp_server() -> None:
    """Run the MCP server via stdio."""
    server = create_mcp_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
