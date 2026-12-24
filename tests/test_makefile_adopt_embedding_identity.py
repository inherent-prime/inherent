"""Only the value 1 turns on the flags of `make adopt-embedding-identity` (#408).

Writing a wrong stamp is hard to notice later, so APPLY=0 must stay a dry run.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="make not installed")


def _printed_recipe(*variables: str) -> str:
    """The commands make would run; -n runs nothing."""
    return subprocess.run(
        ["make", "-n", "adopt-embedding-identity", *variables],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


@pytest.mark.parametrize("off", ["", "0", "false", "0 1", "11"])
def test_other_values_leave_the_flags_off(off: str) -> None:
    recipe = _printed_recipe("WORKSPACE_ID=ws_x", f"ALL_WORKSPACES={off}", f"APPLY={off}")

    assert '--workspace-id "ws_x"' in recipe
    assert "--all-workspaces" not in recipe
    assert "--apply" not in recipe


def test_1_turns_the_flags_on() -> None:
    recipe = _printed_recipe("ALL_WORKSPACES=1", "APPLY=1")

    assert "--all-workspaces" in recipe
    assert "--apply" in recipe


def test_all_workspaces_0_alone_is_a_usage_error() -> None:
    result = subprocess.run(
        ["make", "adopt-embedding-identity", "ALL_WORKSPACES=0", "COMPOSE=false"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "Usage:" in result.stdout
