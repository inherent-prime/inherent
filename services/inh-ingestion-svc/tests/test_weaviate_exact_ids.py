"""Identifier filters must be exact, on old and new collections (#223).

Weaviate's default WORD tokenization makes a filter for "conv-ws-chat" also
match "conv-ws-chat-2". Collections created before #223 keep that index, so the
service compares the full id itself; new collections use FIELD tokenization.
The live proof is in test_weaviate_exact_ids_compose.py.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import pytest
from weaviate.classes.config import DataType, Tokenization
from weaviate.exceptions import WeaviateQueryError

from src.config.settings import Settings
from src.services import weaviate as weaviate_module
from src.services.weaviate import WeaviateService, get_user_tenant_name

DOC = "conv-ws-chat"
OTHER = "conv-ws-chat-2"


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database needed: override the package-level autouse fixture."""
    yield


def _service(tenant: MagicMock) -> WeaviateService:
    service = WeaviateService(
        Settings(DATABASE_URL="postgresql://x/y", WEAVIATE_URL="http://localhost:8080")
    )
    service.client = MagicMock()
    service.client.collections.get.return_value.with_tenant.return_value = tenant
    return service


def _uid(name: str) -> str:
    """A real UUID per short test name; the client rejects anything else."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, name))


def _obj(name: str, document_id: str, certainty: float = 0.99) -> MagicMock:
    obj = MagicMock(uuid=_uid(name), properties={"document_id": document_id, "chunk_index": 0})
    obj.metadata.certainty = certainty
    return obj


def _page(*objects: MagicMock) -> MagicMock:
    return MagicMock(objects=list(objects))


def _deleted(n: int, *, matches: int | None = None, failed: int = 0) -> MagicMock:
    return MagicMock(matches=n if matches is None else matches, successful=n, failed=failed)


def _deleted_ids(tenant: MagicMock) -> list[list[str]]:
    return [call.kwargs["where"].value for call in tenant.data.delete_many.call_args_list]


async def _delete(tenant: MagicMock) -> int:
    return await _service(tenant).delete_document_chunks_with_tenant(DOC, "ws", "user")


def test_identifier_properties_use_field_tokenization() -> None:
    """Schema pin: an identifier property must never fall back to WORD."""
    props = {p.name: p for p in WeaviateService(MagicMock())._get_chunk_properties()}
    for name in ("document_id", "workspace_id", "user_id", "content_hash", "turn_id", "tags"):
        assert props[name].tokenization == Tokenization.FIELD, name
    # A new *_id property must join the list above.
    assert not [
        p.name
        for p in props.values()
        if p.dataType == DataType.TEXT
        and p.name.endswith("_id")
        and p.tokenization != Tokenization.FIELD
    ]
    # Text people search by words keeps the default.
    for name in ("content", "original_filename"):
        assert props[name].tokenization is None, name


async def test_delete_leaves_document_with_similar_id_alone() -> None:
    tenant = MagicMock()
    tenant.query.fetch_objects.return_value = _page(
        _obj("a", DOC), _obj("b", OTHER), _obj("c", "CONV-ws-chat"), _obj("d", DOC)
    )
    tenant.data.delete_many.return_value = _deleted(2)

    assert await _delete(tenant) == 2
    assert _deleted_ids(tenant) == [[_uid("a"), _uid("d")]]


async def test_delete_sends_nothing_when_only_similar_ids_match() -> None:
    tenant = MagicMock()
    tenant.query.fetch_objects.return_value = _page(_obj("b", OTHER))

    assert await _delete(tenant) == 0
    tenant.data.delete_many.assert_not_called()


async def test_delete_walks_past_a_page_of_other_documents(monkeypatch) -> None:
    monkeypatch.setattr(weaviate_module, "_ID_PAGE_SIZE", 2)
    tenant = MagicMock()
    tenant.query.fetch_objects.side_effect = [
        _page(_obj("a", OTHER), _obj("b", OTHER)),
        _page(_obj("c", DOC)),
    ]
    tenant.data.delete_many.return_value = _deleted(1)

    assert await _delete(tenant) == 1
    assert _deleted_ids(tenant) == [[_uid("c")]]
    _, after = tenant.query.fetch_objects.call_args.kwargs["filters"].filters
    assert (after.target, after.value) == ("_id", _uid("b"))


async def test_delete_repeats_a_capped_batch() -> None:
    tenant = MagicMock()
    tenant.query.fetch_objects.return_value = _page(*[_obj(str(i), DOC) for i in range(3)])
    tenant.data.delete_many.side_effect = [_deleted(2, matches=3), _deleted(1)]

    assert await _delete(tenant) == 3


@pytest.mark.parametrize(
    "results",
    [
        [_deleted(2, matches=3, failed=1)],
        [_deleted(0, matches=3)],
        [_deleted(2, matches=3), _deleted(2, matches=3)],
    ],
    ids=["failed", "nothing deleted", "no progress"],
)
async def test_unconfirmed_delete_raises(results) -> None:
    tenant = MagicMock()
    tenant.query.fetch_objects.return_value = _page(*[_obj(str(i), DOC) for i in range(3)])
    tenant.data.delete_many.side_effect = results

    with pytest.raises(RuntimeError):
        await _delete(tenant)


async def test_missing_tenant_has_nothing_to_delete() -> None:
    tenant = MagicMock()
    name = get_user_tenant_name("user")
    tenant.query.fetch_objects.side_effect = WeaviateQueryError(
        f'search: tenant not found: "{name}"', "GRPC search"
    )
    assert await _delete(tenant) == 0


@pytest.mark.parametrize("message", ['tenant not active: "User_X"', "shard is read-only"])
async def test_other_lookup_errors_still_raise(message) -> None:
    tenant = MagicMock()
    tenant.query.fetch_objects.side_effect = WeaviateQueryError(message, "GRPC search")
    with pytest.raises(WeaviateQueryError):
        await _delete(tenant)


async def test_get_all_chunks_returns_only_the_exact_document() -> None:
    tenant = MagicMock()
    tenant.query.fetch_objects.return_value = _page(_obj("a", DOC), _obj("b", OTHER))

    chunks = await _service(tenant).get_all_chunks_for_document(DOC, "ws", "user")

    assert [c["uuid"] for c in chunks] == [_uid("a")]


async def _similar(tenant: MagicMock, top_k: int = 1) -> list[str]:
    found = await _service(tenant).find_similar_chunks(
        workspace_id="ws",
        user_id="user",
        chunk_uuid=uuid.uuid4(),
        exclude_document_id=DOC,
        certainty_threshold=0.9,
        top_k=top_k,
    )
    return [c["uuid"] for c in found]


async def test_similar_chunks_include_a_document_with_similar_id() -> None:
    tenant = MagicMock()
    tenant.query.near_object.return_value = _page(_obj("own", DOC), _obj("other", OTHER))

    assert await _similar(tenant) == [_uid("other")]
    assert tenant.query.near_object.call_args.kwargs["filters"] is None


async def test_similar_chunks_fall_back_when_own_chunks_fill_the_page() -> None:
    tenant = MagicMock()
    tenant.query.near_object.side_effect = [
        _page(*[_obj(f"own{i}", DOC) for i in range(7)], _obj("near", OTHER)),
        _page(_obj("near", OTHER), _obj("far", "doc-b")),
    ]

    assert await _similar(tenant, top_k=2) == [_uid("near"), _uid("far")]


async def test_legacy_search_reads_on_past_another_workspace() -> None:
    service = _service(MagicMock())
    collection = service.client.collections.get.return_value
    foreign = MagicMock(uuid="x", properties={"workspace_id": "ws-b"})
    mine = MagicMock(uuid="y", properties={"workspace_id": "ws"})
    collection.query.bm25.side_effect = [_page(foreign), _page(mine)]

    assert [c["uuid"] for c in await service.search_chunks("q", "ws", limit=1)] == ["y"]
