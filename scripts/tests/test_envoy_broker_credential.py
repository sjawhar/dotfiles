#!/usr/bin/env python3
"""scripts/envoy gives each listener request a credential when the configuration names no bearer.

The case that matters is the one no person ever sees: a systemd timer's send. Four user units on
sami-devbox run `envoy send --source envoy --message-file - <session>` every fifteen minutes with
`Environment=PATH` and nothing else, and 128 of the 174 credential-less sends this script made in
a day were theirs. Such a run has no bearer in its envoy.json, no session
marker, and none of the machine's broker route, which lives in /etc/profile.d/agent-secrets.sh
and is read only by a login shell. The script must read that file itself, ask the Dispatch CLI
for a credential bound to the exact method and URL curl is about to call, and send it.

Technique: a real HTTP listener on 127.0.0.1 records each request's method, path and headers,
against the real curl; a stub stands in for shims/dispatch (ENVOY_CREDENTIAL_COMMAND) and records
the arguments and the broker route it was given. The last class swaps curl for a stub, to read
the argv the script built: a token may never be in one (scripts/AGENTS.md). The broker URL comes
from agent-secrets/broker-url.sh, which reads an overlay env.sh fixture under a scratch DOTFILES_DIR.
"""

from __future__ import annotations

import http.server
import json
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import cast

DOTFILES = Path(__file__).resolve().parents[2]
ENVOY = DOTFILES / "scripts" / "envoy"
TARGET = "01a220d7-7e15-7561-b708-2cfe79bb2c60"
SESSION = "01a24497-6c2d-7bb3-9f3a-5f5b2d4a1c77"
WOKEN = "01a2b0c5-0000-7000-8000-00000000b0c5"
ROUTE = (
    "export AGENT_SECRETS_URL=https://broker.example\n"
    "export AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
    "export AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-vm\n"
)

CREDENTIAL_STUB = r"""
printf '%s\0' "$@" >>"$STUB_ARGV"
printf 'AGENT_SECRETS_MACHINE_IDENTITY=%s\n' "${AGENT_SECRETS_MACHINE_IDENTITY-<unset>}" >>"$STUB_ENV"
printf 'AGENT_SECRETS_MACHINE_AUDIENCE=%s\n' "${AGENT_SECRETS_MACHINE_AUDIENCE-<unset>}" >>"$STUB_ENV"
printf 'AGENT_SECRETS_SESSION=%s\n' "${AGENT_SECRETS_SESSION-<unset>}" >>"$STUB_ENV"
printf 'AGENT_SECRETS_URL=%s\n' "${AGENT_SECRETS_URL-<unset>}" >>"$STUB_ENV"
case "${STUB_EXIT:-0}" in
    0) printf 'Authorization: DPoP tok\nDPoP: proof\n' ;;
    3) echo "this machine has no broker route and no bearer" >&2 ;;
    *) echo "the broker refused the trade" >&2 ;;
esac
exit "${STUB_EXIT:-0}"
"""

CURL_STUB = r"""
printf '%s\0' "$@" >>"$CURL_LOG"
prev=""
for a in "$@"; do
    if [ "$prev" = -H ] && [ "${a#@}" != "$a" ]; then cat "${a#@}" >>"$CURL_HEADERS"; fi
    prev="$a"
done
echo '{"ok":true}'
for a in "$@"; do
    if [ "$a" = '\n%{http_code}' ]; then printf '\n200'; fi
done
"""


def write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    _ = path.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def link_bun(directory: Path) -> None:
    bun = shutil.which("bun")
    assert bun is not None, "bun is required"
    (directory / "bun").symlink_to(bun)


OVERLAY_URL = "https://broker.example.com"


def overlay_checkout(root: Path, env_sh: str | None) -> Path:
    """A DOTFILES_DIR for agent-secrets/broker-url.sh: a link to scripts/overlay-env.sh and, unless
    env_sh is None, the private overlay's env.sh."""
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "overlay-env.sh").symlink_to(DOTFILES / "scripts" / "overlay-env.sh")
    if env_sh is not None:
        env = root / ".secrets" / "dotfiles" / "env.sh"
        env.parent.mkdir(parents=True)
        _ = env.write_text(env_sh, encoding="utf-8")
    return root


