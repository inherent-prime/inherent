#!/usr/bin/env python3
"""The release steps that .github/workflows/release.yml runs.

    changed --before SHA      Did this push change the shared version? Prints
                              `step=candidate` or `step=none` for GITHUB_OUTPUT.
    next                      Which step is due when a person starts the workflow
                              without choosing one? Prints `step=...` as above.
    prepare --bump KIND       Bump the versions, cut the changelog and write the
                              release pull request text. Changes files only.
    candidate                 Wait for the integration run of this commit (start one
                              if there is none), tag the commit vX.Y.Z-rcN and
                              start publish.yml on that tag.
    final                     After a verified candidate: write the draft Release,
                              tag the same commit vX.Y.Z and start publish.yml.
    notes --version X.Y.Z     Print the release notes made from CHANGELOG.md.

Nothing here publishes: publish.yml does, after a person approves it. A tag made
with the workflow token starts no workflow, so each tag is followed by an explicit
start of publish.yml. Standard library only; needs full git history with tags and
`gh`. Every step fails closed and can be run again. See docs/maintainers/releasing.md.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import tempfile
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_release

REPO_ROOT = check_release.REPO_ROOT
CLI_PYPROJECT = "services/inh-cli/pyproject.toml"
CONTRACTS = "services/inh-contracts"
FINAL_RE = re.compile(r"\d+\.\d+\.\d+")
UNRELEASED = "## [Unreleased]\n"
# A change here needs the manual VM check in docs/maintainers/releasing.md.
DEPLOYMENT_PATHS = (
    "docker-compose.release.yml",
    "*Dockerfile",
    "services/inh-cli/src/inh_cli/stack.py",
    "docs/deploy/",
)
# What a release delivers. A change here after the candidate is not in it.
SHIPPED_PATHS = (
    "docker-compose.release.yml",
    "docker/",
    "services/",
    ":(exclude)services/*/tests/*",
)
# publish.yml publishes through these. Without reviewers they do not pause.
ENVIRONMENTS = ("release-publish", "pypi-publish-inh-contracts", "pypi-publish-inherent")
VERIFY_JOB = "verify published images"
INTEGRATION_POLL_SECONDS = 60
# A push lists its run within seconds. After this many polls there is none.
INTEGRATION_START_POLLS = 3
INTEGRATION_POLLS = 150


class ReleaseError(Exception):
    """A reason to stop, worded for the maintainer who reads the run."""


def sh(root: Path, *command: str) -> str:
    ok, out = check_release.run(root, *command)
    if not ok:
        raise ReleaseError(f"`{' '.join(command[:4])} ...` failed: {out}")
    return out.strip()


def gh_json(root: Path, *command: str):
    return json.loads(sh(root, "gh", *command) or "null")


def shared_version(root: Path) -> str:
    return check_release.package_versions(root)[check_release.LOCKSTEP[0]]["version"]


def version_at(root: Path, commit: str, path: str = CLI_PYPROJECT) -> str:
    return tomllib.loads(sh(root, "git", "show", f"{commit}:{path}"))["project"]["version"]


def tags(root: Path) -> set[str]:
    return set(sh(root, "git", "tag", "--list", "v*").split())


def commit_of(root: Path, ref: str) -> str:
    return sh(root, "git", "rev-parse", f"{ref}^{{commit}}")


def previous_release(root: Path, repo: str, version: str) -> str:
    previous, why = check_release.previous_published(root, repo, version)
    if previous is None:
        raise ReleaseError(f"cannot find the release before {version}: {why}")
    return previous


def new_files(root: Path, since: str, until: str, *paths: str, added: bool = False) -> list[str]:
    only = ["--diff-filter=A"] if added else []
    out = sh(root, "git", "diff", "--name-only", "--no-renames", *only, since, until, "--", *paths)
    return out.splitlines()


def new_migrations(root: Path, since: str, until: str) -> list[str]:
    files = new_files(root, since, until, "*/migrations/*.sql", added=True)
    return sorted({Path(line).name for line in files})


# --- changed -----------------------------------------------------------------


def changed(root: Path, before: str) -> str:
    """`candidate` only when this very push moved the version to an untagged one.

    Comparing with the tags alone would tag whatever untagged version `main`
    already carries on the next unrelated push.
    """
    version = shared_version(root)
    if not FINAL_RE.fullmatch(version) or version_at(root, before) == version:
        return "none"
    released = any(t == f"v{version}" or t.startswith(f"v{version}-") for t in tags(root))
    return "none" if released else "candidate"


def next_step(root: Path) -> str:
    """The step that is due: a new version, then its candidate, then its final release.

    A fix merged after the candidate is not in that candidate, so only a person can
    say which of the two to release.
    """
    version = shared_version(root)
    if f"v{version}" in tags(root):
        return "pull-request"
    if newest := newest_rc(root, version):
        rc = f"v{version}-rc{newest}"
        if later := new_files(root, f"refs/tags/{rc}", "HEAD", *SHIPPED_PATHS):
            raise ReleaseError(
                f"main changed after {rc} ({later[0]} and {len(later) - 1} more files). Choose "
                "step `candidate` to release these changes too, or `final` to release "
                f"{rc} without them."
            )
        return "final"
    return "candidate"


# --- prepare -----------------------------------------------------------------


def next_version(current: str, bump: str) -> str:
    if not FINAL_RE.fullmatch(current):
        raise ReleaseError(f"the current version {current} is not X.Y.Z; bump it by hand")
    major, minor, patch = (int(part) for part in current.split("."))
    return {
        "major": f"{major + 1}.0.0",
        "minor": f"{major}.{minor + 1}.0",
        "patch": f"{major}.{minor}.{patch + 1}",
    }[bump]


def set_version(root: Path, package: str, version: str) -> None:
    """Change one package's version in its pyproject.toml and in every uv.lock.

    Edits only the version lines: a newer or older uv would also reformat the
    lock files. check_versions() confirms the result.
    """
    path = root / "services" / package / "pyproject.toml"
    text = path.read_text()
    name = tomllib.loads(text)["project"]["name"]
    text, count = re.subn(
        r'(?ms)(^\[project\]\n(?:(?!^\[).)*?^version = ")[^"]+(")',
        rf"\g<1>{version}\g<2>",
        text,
        count=1,
    )
    if count != 1:
        raise ReleaseError(f"no [project] version in {path}")
    path.write_text(text)
    entry = re.compile(rf'(\[\[package\]\]\nname = "{re.escape(name)}"\nversion = ")[^"]+(")')
    for lock in sorted((root / "services").glob("*/uv.lock")):
        lock.write_text(entry.sub(rf"\g<1>{version}\g<2>", lock.read_text()))


def section(changelog: str, version: str) -> str:
    """The body of one version's CHANGELOG section, or of [Unreleased]."""
    match = re.search(
        rf"(?ms)^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)",
        changelog.replace("\r\n", "\n"),
    )
    if not match:
        raise ReleaseError(f"CHANGELOG.md has no [{version}] section")
    return match.group(1).strip()


