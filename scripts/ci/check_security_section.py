#!/usr/bin/env python3
"""Check that a PR description answers the security checklist (#475).

Usage: check_security_section.py <changed-files.txt>

Reads the PR description from the event file GitHub writes for each run
(``GITHUB_EVENT_PATH``). The description is untrusted text: it is only ever
matched against patterns here, never passed to a shell.

CI can prove that the questions were answered, not that the answers are right.
See docs/threat-models/pr-checklist.md for the rules. Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

MODEL = Path(__file__).resolve().parents[2] / "docs/threat-models/application.md"
CHECKLIST = "docs/threat-models/pr-checklist.md"

# Changes that cannot alter what runs. The two corpus files are written by the
# eval-baseline-ratchet job, whose PR has no author to fill in a section.
EXEMPT = re.compile(
    r"^docs/|\.md$|^services/inh-public-api-svc/tests/evals/corpus/"
    r"(retrieval_baseline\.json|retrieval_history\.jsonl)$"
)

# The least a change to these files must address. This is a floor, kept short on
# purpose: the author still picks every other threat that applies.
REQUIRED: list[tuple[str, str]] = [
    # The code that decides who may see what, and the tests that prove it.
    ("T1", r"^services/inh-public-api-svc/src/(api|mcp_server)/"),
    ("T1", r"^services/inh-public-api-svc/src/services/(auth|database|search)\.py$"),
    ("T1", r"^services/inh-ingestion-svc/src/api/"),
    ("T1", r"^services/inh-public-api-svc/tests/security/"),
    ("T2", r"/src/services/auth\.py$|/src/api/auth\.py$"),
    ("T3", r"/redact[^/]*\.py$"),
    ("T4", r"purge[^/]*\.py$"),
    ("T5", r"/activities/(extract|fetch|notebook)\.py$"),
    ("T5", r"/src/services/(storage|document_intake)\.py$"),
    ("T7", r"/(rate_limiter|rate_limiting|quotas)\.py$"),
    ("T8", r"^\.github/|^scripts/ci/|(^|/)(uv\.lock|pyproject\.toml)$|Dockerfile[^/]*$"),
    ("T9", r"(^|/)docker-compose[^/]*\.ya?ml$"),
]

PLACEHOLDER = re.compile(r"^\W*(todo|tbd|n/?a|evidence|reason|\.*)\W*$", re.IGNORECASE)


def known_threats() -> set[str]:
    """The threat ids that the threat model defines."""
    return set(re.findall(r"^### (T\d+) ", MODEL.read_text(encoding="utf-8"), re.MULTILINE))


def required_threats(changed: list[str]) -> dict[str, str]:
    """Map each threat the changed files touch to the first file that touches it."""
    found: dict[str, str] = {}
    for path in changed:
        for threat, pattern in REQUIRED:
            if re.search(pattern, path):
                found.setdefault(threat, path)
    return found


def security_section(body: str) -> str | None:
    """Text under ``## Security``, without HTML comments; None if there is none."""
    visible = re.sub(r"<!--.*?(-->|\Z)", "", body.replace("\r\n", "\n"), flags=re.DOTALL)
    match = re.search(r"^## Security[ \t]*\n(.*?)(?=^## |\Z)", visible, re.MULTILINE | re.DOTALL)
    return match.group(1) if match else None


def problems(body: str, changed: list[str]) -> list[str]:
    """Everything that is wrong with the description; empty when it passes."""
    relevant = [path for path in changed if not EXEMPT.search(path)]
    if not relevant:
        return []

    section = security_section(body)
    if section is None:
        return ["the PR description has no '## Security' section"]
    line = re.search(r"^Threats:[ \t]*(.*)$", section, re.MULTILINE)
    if line is None or not line.group(1).strip():
        return ["the '## Security' section has no filled-in 'Threats:' line"]

    needed = required_threats(relevant)
    answer = line.group(1).strip()
    none = re.match(r"none\b[\s:,\-–—]*(.*)$", answer, re.IGNORECASE)
    if none:
        if PLACEHOLDER.match(none.group(1)):
            return ["'Threats: none' needs a reason"]
        listed: list[str] = []
    else:
        listed = re.findall(r"\bT\d+\b", answer)
        if not listed:
            return ["'Threats:' must list ids such as T1, or 'none - <reason>'"]

    found = [
        f"{threat} is not listed, but {path} touches it"
        for threat, path in needed.items()
        if threat not in listed
    ]
    known = known_threats()
    for threat in dict.fromkeys(listed):
        if threat not in known:
            found.append(f"{threat} is not in the threat model")
            continue
        evidence = re.search(rf"^[ \t]*[-*][ \t]*{threat}:[ \t]*(.*)$", section, re.MULTILINE)
        if evidence is None or PLACEHOLDER.match(evidence.group(1)):
            found.append(f"{threat} has no evidence line ('- {threat}: ...')")
    return found


def main() -> int:
    changed = Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    found = problems(event["pull_request"].get("body") or "", changed)
    for problem in found:
        print(f"::error::Security check: {problem}. See {CHECKLIST}.")
    if not found:
        print("Security check passed.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
