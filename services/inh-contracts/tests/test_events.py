"""Event round-trip / contract tests for the shared event schemas (#17)."""

import pytest
from pydantic import ValidationError

from inh_contracts.events import (
    CHUNKING_STRATEGIES,
    CONTRACT_VERSION,
    ConversationTurnMessage,
    DocumentCompletionMessage,
    DocumentDeletedMessage,
    DocumentUploadMessage,
    WorkspacePurgedMessage,
)

CANONICAL_UPLOAD_KEYS_V1 = {
    "event_type",
    "document_id",
    "workspace_id",
    "user_id",
    "filename",
    "original_filename",
    "content_type",
    "size_bytes",
    "storage_backend",
    "storage_path",
    "storage_bucket",
    "storage_url",
    "timestamp",
    "contract_version",
    # Ingestion source labeling (inherent-systems/prime#187) — additive,
    # optional, backward compatible.
    "source",
    "connection_id",
    "sync_id",
    # Source link (inherent#391) — additive, optional, backward compatible.
    "source_url",
    # Uploader attribution (prime#331) — additive, optional, backward compatible.
    "uploaded_by",
    # Per-document chunking override (#198) — additive, optional, backward compatible.
    "chunking_strategy",
    # Cross-service trace id (#411) — additive, optional, backward compatible.
    "correlation_id",
}


def _canonical_upload_event() -> dict:
    return {
        "event_type": "document.uploaded",
        "document_id": "507f1f77bcf86cd799439011",
        "workspace_id": "507f1f77bcf86cd799439012",
        "user_id": "507f1f77bcf86cd799439013",
        "filename": "1234567890-abc12345-document.pdf",
        "original_filename": "document.pdf",
        "content_type": "application/pdf",
        "size_bytes": 102400,
        "storage_backend": "gcs",
        "storage_path": "workspaces/507f1f77bcf86cd799439012/doc.pdf",
        "storage_bucket": "documents",
        "storage_url": "https://storage.googleapis.com/documents/workspaces/doc.pdf",
        "timestamp": "2024-01-15T10:30:00Z",
        "contract_version": CONTRACT_VERSION,
        "source": "connector:notion",
        "connection_id": "conn_123",
        "sync_id": "sync_456",
        "source_url": "https://notion.so/workspace/doc-abc123",
        "uploaded_by": "507f1f77bcf86cd799439099",
        "chunking_strategy": "paragraphs",
        "correlation_id": "req-7f3a",
    }


def test_canonical_key_set_matches_model_fields() -> None:
    assert set(DocumentUploadMessage.model_fields.keys()) == CANONICAL_UPLOAD_KEYS_V1


def test_upload_event_round_trip_lossless() -> None:
    event = _canonical_upload_event()
    msg = DocumentUploadMessage(**event)
    dumped = msg.model_dump()

    assert set(dumped.keys()) == CANONICAL_UPLOAD_KEYS_V1
    assert dumped == event
    assert dumped["contract_version"] == "1.0.0"


def test_upload_event_without_contract_version_defaults() -> None:
    event = _canonical_upload_event()
    del event["contract_version"]

    msg = DocumentUploadMessage(**event)
    assert msg.contract_version == "1.0.0"


def test_upload_event_unwraps_avro_union() -> None:
    event = _canonical_upload_event()
    event["storage_bucket"] = {"string": "documents"}
    event["storage_url"] = None

    msg = DocumentUploadMessage(**event)
    assert msg.storage_bucket == "documents"
    assert msg.storage_url is None


def test_upload_event_without_source_defaults_to_none() -> None:
    """Legacy/in-flight messages produced before inherent-systems/prime#187 have no source field at
    all — must still validate, with source/connection_id/sync_id all None."""
    event = _canonical_upload_event()
    del event["source"]
    del event["connection_id"]
    del event["sync_id"]

    msg = DocumentUploadMessage(**event)
    assert msg.source is None
    assert msg.connection_id is None
    assert msg.sync_id is None


def test_upload_event_source_only_no_connection_or_sync() -> None:
    """public-api / manual uploads carry source but no connection_id/sync_id."""
    event = _canonical_upload_event()
    event["source"] = "public-api"
    del event["connection_id"]
    del event["sync_id"]

    msg = DocumentUploadMessage(**event)
    assert msg.source == "public-api"
    assert msg.connection_id is None
    assert msg.sync_id is None


