"""Pin the container image scan: scripts/scan_image.py and image-scan.yml.

What must never happen: a vulnerable image or a broken scanner that looks
clean, or a pull request that can write to the issue tracker. Trivy and `gh`
are small stand-in programs on PATH, so exit codes are the real thing.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "scan_image.py"
WORKFLOW = (REPO_ROOT / ".github" / "workflows" / "image-scan.yml").read_text()
_spec = importlib.util.spec_from_file_location("scan_image", SCRIPT)
scan_image = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan_image)


def _vuln(severity: str, fixed: str = "2.0", name: str = "pkg") -> dict:
    return {
        "PkgName": name,
        "InstalledVersion": "1.0",
        "FixedVersion": fixed,
        "VulnerabilityID": "CVE-1",
        "Severity": severity,
        "PkgPath": "opt/venv/pkg",
    }


DEBIAN = {"Target": "debian", "Type": "debian", "Packages": [{"Name": "libc6"}]}
PYTHON = {"Target": "Python", "Type": "python-pkg", "Packages": [{"Name": "pip"}]}


def _report(*vulns: dict) -> str:
    return json.dumps({"Results": [DEBIAN, {**PYTHON, "Vulnerabilities": list(vulns)}]})


def _program(folder: Path, name: str, source: str) -> None:
    path = folder / name
    path.write_text(f"#!{sys.executable}\n{source}")
    path.chmod(0o755)


def _run(tmp_path: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    path = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=tmp_path,
        env={**os.environ, "PATH": path, "GITHUB_STEP_SUMMARY": "", **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _scan(tmp_path: Path, stdout: str, exit_code: int = 0) -> tuple[int, dict]:
    source = (
        f"import sys\nsys.stdout.write({stdout!r})\nsys.stderr.write('boom')\nsys.exit({exit_code})"
    )
    _program(tmp_path, "trivy", source)
    done = _run(tmp_path, "scan", "image", "--name", "ingestion", "--output", "out.json")
    return done.returncode, json.loads((tmp_path / "out.json").read_text())


# --- scan ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("vulns", "exit_code", "status"),
    [
        ([], 0, "clean"),
        ([_vuln("HIGH")], 0, "clean"),
        ([_vuln("CRITICAL", fixed="")], 0, "clean"),
        ([_vuln("CRITICAL")], 1, "vulnerable"),
    ],
    ids=["nothing", "high-only", "critical-without-fix", "fixable-critical"],
)
def test_only_a_fixable_critical_fails(
    tmp_path: Path, vulns: list[dict], exit_code: int, status: str
) -> None:
    code, result = _scan(tmp_path, _report(*vulns))
    assert (code, result["status"]) == (exit_code, status)


@pytest.mark.parametrize(
    ("stdout", "trivy_exit"),
    [
        (_report(), 1),
        ("not json", 0),
        ("{}", 0),
        ("[]", 0),
        ('{"Results": [{}]}', 0),
        ('{"Results": ["x"]}', 0),
        (json.dumps({"Results": [DEBIAN]}), 0),
        (json.dumps({"Results": [PYTHON]}), 0),
    ],
    ids=[
        "trivy-error",
        "invalid-json",
        "no-results",
        "wrong-shape",
        "empty-target",
        "text-target",
        "no-python-packages",
        "no-debian-packages",
    ],
)
def test_a_broken_scan_never_looks_clean(tmp_path: Path, stdout: str, trivy_exit: int) -> None:
    code, result = _scan(tmp_path, stdout, trivy_exit)
    assert (code, result["status"]) == (2, "broken")


def test_missing_trivy_is_a_broken_scan(tmp_path: Path) -> None:
    done = _run(
        tmp_path, "scan", "image", "--name", "ingestion", "--output", "out.json", PATH=str(tmp_path)
    )
    assert done.returncode == 2


def test_the_same_finding_in_two_layers_is_listed_once(tmp_path: Path) -> None:
    _, result = _scan(tmp_path, _report(_vuln("CRITICAL"), _vuln("CRITICAL")))
    assert len(result["critical"]) == 1


def test_trivy_cannot_pick_up_config_files_from_the_repository(tmp_path: Path) -> None:
    (tmp_path / "trivy.yaml").write_text("severity: [LOW]")
    source = f"import os, sys\nsys.exit(3 if os.listdir() else print({_report()!r}))"
    _program(tmp_path, "trivy", source)
    done = _run(tmp_path, "scan", "image", "--name", "ingestion", "--output", "out.json")
    assert done.returncode == 0


# --- exceptions ---------------------------------------------------------------

TODAY = date(2027, 1, 1)
EXCEPTION = {
    "image": "ingestion",
    "id": "CVE-1",
    "package": "pkg",
    "path": "opt/venv/pkg",
    "expires": "2027-01-31",
    "reason": "no release ships the fix yet",
}


def _exceptions(tmp_path: Path, *entries: object) -> list[dict]:
    path = tmp_path / "exceptions.json"
    path.write_text(json.dumps(entries))
    return scan_image.load_exceptions(path, TODAY)


def test_an_exception_covers_only_its_own_path(tmp_path: Path) -> None:
    active = _exceptions(tmp_path, EXCEPTION)
    elsewhere = {**_vuln("CRITICAL"), "PkgPath": "usr/lib/pkg"}
    result = scan_image.summarize(json.loads(_report(_vuln("CRITICAL"), elsewhere)), active)
    assert [v["path"] for v in result["critical"]] == ["usr/lib/pkg"]
    assert [v["path"] for v in result["excepted"]] == ["opt/venv/pkg"]


def test_an_expired_exception_no_longer_applies(tmp_path: Path) -> None:
    assert _exceptions(tmp_path, {**EXCEPTION, "expires": "2026-12-31"}) == []


@pytest.mark.parametrize(
    "change",
    [{"reason": " "}, {"path": ""}, {"image": "other"}, {"expires": "2027-02-01"}, {"extra": "x"}],
    ids=["no-reason", "no-path", "unknown-image", "too-long", "unknown-field"],
)
def test_a_bad_exception_is_refused(tmp_path: Path, change: dict) -> None:
    with pytest.raises(scan_image.ScanError):
        _exceptions(tmp_path, {**EXCEPTION, **change})


def test_committed_exceptions_are_valid() -> None:
    scan_image.load_exceptions(scan_image.EXCEPTIONS_FILE, date.today())


# --- alert --------------------------------------------------------------------


CLEAN = {"status": "clean", "critical": [], "excepted": [], "fixable_high": 0, "unfixed": 0}
FOUND = {
    **CLEAN,
    "status": "vulnerable",
    "critical": [
        {"package": "pillow", "installed": "12", "fixed": "13", "id": "CVE-9", "path": "opt/p"}
    ],
}
BROKEN = {"status": "broken", "error": "boom"}


class Tracker:
    """A fake `gh` that keeps issues in a file between runs, as GitHub would."""

    def __init__(self, tmp_path: Path, issues: list[dict] | None = None) -> None:
        self.tmp_path = tmp_path
        self.store = tmp_path / "issues.json"
        self.store.write_text(json.dumps(issues or []))
        self.set_comments_working(True)

    def set_comments_working(self, working: bool) -> None:
        _program(
            self.tmp_path,
            "gh",
            f"""import json, sys
