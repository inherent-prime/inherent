"""Only the public API may be published beyond loopback in any Compose file."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    "docker-compose.yml",
    "docker-compose.release.yml",
    "services/inh-cli/src/inh_cli/data/docker-compose.release.yml",
]


@pytest.mark.parametrize("name", FILES)
def test_internal_ports_bind_loopback(name):
    ports = re.findall(r'^\s+- "((?:[\d.]+:)?\d+:\d+)"', (ROOT / name).read_text(), re.M)
    assert ports, f"no published ports found in {name}"
    exposed = [p for p in ports if not p.startswith(("127.0.0.1:", "18000:"))]
    assert not exposed, f"{name} publishes on all interfaces: {exposed}"
