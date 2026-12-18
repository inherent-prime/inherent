"""Guard (#261): bootstrap.sh must seed a user-scoped key and its workspaces."""

from __future__ import annotations

from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[1] / "scripts/dev/bootstrap.sh").read_text()


def test_bootstrap_seeds_user_scoped_key_with_null_workspace() -> None:
    # An empty workspace argument must become SQL NULL, and C's key is seeded that way.
    assert 'echo "NULL"' in SCRIPT
    assert 'seed_principal "$API_KEY_C" "" "$USER_ID_C" ""' in SCRIPT


def test_bootstrap_gives_user_c_two_workspaces() -> None:
    assert 'seed_workspace "$USER_ID_C" "$WORKSPACE_ID_C1"' in SCRIPT
    assert 'seed_workspace "$USER_ID_C" "$WORKSPACE_ID_C2"' in SCRIPT
