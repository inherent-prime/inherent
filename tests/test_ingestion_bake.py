"""Check the effective ingestion build plans without starting a Docker daemon."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

SERVICE = "services/inh-ingestion-svc"


@pytest.mark.skipif(
    shutil.which("docker") is None and not os.environ.get("CI"), reason="needs Docker"
)
@pytest.mark.parametrize(
    ("selection", "target", "tag", "asr"),
    [
        ([], "ingestion", "local", None),
        (["ingestion-asr"], "ingestion-asr", "asr", "1"),
    ],
)
def test_ingestion_bake(selection, target, tag, asr):
    """Resolve inheritance and ensure the default never builds the optional ASR image."""
    result = subprocess.run(
        [
            "docker",
            "buildx",
            "bake",
            "-f",
            "docker-bake.hcl",
            "--print",
            *selection,
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    targets = json.loads(result.stdout)["target"]
    assert list(targets) == [target]
    plan = targets[target]
    assert plan["context"] == "."
    assert plan["dockerfile"] == f"{SERVICE}/Dockerfile"
    assert plan["tags"] == [f"ingestion:{tag}"]
    assert plan.get("args", {}).get("WITH_ASR") == asr
