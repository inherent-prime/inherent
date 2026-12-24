#!/usr/bin/env python3
"""Release consistency checks (#410, #375).

    versions [--tag vX.Y.Z]   Before publishing: the shared service/CLI version,
                              the uv.lock files, the newest CHANGELOG release and
                              the tag must all agree. Offline, read-only.
    running                   Against a booted stack: both services report the
                              package version of this checkout.
    published [--tag vX.Y.Z]  After publishing: tag, CHANGELOG section, GitHub
                              Release, both images (built from the tagged commit)
                              and the Upgrade list of new migrations exist and
                              agree. Without --tag, checks
                              the newest CHANGELOG release. Needs full git
                              history with tags, `gh` and `docker buildx`. Read-only.

Used by .github/workflows/publish.yml and release-consistency.yml, by
tests/test_package_versions.py and tests/test_release_consistency.py, and by
maintainers (docs/maintainers/releasing.md). Standard library only, so it runs
with a bare python3 (3.11+). Every check fails closed: exit 1 with one line per
problem.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# These share one version; inh-contracts is versioned on its own (#385).
LOCKSTEP = ("inh-ingestion-svc", "inh-public-api-svc", "inh-cli")
PACKAGES = (*LOCKSTEP, "inh-contracts")

TAG_RE = re.compile(r"v(\d+\.\d+\.\d+)(?:-(rc\d+))?")
VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)(?:rc\d+)?")
IMAGES = ("ingestion-svc", "public-api-svc")
# Published ports in docker-compose.release.yml.
VERSION_URLS = ("http://localhost:18000/health/ready", "http://localhost:18002/health")

HEADING_RE = re.compile(r"^## \[(\d+\.\d+\.\d+)\]", re.MULTILINE)


def package_versions(root: Path) -> dict[str, dict[str, str]]:
    """services/<dir> -> its [project] table (name and version)."""
    return {
        pkg: tomllib.loads((root / "services" / pkg / "pyproject.toml").read_text())["project"]
        for pkg in PACKAGES
    }


def check_versions(root: Path, tag: str | None = None) -> list[str]:
    """Return every version mismatch that would make a release misreport itself."""
    problems: list[str] = []
    projects = package_versions(root)

    shared = {pkg: projects[pkg]["version"] for pkg in LOCKSTEP}
    if len(set(shared.values())) != 1:
        return [f"service/CLI versions differ: {shared}. Bump all three and re-lock."]
    version = shared[LOCKSTEP[0]]
    match = VERSION_RE.fullmatch(version)
    if not match:
        return [f"package version {version!r} is not X.Y.Z or X.Y.ZrcN"]
    base = match.group(1)

    # The images install from uv.lock, so a stale lock ships a stale version.
    current = {p["name"]: p["version"] for p in projects.values()}
    for pkg in PACKAGES:
        lock = tomllib.loads((root / "services" / pkg / "uv.lock").read_text())
        if projects[pkg]["name"] not in {entry["name"] for entry in lock["package"]}:
            problems.append(f"services/{pkg}/uv.lock has no {projects[pkg]['name']} entry")
        for entry in lock["package"]:
            want = current.get(entry["name"])
            if want and entry.get("version") != want:
                problems.append(
                    f"services/{pkg}/uv.lock has {entry['name']} {entry.get('version')}, "
                    f"pyproject.toml has {want}. Run: uv lock --project services/{pkg}"
                )

    # This is what catches a release cut without a bump (0.9.0 shipped that way).
    headings = HEADING_RE.findall((root / "CHANGELOG.md").read_text())
    newest = headings[0] if headings else None
    if newest != base:
        problems.append(
            f"newest CHANGELOG release is {newest}, service/CLI version is {version}. "
            "Cut the changelog and bump the versions in the same change."
        )

    if tag is not None:
        tag_match = TAG_RE.fullmatch(tag)
        if not tag_match:
            problems.append(f"tag {tag!r} is not vX.Y.Z or vX.Y.Z-rcN")
        else:
            tag_base, rc = tag_match.groups()
            # A candidate may carry the final version: rc and final are usually
            # the same commit. A final tag must match exactly.
            allowed = {tag_base, f"{tag_base}{rc}"} if rc else {tag_base}
            if version not in allowed:
                problems.append(f"tag {tag} does not match service/CLI version {version}")
    return problems


def check_running(root: Path, urls: tuple[str, ...] = VERSION_URLS) -> list[str]:
    """Return a problem for each service that does not report this checkout's version."""
    want = package_versions(root)[LOCKSTEP[0]]["version"]
    problems = []
    for url in urls:
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                got = json.load(response).get("version")
        except (OSError, ValueError) as exc:
            problems.append(f"{url}: no version ({exc})")
            continue
        if got != want:
            problems.append(f"{url} reports version {got}, expected {want}")
    return problems


def run(root: Path, *command: str) -> tuple[bool, str]:
    """Run a command; return (succeeded, stdout or the error text)."""
    try:
        done = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return done.returncode == 0, done.stdout if done.returncode == 0 else done.stderr.strip()


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def migrations_in_upgrade(body: str) -> set[int]:
    """Migration numbers named in the Upgrade section, e.g. `018`, 022-025.

    Three-digit numbers after "#" are issue references, not migrations.
    """
    section = re.search(
        r"(?ms)^#{2,3} [^\n]*\bUpgrade\b[^\n]*\n(.*?)(?=^#{1,3} |\Z)", body.replace("\r\n", "\n")
    )
    if not section:
        return set()
    number = r"(?<![\d#])(\d{3})(?!\d)"
    found = {int(n) for n in re.findall(number, section.group(1))}
    for first, last in re.findall(number + r"`?\s*(?:-|–|—|to)\s*`?" + number, section.group(1)):
        found.update(range(int(first), int(last) + 1))
    return found


