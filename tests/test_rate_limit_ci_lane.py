"""Pins the CI step that runs rate limiting live (#264).

Every Compose lane disables rate limiting, so without this step a broken
limiter has no live signal. The test skips when its URLs are unset, so the step
must set them and fail on a skip.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
TEST_FILE = "tests/integration/test_rate_limit_live.py"


def test_ci_runs_the_live_rate_limit_test_with_skips_forbidden() -> None:
    match = re.search(
        r"(?ms)^      - name: Live rate-limit E2E \(skips forbidden\)\n(.*?)(?=^      - name: |^      # )",
        CI.read_text(),
    )
    assert match, "ci.yml must run the live rate-limit E2E"
    step = match.group(1)
    assert "if: ${{ matrix.service == 'inh-public-api-svc' }}" in step
    assert "continue-on-error" not in step
    assert "valkey/valkey" in step
    assert f"{TEST_FILE} --no-cov -rs" in step
    assert "set -o pipefail" in step
    assert "if grep -q '^SKIPPED' pytest.log; then" in step

    test_source = (REPO_ROOT / "services" / "inh-public-api-svc" / TEST_FILE).read_text()
    for variable in ("RATE_LIMIT_E2E_DATABASE_URL", "RATE_LIMIT_E2E_REDIS_URL"):
        assert f"{variable}: " in step
        assert variable in test_source
