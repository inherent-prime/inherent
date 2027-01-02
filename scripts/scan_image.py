#!/usr/bin/env python3
"""Scan a service image with Trivy, and report failed scans.

A failed scan of main becomes an issue, one of a pull request a comment on it.

    scan_image.py scan <image> --name <name> --output <result.json>
    scan_image.py alert --results <dir>
    scan_image.py comment --results <dir>

`scan` fails on critical vulnerabilities that have a fixed version. It also
fails when the scan itself did not work, with a different exit code, so that a
broken scanner never looks like a clean image. Highs and vulnerabilities
without a fix are only counted. Reviewed exceptions are in EXCEPTIONS_FILE.

Guide: docs/maintainers/image-scanning.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

IMAGES = ("ingestion", "ingestion-asr", "public-api")
EXCEPTIONS_FILE = Path(__file__).resolve().parents[1] / ".github" / "image-scan-exceptions.json"
EXCEPTION_FIELDS = {"image", "id", "package", "path", "expires", "reason"}
MAX_EXCEPTION_DAYS = 30
LABEL = "image-vulnerability"
TITLE = "Container image scan failed on main"
GUIDE = "docs/maintainers/image-scanning.md"

STATE = re.compile(r"<!-- image-scan-state (.*) -->")

COMMENT_MARKER = "<!-- image-scan-comment -->"

CLEAN, VULNERABLE, BROKEN = 0, 1, 2


class ScanError(Exception):
    """The scan did not produce a result that can be trusted."""


def load_exceptions(path: Path, today: date) -> list[dict]:
    """Read the reviewed exceptions. A malformed or expired one fails the scan."""
    entries = json.loads(path.read_text())
    for entry in entries:
        if set(entry) != EXCEPTION_FIELDS or not all(
            isinstance(value, str) and value.strip() for value in entry.values()
        ):
            raise ScanError(f"an exception needs exactly {sorted(EXCEPTION_FIELDS)}: {entry}")
        if entry["image"] not in IMAGES:
            raise ScanError(f"an exception names an unknown image: {entry['image']}")
        expires = date.fromisoformat(entry["expires"])
        if expires > today + timedelta(days=MAX_EXCEPTION_DAYS):
            raise ScanError(
                f"the exception for {entry['id']} runs longer than {MAX_EXCEPTION_DAYS} days"
            )
    return [e for e in entries if date.fromisoformat(e["expires"]) >= today]


def run_trivy(image: str) -> dict:
    """Return Trivy's full report. Severity is decided here, not by Trivy flags."""
    command = ["trivy", "image", "--quiet", "--scanners", "vuln", "--format", "json"]
    # Trivy reads trivy.yaml and .trivyignore from the current folder, and both
    # can hide findings. Run it in an empty one.
    with tempfile.TemporaryDirectory() as empty:
        done = subprocess.run(
            [*command, "--list-all-pkgs", image],
            cwd=empty,
            capture_output=True,
            text=True,
            check=False,
        )
    if done.returncode != 0:
        reason = (done.stderr.strip().splitlines() or ["no error message"])[-1]
        raise ScanError(f"Trivy exited with {done.returncode}: {reason}")
    try:
        report = json.loads(done.stdout)
    except json.JSONDecodeError as error:
        raise ScanError(f"Trivy did not return JSON: {error}") from error
    # Every service image has both kinds. If one is missing, Trivy did not look
    # at a large part of the image, and "no findings" would mean nothing.
    results = report.get("Results") if isinstance(report, dict) else None
    found = {t.get("Type") for t in results or [] if t.get("Packages")}
    for kind in ("debian", "python-pkg"):
        if kind not in found:
            raise ScanError(f"Trivy found no {kind} packages in the image")
    return report


def summarize(report: dict, exceptions: list[dict]) -> dict:
    """Pick the fixable criticals and count the rest."""
    critical: dict[tuple, dict] = {}
    excepted: dict[tuple, dict] = {}
    high: set[tuple] = set()
    unfixed: set[tuple] = set()
    allowed = {(e["id"], e["package"], e["path"]): e for e in exceptions}
    for target in report["Results"]:
        for vuln in target.get("Vulnerabilities") or []:
            if vuln["Severity"] not in ("CRITICAL", "HIGH"):
                continue
            # Rust crates have no path of their own, only the lock file's.
            path = vuln.get("PkgPath") or target["Target"]
            key = (vuln["PkgName"], vuln["InstalledVersion"], vuln["VulnerabilityID"], path)
            if not vuln.get("FixedVersion"):
                unfixed.add(key)
                continue
            if vuln["Severity"] == "HIGH":
                high.add(key)
                continue
            finding = {
                "package": vuln["PkgName"],
                "installed": vuln["InstalledVersion"],
                "fixed": vuln["FixedVersion"],
                "id": vuln["VulnerabilityID"],
                "path": path,
            }
            if exception := allowed.get((finding["id"], finding["package"], path)):
                excepted[key] = {**finding, "expires": exception["expires"]}
            else:
                critical[key] = finding
    return {
        "status": "vulnerable" if critical else "clean",
        "critical": [critical[key] for key in sorted(critical)],
        "excepted": [excepted[key] for key in sorted(excepted)],
        "fixable_high": len(high),
        "unfixed": len(unfixed),
    }