path, args = {str(self.store)!r}, sys.argv[1:]
issues = json.load(open(path))
body = args[args.index("--body") + 1] if "--body" in args else None
if args[:2] == ["issue", "list"]:
    print(json.dumps(issues))
elif args[:2] == ["issue", "create"]:
    issues.append(dict(number=len(issues) + 1, body=body, comments=0, args=args))
elif args[:2] == ["issue", "edit"]:
    next(i for i in issues if str(i["number"]) == args[2])["body"] = body
elif args[:2] == ["issue", "comment"]:
    if not {working}: sys.exit(1)
    next(i for i in issues if str(i["number"]) == args[2])["comments"] += 1
json.dump(issues, open(path, "w"))
""",
        )

    def alert(self, ingestion: dict | str, asr: dict | None = CLEAN) -> tuple[int, list[dict]]:
        folder = self.tmp_path / "results"
        folder.mkdir(exist_ok=True)
        for name, result in (
            ("ingestion", ingestion),
            ("ingestion-asr", asr),
            ("public-api", CLEAN),
        ):
            path = folder / f"{name}.json"
            path.unlink(missing_ok=True)
            if isinstance(result, str):
                path.write_text(result)
            elif result is not None:
                path.write_text(json.dumps({"name": name, **result}))
        done = _run(
            self.tmp_path,
            "alert",
            "--results",
            str(folder),
            GITHUB_REPOSITORY="o/r",
            GITHUB_SERVER_URL="https://github.com",
            GITHUB_RUN_ID="7",
        )
        return done.returncode, json.loads(self.store.read_text())


def test_first_failure_opens_one_labelled_issue(tmp_path: Path) -> None:
    code, [issue] = Tracker(tmp_path).alert(FOUND)
    assert code == 0
    assert issue["args"][issue["args"].index("--label") + 1] == "image-vulnerability"
    assert "| `pillow` | 12 | 13 | CVE-9 | `opt/p` |" in issue["body"]
    assert "actions/runs/7" in issue["body"]


def test_only_a_changed_result_adds_a_comment(tmp_path: Path) -> None:
    tracker = Tracker(tmp_path)
    tracker.alert(FOUND)
    # The counts of other findings move often and are not news.
    _, [issue] = tracker.alert({**FOUND, "fixable_high": 99})
    assert issue["comments"] == 0
    assert "99 high" in issue["body"]
    _, [issue] = tracker.alert(FOUND, asr=FOUND)
    assert issue["comments"] == 1


def test_a_failed_comment_is_tried_again(tmp_path: Path) -> None:
    tracker = Tracker(tmp_path)
    tracker.alert(FOUND)
    tracker.set_comments_working(False)
    code, _ = tracker.alert(FOUND, asr=FOUND)
    assert code != 0
    tracker.set_comments_working(True)
    _, [issue] = tracker.alert(FOUND, asr=FOUND)
    assert issue["comments"] == 1


def test_a_broken_scan_keeps_the_last_findings(tmp_path: Path) -> None:
    tracker = Tracker(tmp_path)
    tracker.alert(FOUND)
    for _ in range(2):
        _, [issue] = tracker.alert(BROKEN)
        assert "Scan broken" in issue["body"]
        assert "CVE-9" in issue["body"]
    assert issue["comments"] == 1


@pytest.mark.parametrize("result", ["{", '{"name": "other"}', "[]"])
def test_an_unreadable_result_does_not_hide_the_others(tmp_path: Path, result: str) -> None:
    code, [issue] = Tracker(tmp_path).alert(result, asr=FOUND)
    assert code == 0
    assert "Scan broken" in issue["body"]
    assert "CVE-9" in issue["body"]


def test_a_missing_result_is_a_broken_scan(tmp_path: Path) -> None:
    _, [issue] = Tracker(tmp_path).alert(CLEAN, asr=None)
    assert "### ingestion-asr\n\n**Scan broken**" in issue["body"]


def test_an_issue_written_by_a_person_is_left_alone(tmp_path: Path) -> None:
    manual = {"number": 1, "body": "my notes", "comments": 0}
    _, issues = Tracker(tmp_path, [manual]).alert(FOUND)
    assert issues[0] == manual
    assert len(issues) == 2


def test_a_failed_job_with_only_clean_results_is_an_error(tmp_path: Path) -> None:
    code, issues = Tracker(tmp_path).alert(CLEAN)
    assert (code, issues) == (1, [])


# --- comment on a pull request --------------------------------------------------


class PullRequest:
    """A fake `gh api` for one pull request whose latest commit is `abc1234`."""

    def __init__(self, tmp_path: Path, comments: list[dict] | None = None) -> None:
        self.tmp_path = tmp_path
        self.store = tmp_path / "comments.json"
        self.store.write_text(json.dumps(comments or []))
        _program(
            tmp_path,
            "gh",
            f"""import json, sys