def test_upload_event_unwraps_avro_union_for_source_fields() -> None:
    """source/connection_id/sync_id travel the same Avro-wrapped-union wire
    format as storage_bucket/storage_url, so they need the same unwrapping."""
    event = _canonical_upload_event()
    event["source"] = {"string": "connector:notion"}
    event["connection_id"] = {"string": "conn_123"}
    event["sync_id"] = None

    msg = DocumentUploadMessage(**event)
    assert msg.source == "connector:notion"
    assert msg.connection_id == "conn_123"
    assert msg.sync_id is None


@pytest.mark.parametrize("field", ["source", "connection_id", "sync_id"])
def test_oversized_source_fields_are_rejected(field: str) -> None:
    """A pathologically oversized source/connection_id/sync_id must fail
    validation (#141 adversarial pass) rather than being silently accepted
    and later truncated downstream. Rejecting here means the ingestion-svc
    trigger's existing PydanticValidationError -> dead-letter poison path
    (see services/inh-ingestion-svc, #6) already handles it uniformly across
    both trigger paths and every future consumer of this contract."""
    event = _canonical_upload_event()
    event[field] = "x" * 501  # one over max_length=500

    with pytest.raises(ValidationError, match=field):
        DocumentUploadMessage(**event)


def test_upload_event_without_source_url_defaults_to_none() -> None:
    """Messages produced before inherent#391 (and manual uploads with no
    connector-supplied link) have no source_url at all — must still validate."""
    event = _canonical_upload_event()
    del event["source_url"]
    msg = DocumentUploadMessage(**event)
    assert msg.source_url is None


def test_upload_event_valid_source_url_kept() -> None:
    event = _canonical_upload_event()
    event["source_url"] = "https://drive.google.com/file/d/abc123/view"
    msg = DocumentUploadMessage(**event)
    assert msg.source_url == "https://drive.google.com/file/d/abc123/view"


def test_upload_event_unsafe_source_url_degrades_to_none_not_a_rejection() -> None:
    """Unlike source/connection_id/sync_id (oversized -> hard rejection above),
    source_url is a citation/display field: a bad value degrades to None so it
    can never fail an otherwise-valid upload (inherent#391 policy)."""
    event = _canonical_upload_event()
    event["source_url"] = "javascript:alert(1)"
    msg = DocumentUploadMessage(**event)
    assert msg.source_url is None


def test_completion_message_round_trip() -> None:
    msg = DocumentCompletionMessage(
        event_type="document.processed",
        document_id="d",
        workspace_id="w",
        user_id="u",
        original_filename="f.pdf",
        success=True,
        status="ready",
        timestamp="2024-01-15T10:30:00Z",
    )
    assert msg.contract_version == "1.0.0"

    dumped = msg.model_dump()
    restored = DocumentCompletionMessage(**dumped)
    assert restored.model_dump() == dumped


# ---------------------------------------------------------------------------
# ConversationTurnMessage (#306)
# ---------------------------------------------------------------------------

CANONICAL_CONVERSATION_TURN_KEYS_V1 = {
    "event_type",
    "workspace_id",
    "user_id",
    "external_id",
    "turn_id",
    "role",
    "text",
    "ts",
    "client",
    "timestamp",
    "contract_version",
    # Uploader attribution (prime#331) — additive, optional.
    "uploaded_by",
    # Cross-service trace id (#411) — additive, optional.
    "correlation_id",
    # Tags of the turn (#449) — additive, optional.
    "user_tags",
}


def _canonical_conversation_turn_event() -> dict:
    return {
        "event_type": "conversation.turn",
        "workspace_id": "507f1f77bcf86cd799439012",
        "user_id": "507f1f77bcf86cd799439013",
        "external_id": "conv-abc123",
        "turn_id": "turn-0001",
        "role": "user",
        "text": "What's the capital of France?",
        "ts": "2026-08-31T10:30:00Z",
        "client": "agent-cli",
        "timestamp": "2026-08-31T10:30:05Z",
        "contract_version": CONTRACT_VERSION,
        "uploaded_by": "507f1f77bcf86cd799439099",
        "correlation_id": "req-7f3a",
        "user_tags": ["billing"],
    }


def test_conversation_turn_canonical_key_set_matches_model_fields() -> None:
    assert set(ConversationTurnMessage.model_fields.keys()) == CANONICAL_CONVERSATION_TURN_KEYS_V1


def test_conversation_turn_round_trip_lossless() -> None:
    event = _canonical_conversation_turn_event()
    msg = ConversationTurnMessage(**event)
    dumped = msg.model_dump()

    assert set(dumped.keys()) == CANONICAL_CONVERSATION_TURN_KEYS_V1
    assert dumped == event
    assert dumped["contract_version"] == "1.0.0"


def test_conversation_turn_without_contract_version_defaults() -> None:
    event = _canonical_conversation_turn_event()
    del event["contract_version"]

    msg = ConversationTurnMessage(**event)
    assert msg.contract_version == "1.0.0"