def table(findings: list[dict]) -> list[str]:
    return [
        "| Package | Installed | Fixed in | Vulnerability | Path |",
        "|---|---|---|---|---|",
        *(
            f"| `{v['package']}` | {v['installed']} | {v['fixed']} | {v['id']} | `{v['path']}` |"
            for v in findings
        ),
    ]


def describe(result: dict) -> str:
    """One image's result as Markdown, for the job summary and the issue."""
    lines = [f"### {result['name']}", ""]
    if result["status"] == "broken":
        lines.append(f"**Scan broken**, so the image was not checked: {result['error']}")
        if result.get("critical"):
            lines += [
                "",
                "Findings from the last scan that worked:",
                "",
                *table(result["critical"]),
            ]
        return "\n".join(lines) + "\n"
    lines += table(result["critical"]) if result["critical"] else ["No critical to fix."]
    for v in result["excepted"]:
        lines += ["", f"Excepted until {v['expires']}: `{v['package']}` {v['id']}"]
    lines += [
        "",
        f"Not failing the scan: {result['fixable_high']} high with a fix, "
        f"{result['unfixed']} critical or high without one.",
    ]
    return "\n".join(lines) + "\n"


def scan(image: str, name: str, output: Path) -> int:
    try:
        exceptions = load_exceptions(EXCEPTIONS_FILE, date.today())
        exceptions = [e for e in exceptions if e["image"] == name]
        result = {"name": name, **summarize(run_trivy(image), exceptions)}
    except (ScanError, OSError, ValueError, LookupError, TypeError, AttributeError) as error:
        result = {"name": name, "status": "broken", "error": str(error) or repr(error)}
    output.write_text(json.dumps(result, indent=2) + "\n")

    text = describe(result)
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(text)
    return {"clean": CLEAN, "vulnerable": VULNERABLE, "broken": BROKEN}[result["status"]]


# --- the issue for failed scans of main ---------------------------------------


def load_results(folder: Path) -> list[dict]:
    """Read one result per image. A missing or unreadable one is a broken scan."""
    results = []
    for name in IMAGES:
        try:
            result = json.loads((folder / f"{name}.json").read_text())
            if result["name"] != name or result["status"] not in ("clean", "vulnerable", "broken"):
                raise ValueError("unexpected content")
            describe(result)  # raises when a field is missing
        except (OSError, ValueError, LookupError, TypeError) as error:
            reason = f"no usable result from the job ({type(error).__name__})"
            result = {"name": name, "status": "broken", "error": reason}
        results.append(result)
    return results


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def alert(folder: Path) -> int:
    failed = [r for r in load_results(folder) if r["status"] != "clean"]
    if not failed:
        # The workflow calls this only after a failed scan job.
        print("::error::a scan job failed, but every result says clean")
        return 1

    repo = os.environ["GITHUB_REPOSITORY"]
    server = os.environ["GITHUB_SERVER_URL"]
    run_url = f"{server}/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    listed = json.loads(
        gh(
            *("issue", "list", "--repo", repo, "--label", LABEL, "--state", "open"),
            *("--limit", "100", "--json", "number,body"),
        )
    )
    # The hidden state line marks the issue as ours. People may use the label too.
    ours = [(i["number"], m) for i in listed if (m := STATE.search(i["body"]))]
    number, match = min(ours, key=lambda pair: pair[0]) if ours else (None, None)
    before = json.loads(match.group(1)) if match else {}

    # A scan that broke says nothing about earlier findings, so keep showing them.
    for result in failed:
        if result["status"] == "broken":
            result["critical"] = before.get(result["name"], {}).get("critical", [])
    now = {r["name"]: {"status": r["status"], "critical": r["critical"]} for r in failed}
    body = "\n".join(
        [
            f"Latest failed scan: {run_url}",
            "",
            *(describe(r) for r in failed),
            f"What to do: [{GUIDE}]({server}/{repo}/blob/main/{GUIDE}). "
            "Close this issue once a scan of `main` passes.",
            f"<!-- image-scan-state {json.dumps(now)} -->",
        ]
    )

    if number is None:
        gh(
            *("label", "create", LABEL, "--repo", repo, "--force", "--color", "B60205"),
            *("--description", "Container image scan failed (auto-filed)"),
        )
        gh("issue", "create", "--repo", repo, "--title", TITLE, "--label", LABEL, "--body", body)
        print("opened an issue")
        return 0

    # Editing an issue notifies nobody, so comment when there is news, and only
    # then. Comment first: if it fails, the old state stays and the next run
    # tries again.
    if now != before:
        comment = f"The result changed. The description has the details. Run: {run_url}"
        gh("issue", "comment", str(number), "--repo", repo, "--body", comment)
    gh("issue", "edit", str(number), "--repo", repo, "--body", body)
    print(f"updated issue {number}")
    return 0


