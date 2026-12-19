#!/usr/bin/env python3
"""scripts/envoy_client gives each request a credential when the envoy.json names no bearer.

unit-health-watch imports this client; six more watches did until INFRA-2397 deleted them
(load-swap-watch, disk-fill-watch, omp-dup-watch, omp-login-watch, src-symlink-watch and
envoy-role-holder-watch). Each ran as a
systemd user unit, whose environment holds only what its unit file sets, and this machine's
envoy.json names no token, so every message they sent reached the Envoy hub with no credential.
They were silent through the day whose 807 untokened sends were counted — a watch speaks only on
a fault — which is why they are not in that count and why they are exactly the senders that must
carry a token before the hub starts refusing (dispatch://INFRA-7414).

Technique: the client runs in a process of its own with PATH and HOME and nothing else, as a
unit's does, against a real HTTP listener on 127.0.0.1 that records each request's headers. A
stub stands in for shims/dispatch and records what it was asked and the broker route it was
given.
"""

from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPTS = DOTFILES / "scripts"
TOPIC = "notifications.role.superfan-cloud"
ROUTE = (
    "export AGENT_SECRETS_URL=https://broker.example\n"
    "export AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
    "export AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-vm\n"
)

CREDENTIAL_STUB = r"""
printf '%s\0' "$@" >>"$STUB_ARGV"
printf 'AGENT_SECRETS_MACHINE_IDENTITY=%s\n' "${AGENT_SECRETS_MACHINE_IDENTITY-<unset>}" >>"$STUB_ENV"
printf 'AGENT_SECRETS_MACHINE_AUDIENCE=%s\n' "${AGENT_SECRETS_MACHINE_AUDIENCE-<unset>}" >>"$STUB_ENV"
case "${STUB_EXIT:-0}" in
    0) printf 'Authorization: DPoP tok\nDPoP: proof\n' ;;
    3) echo "this machine has no broker route and no bearer" >&2 ;;
    *) echo "the broker refused the trade" >&2 ;;
esac
exit "${STUB_EXIT:-0}"
"""

# What a watch does: build the client and publish one notice. argv is the scripts directory and
# the topic, so nothing of this test process reaches the child but PATH, HOME and the stubs.
RUNNER = """
import sys
sys.path.insert(0, sys.argv[1])
import envoy_client
client = envoy_client.Envoy(timeout=20, log=lambda message: print(message, file=sys.stderr))
print("sent" if client.publish(sys.argv[2], "a notice") else "not sent")
"""


class Listener:
    """An HTTP server on 127.0.0.1 that records each request's path and headers."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []
        requests = self.requests

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (the http.server name)
                length = int(self.headers.get("content-length", "0"))
                if length:
                    _ = self.rfile.read(length)
                requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                body = b'{"event_id":"e1"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                _ = self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url: str = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class EnvoyClientCredential(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.addCleanup(self.temp_dir.cleanup)
        self.home = self.root / "home"
        self.home.mkdir()
        self.listener = Listener()
        self.addCleanup(self.listener.close)
        stubs = self.root / "bin"
        stubs.mkdir()
        self.dispatch = stubs / "dispatch"
        _ = self.dispatch.write_text(f"#!/bin/bash\nset -euo pipefail\n{CREDENTIAL_STUB}\n", encoding="utf-8")
        self.dispatch.chmod(self.dispatch.stat().st_mode | stat.S_IEXEC)
        self.argv = self.root / "credential.argv"
        self.seen = self.root / "credential.env"
        self.profile = self.root / "profile.d-agent-secrets.sh"
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        self.write_config(url=self.listener.url)
        # A unit's own environment: PATH and HOME. The route files are this tree's, so the test
        # reads them and never the machine's own.
        self.env: dict[str, str] = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "DOTFILES_AGENT_SECRETS_PROFILE": str(self.profile),
            "DOTFILES_AGENT_SECRETS_ENV_LOCAL": str(self.root / "no-env-local"),
            "ENVOY_CREDENTIAL_COMMAND": str(self.dispatch),
            "STUB_ARGV": str(self.argv),
            "STUB_ENV": str(self.seen),
        }

    def write_config(self, **envoy: object) -> None:
        path = self.home / ".config" / "legion" / "envoy.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"envoy": {"enabled": True, **envoy}}), encoding="utf-8")

    def publish(self, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", RUNNER, str(SCRIPTS), TOPIC],
            capture_output=True,
            text=True,
            env={**self.env, **extra},
            cwd=self.root,
            check=False,
            timeout=120,
        )

    def credential_argv(self) -> list[str]:
        if not self.argv.exists():
            return []
        return self.argv.read_text(encoding="utf-8").split("\0")[:-1]

    def credential_saw(self) -> dict[str, str]:
        if not self.seen.exists():
            return {}
        return dict(line.split("=", 1) for line in self.seen.read_text(encoding="utf-8").splitlines())

    def test_a_watchs_message_carries_the_credential_it_traded_with_the_machines_route(self) -> None:
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "sent", result.stderr)
        self.assertEqual(len(self.listener.requests), 1, self.listener.requests)
        path, headers = self.listener.requests[0]
        self.assertEqual(path, "/v1/messages/publish")
        self.assertEqual(headers.get("authorization"), "DPoP tok")
        self.assertEqual(headers.get("dpop"), "proof")
        self.assertEqual(self.credential_argv(), [
            "envoy-credential", "--method", "POST", "--url", f"{self.listener.url}/v1/messages/publish",
        ])
        # The route came from the profile file: a unit's environment holds PATH and HOME alone.
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_MACHINE_IDENTITY"], "metadata")
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_MACHINE_AUDIENCE"], "agent-secrets-vm")

    def test_a_machine_with_no_credential_sends_as_before_and_says_why(self) -> None:
        """The control: with no credential to be had the notice still goes, with no Authorization
        header, and the reason is on stderr once."""
        result = self.publish(STUB_EXIT="3")
        self.assertEqual(result.stdout.strip(), "sent", result.stderr)
        _, headers = self.listener.requests[0]
        self.assertNotIn("authorization", headers)
        self.assertIn("carries no credential", result.stderr)
        self.assertIn("this machine has no broker route and no bearer", result.stderr)

    def test_a_credential_that_could_not_be_minted_sends_nothing(self) -> None:
        result = self.publish(STUB_EXIT="1")
        self.assertEqual(result.stdout.strip(), "not sent", result.stderr)
        self.assertEqual(self.listener.requests, [])
        self.assertIn("could not be minted", result.stderr)
        self.assertIn("envoy-credential exited 1", result.stderr)

    def test_a_session_trades_under_its_own_session(self) -> None:
        session = "01a24497-6c2d-7bb3-9f3a-5f5b2d4a1c77"
        result = self.publish(OMP_SESSION_ID=session)
        self.assertEqual(result.stdout.strip(), "sent", result.stderr)
        self.assertEqual(self.credential_argv()[-2:], ["--session", session])

    def test_a_configured_bearer_is_sent_and_no_credential_is_traded(self) -> None:
        self.write_config(url=self.listener.url, token="file-token-1")
        result = self.publish()
        self.assertEqual(result.stdout.strip(), "sent", result.stderr)
        _, headers = self.listener.requests[0]
        self.assertEqual(headers.get("authorization"), "Bearer file-token-1")
        self.assertEqual(self.credential_argv(), [])


if __name__ == "__main__":
    _ = unittest.main()