def test_conversation_turn_from_an_older_producer_has_no_user_tags() -> None:
    """None ("not given") must stay different from [] ("remove the tags")."""
    event = _canonical_conversation_turn_event()
    del event["user_tags"]

    assert ConversationTurnMessage(**event).user_tags is None
    assert ConversationTurnMessage(**event, user_tags=[]).user_tags == []


def test_conversation_turn_client_is_optional() -> None:
    event = _canonical_conversation_turn_event()
    del event["client"]

    msg = ConversationTurnMessage(**event)
    assert msg.client is None


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_conversation_turn_role_accepts_both_values(role: str) -> None:
    event = _canonical_conversation_turn_event()
    event["role"] = role
    msg = ConversationTurnMessage(**event)
    assert msg.role == role


def test_conversation_turn_rejects_invalid_role() -> None:
    event = _canonical_conversation_turn_event()
    event["role"] = "system"

    with pytest.raises(ValidationError, match="role"):
        ConversationTurnMessage(**event)


def test_conversation_turn_rejects_empty_text() -> None:
    """Empty text is never a meaningful turn -- reject at the contract
    boundary rather than letting an empty turn ride all the way to
    redact_turns/chunk_conversation."""
    event = _canonical_conversation_turn_event()
    event["text"] = ""

    with pytest.raises(ValidationError, match="text"):
        ConversationTurnMessage(**event)


@pytest.mark.parametrize("field", ["turn_id", "external_id", "workspace_id", "user_id"])
def test_conversation_turn_requires_identity_fields(field: str) -> None:
    event = _canonical_conversation_turn_event()
    del event[field]

    with pytest.raises(ValidationError, match=field):
        ConversationTurnMessage(**event)


def test_upload_event_without_uploaded_by_defaults_to_none() -> None:
    """Messages produced before workspace members existed have no uploaded_by."""
    event = _canonical_upload_event()
    del event["uploaded_by"]

    assert DocumentUploadMessage(**event).uploaded_by is None


def test_upload_event_unwraps_avro_union_for_uploaded_by() -> None:
    event = _canonical_upload_event()
    event["uploaded_by"] = {"string": "user_member"}

    assert DocumentUploadMessage(**event).uploaded_by == "user_member"


# ---------------------------------------------------------------------------
# Per-document chunking_strategy override (#198)
# ---------------------------------------------------------------------------


def test_chunking_strategies_lists_every_allowed_value() -> None:
    """The tuple both upload surfaces validate against mirrors the Literal."""
    assert CHUNKING_STRATEGIES == ("tokens", "sentences", "paragraphs")


def test_upload_event_without_chunking_strategy_defaults_to_none() -> None:
    """Messages produced before #198 carry no override and must still parse."""
    event = _canonical_upload_event()
    del event["chunking_strategy"]

    msg = DocumentUploadMessage(**event)
    assert msg.chunking_strategy is None


@pytest.mark.parametrize("strategy", ["tokens", "sentences", "paragraphs"])
def test_upload_event_accepts_each_chunking_strategy(strategy: str) -> None:
    event = _canonical_upload_event()
    event["chunking_strategy"] = strategy

    assert DocumentUploadMessage(**event).chunking_strategy == strategy


def test_upload_event_rejects_unknown_chunking_strategy() -> None:
    """An unknown strategy is a poison message, not a silent fallback."""
    event = _canonical_upload_event()
    event["chunking_strategy"] = "numbered_sections"

    with pytest.raises(ValidationError):
        DocumentUploadMessage(**event)


# ---------------------------------------------------------------------------
# DocumentDeletedMessage (#406)
# ---------------------------------------------------------------------------

CANONICAL_DELETED_KEYS_V1 = {
    "event_type",
    "document_id",
    "workspace_id",
    "external_id",
    "deleted_at",
    "contract_version",
    "correlation_id",
}


def _canonical_deleted_event() -> dict:
    return {
        "event_type": "document.deleted",
        "document_id": "507f1f77bcf86cd799439011",
        "workspace_id": "507f1f77bcf86cd799439012",
        "external_id": "conv-abc123",
        "deleted_at": "2026-12-19T10:30:00Z",
        "contract_version": CONTRACT_VERSION,
        "correlation_id": "req-7f3a",
    }


def test_deleted_event_canonical_key_set_matches_model_fields() -> None:
    assert set(DocumentDeletedMessage.model_fields.keys()) == CANONICAL_DELETED_KEYS_V1