def previous_published(root: Path, repo: str, version: str) -> tuple[str | None, str]:
    """The newest final version below `version` with a published Release, or why not.

    Not simply the previous tag: a tag whose release failed never reached users,
    so its migrations are still new to them in the next release.
    """
    fields = "tagName,isDraft,isPrerelease"
    ok, out = run(root, "gh", "release", "list", "--repo", repo, "--limit", "200", "--json", fields)
    if not ok:
        return None, out
    published = [
        m.group(1)
        for r in json.loads(out)
        if not (r["isDraft"] or r["isPrerelease"])
        and (m := TAG_RE.fullmatch(r["tagName"]))
        and not m.group(2)
        and _version_key(m.group(1)) < _version_key(version)
    ]
    if not published:
        return None, "no earlier published release"
    return max(published, key=_version_key), ""


def check_image(root: Path, ref: str, commit: str) -> str | None:
    """Return a problem unless every platform of `ref` was built from `commit`."""
    ok, out = run(
        root, "docker", "buildx", "imagetools", "inspect", ref, "--format", "{{json .Image}}"
    )
    if not ok:
        return f"image {ref} does not resolve: {out}"
    image = json.loads(out)
    # One config per platform; a single-platform image is the bare config.
    platforms = {"image": image} if "config" in image else image
    label = "org.opencontainers.image.revision"
    built = {
        name: ((config.get("config") or {}).get("Labels") or {}).get(label)
        for name, config in platforms.items()
    }
    if not built or (commit and set(built.values()) != {commit}):
        return f"image {ref} was built from {built}, the tag is at {commit}"
    return None


def check_published(root: Path, tag: str | None, repo: str, allow_draft: bool = False) -> list[str]:
    """Return everything that keeps `tag` from being a complete, consistent release."""
    problems: list[str] = []
    ok, out = run(root, "git", "tag", "--list", "v*")
    finals = sorted(
        (m.group(1) for m in map(TAG_RE.fullmatch, out.split()) if ok and m and not m.group(2)),
        key=_version_key,
    )

    if tag is None:
        headings = HEADING_RE.findall((root / "CHANGELOG.md").read_text())
        if not headings:
            return ["CHANGELOG.md has no released version"]
        tag = f"v{headings[0]}"
        if finals and _version_key(finals[-1]) > _version_key(headings[0]):
            problems.append(f"tag v{finals[-1]} is newer than the newest CHANGELOG release {tag}")
    match = TAG_RE.fullmatch(tag)
    if not match or match.group(2):
        return [f"{tag!r} is not a final release tag (vX.Y.Z)"]
    version = match.group(1)
    print(f"checking release {tag} in {repo}")

    new_migrations: list[str] = []
    commit = ""  # stays empty only when the tag is missing, already a problem
    if version not in finals:
        problems.append(f"tag {tag} does not exist, but the release claims it")
    else:
        ok, changelog = run(root, "git", "show", f"refs/tags/{tag}:CHANGELOG.md")
        if not ok or version not in HEADING_RE.findall(changelog):
            problems.append(f"CHANGELOG.md at {tag} has no [{version}] section")
        ok, out = run(root, "git", "rev-parse", f"refs/tags/{tag}^{{commit}}")
        if ok:
            commit = out.strip()
        else:
            problems.append(f"cannot resolve the commit of {tag}: {out}")
        previous, diff = previous_published(root, repo, version)
        ok = previous is not None
        if ok:
            ok, diff = run(
                root, "git", "diff", "--name-only", "--no-renames", "--diff-filter=A",
                f"refs/tags/v{previous}", f"refs/tags/{tag}", "--", "*/migrations/*.sql",
            )  # fmt: skip
        if ok:
            new_migrations = [Path(line).name for line in diff.splitlines()]
        else:
            problems.append(f"cannot list migrations new in {tag}: {diff}")

    ok, out = run(
        root, "gh", "release", "view", tag, "--repo", repo, "--json", "isDraft,isPrerelease,body"
    )
    if not ok:
        problems.append(f"no GitHub Release for {tag}: {out}")
    else:
        release = json.loads(out)
        if release["isDraft"] and not allow_draft:
            problems.append(f"the GitHub Release for {tag} is still a draft")
        if release["isPrerelease"]:
            problems.append(f"the GitHub Release for {tag} is marked as a prerelease")
        listed = migrations_in_upgrade(release["body"] or "")
        missing = [name for name in new_migrations if int(name.split("_")[0]) not in listed]
        if missing:
            problems.append(
                f"the Upgrade section of the {tag} release does not list new migrations: "
                + ", ".join(missing)
            )

    for image in IMAGES:
        ref = f"ghcr.io/{repo.split('/')[0].lower()}/{image}:{version}"
        if problem := check_image(root, ref, commit):
            problems.append(problem)
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    versions = commands.add_parser("versions", help="package versions vs tag, locks, changelog")
    versions.add_argument("--tag")
    commands.add_parser("running", help="version reported by a booted stack")
    published = commands.add_parser("published", help="tag, changelog, release, images, migrations")
    published.add_argument("--tag")
    published.add_argument("--allow-draft", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "versions":
        problems = check_versions(REPO_ROOT, args.tag)
    elif args.command == "running":
        problems = check_running(REPO_ROOT)
    else:
        repo = os.environ.get("GITHUB_REPOSITORY", "inherent-prime/inherent")
        problems = check_published(REPO_ROOT, args.tag, repo, args.allow_draft)
    for problem in problems:
        print(f"ERROR: {problem}", file=sys.stderr)
    if not problems:
        print(f"check_release {args.command}: OK")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
