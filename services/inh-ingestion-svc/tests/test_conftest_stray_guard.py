"""The stray-id snapshot fails closed (#358)."""

from sqlalchemy import text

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


def test_prepare_test_db_refuses_any_other_database():
    """The script drops its database: it must only ever touch the throwaway one (#375)."""
    import os
    import subprocess
    from pathlib import Path

    script = Path(__file__).resolve().parents[3] / "scripts/dev/prepare-test-db.sh"
    # Port 1 refuses connections, so even a broken guard could not reach a server.
    url = "postgresql://postgres:secret@127.0.0.1:1/knowledge_base"
    proc = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env={**os.environ, "TEST_DATABASE_URL": url},
    )
    assert proc.returncode == 1
    assert "refusing: TEST_DATABASE_URL must name" in proc.stderr
    assert "secret" not in proc.stderr


def test_cleanup_deletes_only_the_literal_test_prefix(db_service):
    """`LIKE 'test_%'` also matched workspaces such as "testing" (#375)."""
    import inspect

    from tests import conftest

    assert "LIKE 'test_%'" not in inspect.getsource(conftest)
    with db_service.get_session() as session:
        matched = session.execute(
            text("SELECT 'testing' LIKE :p ESCAPE '\\', 'test_ws' LIKE :p ESCAPE '\\'"),
            {"p": conftest._TEST_LIKE},
        ).one()
    assert tuple(matched) == (False, True)