# --- the comment on a pull request --------------------------------------------

# A pull request can change this script and so write anything into its results.
# These patterns leave no room for Markdown, links or mentions.
SAFE_FIELDS = {
    "package": re.compile(r"[\w.+@/-]{1,100}", re.ASCII),
    "installed": re.compile(r"[\w.+~:-]{1,100}", re.ASCII),
    "fixed": re.compile(r"[\w.+~:, -]{1,200}", re.ASCII),
    "id": re.compile(r"[A-Z]{2,10}-[\w-]{1,40}", re.ASCII),
    "path": re.compile(r"[\w.+@/ -]{1,300}", re.ASCII),
    "expires": re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII),
}
MAX_LISTED = 50


def untrusted(result: dict) -> dict:
    """Rebuild a result from a pull request, keeping only values that look right."""
    name = result["name"]
    if result["status"] == "broken":
        return {"name": name, "status": "broken", "error": "see the run for the reason"}
    try:
        lists = {}
        for kind, extra in (("critical", ()), ("excepted", ("expires",))):
            fields = ("package", "installed", "fixed", "id", "path", *extra)
            lists[kind] = [{f: finding[f] for f in fields} for finding in result[kind]]
            for finding in lists[kind]:
                if not all(SAFE_FIELDS[f].fullmatch(value) for f, value in finding.items()):
                    raise ValueError("unexpected characters")
            if len(lists[kind]) > MAX_LISTED:
                raise ValueError("too many findings")
        counts = {f: int(result[f]) for f in ("fixable_high", "unfixed")}
    except (ValueError, LookupError, TypeError):
        return {"name": name, "status": "broken", "error": "the result could not be read"}
    status = "vulnerable" if lists["critical"] else "clean"
    return {"name": name, "status": status, **lists, **counts}


def comment(folder: Path) -> int:
    repo, sha = os.environ["GITHUB_REPOSITORY"], os.environ["HEAD_SHA"]
    server = os.environ["GITHUB_SERVER_URL"]
    # Ask GitHub which pull request this is. The results could name any other.
    head = f"{os.environ['HEAD_OWNER']}:{os.environ['HEAD_BRANCH']}"
    listed = gh(
        *("api", "--method", "GET", f"repos/{repo}/pulls"),
        *("-f", "state=open", "-f", f"head={head}"),
    )
    numbers = [p["number"] for p in json.loads(listed) if p["head"]["sha"] == sha]
    if not numbers:
        print("no open pull request has this commit as its latest, nothing to do")
        return 0

    results = [untrusted(r) for r in load_results(folder)]
    failed = [r for r in results if r["status"] != "clean"]
    run_url = f"{server}/{repo}/actions/runs/{os.environ['SCAN_RUN_ID']}"
    if failed:
        lines = [
            "## Image scan failed",
            "",
            "These can come from this pull request or already be on `main`. "
            "This is not a required check.",
            "",
            *(describe(r) for r in failed),
            f"What to do: [{GUIDE}]({server}/{repo}/blob/main/{GUIDE}).",
        ]
    else:
        lines = ["## Image scan passed", "", "No critical vulnerability with a fix is left."]
    body = "\n".join([*lines, "", f"Commit {sha[:7]}, [scan run]({run_url}).", COMMENT_MARKER])

    for number in numbers:
        path = f"repos/{repo}/issues/{number}/comments"
        # --slurp returns one list per page.
        pages = json.loads(gh("api", "--paginate", "--slurp", path))
        ours = [
            c["id"]
            for page in pages
            for c in page
            if COMMENT_MARKER in c["body"] and c["user"]["login"] == "github-actions[bot]"
        ]
        if ours:
            edit = f"repos/{repo}/issues/comments/{ours[0]}"
            gh("api", "--method", "PATCH", edit, "-f", f"body={body}")
        elif failed:
            gh("api", "--method", "POST", path, "-f", f"body={body}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    scan_args = commands.add_parser("scan")
    scan_args.add_argument("image")
    scan_args.add_argument("--name", required=True, choices=IMAGES)
    scan_args.add_argument("--output", required=True, type=Path)
    alert_args = commands.add_parser("alert")
    alert_args.add_argument("--results", required=True, type=Path)
    comment_args = commands.add_parser("comment")
    comment_args.add_argument("--results", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "scan":
        return scan(args.image, args.name, args.output)
    return alert(args.results) if args.command == "alert" else comment(args.results)


if __name__ == "__main__":
    sys.exit(main())