def cut_changelog(text: str, version: str, day: str, packages: str, migrations: list[str]) -> str:
    """Turn [Unreleased] into [version], with an Upgrade entry for new migrations."""
    body = section(text, "Unreleased")
    if not body:
        raise ReleaseError(
            "CHANGELOG.md has nothing under [Unreleased]; there is nothing to release"
        )
    listed = check_release.migrations_in_upgrade(body)
    missing = [name for name in migrations if int(name.split("_")[0]) not in listed]
    if missing:
        names = ", ".join(f"`{name}`" for name in missing)
        bullet = (
            f"- Run these new migrations before you start the new images: {names}. "
            "Compose applies them through `postgres-init`.\n"
        )
        if re.search(r"(?m)^### Upgrade$", body):
            body = re.sub(r"(?m)^### Upgrade\n\n?", lambda m: m.group(0) + bullet, body, count=1)
        else:
            body = f"### Upgrade\n\n{bullet}\n{body}"
    start = text.index(UNRELEASED)
    following = re.search(r"(?m)^## \[", text[start + len(UNRELEASED) :])
    rest = text[start + len(UNRELEASED) + following.start() :] if following else ""
    head = f"{UNRELEASED}\n## [{version}] — {day}\n\n{packages}\n\n{body}\n"
    return text[:start] + head + (f"\n{rest}" if rest else "")