class Listener:
    """An HTTP server on 127.0.0.1 that records each request's method, path and headers, and
    each request's body apart."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.bodies: list[bytes] = []
        requests = self.requests
        bodies = self.bodies

        class Handler(http.server.BaseHTTPRequestHandler):
            def record(self, method: str) -> None:
                length = int(self.headers.get("content-length", "0"))
                bodies.append(self.rfile.read(length) if length else b"")
                requests.append((method, self.path, {k.lower(): v for k, v in self.headers.items()}))
                body = b"[]" if self.path.endswith("/v1/sessions") else b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                _ = self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                self.record("GET")

            def do_POST(self) -> None:  # noqa: N802
                self.record("POST")

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url: str = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class CredentialCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.addCleanup(self.temp_dir.cleanup)
        self.home = self.root / "home"
        self.home.mkdir()
        self.stubs = self.root / "bin"
        self.stubs.mkdir()
        write_stub(self.stubs, "dispatch", CREDENTIAL_STUB)
        link_bun(self.stubs)
        self.argv = self.root / "credential.argv"
        self.seen = self.root / "credential.env"
        self.profile = self.root / "profile.d-agent-secrets.sh"
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        self.dotfiles = overlay_checkout(self.root / "dotfiles", f"AGENT_SECRETS_URL={OVERLAY_URL}\n")
        self.env: dict[str, str] = {
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "HOME": str(self.home),
            "DOTFILES_DIR": str(self.dotfiles),
            "DOTFILES_AGENT_SECRETS_PROFILE": str(self.profile),
            "DOTFILES_AGENT_SECRETS_ENV_LOCAL": str(self.root / "no-env-local"),
            "ENVOY_CREDENTIAL_COMMAND": str(self.stubs / "dispatch"),
            "STUB_ARGV": str(self.argv),
            "STUB_ENV": str(self.seen),
        }

    def write_config(self, **envoy: object) -> None:
        path = self.home / ".config" / "legion" / "envoy.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"envoy": {"enabled": True, **envoy}}), encoding="utf-8")

    def envoy(self, *args: str, stdin: str | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(ENVOY), *args],
            input=stdin,
            capture_output=True,
            text=True,
            env={**self.env, **extra},
            cwd=self.root,
            check=False,
            timeout=60,
        )

    def credential_argv(self) -> list[str]:
        if not self.argv.exists():
            return []
        return self.argv.read_text(encoding="utf-8").split("\0")[:-1]

    def credential_saw(self) -> dict[str, str]:
        if not self.seen.exists():
            return {}
        return dict(line.split("=", 1) for line in self.seen.read_text(encoding="utf-8").splitlines())


class TimerSend(CredentialCase):
    """`envoy send --source envoy --message-file - <session>`, as the four units run it."""

    def setUp(self) -> None:
        super().setUp()
        self.listener = Listener()
        self.addCleanup(self.listener.close)
        self.write_config(url=self.listener.url)

    def send(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return self.envoy(
            "send", "--source", "envoy", "--message-file", "-", *args, stdin="OWNER-COVER-TICK", **extra
        )

    def test_a_timers_send_carries_the_credential_it_traded_with_the_machines_route(self) -> None:
        result = self.send(TARGET)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.listener.requests), 1, self.listener.requests)
        method, path, headers = self.listener.requests[0]
        self.assertEqual((method, path), ("POST", "/v1/messages/send"))
        self.assertEqual(headers.get("authorization"), "DPoP tok")
        self.assertEqual(headers.get("dpop"), "proof")
        self.assertEqual(self.credential_argv(), [
            "envoy-credential", "--method", "POST", "--url", f"{self.listener.url}/v1/messages/send",
        ])
        self.assertNotIn("--session", self.credential_argv())
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_MACHINE_IDENTITY"], "metadata")
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_MACHINE_AUDIENCE"], "agent-secrets-vm")
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_URL"], OVERLAY_URL)
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_SESSION"], "<unset>")

    def test_without_the_overlay_the_send_trades_with_the_machines_profile_route(self) -> None:
        """No overlay env.sh: the send still trades, with the URL of the machine's route file;
        nothing names the overlay's broker. (envoy reads the route quietly, so broker-url.sh's line
        on the missing overlay is not in its stderr.)"""
        no_overlay = overlay_checkout(self.root / "no-overlay", None)
        result = self.send(TARGET, DOTFILES_DIR=str(no_overlay))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.listener.requests), 1, self.listener.requests)
        self.assertEqual(self.listener.requests[0][2].get("authorization"), "DPoP tok")
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_URL"], "https://broker.example")

    def test_a_machine_with_no_credential_sends_as_before_and_says_why(self) -> None:
        """The control for the test above: with the same send and no credential to be had, the
        message still goes, with no Authorization header, and the reason is on stderr."""
        result = self.send(TARGET, STUB_EXIT="3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.listener.requests), 1, self.listener.requests)
        _, _, headers = self.listener.requests[0]
        self.assertNotIn("authorization", headers)
        self.assertIn("carries no credential", result.stderr)
        self.assertIn("this machine has no broker route and no bearer", result.stderr)

    def test_a_credential_that_could_not_be_minted_sends_nothing(self) -> None:
        """The other control: a machine that has a credential and cannot mint one now must not
        send the message unauthenticated, because the hub would refuse it later with no record
        of who sent it."""
        result = self.send(TARGET, STUB_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.listener.requests, [])
        self.assertIn("could not be minted", result.stderr)
        self.assertIn("exited 1", result.stderr)
        self.assertIn("the broker refused the trade", result.stderr)

    def test_a_caller_with_only_a_machine_identity_gets_the_overlays_broker_url(self) -> None:
        """A caller that sets AGENT_SECRETS_MACHINE_IDENTITY brings its own route, so the machine's
        route file is not read (its audience does not reach the trade); the broker URL still comes
        from the overlay, through broker-url.sh. Without the overlay there is no URL, and envoy says
        nothing about it: the session launcher says once per launch that the overlay is missing."""
        result = self.send(TARGET, AGENT_SECRETS_MACHINE_IDENTITY="caller-identity")
        self.assertEqual(result.returncode, 0, result.stderr)
        saw = self.credential_saw()
        self.assertEqual((saw["AGENT_SECRETS_URL"], saw["AGENT_SECRETS_MACHINE_IDENTITY"],
                          saw["AGENT_SECRETS_MACHINE_AUDIENCE"]), (OVERLAY_URL, "caller-identity", "<unset>"))
        self.seen.unlink()
        no_overlay = overlay_checkout(self.root / "no-overlay", None)
        result = self.send(TARGET, AGENT_SECRETS_MACHINE_IDENTITY="caller-identity", DOTFILES_DIR=str(no_overlay))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_URL"], "<unset>")
        self.assertNotIn("private overlay", result.stderr)

    def test_a_session_trades_under_its_own_session(self) -> None:
        result = self.envoy(
            "send", "--message-file", "-", TARGET, stdin="a message", OMP_SESSION_ID=SESSION
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.credential_argv(), [
            "envoy-credential", "--method", "POST", "--url", f"{self.listener.url}/v1/messages/send",
            "--session", SESSION,
        ])

    def test_a_command_with_only_dispatch_session_id_trades_and_sends_under_it(self) -> None:
        """A session pod's agent-start sets DISPATCH_SESSION_ID for a command that is not omp,
        such as a schedule's run in a session pod, where the broker refuses a trade that names no
        session. With neither harness variable set, the script names it last."""
        result = self.envoy(
            "send", "--message-file", "-", TARGET, stdin="a message", DISPATCH_SESSION_ID=SESSION
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.credential_argv(), [
            "envoy-credential", "--method", "POST", "--url", f"{self.listener.url}/v1/messages/send",
            "--session", SESSION,
        ])
        payload = cast(dict[str, object], json.loads(self.listener.bodies[0]))
        self.assertEqual((payload["source"], payload["source_session"]), ("agent", SESSION))

    def test_a_sessionless_send_hands_agent_secrets_session_to_the_credential_command(self) -> None:
        """A box's restart waker sends `--source envoy` with AGENT_SECRETS_SESSION naming the
        session it wakes. For a request that acts as no session, the Dispatch CLI trades the
        machine under that variable (tradeSession, packages/cipher-client/src/environment.ts in
        sjawhar/legion), so the script hands the variable on and adds neither a --session nor a
        source_session: the hub still records a notice from the platform, from no session."""
        result = self.send(TARGET, AGENT_SECRETS_SESSION=WOKEN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.credential_argv(), [
            "envoy-credential", "--method", "POST", "--url", f"{self.listener.url}/v1/messages/send",
        ])
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_SESSION"], WOKEN)
        payload = cast(dict[str, object], json.loads(self.listener.bodies[0]))
        self.assertEqual(payload["source"], "envoy")
        self.assertNotIn("source_session", payload)

    def test_a_read_with_no_harness_session_hands_agent_secrets_session_on(self) -> None:
        """The waker's other call, `envoy ps --json`, from the runner's environment: no
        OMP_SESSION_ID and no CLAUDE_CODE_SESSION_ID."""
        result = self.envoy("ps", "--json", AGENT_SECRETS_SESSION=WOKEN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.credential_argv(), [
            "envoy-credential", "--method", "GET", "--url", f"{self.listener.url}/v1/sessions",
        ])
        self.assertEqual(self.credential_saw()["AGENT_SECRETS_SESSION"], WOKEN)

    def test_a_send_that_names_its_session_trades_under_it_whatever_the_variable_says(self) -> None:
        """The control: a message that names a source_session trades under that session, whose
        --session the Dispatch CLI puts before AGENT_SECRETS_SESSION, and stamps it."""
        result = self.envoy(
            "send", "--message-file", "-", TARGET, stdin="a message",
            OMP_SESSION_ID=SESSION, AGENT_SECRETS_SESSION=WOKEN,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.credential_argv(), [
            "envoy-credential", "--method", "POST", "--url", f"{self.listener.url}/v1/messages/send",
            "--session", SESSION,
        ])
        payload = cast(dict[str, object], json.loads(self.listener.bodies[0]))
        self.assertEqual((payload["source"], payload["source_session"]), ("agent", SESSION))

    def test_a_read_trades_under_the_shells_own_session(self) -> None:
        result = self.envoy("ps", "--json", OMP_SESSION_ID=SESSION)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.credential_argv(), [
            "envoy-credential", "--method", "GET", "--url", f"{self.listener.url}/v1/sessions",
            "--session", SESSION,
        ])
        self.assertEqual(self.listener.requests[0][0], "GET")

    def test_a_read_with_only_dispatch_session_id_trades_under_it(self) -> None:
        """The read side of the DISPATCH_SESSION_ID fallback: `envoy ps --json` from a command
        that is not omp, whose environment holds neither OMP_SESSION_ID nor
        CLAUDE_CODE_SESSION_ID. A send names the trade's session itself, from the message's
        sender, so only a read takes the session the script reads when it starts."""
        self.assertFalse({"OMP_SESSION_ID", "CLAUDE_CODE_SESSION_ID"} & self.env.keys())
        result = self.envoy("ps", "--json", DISPATCH_SESSION_ID=SESSION)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.credential_argv(), [
            "envoy-credential", "--method", "GET", "--url", f"{self.listener.url}/v1/sessions",
            "--session", SESSION,
        ])

    def test_a_configured_bearer_is_sent_and_no_credential_is_traded(self) -> None:
        self.write_config(url=self.listener.url, token="file-token-1")
        result = self.send(TARGET)
        self.assertEqual(result.returncode, 0, result.stderr)
        _, _, headers = self.listener.requests[0]
        self.assertEqual(headers.get("authorization"), "Bearer file-token-1")
        self.assertEqual(self.credential_argv(), [])


class CredentialArgv(CredentialCase):
    """The headers reach curl through a file descriptor, never an argv."""

    def test_the_credential_is_never_in_an_argv(self) -> None:
        write_stub(self.stubs, "curl", CURL_STUB)
        curl_log = self.root / "curl.argv"
        headers = self.root / "curl.headers"
        self.write_config(url="http://listener.test:9020")
        result = self.envoy(
            "send", "--source", "envoy", "--message-file", "-", TARGET, stdin="a notice",
            CURL_LOG=str(curl_log), CURL_HEADERS=str(headers),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            headers.read_text(encoding="utf-8").splitlines(), ["Authorization: DPoP tok", "DPoP: proof"]
        )
        self.assertNotIn("DPoP tok", curl_log.read_text(encoding="utf-8"))
        self.assertNotIn("DPoP: proof", curl_log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    _ = unittest.main()
