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


def test_principal_c_only_seeded_on_local_dev_default_key() -> None:
    assert 'if [[ "$seed_b" == true && "$API_KEY" == "$LOCAL_DEV_API_KEY" ]]; then' in SCRIPT
    assert 'if [[ "$seed_c" == true ]]; then\n  echo "Seeding user-scoped principal C' in SCRIPT


def test_principal_c_collisions_checked_before_any_write() -> None:
    check = SCRIPT.index("principal C must differ")
    first_write = SCRIPT.index('seed_principal "$API_KEY" "$KEY_ID"')
    assert check < first_write
    for ws in ("C1", "C2"):
        assert f'"$WORKSPACE_ID_{ws}" == "$WORKSPACE_ID"' in SCRIPT