def prepare(root: Path, repo: str, bump: str, contracts: str, day: str) -> tuple[str, str]:
    """Edit the checkout for the next release; return (version, pull request text)."""
    current = shared_version(root)
    if f"v{current}" not in tags(root):
        raise ReleaseError(
            f"{current} is on main but has no tag v{current} yet. Finish that release first "
            "(run this workflow with step `candidate`)."
        )
    version = next_version(current, bump)
    since = f"v{previous_release(root, repo, version)}"

    old_contracts = version_at(root, "HEAD", f"{CONTRACTS}/pyproject.toml")
    if contracts:
        if not FINAL_RE.fullmatch(contracts):
            raise ReleaseError(f"contracts version {contracts!r} is not X.Y.Z")
        set_version(root, "inh-contracts", contracts)
    elif new_files(root, since, "HEAD", f"{CONTRACTS}/src") and old_contracts == version_at(
        root, since, f"{CONTRACTS}/pyproject.toml"
    ):
        raise ReleaseError(
            f"inh-contracts changed since {since} but is still {old_contracts}. "
            "Run again and give its new version."
        )
    contracts = contracts or old_contracts

    for package in check_release.LOCKSTEP:
        set_version(root, package, version)
    packages = (
        "Package versions: `inh-ingestion-svc`, `inh-public-api-svc` and `inh-cli` "
        f"{version}, `inh-contracts` {contracts}."
    )
    migrations = new_migrations(root, since, "HEAD")
    path = root / "CHANGELOG.md"
    path.write_text(cut_changelog(path.read_text(), version, day, packages, migrations))
    if problems := check_release.check_versions(root, f"v{version}"):
        raise ReleaseError("; ".join(problems))

    deployment = new_files(root, since, "HEAD", *DEPLOYMENT_PATHS)
    vm = (
        "Runs by itself on the candidate, because deployment files changed. The final release needs it to pass."
        if deployment
        else "Not needed: no deployment file changed."
    )
    migration_names = ", ".join(f"`{name}`" for name in migrations) or "none"
    # Markdown keeps the line breaks of a pull request text, so paragraphs stay on one line.
    # ruff: noqa: E501
    text = f"""## Summary

Before: `main` holds everything merged since {since}, but the packages still say {current} and the changelog lists the changes as unreleased.

After: the services and the CLI are {version}, and the changelog has a dated {version} section.

**Merging this pull request starts the release.** When the integration run on `main` is green, the Release workflow tags `v{version}-rc1` and builds it. Nothing is published before a reviewer approves it in the Actions tab.

How: the Release workflow wrote this. It changed only version lines, `uv.lock` version entries and the changelog heading. New migrations: {migration_names}.

## Validation

- [ ] The changelog section reads correctly and its Upgrade entries are complete
- [ ] The bump is right for the changes (`minor` for a new or breaking change before 1.0)
- [ ] Required CI checks are passing. If they have not started, press **Approve workflows to run** on this page

## Notes

Server check: {vm}
"""
    return version, text


# --- notes -------------------------------------------------------------------

REFS_RE = re.compile(r"\s*\((#\d+(?:,\s*#\d+)*)\)")


def _condense(entry: str) -> tuple[str, list[str]]:
    """One changelog entry -> (its one-line bullet, its Upgrade instructions)."""
    entry = " ".join(entry.split())
    refs = REFS_RE.findall(entry)
    suffix = f" ({refs[-1]})" if refs else ""
    plain = REFS_RE.sub("", entry)
    lead = re.match(r"\*\*(.+?)\*\*", plain)
    text = lead.group(1) if lead else re.split(r"(?<=[^.]\.)\s+(?=[A-Z`*])", plain, maxsplit=1)[0]
    text = text.strip().rstrip(".:")
    # An instruction such as "optional, see the guide" means nothing without its subject.
    upgrades = [
        f"{text}: {part.strip().rstrip('.')}{suffix}"
        for part in plain.split("**Upgrade:**")[1:]
        if part.strip()
    ]
    return f"{text}{suffix}", upgrades


