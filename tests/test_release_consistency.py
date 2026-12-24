"""Pin the "is it really released" checks and their workflow wiring (#375).

Uses a real throwaway git repository for tags and migrations; `gh` and `docker`
are replaced by a table of answers.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import re
import subprocess
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
_spec = importlib.util.spec_from_file_location(
    "check_release", REPO_ROOT / "scripts" / "check_release.py"
)
check_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_release)

GOOD_BODY = "### Added\n- x (#1)\n\n### Upgrade\n- Run migration `002`.\n\nFull details: link\n"


def _git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    # Ignore the developer's own config (signing, hooks).
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "PATH": "/usr/bin:/bin:/usr/local/bin"}
    subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True, env=env)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """v1.0.0 with migration 001, then v1.1.0 adding migration 002."""
    migrations = tmp_path / "services" / "svc" / "scripts" / "migrations"
    migrations.mkdir(parents=True)
    _git(tmp_path, "init", "-q")
    for number, version in (("001", "1.0.0"), ("002", "1.1.0")):
        (migrations / f"{number}_change.sql").write_text(f"SELECT {number};\n")
        (tmp_path / "CHANGELOG.md").write_text(f"## [Unreleased]\n\n## [{version}] — 2026-01-01\n")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", version)
        _git(tmp_path, "tag", f"v{version}")
    return tmp_path


def _check(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    tag: str | None = "v1.1.0",
    *,
    release: dict | None = None,
    missing_image: str = "",
    stale_arm64: bool = False,
    published: tuple[str, ...] = ("v1.1.0", "v1.0.0"),
    allow_draft: bool = False,
) -> list[str]:
    real_run = check_release.run
    answer = {"isDraft": False, "isPrerelease": False, "body": GOOD_BODY, **(release or {})}

    def image(commit: str) -> dict:
        return {"config": {"Labels": {"org.opencontainers.image.revision": commit}}}

    def fake_run(cwd: Path, *command: str) -> tuple[bool, str]:
        if command[:3] == ("gh", "release", "list"):
            rows = [{"tagName": t, "isDraft": False, "isPrerelease": "-" in t} for t in published]
            return True, json.dumps(rows)
        if command[0] == "gh":
            return (False, "release not found") if release == {} else (True, json.dumps(answer))
        if command[0] == "docker":
            ref = command[4]
            if missing_image and missing_image in ref:
                return False, "manifest unknown"
            commit = real_run(root, "git", "rev-parse", f"v{ref.split(':')[1]}^{{commit}}")[
                1
            ].strip()
            arm64 = image("0" * 40 if stale_arm64 else commit)
            return True, json.dumps({"linux/amd64": image(commit), "linux/arm64": arm64})
        return real_run(cwd, *command)

    monkeypatch.setattr(check_release, "run", fake_run)
    return check_release.check_published(root, tag, "Inherent-Prime/inherent", allow_draft)


@pytest.mark.parametrize("tag", ["v1.1.0", None])
def test_complete_release_passes(monkeypatch, repo: Path, tag: str | None) -> None:
    assert _check(monkeypatch, repo, tag) == []


def test_changelog_release_without_a_tag_fails(monkeypatch, repo: Path) -> None:
    # The #371 failure: changelog cut, issue closed, nothing tagged.
    (repo / "CHANGELOG.md").write_text("## [1.2.0] — 2026-02-01\n")
    problems = _check(monkeypatch, repo, None, release={}, missing_image="svc")
    assert any("tag v1.2.0 does not exist" in p for p in problems)
    assert any("no GitHub Release for v1.2.0" in p for p in problems)
    assert sum("does not resolve" in p for p in problems) == 2


def test_tag_newer_than_the_changelog_fails(monkeypatch, repo: Path) -> None:
    _git(repo, "tag", "v1.2.0")
    problems = _check(monkeypatch, repo, None)
    assert problems == ["tag v1.2.0 is newer than the newest CHANGELOG release v1.1.0"]


def test_tag_without_its_changelog_section_fails(monkeypatch, repo: Path) -> None:
    _git(repo, "tag", "v1.2.0")
    assert _check(monkeypatch, repo, "v1.2.0") == ["CHANGELOG.md at v1.2.0 has no [1.2.0] section"]


def test_one_missing_image_fails(monkeypatch, repo: Path) -> None:
    problems = _check(monkeypatch, repo, missing_image="public-api-svc")
    assert problems == [
        "image ghcr.io/inherent-prime/public-api-svc:1.1.0 does not resolve: manifest unknown"
    ]


def test_draft_is_only_accepted_before_publishing(monkeypatch, repo: Path) -> None:
    draft = {"isDraft": True}
    assert _check(monkeypatch, repo, release=draft, allow_draft=True) == []
    assert "still a draft" in _check(monkeypatch, repo, release=draft)[0]


def test_unlisted_migration_fails(monkeypatch, repo: Path) -> None:
    body = "### Changed\n- migration 002 added\n\n### Upgrade\n- Nothing (#002)\n"
    problems = _check(monkeypatch, repo, release={"body": body}, allow_draft=True)
    assert len(problems) == 1 and "002_change.sql" in problems[0]


def test_migrations_of_a_failed_release_must_still_be_listed(monkeypatch, repo: Path) -> None:
    # v1.1.0 added 002 but was never published; users go from 1.0.0 to 1.1.1.
    (repo / "CHANGELOG.md").write_text("## [1.1.1] — 2026-02-01\n")
    _git(repo, "commit", "-qam", "1.1.1")
    _git(repo, "tag", "v1.1.1")
    empty = {"body": "### Upgrade\n- Nothing\n"}
    problems = _check(monkeypatch, repo, "v1.1.1", release=empty, published=("v1.0.0",))
    assert len(problems) == 1 and "002_change.sql" in problems[0]
    # Had v1.1.0 been published, 002 would already be behind its users.
    both = ("v1.1.0", "v1.0.0")
    assert _check(monkeypatch, repo, "v1.1.1", release=empty, published=both) == []


def test_image_built_from_another_commit_fails(monkeypatch, repo: Path) -> None:
    problems = _check(monkeypatch, repo, stale_arm64=True)
    assert len(problems) == 2 and all("linux/arm64': '0000" in p for p in problems)


def test_first_tag_cannot_prove_its_migrations(monkeypatch, repo: Path) -> None:
    # Nothing published before it: fail, don't assume there are none.
    assert "no earlier" in _check(monkeypatch, repo, "v1.0.0")[0]


@pytest.mark.parametrize("tag", ["v1.1.0-rc1", "1.1.0", "--help"])
def test_only_final_tags_are_accepted(monkeypatch, repo: Path, tag: str) -> None:
    assert "not a final release tag" in _check(monkeypatch, repo, tag)[0]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Run migrations `018`, `019`, `020`.", {18, 19, 20}),  # v0.7.0 notes
        ("Run the additive Postgres migrations 022–025 on deploy.", {22, 23, 24, 25}),  # v0.8.0
        ("Apply `021_dead_letter_dedup_key.sql`", {21}),
        ("`022`-`024`", {22, 23, 24}),
        ("See (#338, #355); port 15432", set()),
    ],
)
def test_upgrade_section_migration_numbers(line: str, expected: set[int]) -> None:
    body = f"### Added\r\n- 099\r\n\r\n### Upgrade\r\n- {line}\r\n\r\n### Removed\r\n- 098\r\n"
    assert check_release.migrations_in_upgrade(body) == expected


def test_running_stack_must_report_this_version() -> None:
    want = check_release.package_versions(REPO_ROOT)["inh-cli"]["version"]

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            version = want if self.path == "/good" else "0.0.1"
            self.wfile.write(json.dumps({"version": version}).encode())

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert check_release.check_running(REPO_ROOT, (f"{base}/good",)) == []
        assert (
            "reports version 0.0.1" in check_release.check_running(REPO_ROOT, (f"{base}/bad",))[0]
        )
    finally:
        server.shutdown()
        server.server_close()
    assert "no version" in check_release.check_running(REPO_ROOT, (f"{base}/good",))[0]


def _jobs() -> dict[str, str]:
    text = (WORKFLOWS / "publish.yml").read_text().split("\njobs:")[1]
    return dict(re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", text))


def test_github_release_depends_on_the_verified_images() -> None:
    jobs = _jobs()
    assert "needs: publish\n" in jobs["verify-published"]
    assert "needs: verify-published\n" in jobs["github-release"]
    assert "needs: github-release\n" in jobs["release-consistency"]
    # A status function in `if:` would let the job run after a failed `needs`.
    for name in ("verify-published", "github-release", "release-consistency"):
        job_if = re.search(r"(?m)^    if: (.*)$", jobs[name])
        assert not job_if or not re.search(r"always|failure|cancelled", job_if.group(1))
    # Only this job may publish the Release.
    assert [n for n, body in jobs.items() if "gh release" in body] == ["github-release"]


def test_verification_steps_are_never_skipped_individually() -> None:
    # #272: per-step skip conditions let a run that did nothing finish green.
    verify = _jobs()["verify-published"]
    assert re.findall(r"(?m)^        if: (.*)$", verify) == ["failure()", "always()"]
    assert "continue-on-error" not in verify
    assert "COMPOSE_FILE: docker-compose.release.yml" in verify
    assert 'SUITE_MAX_SKIP_PCT: "0"' in verify
    assert verify.count("scripts/dev/run-suite.sh") == 2
    consistency = (WORKFLOWS / "release-consistency.yml").read_text()
    assert not re.search(r"(?m)^        if:", consistency)


def test_consistency_check_runs_on_release_events_and_on_a_schedule() -> None:
    text = (WORKFLOWS / "release-consistency.yml").read_text()
    for trigger in ("release:\n    types: [published]", "schedule:\n    - cron:", "workflow_call:"):
        assert trigger in text