def test_deleted_event_round_trip_lossless() -> None:
    event = _canonical_deleted_event()
    assert DocumentDeletedMessage(**event).model_dump() == event


def test_deleted_event_minimal_payload_defaults() -> None:
    """external_id is optional (file uploads have none); version defaults."""
    event = _canonical_deleted_event()
    del event["external_id"]
    del event["contract_version"]

    msg = DocumentDeletedMessage(**event)
    assert msg.external_id is None
    assert msg.contract_version == CONTRACT_VERSION


@pytest.mark.parametrize("field", ["document_id", "workspace_id", "deleted_at"])
def test_deleted_event_requires_identity_fields(field: str) -> None:
    event = _canonical_deleted_event()
    del event[field]

    with pytest.raises(ValidationError):
        DocumentDeletedMessage(**event)


def test_deleted_event_rejects_other_event_types() -> None:
    event = _canonical_deleted_event()
    event["event_type"] = "document.uploaded"

    with pytest.raises(ValidationError):
        DocumentDeletedMessage(**event)


# ---------------------------------------------------------------------------
# WorkspacePurgedMessage (#450)
# ---------------------------------------------------------------------------


def _workspace_purged_event() -> dict:
    return {
        "event_type": "workspace.purged",
        "workspace_id": "ws-1",
        "purged_at": "2026-12-19T10:30:00+00:00",
        "contract_version": CONTRACT_VERSION,
        "correlation_id": None,
    }


def test_workspace_purged_event_shape() -> None:
    event = _workspace_purged_event()
    assert WorkspacePurgedMessage(**event).model_dump() == event


@pytest.mark.parametrize("field", ["event_type", "workspace_id", "purged_at"])
def test_workspace_purged_event_requires_identity_fields(field: str) -> None:
    event = _workspace_purged_event()
    del event[field]

    with pytest.raises(ValidationError):
        WorkspacePurgedMessage(**event)


def test_workspace_purged_event_rejects_other_event_types() -> None:
    with pytest.raises(ValidationError):
        WorkspacePurgedMessage(**{**_workspace_purged_event(), "event_type": "document.deleted"})


# ---------------------------------------------------------------------------
# correlation_id on every event (#411)
# ---------------------------------------------------------------------------


def _completion_event() -> dict:
    return {
        "event_type": "document.processed",
        "document_id": "d",
        "workspace_id": "w",
        "user_id": "u",
        "original_filename": "f.pdf",
        "success": True,
        "status": "ready",
        "timestamp": "2024-01-15T10:30:00Z",
    }


_EVENTS = [
    (DocumentUploadMessage, _canonical_upload_event),
    (ConversationTurnMessage, _canonical_conversation_turn_event),
    (DocumentDeletedMessage, _canonical_deleted_event),
    (DocumentCompletionMessage, _completion_event),
    (WorkspacePurgedMessage, _workspace_purged_event),
]


@pytest.mark.parametrize("model,make", _EVENTS)
def test_event_without_correlation_id_still_parses(model, make) -> None:
    """Messages produced before #411 have no correlation_id at all."""
    event = make()
    event.pop("correlation_id", None)

    assert model(**event).correlation_id is None


@pytest.mark.parametrize("model,make", _EVENTS)
def test_event_keeps_a_correlation_id(model, make) -> None:
    event = make()
    event["correlation_id"] = "req-123_abc.9"

    assert model(**event).correlation_id == "req-123_abc.9"


@pytest.mark.parametrize("model,make", _EVENTS)
@pytest.mark.parametrize("bad", ["x" * 129, "", 42, {"nested": "obj"}])
def test_unusable_correlation_id_degrades_to_none(model, make, bad) -> None:
    """A tracing field must never turn a valid event into a poison message."""
    event = make()
    event["correlation_id"] = bad

    assert model(**event).correlation_id is None


def test_upload_event_unwraps_avro_union_for_correlation_id() -> None:
    event = _canonical_upload_event()
    event["correlation_id"] = {"string": "req-avro"}

    assert DocumentUploadMessage(**event).correlation_id == "req-avro"


def test_upload_event_unwraps_avro_chunking_strategy() -> None:
    event = _canonical_upload_event()
    event["chunking_strategy"] = {"string": "tokens"}
    assert DocumentUploadMessage(**event).chunking_strategy == "tokens"


@pytest.mark.parametrize(
    "bad", [["tokens"], {"string": None}, {"string": 42}, {"other": "tokens"}, 5]
)
def test_upload_event_rejects_malformed_chunking_strategy(bad: object) -> None:
    event = _canonical_upload_event()
    event["chunking_strategy"] = bad
    with pytest.raises(ValidationError):
        DocumentUploadMessage(**event)
