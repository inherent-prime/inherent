"""Repo-level guard: the per-PR security check (#475).

`scripts/ci/check_security_section.py` is the only thing that makes "every PR is
checked against the threat model" more than a sentence in a document. These
tests run the real script the way the workflow does, and keep the threat model,
the checklist, the template and the script in agreement.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ci/check_security_section.py"
WORKFLOW = ROOT / ".github/workflows/conventions.yml"
TEMPLATE = ROOT / ".github/pull_request_template.md"
CHECKLIST = ROOT / "docs/threat-models/pr-checklist.md"

_spec = importlib.util.spec_from_file_location("check_security_section", SCRIPT)
assert _spec and _spec.loader
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

PLAIN = "services/inh-cli/src/inherent_cli/main.py"
ROUTE = "services/inh-public-api-svc/src/api/v1/search.py"
GOOD_T1 = "## Security\n\nThreats: T1\n\n- T1: covered by test_workspace_isolation.py\n"


def _run(body: str | None, changed: list[str], tmp_path: Path) -> subprocess.CompletedProcess:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"body": body}}))
    files = tmp_path / "changed.txt"
    files.write_text("".join(f"{p}\n" for p in changed))
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(files)],
        env={**os.environ, "GITHUB_EVENT_PATH": str(event)},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("body", "changed"),
    [
        (GOOD_T1, [ROUTE]),
        (GOOD_T1.replace("\n", "\r\n"), [ROUTE]),  # GitHub's editor sends CRLF
        ("## Security\nThreats: none - only renames a variable\n", [PLAIN]),
        ("## Security\nThreats: none — only renames a variable\n## Notes\n", [PLAIN]),
        (None, ["docs/testing.md", "README.md"]),
        (
            None,
            [
                "services/inh-public-api-svc/tests/evals/corpus/retrieval_baseline.json",
                "services/inh-public-api-svc/tests/evals/corpus/retrieval_history.jsonl",
                "README.md",
                "docs/_generated/retrieval-baseline.md",
            ],
        ),
    ],
)
def test_passes(body: str | None, changed: list[str], tmp_path: Path) -> None:
    result = _run(body, changed, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("body", "changed", "message"),
    [
        (None, [PLAIN], "no '## Security' section"),
        ("## Security\n\nThreats:\n\n## Notes\nThreats: T1\n", [PLAIN], "no filled-in"),
        ("<!--\n" + GOOD_T1 + "-->\n", [ROUTE], "no '## Security' section"),
        ("## Security\nThreats: none\n", [PLAIN], "needs a reason"),
        ("## Security\nThreats: none - <reason>\n", [PLAIN], "needs a reason"),
        ("## Security\nThreats: looks fine\n", [PLAIN], "must list ids"),
        ("## Security\nThreats: none - trust me\n", [ROUTE], "T1 is not listed"),
        ("## Security\nThreats: T1\n", [ROUTE], "T1 has no evidence"),
        ("## Security\nThreats: T1\n- T1: TODO\n", [ROUTE], "T1 has no evidence"),
        ("## Security\nThreats: T99\n- T99: x\n", [PLAIN], "T99 is not in the threat model"),
        # Source changes next to docs or generated files are not exempt.
        (None, ["docs/testing.md", PLAIN], "no '## Security' section"),
    ],
)
def test_blocks(body: str | None, changed: list[str], message: str, tmp_path: Path) -> None:
    result = _run(body, changed, tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert message in result.stdout


def test_untouched_template_is_blocked(tmp_path: Path) -> None:
    """The template has the section, so forgetting to fill it in must still fail."""
    result = _run(TEMPLATE.read_text(), [PLAIN], tmp_path)
    assert result.returncode == 1
    assert "no filled-in 'Threats:' line" in result.stdout


@pytest.mark.parametrize(
    ("threat", "path"),
    [
        ("T1", "services/inh-public-api-svc/src/services/auth.py"),
        ("T2", "services/inh-public-api-svc/src/services/auth.py"),
        ("T2", "services/inh-ingestion-svc/src/api/auth.py"),
        ("T1", "services/inh-public-api-svc/src/mcp_server/server.py"),
        ("T3", "services/inh-ingestion-svc/src/temporal/activities/redact.py"),
        ("T3", "services/inh-ingestion-svc/src/services/redaction_patterns.py"),
        ("T4", "services/inh-ingestion-svc/src/temporal/activities/purge.py"),
        ("T5", "services/inh-ingestion-svc/src/temporal/activities/extract.py"),
        ("T5", "services/inh-ingestion-svc/src/services/storage.py"),
        ("T7", "services/inh-public-api-svc/src/core/rate_limiter.py"),
        ("T7", "services/inh-public-api-svc/src/mcp_server/quotas.py"),
        ("T8", ".github/workflows/publish.yml"),
        ("T8", "services/inh-public-api-svc/uv.lock"),
        ("T8", "services/inh-public-api-svc/Dockerfile"),
        ("T9", "docker-compose.release.yml"),
    ],
)
def test_sensitive_files_need_their_threat(threat: str, path: str) -> None:
    assert (ROOT / path).exists(), f"{path} moved: update REQUIRED in the script"
    assert threat in gate.required_threats([path])


def test_model_checklist_and_script_agree_on_threats() -> None:
    model = gate.known_threats()
    checklist = set(re.findall(r"^### (T\d+) ", CHECKLIST.read_text(), re.MULTILINE))
    assert model, "no threats found in the threat model"
    assert checklist == model
    assert {threat for threat, _ in gate.REQUIRED} <= model


def test_workflow_runs_the_gate_on_every_pr_and_on_description_edits() -> None:
    text = WORKFLOW.read_text()
    types = re.search(r"^    types: \[(.+)\]$", text, re.MULTILINE)
    assert types and "edited" in types.group(1).split(", "), "a fixed description must re-run it"
    step = text[text.index("- name: Security gate") :]
    assert "check_security_section.py changed.txt" in step
    assert "if:" not in step, "the security gate has no opt-out"
    assert "continue-on-error" not in step