def release_notes(changelog: str, version: str, repo: str, vm_check: str = "", rc: str = "") -> str:
    """The changelog section as one-line bullets, Upgrade last and in full."""
    body = section(changelog, version)
    packages = re.search(r"(?m)^Package versions: (.+)$", body)
    groups: list[tuple[str, list[str]]] = []
    upgrade: list[str] = []
    for heading, content in re.findall(r"(?ms)^### ([^\n]+)\n(.*?)(?=^### |\Z)", body):
        entries = [e for e in re.split(r"(?m)^- ", content) if e.strip()]
        if heading.strip() == "Upgrade":
            upgrade += [" ".join(e.split()) for e in entries]
            continue
        bullets = []
        for entry in entries:
            bullet, instructions = _condense(entry)
            bullets.append(bullet)
            upgrade += instructions
        groups.append((heading.strip(), bullets))
    if not groups and not upgrade:
        raise ReleaseError(f"the [{version}] section of CHANGELOG.md has no entries")
    if vm_check:
        upgrade.append(f"Server check on {rc}: {' '.join(vm_check.split())}")
    groups.append(("Upgrade", upgrade or ["No action needed"]))
    parts = [f"Packages: {packages.group(1).rstrip('.')}"] if packages else []
    parts += [f"### {name}\n" + "\n".join(f"- {b}" for b in bullets) for name, bullets in groups]
    parts.append(f"Full details: [CHANGELOG.md](https://github.com/{repo}/blob/main/CHANGELOG.md)")
    return "\n\n".join(parts) + "\n"


# --- candidate and final -----------------------------------------------------


def start_integration(root: Path, repo: str, commit: str) -> None:
    """Start integration.yml on main, which must still be at `commit`.

    A workflow can be started on a branch, not on a commit.
    """
    head = gh_json(root, "api", f"repos/{repo}/commits/main")["sha"]
    if head != commit:
        raise ReleaseError(
            f"no integration run exists for {commit[:7]}, and main has moved to {head[:7]}. "
            "Run step `candidate` again to release the newest commit."
        )
    sh(root, "gh", "workflow", "run", "integration.yml", "--repo", repo, "--ref", "main")
    print(f"started integration.yml on {commit[:7]}", flush=True)


def wait_for_integration(root: Path, repo: str, commit: str) -> None:
    """Return once integration.yml passed on `commit`; raise if it did not.

    Starts the run when there is none: integration.yml skips a push that changes
    only the retrieval scores. A run that failed is not started again.
    """
    started_at: int | None = None
    url = f"repos/{repo}/actions/workflows/integration.yml/runs?head_sha={commit}&branch=main"
    for poll in range(INTEGRATION_POLLS):
        runs = gh_json(root, "api", url)["workflow_runs"]
        if any(r["conclusion"] == "success" for r in runs):
            return
        waiting = [r for r in runs if r["status"] != "completed"]
        if runs and not waiting:
            raise ReleaseError(
                f"the integration run on {commit[:7]} ended as {runs[0]['conclusion']}: "
                f"{runs[0]['html_url']}. Fix it or re-run it, then run step `candidate`."
            )
        if not runs and started_at is None and poll >= INTEGRATION_START_POLLS:
            start_integration(root, repo, commit)
            started_at = poll
        elif not runs and started_at is not None and poll - started_at > INTEGRATION_START_POLLS:
            raise ReleaseError(
                f"the integration run started for {commit[:7]} did not appear. main may have "
                "moved: run step `candidate` again."
            )
        print(f"waiting for the integration run on {commit[:7]}", flush=True)
        time.sleep(INTEGRATION_POLL_SECONDS)
    raise ReleaseError(f"the integration run on {commit[:7]} did not finish in time")


def tag_commit(root: Path, repo: str, tag: str, commit: str) -> None:
    """Create the tag, or accept an existing one on the same commit."""
    if tag in tags(root):
        if commit_of(root, f"refs/tags/{tag}") != commit:
            raise ReleaseError(f"{tag} already exists on another commit")
        return
    sh(
        root, "gh", "api", f"repos/{repo}/git/refs",
        "-f", f"ref=refs/tags/{tag}", "-f", f"sha={commit}",
    )  # fmt: skip


def publish_runs(root: Path, repo: str, tag: str) -> list[dict]:
    url = f"repos/{repo}/actions/workflows/publish.yml/runs?branch={tag}"
    return gh_json(root, "api", url)["workflow_runs"]


def require_approvals(root: Path, repo: str) -> None:
    """Refuse to go on when publish.yml would publish without asking anyone.

    GitHub creates a missing Environment on first use, with no reviewers. A
    release that starts by itself would then also publish by itself.
    """
    for name in ENVIRONMENTS:
        rules = gh_json(root, "api", f"repos/{repo}/environments/{name}").get("protection_rules")
        if not any(r["type"] == "required_reviewers" and r.get("reviewers") for r in rules or []):
            raise ReleaseError(
                f"the Environment `{name}` has no required reviewers, so publishing would not "
                f"wait for approval. Add them in Settings > Environments > {name}."
            )


