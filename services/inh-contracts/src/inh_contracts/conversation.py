"""Conversation-document contract: the synthetic identifiers a conversation's
``processed_documents`` row and Weaviate chunks carry (#306).

A conversation is not a file. It has no uploaded bytes, so
``ConversationMemoryWorkflow`` stamps synthetic-but-real values that satisfy
``processed_documents``' file-shaped NOT NULL/CHECK constraints (migration
001) while still being unambiguously identifiable as "not a file":

- ``content_type = CONVERSATION_CONTENT_TYPE`` -- written to
  ``processed_documents.content_type`` AND to every Weaviate chunk object's
  ``content_type`` property, so BOTH read paths (Postgres document row,
  Weaviate search result) can tell a conversation chunk from a file chunk
  without a second lookup.
- ``document_type = CONVERSATION_DOCUMENT_TYPE`` -- the Postgres-only column
  migration 020 adds, used for row-scoped queries (external-id lookup,
  conversation stats).

These live here rather than in either service because both sides need them:
``inh-ingestion-svc`` WRITES them (``conversation_memory.py``) and
``inh-public-api-svc`` READS them (freshness/staleness, conversation
queries). Same drift lesson as ``file_types.py`` -- a string literal
duplicated across two services is a bug waiting for one of them to be
edited alone.
"""

import unicodedata
from collections.abc import Iterable
from typing import Final

# The synthetic MIME type a conversation document/chunk carries. Deliberately
# in the `application/x-` vendor-extension space: it is NOT a real file format
# and must never match a FILE_TYPE_REGISTRY entry (see file_types.py).
CONVERSATION_CONTENT_TYPE: Final[str] = "application/x-inherent-conversation"

# `processed_documents.document_type` values (migration 020's CHECK
# constraint allows exactly these two). 'file' is the default every
# pre-existing row backfilled to.
CONVERSATION_DOCUMENT_TYPE: Final[str] = "conversation"
FILE_DOCUMENT_TYPE: Final[str] = "file"

# Chunk metadata key with the time a turn's tags were set. Only orders tag
# edits (#449), so APIs do not show it.
USER_TAGS_AT_KEY: Final[str] = "user_tags_at"

# Limits for the tags a caller puts on one turn (#449).
MAX_USER_TAGS: Final[int] = 10
USER_TAG_MAX_LENGTH: Final[int] = 64
# Put before every tag in Weaviate only. Weaviate refuses to filter by a
# stopword, so without it a search for the tag "it" or "no" would fail.
USER_TAG_INDEX_PREFIX: Final[str] = "#"


def is_conversation(
    *,
    content_type: str | None = None,
    document_type: str | None = None,
) -> bool:
    """Return True when either signal identifies a conversation document.

    Both arguments are optional and independently sufficient, because the two
    read paths carry different ones: a Weaviate search result has the chunk's
    ``content_type`` but no ``document_type`` (that column is Postgres-only),
    while a ``processed_documents`` row has both. Unknown/absent values
    (``None``) simply do not match -- this never guesses.
    """
    return content_type == CONVERSATION_CONTENT_TYPE or document_type == CONVERSATION_DOCUMENT_TYPE


def user_tag_key(tag: str) -> str:
    """The form a tag is stored and searched in, so "Billing" finds "billing"."""
    return tag.strip().casefold()


def clean_user_tags(tags: Iterable[str]) -> list[str]:
    """Trim and deduplicate a caller's tags, or raise ValueError (#449).

    Case is kept: redaction runs later and recognizes credentials by their
    exact case. Messages never repeat a tag, because they are logged.
    """
    unique: dict[str, str] = {}
    for tag in tags:
        # Before trimming, which would hide a tab or newline at the ends.
        # PostgreSQL rejects NUL, which would fail the whole batch of turns.
        if any(unicodedata.category(char) == "Cc" for char in tag):
            raise ValueError("tags cannot contain control characters")
        tag = tag.strip()
        if not tag:
            raise ValueError("tags cannot be empty")
        key = user_tag_key(tag)
        # The key can be longer ("İ" becomes two characters). It is what search
        # returns, so it must be valid as a filter too.
        if max(len(tag), len(key)) > USER_TAG_MAX_LENGTH:
            raise ValueError(f"each tag can have at most {USER_TAG_MAX_LENGTH} characters")
        unique.setdefault(key, tag)
    if len(unique) > MAX_USER_TAGS:
        raise ValueError(f"at most {MAX_USER_TAGS} tags are allowed")
    return list(unique.values())
