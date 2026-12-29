from __future__ import annotations

import json
import subprocess
import sys
from io import StringIO
from unittest.mock import patch

import pytest

from inh_cli.client import ClientError
from inh_cli.compose import (
    bundled_compose_path,
    compose_argv,
    parse_compose_ps,
    preflight_docker,
    run_compose,
)


def test_compose_argv_is_exact(inherent_home) -> None:
    env_file = inherent_home / "compose.env"
    argv = compose_argv("up", "-d", "--wait", env_file=env_file)
    assert argv == [
        "docker",
        "compose",
        "-p",
        "inherent",
        "-f",
        str(bundled_compose_path()),
        "--env-file",
        str(env_file),
        "up",
        "-d",
        "--wait",
    ]


def test_bundled_compose_exists() -> None:
    path = bundled_compose_path()
    assert path.is_file()
    assert "services:" in path.read_text(encoding="utf-8")


def test_parse_compose_ps_jsonl() -> None:
    payload = (
        json.dumps({"Service": "postgres", "State": "running"})
        + "\n"
        + json.dumps({"Service": "weaviate", "State": "running"})
        + "\n"
    )
    rows = parse_compose_ps(payload)
    assert [row["Service"] for row in rows] == ["postgres", "weaviate"]


def test_parse_compose_ps_array() -> None:
    payload = json.dumps([{"Service": "postgres", "State": "running"}])
    assert parse_compose_ps(payload)[0]["Service"] == "postgres"


def test_missing_docker_is_actionable() -> None:
    with patch("inh_cli.compose.subprocess.run", side_effect=FileNotFoundError):
        with pytest.raises(ClientError, match="Docker is not installed") as error:
            preflight_docker()
    assert error.value.exit_code == 1
    assert "https://docs.docker.com/get-docker/" in str(error.value)


def test_daemon_down_is_actionable() -> None:
    with patch(
        "inh_cli.compose.subprocess.run",
        return_value=subprocess.CompletedProcess(["docker"], 1, stdout="", stderr="Cannot connect"),
    ):
        with pytest.raises(ClientError, match="Docker daemon is not running") as error:
            preflight_docker()
    assert error.value.exit_code == 1


def test_run_compose_missing_docker() -> None:
    from inh_cli.compose import run_compose

    with patch("inh_cli.compose.subprocess.run", side_effect=FileNotFoundError):
        with pytest.raises(ClientError, match="Docker is not installed"):
            run_compose(["ps"])


def test_run_compose_nonzero_raises() -> None:
    from inh_cli.compose import run_compose

    with patch(
        "inh_cli.compose.subprocess.run",
        return_value=subprocess.CompletedProcess(["docker"], 1, stdout="", stderr="boom"),
    ):
        with pytest.raises(ClientError, match="boom"):
            run_compose(["down"])


def test_run_compose_streams_and_flushes_both_child_streams(monkeypatch, tmp_path, capsys) -> None:
    acknowledgement = tmp_path / "seen"
    script = """
import os, sys, time
from pathlib import Path

assert os.environ['COMPOSE_ANSI'] == 'never'
assert os.environ['COMPOSE_PROGRESS'] == 'plain'
print('engine Pulling', flush=True)
deadline = time.monotonic() + 3
while not Path(sys.argv[1]).exists():
    if time.monotonic() >= deadline:
        sys.exit('parent did not flush progress before child exit')
    time.sleep(0.01)
print('engine Healthy', file=sys.stderr, flush=True)
"""
    monkeypatch.setattr(
        "inh_cli.compose.compose_argv",
        lambda *a, **k: [sys.executable, "-c", script, str(acknowledgement)],
    )

    class AcknowledgingStderr(StringIO):
        def flush(self) -> None:
            if "engine Pulling\n" in self.getvalue():
                acknowledgement.touch()

    stderr = AcknowledgingStderr()
    with monkeypatch.context() as capture:
        capture.setattr(sys, "stderr", stderr)
        run_compose(["up", "-d", "--wait"], stream=True)

    assert stderr.getvalue() == "engine Pulling\nengine Healthy\n"
    assert capsys.readouterr().out == ""


def test_run_compose_stream_retains_a_bounded_tail_and_missing_marker(monkeypatch, capsys) -> None:
    script = """
import sys

print('registry error: manifest unknown', file=sys.stderr)
for index in range(500):
    print('progress', index, 'x' * 1000)
sys.exit(1)
"""
    monkeypatch.setattr(
        "inh_cli.compose.compose_argv", lambda *a, **k: [sys.executable, "-c", script]
    )

    result = run_compose(["up", "-d", "--wait"], stream=True, check=False)

    assert result.returncode == 1
    assert "manifest unknown" in result.stderr
    assert "progress 499" in result.stderr
    assert "progress 0 " not in result.stderr
    assert len(result.stderr) < 100_000
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "progress 0 " in captured.err


def test_run_compose_stream_reaps_interrupted_child(monkeypatch) -> None:
    script = """
import signal, time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
print('engine Pulling', flush=True)
time.sleep(60)
"""
    monkeypatch.setattr(
        "inh_cli.compose.compose_argv", lambda *a, **k: [sys.executable, "-c", script]
    )
    started = []
    popen = subprocess.Popen

    def remember_child(*args, **kwargs):
        child = popen(*args, **kwargs)
        started.append(child)
        return child

    class InterruptedStderr(StringIO):
        def flush(self) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "Popen", remember_child)
    with monkeypatch.context() as capture:
        capture.setattr(sys, "stderr", InterruptedStderr())
        with pytest.raises(KeyboardInterrupt):
            run_compose(["up", "-d", "--wait"], stream=True)

    assert started[0].returncode is not None
    assert started[0].stdout.closed


def test_compose_ps_empty_on_failure(inherent_home) -> None:
    from inh_cli.compose import compose_ps

    with patch(
        "inh_cli.compose.run_compose",
        return_value=subprocess.CompletedProcess(["docker"], 1, stdout="", stderr="x"),
    ):
        assert compose_ps() == []


def test_require_running_stack_exit_2(inherent_home) -> None:
    from inh_cli.compose import require_running_stack

    with pytest.raises(ClientError) as error:
        require_running_stack()
    assert error.value.exit_code == 2


def test_stack_is_running_from_rows() -> None:
    from inh_cli.compose import stack_is_running

    assert stack_is_running([{"State": "running"}])
    assert not stack_is_running([{"State": "exited"}])


def test_parse_compose_ps_empty() -> None:
    assert parse_compose_ps("") == []


def test_compose_v1_is_rejected() -> None:
    def fake_run(argv, **kwargs):
        if argv[:3] == ["docker", "version", "--format"]:
            return subprocess.CompletedProcess(argv, 0, stdout="28.0.0\n", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unknown command")

    with patch("inh_cli.compose.subprocess.run", side_effect=fake_run):
        with pytest.raises(ClientError, match="Compose v2") as error:
            preflight_docker()
    assert error.value.exit_code == 1
