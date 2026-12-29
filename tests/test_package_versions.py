"""Guard (#410, #385): package versions, uv.lock, CHANGELOG and the tag agree.

0.9.0 was released with the services still at 0.6.0/0.8.0, so /health/ready and
whoami reported the wrong engine. Policy: "Versioning" in
docs/maintainers/releasing.md. The rules live in scripts/check_release.py, which
publish.yml also runs against the pushed tag.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "check_release", REPO_ROOT / "scripts" / "check_release.py"
)
check_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_release)


def _tree(root: Path, *, changelog: str = "1.2.0", **overrides: str) -> Path:
    """Minimal repo: every package at 1.2.0 except the overrides (dir=version)."""
    names = {pkg: pkg for pkg in check_release.PACKAGES} | {"inh-cli": "inherent"}
    for pkg, name in names.items():
        version = overrides.get(pkg.replace("-", "_"), "1.2.0")
        lock_version = overrides.get("lock_" + pkg.replace("-", "_"), version)
        path = root / "services" / pkg
        path.mkdir(parents=True)
        (path / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "{version}"\n')
        (path / "uv.lock").write_text(
            f'version = 1\n[[package]]\nname = "{name}"\nversion = "{lock_version}"\n'
        )
    (root / "CHANGELOG.md").write_text(
        f"## [Unreleased]\n\n## [{changelog}] — 2026-01-01\n\n## [1.1.0] — 2025-01-01\n"
    )
    return root


def test_repository_versions_are_consistent() -> None:
    assert check_release.check_versions(REPO_ROOT) == []


@pytest.mark.parametrize("tag", [None, "v1.2.0", "v1.2.0-rc1"])
def test_matching_tag_passes(tmp_path: Path, tag: str | None) -> None:
    assert check_release.check_versions(_tree(tmp_path), tag) == []


@pytest.mark.parametrize("tag", ["v1.3.0", "v1.3.0-rc1", "1.2.0", "vnext", "v1.2"])
def test_wrong_or_malformed_tag_fails(tmp_path: Path, tag: str) -> None:
    problems = check_release.check_versions(_tree(tmp_path), tag)
    assert len(problems) == 1 and tag in problems[0]


def test_final_tag_rejects_a_prerelease_package_version(tmp_path: Path) -> None:
    rc = "1.2.0rc1"
    root = _tree(tmp_path, inh_ingestion_svc=rc, inh_public_api_svc=rc, inh_cli=rc)
    assert check_release.check_versions(root, "v1.2.0-rc1") == []
    assert check_release.check_versions(root, "v1.2.0")
    assert check_release.check_versions(root, "v1.2.0-rc2")


def test_one_service_left_behind_fails(tmp_path: Path) -> None:
    problems = check_release.check_versions(_tree(tmp_path, inh_public_api_svc="1.1.0"))
    assert "versions differ" in problems[0]


def test_release_cut_without_a_bump_fails(tmp_path: Path) -> None:
    # The 0.9.0 incident: changelog cut, versions untouched.
    problems = check_release.check_versions(_tree(tmp_path, changelog="1.3.0"))
    assert "newest CHANGELOG release is 1.3.0" in problems[0]


def test_stale_lock_fails(tmp_path: Path) -> None:
    problems = check_release.check_versions(_tree(tmp_path, lock_inh_cli="1.1.0"))
    assert "services/inh-cli/uv.lock has inherent 1.1.0" in problems[0]


def test_lock_without_the_projects_own_entry_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    (root / "services/inh-cli/uv.lock").write_text(
        'version = 1\n[[package]]\nname = "other"\nversion = "1.0"\n'
    )
    assert check_release.check_versions(root) == ["services/inh-cli/uv.lock has no inherent entry"]


def test_contracts_keep_their_own_version(tmp_path: Path) -> None:
    assert check_release.check_versions(_tree(tmp_path, inh_contracts="7.0.0"), "v1.2.0") == []


def test_publish_workflow_builds_nothing_before_the_version_check() -> None:
    text = (REPO_ROOT / ".github/workflows/publish.yml").read_text()
    jobs = dict(
        re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", text.split("\njobs:")[1])
    )
    assert 'check_release.py versions "${args[@]}"' in jobs["check-versions"]
    assert '--tag "$GITHUB_REF_NAME"' in jobs["check-versions"]
    assert "needs: check-versions" in jobs["build"]
    assert "needs: [check-versions, check-cli-version]" in jobs["build-cli"]
