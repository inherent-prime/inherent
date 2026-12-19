"""The stray-id snapshot fails closed (#358)."""

from tests.conftest import _unprefixed_document_ids


class _BrokenDb:
    def get_session(self):
        raise RuntimeError("db down")


def test_snapshot_returns_none_when_query_fails():
    assert _unprefixed_document_ids(_BrokenDb()) is None
