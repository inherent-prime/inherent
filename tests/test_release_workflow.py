"""Pin the automated release steps: scripts/release.py and release.yml.

What must never happen: a tag for a version nobody just released, a tag on an
untested commit, a publish that asks nobody, or a final release that differs
from its candidate. Uses a real throwaway git repository; `gh` is a fake that
answers from a table and creates tags in that repository.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
_spec = importlib.util.spec_from_file_location("release", REPO_ROOT / "scripts" / "release.py")
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)

REPO = "inherent-prime/inherent"
NAMES = {pkg: pkg for pkg in release.check_release.PACKAGES} | {"inh-cli": "inherent"}
UNRELEASED = """### Upgrade

- Entries marked **Upgrade:** need a check.

### Added

- **New route.** It lists things. More detail. **Upgrade:** optional, see the guide. (#12, #11)
- Plain entry with no bold lead. A second sentence. (#13)

### Fixed

- **A wrapped
  entry.** Its text runs over
  two lines.
"""


def _git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "PATH": "/usr/bin:/bin:/usr/local/bin"}
    done = subprocess.run(
        ["git", *identity, *args], cwd=root, check=True, capture_output=True, text=True, env=env
    )
    return done.stdout.strip()


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _migration(root: Path, name: str) -> None:
    # The two services carry identical copies.
    for service in ("inh-ingestion-svc", "inh-public-api-svc"):
        path = root / "services" / service / "scripts" / "migrations"
        path.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("SELECT 1;\n")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """v1.0.0 released, then unreleased work on top."""
    for pkg, name in NAMES.items():
        path = tmp_path / "services" / pkg
        (path / "src").mkdir(parents=True)
        (path / "src" / "code.py").write_text("x = 1\n")
        version = "2.0.0" if pkg == "inh-contracts" else "1.0.0"
        (path / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "{version}"\n\n[tool.x]\nversion = "9.9.9"\n'
        )
        lock = f'version = 1\n\n[[package]]\nname = "{name}"\nversion = "{version}"\n'
        if pkg != "inh-contracts":
            lock += '\n[[package]]\nname = "inh-contracts"\nversion = "2.0.0"\n'
        (path / "uv.lock").write_text(lock + '\n[[package]]\nname = "other"\nversion = "1.0.0"\n')
    (tmp_path / "CHANGELOG.md").write_text("## [Unreleased]\n\n## [1.0.0] — 2026-01-01\n\n- a\n")
    _migration(tmp_path, "001_first.sql")
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, "1.0.0")
    _git(tmp_path, "tag", "v1.0.0")
    (tmp_path / "CHANGELOG.md").write_text(
        f"## [Unreleased]\n\n{UNRELEASED}\n## [1.0.0] — 2026-01-01\n\n- a\n"
    )
    _migration(tmp_path, "002_second.sql")
    _commit(tmp_path, "work")
    return tmp_path


class GitHub:
    """Answers the `gh` calls of release.py and records what would change GitHub."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.releases = [{"tagName": "v1.0.0", "isDraft": False, "isPrerelease": False}]
        self.integration = [{"status": "completed", "conclusion": "success", "html_url": "u"}]
        # The runs listed after integration.yml is started; None: none appears.
        self.started_integration: list[dict] | None = None
        self.main: str | None = None  # None: main is at the checked-out commit
        self.publish: dict[str, list[dict]] = {}
        self.verified = "success"
        self.unprotected: str | None = None
        self.drafts: dict[str, str] = {}
        self.writes: list[str] = []
        self.comments: list[str] = []

    def __call__(self, command: tuple[str, ...]) -> str:
        args = command[1:]
        if args[:2] == ("release", "list"):
            return json.dumps(self.releases)
        if args[:2] == ("release", "create"):
            assert "--draft" in args
            self.drafts[args[2]] = Path(args[args.index("--notes-file") + 1]).read_text()
            self.releases.append({"tagName": args[2], "isDraft": True, "isPrerelease": False})
            self.writes.append(f"draft {args[2]}")
            return ""
        if args[:2] == ("workflow", "run"):
            tag = args[args.index("--ref") + 1]
            if args[2] == "integration.yml":
                self.integration = self.started_integration or []
                self.writes.append(f"run {args[2]} {tag}")
                return ""
            self.publish.setdefault(tag, []).append({"id": 7})
            self.writes.append(f"run {args[2]} {tag}")
            return ""
        assert args[0] == "api", args
        url = args[1]
        if url.endswith("/git/refs"):
            fields = dict(a.split("=", 1) for a in args[2:] if "=" in a)
            tag = fields["ref"].removeprefix("refs/tags/")
            _git(self.root, "tag", tag, fields["sha"])
            self.writes.append(f"tag {tag}")
            return "{}"
        if url.endswith("/commits/main"):
            return json.dumps({"sha": self.main or _git(self.root, "rev-parse", "HEAD")})
        if "integration.yml" in url:
            return json.dumps({"workflow_runs": self.integration})
        if "publish.yml" in url:
            return json.dumps({"workflow_runs": self.publish.get(url.split("branch=")[1], [])})
        if "/jobs" in url:
            job = {"name": "verify published images", "conclusion": self.verified}
            return json.dumps({"jobs": [job]})
        if "/environments/" in url:
            bare = url.endswith(f"/{self.unprotected}")
            rule = {"type": "required_reviewers", "reviewers": [{}]}
            return json.dumps({"protection_rules": [] if bare else [rule]})
        if url.endswith("/pulls"):
            return json.dumps([{"number": 5}])
        if url.endswith("/comments"):
            self.comments.append(args[-1])
            return "{}"
        raise AssertionError(f"unexpected gh call {args}")


@pytest.fixture
def github(repo: Path, monkeypatch: pytest.MonkeyPatch) -> GitHub:
    fake = GitHub(repo)
    real_run = release.check_release.run

    def run(root: Path, *command: str) -> tuple[bool, str]:
        return (True, fake(command)) if command[0] == "gh" else real_run(root, *command)

    monkeypatch.setattr(release.check_release, "run", run)
    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    return fake


def _prepared(root: Path) -> str:
    """The release pull request, merged."""
    release.prepare(root, REPO, "minor", "", "2026-02-02")
    return _commit(root, "chore(release): prepare v1.1.0")


# --- prepare -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("bump", "want"), [("major", "2.0.0"), ("minor", "1.1.0"), ("patch", "1.0.1")]
)
def test_prepare_bumps_every_version_consistently(repo, github, bump, want) -> None:
    version, body = release.prepare(repo, REPO, bump, "", "2026-02-02")
    assert version == want
    assert release.check_release.check_versions(repo, f"v{want}") == []
    # Other packages and other tables that say `version` stay as they are.
    cli = repo / "services" / "inh-cli"
    assert 'name = "other"\nversion = "1.0.0"' in (cli / "uv.lock").read_text()
    assert 'version = "9.9.9"' in (cli / "pyproject.toml").read_text()
    assert "Merging this pull request starts the release" in body
    assert github.writes == []


def test_prepare_cuts_the_changelog_and_names_new_migrations(repo, github) -> None:
    release.prepare(repo, REPO, "minor", "", "2026-02-02")
    text = (repo / "CHANGELOG.md").read_text()
    assert text.startswith("## [Unreleased]\n\n## [1.1.0] — 2026-02-02\n\nPackage versions: ")
    assert text.count("`002_second.sql`") == 1  # once, though two services carry it
    assert "001_first" not in text
    assert text.endswith("## [1.0.0] — 2026-01-01\n\n- a\n")


def test_prepare_does_not_repeat_a_migration_that_is_already_listed(repo, github) -> None:
    path = repo / "CHANGELOG.md"
    path.write_text(path.read_text().replace("### Upgrade\n", "### Upgrade\n\n- Run `002`.\n"))
    release.prepare(repo, REPO, "minor", "", "2026-02-02")
    assert "002_second" not in path.read_text()


def test_prepare_adds_an_upgrade_section_when_there_is_none() -> None:
    text = "## [Unreleased]\n\n### Added\n\n- x\n"
    cut = release.cut_changelog(text, "1.1.0", "2026-02-02", "P", ["002_second.sql"])
    assert release.check_release.migrations_in_upgrade(cut) == {2}
    assert cut.index("### Upgrade") < cut.index("### Added")


def test_prepare_refuses_an_empty_release(repo, github) -> None:
    (repo / "CHANGELOG.md").write_text("## [Unreleased]\n\n## [1.0.0] — 2026-01-01\n")
    with pytest.raises(release.ReleaseError, match="nothing to release"):
        release.prepare(repo, REPO, "minor", "", "2026-02-02")


def test_prepare_refuses_while_the_current_version_is_unreleased(repo, github) -> None:
    _prepared(repo)
    with pytest.raises(release.ReleaseError, match="Finish that release first"):
        release.prepare(repo, REPO, "minor", "", "2026-02-03")


def test_changed_contracts_need_a_version_from_a_person(repo, github) -> None:
    (repo / "services/inh-contracts/src/code.py").write_text("x = 2\n")
    _commit(repo, "schema")
    with pytest.raises(release.ReleaseError, match="inh-contracts changed"):
        release.prepare(repo, REPO, "minor", "", "2026-02-02")
    release.prepare(repo, REPO, "minor", "2.1.0", "2026-02-02")
    assert release.check_release.check_versions(repo) == []
    assert "`inh-contracts` 2.1.0" in (repo / "CHANGELOG.md").read_text()


# --- what a merge starts -----------------------------------------------------


def test_only_a_merge_that_changes_the_version_releases(repo, github) -> None:
    before = _git(repo, "rev-parse", "HEAD")
    merged = _prepared(repo)
    assert release.changed(repo, before) == "candidate"
    # The next, unrelated merge must not tag the version that is still untagged.
    (repo / "README.md").write_text("docs\n")
    _commit(repo, "docs")
    assert release.changed(repo, merged) == "none"


@pytest.mark.parametrize("tag", ["v1.1.0", "v1.1.0-rc1"])
def test_a_version_that_already_has_a_tag_is_left_alone(repo, github, tag) -> None:
    before = _git(repo, "rev-parse", "HEAD")
    _prepared(repo)
    _git(repo, "tag", tag)
    assert release.changed(repo, before) == "none"


def test_next_opens_a_release_or_finishes_the_one_that_was_merged(repo, github) -> None:
    assert release.next_step(repo) == "pull-request"
    _prepared(repo)
    assert release.next_step(repo) == "candidate"
    _git(repo, "tag", "v1.1.0-rc1")
    assert release.next_step(repo) == "final"
    tests = repo / "services" / "inh-cli" / "tests"
    tests.mkdir()
    (tests / "test_x.py").write_text("x = 1\n")
    (repo / "ci.yml").write_text("on: push\n")
    _commit(repo, "nothing that ships")
    assert release.next_step(repo) == "final"
    (repo / "services" / "inh-cli" / "src" / "code.py").write_text("x = 2\n")
    _commit(repo, "fix")
    with pytest.raises(release.ReleaseError, match="changed after v1.1.0-rc1"):
        release.next_step(repo)
    _git(repo, "tag", "v1.1.0")
    assert release.next_step(repo) == "pull-request"


# --- candidate ---------------------------------------------------------------


def test_candidate_tags_the_tested_commit_and_starts_publish(repo, github) -> None:
    merged = _prepared(repo)
    assert release.candidate(repo, REPO) == "v1.1.0-rc1"
    assert github.writes == ["tag v1.1.0-rc1", "run publish.yml v1.1.0-rc1"]
    assert _git(repo, "rev-parse", "v1.1.0-rc1") == merged
    # Running it again on the same commit changes nothing.
    assert release.candidate(repo, REPO) == "v1.1.0-rc1"
    assert len(github.writes) == 2


def test_a_fix_on_main_gets_the_next_candidate(repo, github) -> None:
    _prepared(repo)
    release.candidate(repo, REPO)
    (repo / "fix").write_text("x")
    _commit(repo, "fix")
    assert release.candidate(repo, REPO) == "v1.1.0-rc2"


@pytest.mark.parametrize(
    ("runs", "message"),
    [
        ([{"status": "completed", "conclusion": "failure", "html_url": "u"}], "ended as failure"),
        ([{"status": "completed", "conclusion": "cancelled", "html_url": "u"}], "as cancelled"),
        ([{"status": "in_progress", "conclusion": None, "html_url": "u"}], "did not finish"),
    ],
)
def test_an_untested_commit_is_never_tagged(repo, github, runs, message) -> None:
    _prepared(repo)
    github.integration = runs
    with pytest.raises(release.ReleaseError, match=message):
        release.candidate(repo, REPO)
    assert github.writes == []


def test_a_commit_without_an_integration_run_gets_one(repo, github) -> None:
    _prepared(repo)
    github.integration = []
    github.started_integration = [{"status": "completed", "conclusion": "success", "html_url": "u"}]
    assert release.candidate(repo, REPO) == "v1.1.0-rc1"
    assert github.writes == [
        "run integration.yml main",
        "tag v1.1.0-rc1",
        "run publish.yml v1.1.0-rc1",
    ]


@pytest.mark.parametrize(
    ("started", "message"),
    [
        ([{"status": "completed", "conclusion": "failure", "html_url": "u"}], "ended as failure"),
        (None, "did not appear"),
    ],
)
def test_a_started_integration_run_must_pass(repo, github, started, message) -> None:
    _prepared(repo)
    github.integration = []
    github.started_integration = started
    with pytest.raises(release.ReleaseError, match=message):
        release.candidate(repo, REPO)
    # Started once, and nothing is tagged.
    assert github.writes == ["run integration.yml main"]


def test_integration_is_not_started_on_another_commit(repo, github) -> None:
    _prepared(repo)
    github.integration = []
    github.main = "f" * 40
    with pytest.raises(release.ReleaseError, match="main has moved"):
        release.candidate(repo, REPO)
    assert github.writes == []


@pytest.mark.parametrize("environment", release.ENVIRONMENTS)
def test_nothing_starts_when_publishing_would_ask_nobody(repo, github, environment) -> None:
    _prepared(repo)
    github.unprotected = environment
    with pytest.raises(release.ReleaseError, match="no required reviewers"):
        release.candidate(repo, REPO)
    assert github.writes == []


# --- final -------------------------------------------------------------------


def test_final_releases_the_candidate_commit_with_a_draft(repo, github) -> None:
    merged = _prepared(repo)
    release.candidate(repo, REPO)
    (repo / "later").write_text("x")
    _commit(repo, "later work")  # main moved on while the candidate was built
    github.writes.clear()

    assert release.final(repo, REPO, "1.1.0") == "v1.1.0"
    assert github.writes == ["draft v1.1.0", "tag v1.1.0", "run publish.yml v1.1.0"]
    assert _git(repo, "rev-parse", "v1.1.0") == merged
    assert release.check_release.migrations_in_upgrade(github.drafts["v1.1.0"]) == {2}

    # Again: the draft (perhaps edited) and the tag stay, nothing starts twice.
    github.writes.clear()
    assert release.final(repo, REPO, "1.1.0") == "v1.1.0"
    assert github.writes == []


def test_final_needs_a_verified_candidate(repo, github) -> None:
    _prepared(repo)
    with pytest.raises(release.ReleaseError, match="no candidate yet"):
        release.final(repo, REPO, "1.1.0")
    release.candidate(repo, REPO)
    github.verified = "failure"
    github.writes.clear()
    with pytest.raises(release.ReleaseError, match="have not passed"):
        release.final(repo, REPO, "1.1.0")
    assert github.writes == []


def test_changed_deployment_files_wait_for_the_server_check(repo, github) -> None:
    (repo / "docker-compose.release.yml").write_text("services: {}\n")
    _commit(repo, "compose")
    _prepared(repo)
    assert release.server_check_tag(repo, REPO, "1.1.0") == ""  # no candidate yet
    release.candidate(repo, REPO)
    assert release.server_check_tag(repo, REPO, "1.1.0") == "v1.1.0-rc1"
    github.verified = "failure"
    with pytest.raises(release.ReleaseError, match="have not passed"):
        release.server_check_tag(repo, REPO, "1.1.0")
    github.verified = "success"
    github.writes.clear()
    assert release.final(repo, REPO, "1.1.0", "  ") is None
    assert github.writes == []
    # The outcome is written down where the release notes need it.
    assert release.final(repo, REPO, "1.1.0", "skipped:\nno server at hand") == "v1.1.0"
    line = "- Server check on v1.1.0-rc1: skipped: no server at hand\n"
    assert line in github.drafts["v1.1.0"].split("### Upgrade")[1]


def test_no_server_check_without_changed_deployment_files(repo, github) -> None:
    _prepared(repo)
    release.candidate(repo, REPO)
    assert release.server_check_tag(repo, REPO, "1.1.0") == ""


def test_a_published_release_is_not_touched(repo, github) -> None:
    (repo / "docker-compose.release.yml").write_text("services: {}\n")
    _commit(repo, "compose")
    _prepared(repo)
    release.candidate(repo, REPO)
    github.releases.append({"tagName": "v1.1.0", "isDraft": False, "isPrerelease": False})
    github.writes.clear()
    assert release.server_check_tag(repo, REPO, "1.1.0") == ""
    assert release.final(repo, REPO, "1.1.0") == "v1.1.0"
    assert github.writes == []


def test_a_tag_on_another_commit_stops_the_release(repo, github) -> None:
    _prepared(repo)
    release.candidate(repo, REPO)
    _git(repo, "tag", "v1.1.0", "v1.0.0")
    with pytest.raises(release.ReleaseError, match="another commit"):
        release.final(repo, REPO, "1.1.0")


def test_the_reminder_goes_to_the_release_pull_request(repo, github) -> None:
    _prepared(repo)
    release.tell(repo, REPO, "1.1.0", "hello")
    assert github.comments == ["body=hello"]


def test_a_stopped_final_step_is_reported_where_people_look(repo, github, monkeypatch) -> None:
    """publish.yml starts it, so GitHub would mail nobody about the failure."""
    _prepared(repo)
    release.candidate(repo, REPO)
    github.verified = "failure"
    monkeypatch.setattr(release, "REPO_ROOT", repo)
    assert release.main(["final", "--candidate", "v1.1.0-rc1"]) == 1
    assert "have not passed" in github.comments[0]


def test_a_failed_server_check_tags_nothing_and_is_reported(
    repo, github, monkeypatch, capsys
) -> None:
    (repo / "docker-compose.release.yml").write_text("services: {}\n")
    _commit(repo, "compose")
    _prepared(repo)
    release.candidate(repo, REPO)
    github.writes.clear()
    monkeypatch.setattr(release, "REPO_ROOT", repo)
    assert release.main(["server-check-tag", "--candidate", "v1.1.0-rc1"]) == 0
    assert "check=v1.1.0-rc1\n" in capsys.readouterr().out
    # release.yml passes an empty result on when the check failed.
    assert release.main(["final", "--candidate", "v1.1.0-rc1", "--vm-check", ""]) == 1
    assert "server check" in github.comments[0]
    assert github.writes == []


# --- notes -------------------------------------------------------------------


def test_notes_are_one_line_per_entry_with_upgrade_last() -> None:
    changelog = f"## [1.1.0] — 2026-02-02\n\nPackage versions: `a` 1.1.0.\n\n{UNRELEASED}"
    notes = release.release_notes(changelog, "1.1.0", REPO)
    assert notes == (
        "Packages: `a` 1.1.0\n\n"
        "### Added\n- New route (#12, #11)\n- Plain entry with no bold lead (#13)\n\n"
        "### Fixed\n- A wrapped entry\n\n"
        "### Upgrade\n- Entries marked **Upgrade:** need a check.\n"
        "- New route: optional, see the guide (#12, #11)\n\n"
        f"Full details: [CHANGELOG.md](https://github.com/{REPO}/blob/main/CHANGELOG.md)\n"
    )


def test_notes_of_the_real_changelog_name_its_migrations() -> None:
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text()
    notes = release.release_notes(changelog, "0.10.0", REPO)
    assert {26, 27} <= release.check_release.migrations_in_upgrade(notes)
    assert all(len(line) > 6 for line in notes.splitlines() if line.startswith("- "))


# --- workflow wiring ---------------------------------------------------------


def _job(workflow: str, name: str) -> str:
    jobs = (WORKFLOWS / workflow).read_text().split("\njobs:")[1]
    return re.search(rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)", jobs).group(1)


def test_workflow_starts_only_from_upstream_main() -> None:
    text = (WORKFLOWS / "release.yml").read_text()
    plan = _job("release.yml", "plan")
    assert "github.repository == 'inherent-prime/inherent'" in plan
    assert "github.ref == 'refs/heads/main'" in plan
    for job in ("pull-request", "candidate", "final"):
        block = _job("release.yml", job)
        assert re.search(r"needs: (plan$|\[plan, )", block, re.MULTILINE)
        assert f"needs.plan.outputs.step == '{job}'" in block
        assert f"          - {job}\n" in text  # offered as a choice
        assert "fetch-depth: 0" in block
    # The preselected step is safe to start without reading the list.
    assert "        default: next\n" in text
    assert "if: inputs.step == 'next'" in plan
    assert "pull_request_target" not in text
    assert "secrets." not in text


def test_the_final_step_runs_the_server_check_first() -> None:
    check = _job("release.yml", "server-check")
    assert "if: needs.plan.outputs.check != ''" in check
    assert "uses: ./.github/workflows/server-check.yml" in check
    final = _job("release.yml", "final")
    assert "needs: [plan, server-check]" in final
    # A failed plan must not count as "no check needed".
    assert "needs.plan.result == 'success'" in final
    assert "VM_CHECK: ${{ inputs.vm_check || needs.server-check.outputs.result }}" in final
    # The result exists only when every check passed.
    script = (REPO_ROOT / "scripts" / "server_check.py").read_text()
    assert 'if passed and (path := os.environ.get("GITHUB_OUTPUT")):' in script


def test_inputs_reach_the_scripts_only_through_env() -> None:
    """An input inside `run:` would be executed as shell text."""
    text = (WORKFLOWS / "release.yml").read_text()
    for block in re.findall(r"(?m)^ +run: (?:[|>]-?\n(?: {10,}.*\n|\n)+|.*\n)", text):
        assert "${{" not in block, block


def test_publish_hands_only_candidates_over_after_verification() -> None:
    block = _job("publish.yml", "next-step")
    assert "needs: verify-published" in block
    assert "if: github.ref_type == 'tag' && contains(github.ref_name, '-rc')" in block
    assert "gh workflow run release.yml" in block
    assert "-f step=final" in block


def test_the_script_knows_the_names_publish_uses() -> None:
    text = (WORKFLOWS / "publish.yml").read_text()
    assert f"name: {release.VERIFY_JOB}\n" in text
    assert "environment: release-publish" in text or "name: release-publish" in text
    assert "pypi-publish-${{ matrix.package }}" in text
    packages = set(re.findall(r"- package: (\S+)", text))
    wanted = {"release-publish", *(f"pypi-publish-{p}" for p in packages)}
    assert set(release.ENVIRONMENTS) == wanted
