#!/usr/bin/env python3
"""Server check of a release candidate, on a throwaway Linux VM.

Boots the published images with docker-compose.release.yml behind a TLS proxy and
checks what the smoke tests can't: the stack comes back after Docker restarts,
exposes only the intended ports, is reachable over HTTPS, and is honest when the
disk is full. docs/maintainers/releasing.md explains each item.

Destroys the machine's Docker state. Refuses to run outside GitHub Actions
unless --throwaway is given. Needs root through sudo. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE = REPO_ROOT / "docker-compose.release.yml"
HOST = "engine.test"
WORKSPACE = "ws_default"
PROXY = "server-check-proxy"
PROXY_IMAGE = "caddy:2-alpine"
# The proxy, and the public API that a firewall is expected to close.
ALLOWED_PORTS = {80, 443, 18000}
DISK_GB = 30
BOOT_SECONDS = 600
INGEST_SECONDS = 300
FULL_DISK_SECONDS = 180
RECOVERY_SECONDS = 180
# For the Upgrade section of the release notes. release.yml passes it on.
RESULT = (
    "passed on a fresh GitHub-hosted server: TLS, exposed ports, Docker restart (not a "
    "full reboot), full disk. After a full disk, recreate the containers."
)


class CheckError(RuntimeError):
    pass


def say(text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def sh(*command: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    if check and result.returncode:
        tail = (result.stdout + result.stderr)[-2000:]
        raise CheckError(f"`{' '.join(command[:6])}` failed: {tail}")
    return result.stdout.strip()


def wait_for(what: str, seconds: int, probe) -> None:  # type: ignore[no-untyped-def]
    """Poll until `probe` returns None; it returns the reason while it isn't ready."""
    end = time.monotonic() + seconds
    reason = "not tried"
    while time.monotonic() < end:
        reason = probe()
        if reason is None:
            return
        time.sleep(5)
    raise CheckError(f"{what}: not ready after {seconds}s: {reason}")


# --- the machine --------------------------------------------------------------


class Disk:
    """One filesystem for all Docker data, so filling it can't hurt the host."""

    def __init__(self, work: Path) -> None:
        self.image = work / "docker.img"
        self.mount = work / "disk"
        self.filler = self.mount / "fill"

    def create(self) -> None:
        self.mount.mkdir()
        sh("sudo", "systemctl", "stop", "docker.socket", "docker", "containerd")
        sh("truncate", "-s", f"{DISK_GB}G", str(self.image))
        sh("mkfs.ext4", "-q", "-F", "-m", "0", str(self.image))
        sh("sudo", "mount", "-o", "loop", str(self.image), str(self.mount))
        for name in ("docker", "containerd"):
            source, target = self.mount / name, f"/var/lib/{name}"
            sh("sudo", "mkdir", "-p", str(source), target)
            sh("sudo", "mount", "--bind", str(source), target)
        sh("sudo", "systemctl", "start", "containerd", "docker.socket", "docker")

    def fill(self) -> int:
        """Take every free block; returns how many bytes are left."""
        part = 0
        while (free := shutil.disk_usage(self.mount).free) > 1 << 20 and part < 20:
            sh("sudo", "fallocate", "-l", str(free * 99 // 100), f"{self.filler}{part}", check=False)
            part += 1
        sh("sudo", "dd", "if=/dev/zero", f"of={self.filler}-rest", "bs=4k", check=False)
        return shutil.disk_usage(self.mount).free

    def release(self) -> None:
        for path in self.mount.glob("fill*"):
            sh("sudo", "rm", "-f", str(path))


def restart_docker() -> None:
    """What a reboot does to the stack: everything stops, then only Docker starts."""
    sh("sudo", "systemctl", "stop", "docker.socket", "docker", "containerd")
    if left := sh("pgrep", "-c", "containerd-shim", check=False):
        say(f"containers still running after Docker stopped: {left}")
    sh("sudo", "systemctl", "start", "containerd", "docker.socket", "docker")


def own_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))  # sends nothing; picks the outgoing address
        return str(probe.getsockname()[0])


