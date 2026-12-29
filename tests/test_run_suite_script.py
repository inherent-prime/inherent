"""Pin scripts/dev/run-suite.sh: floors and skip ratio (#375).

The zero-executed and multi-<testsuite> cases are covered through its wrapper in
test_run_compose_suite_script.py. The "pytest" here is a stub that writes a
chosen JUnit report, so no service environment is needed.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "dev" / "run-suite.sh"

STUB = """#!/usr/bin/env bash
for arg in "$@"; do
  case "$arg" in --junitxml=*) report="${arg#--junitxml=}" ;; esac
done
printf '<testsuites><testsuite errors="0" skipped="%s" tests="%s"/></testsuites>' "$SKIPPED" "$TESTS" > "$report"
exit "$CODE"
"""


def _run(
    tmp_path: Path,
    floor: str,
    *,
    tests: int,
    skipped: int,
    code: int = 0,
    max_skip: str | None = None,
) -> subprocess.CompletedProcess[str]:
    stub = tmp_path / "stub"
    stub.write_text(STUB)
    stub.chmod(0o755)
    env = {**os.environ, "TESTS": str(tests), "SKIPPED": str(skipped), "CODE": str(code)}
    env.pop("SUITE_MAX_SKIP_PCT", None)  # set when this suite runs under release-check
    if max_skip is not None:
        env["SUITE_MAX_SKIP_PCT"] = max_skip
    return subprocess.run(
        ["bash", str(SCRIPT), str(tmp_path), "label", floor, str(stub)],
        capture_output=True,
        text=True,
        env=env,
    )


@pytest.mark.parametrize(
    ("floor", "tests", "skipped", "max_skip", "passes"),
    [
        ("100", 100, 0, None, True),
        ("100", 110, 11, None, False),  # 99 executed: below the floor
        ("850", 1406, 508, None, True),  # `make test` without PostgreSQL
        ("850", 1406, 508, "5", False),  # the same run under release-check
        ("850", 1406, 13, "5", True),  # optional extras only
        ("1", 1, 1, "0", False),
        ("1", 14, 1, "0", False),  # one skipped smoke test
        ("1", 14, 0, "0", True),
    ],
)
def test_floor_and_skip_ratio(
    tmp_path: Path, floor: str, tests: int, skipped: int, max_skip: str | None, passes: bool
) -> None:
    proc = _run(tmp_path, floor, tests=tests, skipped=skipped, max_skip=max_skip)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr


def test_real_failures_keep_pytests_exit_code(tmp_path: Path) -> None:
    assert _run(tmp_path, "1", tests=10, skipped=0, code=3).returncode == 3


@pytest.mark.parametrize(("floor", "max_skip"), [("0", None), ("x", None), ("1", "five")])
def test_bad_limits_are_refused(tmp_path: Path, floor: str, max_skip: str | None) -> None:
    proc = _run(tmp_path, floor, tests=10, skipped=0, max_skip=max_skip)
    assert proc.returncode == 2


def test_every_release_suite_runs_through_the_guard() -> None:
    makefile = (REPO_ROOT / "Makefile").read_text()
    for target in ("test", "release-check"):
        body = re.search(rf"(?m)^{target}:[^=\n]*\n((?:\t.*\n)+)", makefile).group(1)
        suites = [line for line in body.splitlines() if "pytest" in line]
        assert suites
        assert all("$(RUN_SUITE)" in line for line in suites), suites


def test_release_check_stops_when_the_database_check_fails(tmp_path: Path) -> None:
    # `uv` stubbed to fail: the database probe cannot succeed, and no lint or
    # test may run after it.
    calls = tmp_path / "calls"
    uv = tmp_path / "uv"
    uv.write_text(
        f'#!/usr/bin/env bash\necho "$* $TEST_DATABASE_URL $DATABASE_URL" >> {calls}\nexit 1\n'
    )
    uv.chmod(0o755)
    proc = subprocess.run(
        ["make", "release-check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "MAKEFLAGS": "",
            "TEST_DB_SERVER": "postgresql://test-server",
            # What a developer may have exported: tests delete rows, so neither
            # of these may win over the throwaway database.
            "TEST_DATABASE_URL": "postgresql://test-server/knowledge_base",
            "DATABASE_URL": "postgresql://test-server/knowledge_base",
        },
    )
    assert proc.returncode != 0
    assert "needs PostgreSQL" in proc.stderr
    database = "postgresql://test-server/inherent_test"
    assert calls.read_text().splitlines() == [f"run python - {database} {database}"]


@pytest.mark.parametrize("flags", [["-k"], ["-j8"], ["-k", "-j8"]])
def test_release_check_never_tests_another_database(tmp_path: Path, flags: list[str]) -> None:
    # Everything fails except lint tools: with -k or -j make goes on after the
    # failed database step, and command-line variables beat plain assignments.
    calls = tmp_path / "calls"
    for tool in ("uv", "uvx"):
        stub = tmp_path / tool
        stub.write_text(
            f'#!/usr/bin/env bash\necho "$* $TEST_DATABASE_URL $DATABASE_URL" >> {calls}\n'
            '[ "$2" != python ] || { sleep 0.5; exit 1; }\n'
        )
        stub.chmod(0o755)
    other = "postgresql://test-server/knowledge_base"
    proc = subprocess.run(
        ["make", *flags, "release-check", f"TEST_DATABASE_URL={other}", f"DATABASE_URL={other}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "MAKEFLAGS": "",
            "TEST_DB_SERVER": "postgresql://test-server",
        },
    )
    assert proc.returncode != 0
    ran = calls.read_text()
    assert "run python - postgresql://test-server/inherent_test" in ran
    assert "knowledge_base" not in ran
    assert "pytest" not in ran


def test_prepare_test_db_ignores_an_exported_migrations_dir(tmp_path: Path) -> None:
    uv = tmp_path / "uv"
    uv.write_text('#!/usr/bin/env bash\necho "dir=[$MIGRATIONS_DIR]"\n')
    uv.chmod(0o755)
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/dev/prepare-test-db.sh")],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "MIGRATIONS_DIR": "/old",
        },
    )
    assert proc.stdout.strip() == "dir=[]"
