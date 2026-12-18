"""Guard (#260): bootstrap.sh and the Makefile must agree on the dev API key.

bootstrap.sh seeds principal B (the tenancy-test fixture) when API_KEY equals
its LOCAL_DEV_API_KEY. `make bootstrap` passes the Makefile's DEV_API_KEY. If
the two literals drift, B silently stops being seeded, so pin them together.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_bootstrap_dev_key_matches_makefile_default() -> None:
    script = (REPO_ROOT / "scripts/dev/bootstrap.sh").read_text()
    makefile = (REPO_ROOT / "Makefile").read_text()
    script_key = re.search(r'^LOCAL_DEV_API_KEY="([^"]+)"', script, re.MULTILINE)
    make_key = re.search(r"^DEV_API_KEY\s*\?=\s*(\S+)", makefile, re.MULTILINE)
    assert script_key and make_key, "could not find the dev key literals"
    assert script_key.group(1) == make_key.group(1), (
        "scripts/dev/bootstrap.sh LOCAL_DEV_API_KEY and Makefile DEV_API_KEY drifted: "
        "principal B would silently stop being seeded"
    )
