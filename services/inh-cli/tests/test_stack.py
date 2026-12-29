from __future__ import annotations

import json
import subprocess
import sys

import httpx
import pytest
from typer.testing import CliRunner

import inh_cli.client as client_mod
from inh_cli.main import app
from inh_cli.secrets import load_or_create_compose_env, parse_env_file

PS_PAYLOAD = [
    {
        "Service": "inh-public-api-svc",
        "State": "running",
        "Health": "healthy",
        "Image": "public-api-svc:0.7.0",
        "Publishers": [{"PublishedPort": 18000, "TargetPort": 8080}],
    },
    {
        "Service": "inh-ingestion-svc",
        "State": "running",
        "Health": "healthy",
        "Image": "ingestion-svc:0.7.0",
        "Publishers": [{"PublishedPort": 18002, "TargetPort": 8000}],
    },
]
STARTING_STACK = "Starting stack (pulling missing images if needed)…"


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def test_up_compose_argv_and_whoami(inherent_home, runner, monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        assert kwargs["stream"] is True
        assert kwargs["env"]["INHERENT_VERSION"]
        return subprocess.CompletedProcess(["docker"], 0, stdout="", stderr="")

    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr("inh_cli.stack.run_compose", fake_run)
    monkeypatch.setattr("inh_cli.stack.compose_ps", lambda **_: PS_PAYLOAD)

    def whoami(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/whoami"
        return httpx.Response(200, json={"key_id": "k", "workspace_id": "ws"}, request=request)

    monkeypatch.setattr(client_mod, "_transport", httpx.MockTransport(whoami))

    result = runner.invoke(app, ["up"])
    assert result.exit_code == 0, result.output
    assert calls == [["up", "-d", "--wait"]]
    assert STARTING_STACK in result.stderr
    assert STARTING_STACK not in result.stdout
    assert "Workspace ready" in result.stdout
    assert (inherent_home / "config.toml").exists()


@pytest.mark.parametrize("short_key", [False, True])
def test_up_never_prints_the_full_api_key(inherent_home, runner, monkeypatch, short_key) -> None:
    """`inherent up` runs in CI, and both streams land in build logs."""

    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    script = """
import os, sys
from pathlib import Path

keys = dict(line.split('=', 1) for line in Path(sys.argv[1]).read_text().splitlines())
print('compose env-file key:', keys['INHERENT_API_KEY'], file=sys.stderr)
print('compose inherited key:', os.environ['INHERENT_API_KEY'])
"""
    monkeypatch.setattr(
        "inh_cli.compose.compose_argv",
        lambda *a, env_file: [sys.executable, "-c", script, str(env_file)],
    )
    inherited_key = "ink_inherited_test_api_key"
    monkeypatch.setenv("INHERENT_API_KEY", inherited_key)
    if short_key:
        (inherent_home / "compose.env").write_text("INHERENT_API_KEY=ink_short\n")
    monkeypatch.setattr("inh_cli.stack.compose_ps", lambda **_: PS_PAYLOAD)
    monkeypatch.setattr(
        client_mod,
        "_transport",
        httpx.MockTransport(lambda request: httpx.Response(200, json={}, request=request)),
    )

    result = runner.invoke(app, ["up"])
    assert result.exit_code == 0, result.output

    api_key = parse_env_file(inherent_home / "compose.env")["INHERENT_API_KEY"]
    assert api_key not in result.output
    assert inherited_key not in result.output
    assert "compose env-file key:" in result.stderr
    assert "compose inherited key:" in result.stderr
    assert (api_key[:12] + "…" if not short_key else "    …") in result.stdout


def test_status_table_and_json(inherent_home, runner, monkeypatch) -> None:
    load_or_create_compose_env()
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr("inh_cli.stack.compose_ps", lambda **_: PS_PAYLOAD)
    monkeypatch.setattr("inh_cli.stack.stack_is_running", lambda *_: True)

    health = {
        "status": "healthy",
        "version": "0.7.0",
        "service": "inh-public-api-svc",
        "checks": {},
    }
    monkeypatch.setattr("inh_cli.stack._health_payload", lambda path="/health": (200, health))

    table = runner.invoke(app, ["status"])
    assert table.exit_code == 0, table.output
    assert "inh-public-api-svc" in table.stdout

    encoded = runner.invoke(app, ["--json", "status"])
    assert encoded.exit_code == 0
    payload = json.loads(encoded.stdout)
    assert payload["services"][0]["service"] == "inh-public-api-svc"
    assert encoded.stdout.strip() == json.dumps(payload, separators=(",", ":"))


def test_status_without_stack_exits_2(inherent_home, runner, monkeypatch) -> None:
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 2


def test_doctor_degraded_exits_1(inherent_home, runner, monkeypatch) -> None:
    load_or_create_compose_env()
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr("inh_cli.stack.stack_is_running", lambda *_: True)
    monkeypatch.setattr(
        "inh_cli.stack._health_payload",
        lambda path="/health/ready": (
            200,
            {
                "status": "degraded",
                "checks": {"weaviate": {"status": "degraded", "message": "slow"}},
            },
        ),
    )
    monkeypatch.setattr(
        "inh_cli.stack.httpx.get",
        lambda *a, **k: httpx.Response(200),
    )
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1


def test_logs_unknown_service_suggests_match(inherent_home, runner, monkeypatch) -> None:
    load_or_create_compose_env()
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr(
        "inh_cli.stack.require_running_stack", lambda: inherent_home / "compose.env"
    )
    monkeypatch.setattr("inh_cli.stack.compose_ps", lambda **_: PS_PAYLOAD)
    result = runner.invoke(app, ["logs", "inh-public-api"])
    assert result.exit_code == 1
    assert "inh-public-api-svc" in result.output


def test_up_no_detach_and_registry(inherent_home, runner, monkeypatch) -> None:
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = list(args)
        seen["env"] = kwargs.get("env")
        seen["capture"] = kwargs.get("capture")
        seen["stream"] = kwargs.get("stream", False)
        return subprocess.CompletedProcess(["docker"], 0, stdout="", stderr="")

    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr("inh_cli.stack.run_compose", fake_run)
    monkeypatch.setattr("inh_cli.stack.compose_ps", lambda **_: PS_PAYLOAD)
    monkeypatch.setattr(
        client_mod,
        "_transport",
        httpx.MockTransport(lambda req: httpx.Response(200, json={}, request=req)),
    )
    result = runner.invoke(
        app, ["up", "--no-detach", "--registry", "ghcr.io/example", "--engine-version", "0.8.5"]
    )
    assert result.exit_code == 0, result.output
    assert seen["args"] == ["up"]
    assert seen["capture"] is False
    assert seen["stream"] is False
    assert STARTING_STACK not in result.stderr
    assert seen["env"]["INHERENT_REGISTRY"] == "ghcr.io/example"
    assert seen["env"]["INHERENT_VERSION"] == "0.8.5"


def test_up_refuses_major_version_mismatch_without_force(
    inherent_home, runner, monkeypatch
) -> None:
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    result = runner.invoke(app, ["up", "--engine-version", "1.2.3"])
    assert result.exit_code == 2
    assert "--force" in result.output


def test_up_allows_major_version_mismatch_with_force(inherent_home, runner, monkeypatch) -> None:
    seen = {}

    def fake_run(args, **kwargs):
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(["docker"], 0, stdout="", stderr="")

    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr("inh_cli.stack.run_compose", fake_run)
    monkeypatch.setattr("inh_cli.stack.compose_ps", lambda **_: PS_PAYLOAD)
    monkeypatch.setattr(
        client_mod,
        "_transport",
        httpx.MockTransport(lambda req: httpx.Response(200, json={}, request=req)),
    )
    result = runner.invoke(app, ["up", "--engine-version", "1.2.3", "--force"])
    assert result.exit_code == 0, result.output
    assert seen["env"]["INHERENT_VERSION"] == "1.2.3"


def test_down_and_logs_passthrough(inherent_home, runner, monkeypatch) -> None:
    load_or_create_compose_env()
    calls = []
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr(
        "inh_cli.stack.run_compose",
        lambda args, **kwargs: calls.append(list(args))
        or subprocess.CompletedProcess(["docker"], 0),
    )
    monkeypatch.setattr(
        "inh_cli.stack.require_running_stack", lambda: inherent_home / "compose.env"
    )
    monkeypatch.setattr("inh_cli.stack.compose_ps", lambda **_: PS_PAYLOAD)
    assert runner.invoke(app, ["down"]).exit_code == 0
    assert calls[-1] == ["down"]
    assert runner.invoke(app, ["down", "--volumes", "--yes"]).exit_code == 0
    assert calls[-1] == ["down", "-v"]
    assert runner.invoke(app, ["logs", "inh-public-api-svc", "-f", "--tail", "20"]).exit_code == 0
    assert calls[-1] == ["logs", "-f", "--tail", "20", "inh-public-api-svc"]


def test_doctor_json_healthy(inherent_home, runner, monkeypatch) -> None:
    load_or_create_compose_env()
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr("inh_cli.stack.stack_is_running", lambda *_: True)
    monkeypatch.setattr(
        "inh_cli.stack._health_payload",
        lambda path="/health/ready": (
            200,
            {"status": "healthy", "checks": {"db": {"status": "healthy"}}},
        ),
    )
    monkeypatch.setattr("inh_cli.stack.httpx.get", lambda *a, **k: httpx.Response(200))
    result = runner.invoke(app, ["--json", "doctor"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["status"] == "healthy"


def test_down_volumes_without_tty_requires_yes(inherent_home, runner, monkeypatch) -> None:
    load_or_create_compose_env()
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    result = runner.invoke(app, ["down", "--volumes"])
    assert result.exit_code == 1
    assert "--yes" in result.output


def test_status_reports_the_engine_version_from_health_ready(
    inherent_home, runner, monkeypatch
) -> None:
    """`/health` is liveness-only: reading `version` off it left the field null."""
    load_or_create_compose_env()
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr("inh_cli.stack.compose_ps", lambda **_: PS_PAYLOAD)
    monkeypatch.setattr("inh_cli.stack.stack_is_running", lambda *_: True)

    # Shapes the real service returns for each path.
    payloads = {
        "/health": {"status": "healthy", "service": "inh-public-api-svc"},
        "/health/ready": {
            "status": "healthy",
            "version": "0.7.0",
            "service": "inh-public-api-svc",
            "checks": {},
        },
    }
    monkeypatch.setattr(
        "inh_cli.stack._health_payload", lambda path="/health": (200, payloads[path])
    )

    result = runner.invoke(app, ["--json", "status"])

    assert result.exit_code == 0, result.output
    api = json.loads(result.stdout)["services"][0]
    assert api["engine_version"] == "0.7.0"
    assert api["api_health"] == "healthy"


@pytest.mark.parametrize("detail", ["manifest unknown", "port is already allocated", ""])
def test_up_streams_compose_failure_once_and_skips_readiness(
    inherent_home, runner, monkeypatch, detail
) -> None:
    script = """
import sys

if sys.argv[1]:
    print(sys.argv[1], file=sys.stderr)
    for index in range(500):
        print('progress', index)
sys.exit(1)
"""
    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr(
        "inh_cli.compose.compose_argv", lambda *a, **k: [sys.executable, "-c", script, detail]
    )

    def unexpected_whoami(*args, **kwargs):
        pytest.fail("Compose failure should skip the identity check")

    monkeypatch.setattr("inh_cli.stack.make_client", unexpected_whoami)

    result = runner.invoke(app, ["up"])

    assert result.exit_code == 1
    assert result.stderr.startswith(STARTING_STACK + "\n")
    assert result.stdout == ""
    if detail:
        assert result.stderr.count(detail + "\n") == 1
        assert result.stderr.count("progress 499\n") == 1
    if detail == "manifest unknown":
        assert "No engine images published for version" in result.stderr
        assert "--engine-version" in result.stderr
    else:
        assert "No engine images published" not in result.stderr
        assert "docker compose up -d --wait failed" in result.stderr
    assert not (inherent_home / "config.toml").exists()


def _capture_up_env(monkeypatch) -> dict:
    """Stub docker + whoami for `up` and return the env compose would get."""

    seen: dict = {}

    def fake_run(args, **kwargs):
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(["docker"], 0, stdout="", stderr="")

    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr("inh_cli.stack.run_compose", fake_run)
    monkeypatch.setattr("inh_cli.stack.compose_ps", lambda **_: PS_PAYLOAD)
    monkeypatch.setattr(
        client_mod,
        "_transport",
        httpx.MockTransport(lambda req: httpx.Response(200, json={}, request=req)),
    )
    return seen


def test_up_asr_selects_the_asr_ingestion_image(inherent_home, runner, monkeypatch) -> None:
    """#430: `--asr` sets INHERENT_ASR, which the release compose file turns
    into the ingestion-svc:<version>-asr tag."""

    seen = _capture_up_env(monkeypatch)
    result = runner.invoke(app, ["up", "--asr", "--engine-version", "0.9.0"])
    assert result.exit_code == 0, result.output
    assert seen["env"]["INHERENT_ASR"] == "1"
    assert seen["env"]["INHERENT_VERSION"] == "0.9.0"


def test_up_without_asr_forces_the_default_image(inherent_home, runner, monkeypatch) -> None:
    """#430: the flag is the single source of truth. An INHERENT_ASR left in
    the caller's shell must not silently pull the larger ASR image."""

    monkeypatch.setenv("INHERENT_ASR", "1")
    seen = _capture_up_env(monkeypatch)
    result = runner.invoke(app, ["up"])
    assert result.exit_code == 0, result.output
    assert seen["env"]["INHERENT_ASR"] == ""


def test_up_asr_names_the_asr_tag_when_the_image_is_missing(
    inherent_home, runner, monkeypatch
) -> None:
    """#430: an engine release without the -asr variant must say which tag
    was missing, not the plain version."""

    def fail(*_a, **_k):
        raise client_mod.ClientError(
            "ingestion-svc Error manifest unknown: manifest unknown", exit_code=1
        )

    monkeypatch.setattr("inh_cli.stack.preflight_docker", lambda: None)
    monkeypatch.setattr("inh_cli.stack.run_compose", fail)
    result = runner.invoke(app, ["up", "--asr", "--engine-version", "0.9.0"])
    assert result.exit_code == 1
    assert "0.9.0-asr" in result.output
    assert "--asr" in result.output