def open_ports(address: str) -> set[int]:
    def is_open(port: int) -> bool:
        with socket.socket() as attempt:
            attempt.settimeout(1)
            if attempt.connect_ex((address, port)):
                return False
            # Scanning ourselves, a closed port can be the attempt's own source
            # port: TCP then connects the socket to itself.
            return bool(attempt.getsockname() != attempt.getpeername())

    with ThreadPoolExecutor(200) as pool:
        ports = range(1, 65536)
        return {port for port, up in zip(ports, pool.map(is_open, ports), strict=True) if up}


def listening_ports() -> set[int]:
    """TCP ports listening on more than loopback, IPv6 included."""
    ports = set()
    for line in sh("ss", "-Hltn").splitlines():
        address, port = line.split()[3].rsplit(":", 1)
        if not address.startswith(("127.", "[::1]", "[::ffff:127.")):
            ports.add(int(port))
    return ports


# --- the stack ----------------------------------------------------------------


class Stack:
    def __init__(self, work: Path) -> None:
        self.work = work
        self.key = f"ink_{secrets.token_hex(16)}"
        self.env = os.environ | {
            "POSTGRES_PASSWORD": secrets.token_hex(16),
            "WEAVIATE_API_KEY": secrets.token_hex(16),
            "INGESTION_API_KEY": secrets.token_hex(16),
            "INHERENT_API_KEY": self.key,
        }
        self.tls = ssl.create_default_context()

    def compose(self, *args: str, check: bool = True) -> str:
        return sh("docker", "compose", "-f", str(COMPOSE), *args, check=check, env=self.env)

    def boot(self) -> None:
        for wait in (15, 60):  # an image registry can be down for a moment
            try:
                self.compose("pull", "--quiet")
                break
            except CheckError as error:
                say(f"pull failed, trying again in {wait}s: {error}")
                time.sleep(wait)
        else:
            self.compose("pull", "--quiet")
        self.compose("up", "-d", "--wait", "--wait-timeout", str(BOOT_SECONDS))

    def start_proxy(self) -> None:
        config = self.work / "Caddyfile"
        # Only on the server's own address: something on the runner that already
        # holds a port on loopback would otherwise keep the proxy from starting.
        bind = f"  bind {own_ip()}\n"
        config.write_text(
            f"http://{HOST} {{\n{bind}  redir https://{HOST}{{uri}} permanent\n}}\n"
            f"https://{HOST} {{\n{bind}  tls internal\n  reverse_proxy 127.0.0.1:18000\n}}\n"
        )
        sh(
            "docker", "run", "-d", "--name", PROXY, "--restart", "unless-stopped",
            "--network", "host", "-v", f"{config}:/etc/caddy/Caddyfile:ro", PROXY_IMAGE,
        )  # fmt: skip
        sh("sudo", "sh", "-c", f"echo '{own_ip()} {HOST}' >> /etc/hosts")
        root = "/data/caddy/pki/authorities/local/root.crt"

        def answers() -> str | None:
            text = sh("docker", "exec", PROXY, "cat", root, check=False)
            if "END CERTIFICATE" in text:
                self.tls.load_verify_locations(cadata=text)
                code, reply = self.call("GET", "/health")
                if code == 200:
                    return None
                reason = f"answered {code} {reply.get('error', '')}"
            else:
                reason = "no certificate yet"
            state = sh("docker", "inspect", "-f", "{{.State.Status}} {{.RestartCount}}", PROXY)
            logs = sh("sh", "-c", f"docker logs --tail 4 {PROXY} 2>&1", check=False)
            held = sh("sudo", "ss", "-Htanp", "( sport = :80 or sport = :443 )", check=False)
            return f"{reason}; proxy {state}; on ports 80 and 443: {held or 'nothing'}; {logs}"

        wait_for("TLS proxy", 90, answers)

    def unhealthy(self) -> str | None:
        rows = [json.loads(line) for line in self.compose("ps", "-a", "--format", "json").splitlines()]
        if not rows:
            return "no containers"
        config = json.loads(self.compose("config", "--format", "json"))["services"]
        jobs = {name for name, service in config.items() if service.get("restart") == "no"}
        bad = [
            f"{r['Service']}={r['State']}/{r['Health'] or '-'}"
            for r in rows
            if not (
                (r["State"] == "running" and r["Health"] in ("healthy", ""))
                or (r["Service"] in jobs and r["State"] == "exited" and r["ExitCode"] == 0)
            )
        ]
        return ", ".join(bad) or None

    def call(self, method: str, path: str, body: bytes | None = None, kind: str = "") -> tuple[int, dict]:
        headers = {"X-API-Key": self.key, "X-Workspace-Id": WORKSPACE}
        if kind:
            headers["Content-Type"] = kind
        request = urllib.request.Request(f"https://{HOST}{path}", body, headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=60, context=self.tls) as reply:
                return reply.status, json.loads(reply.read() or b"{}")
        except urllib.error.HTTPError as error:
            return error.code, {"error": error.read().decode(errors="replace")[:300]}
        except (OSError, ValueError) as error:
            return 0, {"error": repr(error)[:300]}

    def upload(self, word: str) -> tuple[int, dict]:
        edge = uuid.uuid4().hex
        text = f"Server check note {word}. The {word} ledger lists every harbour crossing.\n"
        body = (
            f"--{edge}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{word}.txt\"\r\n"
            f"Content-Type: text/plain\r\n\r\n{text}\r\n--{edge}--\r\n"
        ).encode()
        return self.call("POST", "/v1/documents", body, f"multipart/form-data; boundary={edge}")

    def status(self, document: str) -> str:
        code, reply = self.call("GET", f"/v1/documents/{document}")
        return str(reply.get("status")) if code == 200 else f"HTTP {code} {reply.get('error', '')}"

    def finds(self, word: str, document: str) -> str | None:
        """None when search returns the document, else what came back."""
        query = json.dumps({"query": f"{word} ledger harbour crossing", "limit": 20}).encode()
        code, reply = self.call("POST", "/v1/search", query, "application/json")
        if code != 200:
            return f"search answered {code}: {reply.get('error')}"
        found = [hit.get("document_id") for hit in reply.get("results", [])]
        return None if document in found else f"search found {len(found)} other results"

    def add(self, word: str) -> str:
        """Upload a document and wait until search returns it."""
        code, reply = self.upload(word)
        if code not in (200, 201, 202):
            raise CheckError(f"upload answered {code}: {reply.get('error')}")
        document = str(reply["document_id"])
        self.wait_searchable(word, document)
        return document

    def wait_searchable(self, word: str, document: str) -> None:
        def ready() -> str | None:
            state = self.status(document)
            if state == "failed":
                raise CheckError(f"document {word} ended as failed")
            return self.finds(word, document) if state == "processed" else f"status {state}"

        wait_for(f"document {word}", INGEST_SECONDS, ready)

    def takes_uploads(self) -> None:
        """Wait for healthy services, then for a new upload to become searchable."""
        wait_for("the stack", RECOVERY_SECONDS, self.unhealthy)
        word, document = f"after{secrets.token_hex(4)}", ""

        def accepted() -> str | None:
            # A service that just crashed can still show as healthy.
            nonlocal document
            code, reply = self.upload(word)
            if code not in (200, 201, 202):
                return f"upload answered {code}: {reply.get('error')}"
            document = str(reply["document_id"])
            return None

        wait_for("a new upload", RECOVERY_SECONDS, accepted)
        self.wait_searchable(word, document)

    def recreate(self) -> None:
        # Not `restart`: that runs every one-shot job at once, before its services.
        self.compose("up", "-d", "--force-recreate", "--wait", "--wait-timeout", str(BOOT_SECONDS))


