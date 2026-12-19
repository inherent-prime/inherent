"""The stray-id snapshot fails closed (#358)."""

from tests.conftest import _unprefixed_document_ids


class _BrokenDb:
    def get_session(self):
        raise RuntimeError("db down")


def test_snapshot_returns_none_when_query_fails():
    assert _unprefixed_document_ids(_BrokenDb()) is None


def test_like_pattern_escapes_underscore():
    from sqlalchemy import column
    from sqlalchemy.dialects import postgresql

    from tests.conftest import _TEST_LIKE

    sql = str(column("x").like(_TEST_LIKE, escape="\\").compile(dialect=postgresql.dialect()))
    assert "ESCAPE" in sql and _TEST_LIKE == "test\\_%"
