"""Shared identity derivation for conversation ingestion (#306, #443).

The id is used as the conversation's Temporal workflow id and as its
``processed_documents.document_id``. The two are equal, except for a
conversation stored before #443: it keeps its legacy document id while later
runs use the new workflow id. ``conversation_trigger.py`` picks both and passes
the document id to ``ConversationMemoryWorkflow``.

Two schemes exist:

* ``conversation_id`` -- used for every new conversation. A hash over an
  unambiguous encoding of ``(workspace_id, external_id)``.
* ``legacy_conversation_id`` -- the original ``conv-<workspace>-<external>``.
  It is ambiguous: workspace ``team-a`` + ``notes`` and workspace ``team`` +
  ``a-notes`` give the same string, so one workspace could append to another's
  conversation (#443). It is kept ONLY so conversations created before #443
  keep their id; the trigger must confirm ownership before using it.
"""

from __future__ import annotations

import hashlib
import json

# Can't be mistaken for a legacy id: those always start with "conv-".
_CONVERSATION_ID_PREFIX = "convh-"


def conversation_id(workspace_id: str, external_id: str) -> str:
    """The workflow id and document id of a conversation.

    JSON-encoding the pair keeps the boundary between the two parts, so
    different pairs never hash the same input. The result has a fixed length
    (70) that fits ``processed_documents.document_id`` (VARCHAR(100)).
    """
    identity = json.dumps([workspace_id, external_id])
    return f"{_CONVERSATION_ID_PREFIX}{hashlib.sha256(identity.encode('utf-8')).hexdigest()}"


def legacy_conversation_id(workspace_id: str, external_id: str) -> str:
    """The pre-#443 id. Ambiguous -- see the module docstring before using it."""
    return f"conv-{workspace_id}-{external_id}"