# --- the checks ---------------------------------------------------------------


def check_tls(stack: Stack) -> str:
    code, _ = stack.call("GET", "/health")
    if code != 200:
        raise CheckError(f"https://{HOST}/health answered {code}")

    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return None

    try:
        with urllib.request.build_opener(Stay).open(f"http://{HOST}/health", timeout=10) as reply:
            raise CheckError(f"plain HTTP answered {reply.status} instead of a redirect")
    except urllib.error.HTTPError as error:
        target = error.headers.get("Location", "")
        if error.code not in (301, 302, 307, 308) or not target.startswith("https://"):
            raise CheckError(f"plain HTTP answered {error.code}") from error
        return f"HTTPS verified, plain HTTP redirects ({error.code})"


def check_ports(before: set[int]) -> str:
    ip = own_ip()
    new = (open_ports(ip) | listening_ports()) - before
    if extra := new - ALLOWED_PORTS:
        raise CheckError(f"unexpected open ports: {sorted(extra)}")
    if missing := {80, 443} - new:
        raise CheckError(f"the scan missed open ports {sorted(missing)}, so it proves nothing")
    return f"only {sorted(new)} opened"


def check_restart(stack: Stack, word: str, document: str) -> str:
    restart_docker()
    started = time.monotonic()
    wait_for("the stack after the restart", BOOT_SECONDS, stack.unhealthy)
    wait_for("search after the restart", 120, lambda: stack.finds(word, document))
    return f"healthy again by itself after {time.monotonic() - started:.0f}s, document still found"