def start_publish(root: Path, repo: str, tag: str) -> None:
    if publish_runs(root, repo, tag):
        print(f"publish.yml already ran for {tag}; re-run it from the Actions tab if it failed")
        return
    sh(root, "gh", "workflow", "run", "publish.yml", "--repo", repo, "--ref", tag)
    print(f"started publish.yml on {tag}")


def newest_rc(root: Path, version: str) -> int:
    """The highest N of vX.Y.Z-rcN, or 0."""
    pattern = re.compile(rf"v{re.escape(version)}-rc(\d+)")
    return max((int(m.group(1)) for t in tags(root) if (m := pattern.fullmatch(t))), default=0)


def candidate(root: Path, repo: str) -> str:
    version = shared_version(root)
    existing = tags(root)
    if f"v{version}" in existing:
        raise ReleaseError(f"v{version} is already tagged. Open a release pull request first.")
    commit = commit_of(root, "HEAD")
    newest = newest_rc(root, version)
    tag = f"v{version}-rc{newest}"
    # The same commit again means "carry on", not a second candidate.
    if not newest or commit_of(root, f"refs/tags/{tag}") != commit:
        tag = f"v{version}-rc{newest + 1}"
    if problems := check_release.check_versions(root, tag):
        raise ReleaseError("; ".join(problems))
    require_approvals(root, repo)
    wait_for_integration(root, repo, commit)
    tag_commit(root, repo, tag, commit)
    start_publish(root, repo, tag)
    return tag