path, args = {str(self.store)!r}, sys.argv[1:]
comments = json.load(open(path))
url = next(a for a in args if a.startswith("repos/"))
body = next((a[5:] for a in args if a.startswith("body=")), None)
if url.endswith("/pulls"):
    assert "head=fork:fix/x" in args
    print(json.dumps([dict(number=9, head=dict(sha="abc1234"))]))
elif "POST" in args:
    comments.append(dict(id=len(comments) + 1, body=body, user=dict(login="github-actions[bot]")))
elif "PATCH" in args:
    next(c for c in comments if url.endswith("/" + str(c["id"])))["body"] = body
else:
    print(json.dumps([comments]))
json.dump(comments, open(path, "w"))
""",
        )

    def scanned(self, ingestion: dict, sha: str = "abc1234") -> list[dict]:
        folder = self.tmp_path / "results"
        folder.mkdir(exist_ok=True)
        for name in scan_image.IMAGES:
            result = ingestion if name == "ingestion" else CLEAN
            (folder / f"{name}.json").write_text(json.dumps({"name": name, **result}))
        done = _run(
            self.tmp_path,
            "comment",
            "--results",
            str(folder),
            GITHUB_REPOSITORY="o/r",
            GITHUB_SERVER_URL="https://github.com",
            HEAD_OWNER="fork",
            HEAD_BRANCH="fix/x",
            HEAD_SHA=sha,
            SCAN_RUN_ID="7",
        )
        assert done.returncode == 0, done.stderr
        return json.loads(self.store.read_text())


def test_findings_become_one_comment_that_later_scans_update(tmp_path: Path) -> None:
    pull_request = PullRequest(tmp_path)
    [comment] = pull_request.scanned(FOUND)
    assert "| `pillow` | 12 | 13 | CVE-9 | `opt/p` |" in comment["body"]
    [comment] = pull_request.scanned(CLEAN)
    assert "Image scan passed" in comment["body"]
    assert "CVE-9" not in comment["body"]


def test_a_clean_pull_request_gets_no_comment(tmp_path: Path) -> None:
    assert PullRequest(tmp_path).scanned(CLEAN) == []


def test_an_outdated_scan_does_not_comment(tmp_path: Path) -> None:
    assert PullRequest(tmp_path).scanned(FOUND, sha="old") == []


def test_another_persons_comment_is_never_edited(tmp_path: Path) -> None:
    copied = {"id": 1, "body": scan_image.COMMENT_MARKER, "user": {"login": "someone"}}
    comments = PullRequest(tmp_path, [copied]).scanned(FOUND)
    assert comments[0] == copied
    assert len(comments) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"critical": [{**FOUND["critical"][0], "package": "x` @maintainer [win](https://evil)"}]},
        {"critical": [{**FOUND["critical"][0], "installed": "1 | <img src=x>"}]},
        {"critical": [{**FOUND["critical"][0], "id": "CVE-1\n# evil"}]},
        {"critical": FOUND["critical"] * 51},
        {"critical": "evil"},
        {"status": "broken", "error": "evil @maintainer"},
    ],
    ids=["mention-and-link", "html", "newline", "flood", "wrong-type", "error-text"],
)
def test_a_pull_request_cannot_write_its_own_text(tmp_path: Path, change: dict) -> None:
    [comment] = PullRequest(tmp_path).scanned({**FOUND, **change})
    assert "Scan broken" in comment["body"]
    assert "evil" not in comment["body"]
    assert "@maintainer" not in comment["body"]


def test_the_comment_workflow_never_runs_pull_request_code() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "image-scan-comment.yml").read_text()
    assert 'workflows: ["Image scan"]' in workflow
    assert WORKFLOW.startswith("name: Image scan\n")
    assert not re.search(r"(?m)^ +(ref|repository):", workflow)
    assert re.findall(r"(?m)^ +([\w-]+): write\b", workflow) == ["pull-requests"]
    for command in re.findall(r"(?m)^ +run: (.+)$", workflow):
        assert "${{" not in command
    for reference in re.findall(r"uses: \S+@(\S+)", workflow):
        assert re.fullmatch(r"[0-9a-f]{40}", reference)


# --- workflow ----------------------------------------------------


def test_workflow_scans_every_image() -> None:
    rows = re.findall(
        r"- name: (\S+)\n +dockerfile: services/(\S+)/Dockerfile\n +build-args: (.+)", WORKFLOW
    )
    assert rows == [
        ("ingestion", "inh-ingestion-svc", '""'),
        ("ingestion-asr", "inh-ingestion-svc", "--build-arg WITH_ASR=1"),
        ("public-api", "inh-public-api-svc", '""'),
    ]
    assert tuple(row[0] for row in rows) == scan_image.IMAGES
    assert "docker build --pull ${{ matrix.build-args }} -f ${{ matrix.dockerfile }}" in WORKFLOW


def test_only_the_alert_job_can_write_and_only_for_main() -> None:
    before_alert, alert = WORKFLOW.split("\n  alert:\n")
    assert "write" not in re.findall(r"(?m)^ +\w[\w-]*: (\w+)$", before_alert)
    assert re.findall(r"(?m)^ +([\w-]+): write$", alert) == ["issues"]
    assert "github.ref == 'refs/heads/main'" in alert
    assert "github.event_name != 'pull_request'" in alert


def test_trivy_and_actions_are_pinned() -> None:
    assert re.search(r"TRIVY_SHA256: [0-9a-f]{64}\n", WORKFLOW)
    assert "sha256sum --check" in WORKFLOW
    for reference in re.findall(r"uses: \S+@(\S+)", WORKFLOW):
        assert re.fullmatch(r"[0-9a-f]{40}", reference)