def check_full_disk(stack: Stack, disk: Disk, word: str, document: str) -> str:
    left = disk.fill()
    say(f"disk is full, {left} bytes left")
    outcome, late, late_word = "", "", f"full{secrets.token_hex(4)}"
    try:
        code, reply = stack.upload(late_word)
        if code not in (200, 201, 202):
            outcome = f"upload rejected ({code})"
        else:
            late = str(reply["document_id"])
            end = time.monotonic() + FULL_DISK_SECONDS
            state = "unknown"
            while time.monotonic() < end and state not in ("processed", "failed"):
                time.sleep(5)
                state = stack.status(late)
            outcome = f"upload ended as {state}"
            if state == "processed" and (reason := stack.finds(late_word, late)):
                raise CheckError(f"the full disk lost a document: processed, but {reason}")
            if state not in ("processed", "failed"):
                outcome = f"upload was accepted and still not finished after {FULL_DISK_SECONDS}s ({state})"
        say(outcome)
    finally:
        disk.release()
    try:
        stack.takes_uploads()
        outcome += "; with space again it works by itself"
    except CheckError as error:
        # Expected with Weaviate: a full disk makes it read-only until a restart.
        say(f"with space again: {error}; recreating the containers")
        stack.recreate()
        stack.takes_uploads()
        outcome += "; with space again it works after `docker compose up -d --force-recreate`"
    if reason := stack.finds(word, document):
        raise CheckError(f"the old document is lost after the full disk: {reason}")
    if late:
        state = stack.status(late)
        say(f"the upload made on the full disk is now {state}")
        if state == "processed" and (reason := stack.finds(late_word, late)):
            raise CheckError(f"the full disk lost a document: processed, but {reason}")
        if state not in ("processed", "failed"):
            raise CheckError(f"the upload made on the full disk is stuck as {state}")
        outcome += f", later {state}"
    return f"{outcome}; a new upload and the old document are found"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--throwaway", action="store_true", help="this machine may be destroyed")
    args = parser.parse_args(argv)
    if not (args.throwaway or os.environ.get("GITHUB_ACTIONS") == "true"):
        parser.error("this destroys the machine's Docker state; pass --throwaway on a fresh VM")

    work = Path(tempfile.mkdtemp(prefix="server-check-"))
    disk, stack = Disk(work), Stack(work)
    results: list[tuple[str, bool, str]] = []

    def run(name: str, check) -> None:  # type: ignore[no-untyped-def]
        say(f"check: {name}")
        try:
            results.append((name, True, check()))
        except CheckError as error:
            results.append((name, False, str(error)))
        say(f"{name}: {'passed' if results[-1][1] else 'FAILED'}: {results[-1][2]}")

    try:
        disk.create()
        before = open_ports(own_ip()) | listening_ports()
        say(f"ports open before the stack: {sorted(before)}")
        stack.boot()
        stack.start_proxy()
        word = f"first{secrets.token_hex(4)}"
        document = stack.add(word)
        say("stack is up behind TLS, one document is searchable")
        run("TLS", lambda: check_tls(stack))
        run("exposed ports", lambda: check_ports(before))
        run("restart", lambda: check_restart(stack, word, document))
        run("full disk", lambda: check_full_disk(stack, disk, word, document))
    except CheckError as error:
        results.append(("setup", False, str(error)))
        say(f"setup FAILED: {error}")

    passed = all(ok for _, ok, _ in results)
    if not passed:
        print(stack.compose("ps", "-a", check=False))
        print(stack.compose("logs", "--no-color", "--tail=40", check=False)[-30000:])
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("| Check | Result | Detail |\n| --- | --- | --- |\n")
            for name, ok, detail in results:
                line = " ".join(detail.split())[:300].replace("|", "/")
                handle.write(f"| {name} | {'passed' if ok else '**failed**'} | {line} |\n")
    if passed and (path := os.environ.get("GITHUB_OUTPUT")):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"result={RESULT}\n")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