def require_verified(root: Path, repo: str, tag: str) -> None:
    """The candidate's images must have passed `verify-published`."""
    for run in publish_runs(root, repo, tag):
        jobs = gh_json(root, "api", f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")
        if any(j["name"] == VERIFY_JOB and j["conclusion"] == "success" for j in jobs["jobs"]):
            return
    raise ReleaseError(f"the images of {tag} have not passed `{VERIFY_JOB}`")


def releases(root: Path, repo: str) -> list[dict]:
    return gh_json(
        root, "release", "list", "--repo", repo, "--limit", "200", "--json", "tagName,isDraft"
    )


def ensure_draft(root: Path, repo: str, tag: str, notes: str) -> None:
    """Create the draft Release. Keep one that exists: a person may have edited it."""
    for row in releases(root, repo):
        if row["tagName"] == tag:
            print(f"::notice::keeping the draft that exists for {tag}; its notes are not changed")
            return
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8") as handle:
        handle.write(notes)
        handle.flush()
        sh(
            root, "gh", "release", "create", tag, "--repo", repo, "--draft",
            "--title", tag, "--notes-file", handle.name,
        )  # fmt: skip


def is_published(root: Path, repo: str, tag: str) -> bool:
    return any(r["tagName"] == tag and not r["isDraft"] for r in releases(root, repo))


def needs_server_check(root: Path, repo: str, version: str, rc: str) -> bool:
    since = f"v{previous_release(root, repo, version)}"
    return bool(new_files(root, since, f"refs/tags/{rc}", *DEPLOYMENT_PATHS))


def server_check_tag(root: Path, repo: str, version: str) -> str:
    """The candidate that server-check.yml must check before `final`, or nothing.

    `final` decides again by itself, so a wrong answer here cannot skip the check.
    """
    newest = newest_rc(root, version)
    rc = f"v{version}-rc{newest}"
    if not newest or is_published(root, repo, f"v{version}"):
        return ""
    require_verified(root, repo, rc)  # no images to check before that
    return rc if needs_server_check(root, repo, version, rc) else ""


def final(root: Path, repo: str, version: str, vm_check: str = "") -> str | None:
    """Release the newest candidate. Returns None when the server check has not passed."""
    tag = f"v{version}"
    if is_published(root, repo, tag):
        print(f"::notice::{tag} is already published")
        return tag
    newest = newest_rc(root, version)
    if not newest:
        raise ReleaseError(f"{version} has no candidate yet. Run step `candidate` first.")
    rc = f"{tag}-rc{newest}"
    commit = commit_of(root, f"refs/tags/{rc}")
    require_approvals(root, repo)
    require_verified(root, repo, rc)

    if needs_server_check(root, repo, version, rc) and not vm_check.strip():
        return None

    since = f"v{previous_release(root, repo, version)}"
    changelog = sh(root, "git", "show", f"{commit}:CHANGELOG.md")
    notes = release_notes(changelog, version, repo, vm_check, rc)
    listed = check_release.migrations_in_upgrade(notes)
    missing = [m for m in new_migrations(root, since, commit) if int(m.split("_")[0]) not in listed]
    if missing:
        raise ReleaseError(f"the Upgrade notes do not name these migrations: {', '.join(missing)}")
    # The tag comes after the draft: a failure before it leaves nothing public.
    ensure_draft(root, repo, tag, notes)
    tag_commit(root, repo, tag, commit)
    start_publish(root, repo, tag)
    return tag


def tell(root: Path, repo: str, version: str, text: str) -> None:
    """Comment on the pull request that set this version, so its followers get it."""
    line = f'-Sversion = "{version}"'
    log = sh(root, "git", "log", "-1", "--format=%H", line, "--", CLI_PYPROJECT)
    pulls = gh_json(root, "api", f"repos/{repo}/commits/{log}/pulls") if log else []
    if not pulls:
        print("::warning::no release pull request found to comment on")
        return
    number = pulls[0]["number"]
    sh(root, "gh", "api", f"repos/{repo}/issues/{number}/comments", "-f", f"body={text}")


# --- command line ------------------------------------------------------------


def output(**values: str) -> None:
    lines = "".join(f"{key}={value}\n" for key, value in values.items())
    print(lines, end="")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("changed").add_argument("--before", required=True)
    commands.add_parser("next")
    prepare_args = commands.add_parser("prepare")
    prepare_args.add_argument("--bump", choices=("major", "minor", "patch"), required=True)
    prepare_args.add_argument("--contracts", default="")
    prepare_args.add_argument("--body-file", type=Path, required=True)
    commands.add_parser("candidate")
    check_args = commands.add_parser("server-check-tag")
    check_args.add_argument("--candidate", default="", help="the tag that was just verified")
    final_args = commands.add_parser("final")
    final_args.add_argument("--vm-check", default="")
    final_args.add_argument("--candidate", default="", help="the tag that was just verified")
    notes_args = commands.add_parser("notes")
    notes_args.add_argument("--version", required=True)
    args = parser.parse_args(argv)

    repo = os.environ.get("GITHUB_REPOSITORY", "inherent-prime/inherent")
    actions = f"https://github.com/{repo}/actions"
    version = ""
    try:
        if args.command == "changed":
            output(step=changed(REPO_ROOT, args.before))
        elif args.command == "next":
            output(step=next_step(REPO_ROOT))
        elif args.command == "prepare":
            day = datetime.datetime.now(datetime.UTC).date().isoformat()
            version, body = prepare(REPO_ROOT, repo, args.bump, args.contracts.strip(), day)
            args.body_file.write_text(body, encoding="utf-8")
            output(version=version)
        elif args.command == "candidate":
            output(tag=candidate(REPO_ROOT, repo))
        elif args.command == "notes":
            text = (REPO_ROOT / "CHANGELOG.md").read_text()
            print(release_notes(text, args.version, repo), end="")
        else:
            match = check_release.TAG_RE.fullmatch(args.candidate)
            if args.candidate and not match:
                raise ReleaseError(f"{args.candidate!r} is not a candidate tag")
            version = match.group(1) if match else shared_version(REPO_ROOT)
            if args.command == "server-check-tag":
                output(check=server_check_tag(REPO_ROOT, repo, version))
                return 0
            tag = final(REPO_ROOT, repo, version, args.vm_check)
            output(tag=tag or "")
            if tag is None:
                tell(
                    REPO_ROOT,
                    repo,
                    version,
                    "The final release did not start: the server check of the candidate did not "
                    f"pass ({actions}/runs/{os.environ.get('GITHUB_RUN_ID', '')}). Fix the cause "
                    "on `main` and run step `candidate`, or run the Release workflow again if "
                    "the check failed for another reason (docs/maintainers/releasing.md).",
                )
                print("::error::the server check of the candidate did not pass")
                return 1
    except ReleaseError as exc:
        print(f"::error::{exc}")
        if args.command == "final" and args.candidate and version:
            # publish.yml started this run, so GitHub mails nobody about it.
            tell(REPO_ROOT, repo, version, f"The final release did not start: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
