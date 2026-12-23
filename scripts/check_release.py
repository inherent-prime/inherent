#!/usr/bin/env python3
"""Release consistency checks (#410, #375).

    versions [--tag vX.Y.Z]   Before publishing: the shared service/CLI version,
                              the uv.lock files, the newest CHANGELOG release and
                              the tag must all agree. Offline, read-only.

Used by .github/workflows/publish.yml, tests/test_package_versions.py and
maintainers (docs/maintainers/releasing.md). Standard library only, so it runs
with a bare python3 (3.11+). Every check fails closed: exit 1 with one line per
problem.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# These share one version; inh-contracts is versioned on its own (#385).
LOCKSTEP = ("inh-ingestion-svc", "inh-public-api-svc", "inh-cli")
PACKAGES = (*LOCKSTEP, "inh-contracts")

TAG_RE = re.compile(r"v(\d+\.\d+\.\d+)(?:-(rc\d+))?")
VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)(?:rc\d+)?")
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    versions = commands.add_parser("versions", help="package versions vs tag, locks, changelog")
    versions.add_argument("--tag")
    args = parser.parse_args(argv)

    problems = check_versions(REPO_ROOT, args.tag)
    for problem in problems:
        print(f"ERROR: {problem}", file=sys.stderr)
    if not problems:
        print(f"check_release {args.command}: OK")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
