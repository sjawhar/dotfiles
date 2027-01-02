#!/usr/bin/env python3
"""scripts/envoy send and notify: who the message says it is from, and how the body is given.

With no flag the sender is derived from the environment: an agent harness's session marker
stamps source=agent and that session's id as source_session. A leading `--source envoy` stamps
source=envoy and never a source_session, whatever the environment holds, so an automated notice
does not show as the session that happened to run it (the inbox renders the sender as
`source_session ?? source`). envoy is the only value a caller may assert. `notify` is that send,
for the timers that post such notices.

A session marker in the environment also decides how the body may be given: an agent session
must pass it through --message-file (a path, or - for stdin), never as a command-line word,
because the shell expands backticks and $(...) in that word before envoy sees it. A person at a
terminal, with no marker, keeps the positional form.

Technique: stub `curl` first on PATH; it records its argv NUL-separated and answers as the
listener would, so each test reads back the URL and the JSON body the script posted.
"""

from __future__ import annotations

import json
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
ENVOY = DOTFILES / "scripts" / "envoy"
ENVOY_URL = "http://envoy.test:9020"
TOPIC = "notifications.role.example-watch"

CURL_STUB = r"""
printf '%s\0' "$@" > "$CURL_LOG"
body="${CURL_BODY-}"
[ -n "$body" ] || body='{"ok":true}'
printf '%s\n' "$body"
# The status, where the caller asks for it as scripts/envoy does (-w '\n%{http_code}').
for arg in "$@"; do
    if [ "$arg" = '\n%{http_code}' ]; then printf '\n%s' "${CURL_STATUS:-200}"; fi
done
"""

CREDENTIAL_STUB = r"""
echo "this machine holds no Envoy credential" >&2
exit 3
"""


def write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def link_bun(directory: Path) -> None:
    bun = shutil.which("bun")
    assert bun is not None, "bun is required"
    (directory / "bun").symlink_to(bun)


class EnvoySend(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        stub_dir = root / "bin"
        stub_dir.mkdir()
        write_stub(stub_dir, "curl", CURL_STUB)
        write_stub(stub_dir, "credential", CREDENTIAL_STUB)
        link_bun(stub_dir)
        self.curl_log = root / "curl.argv"
        self.env = {
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "HOME": str(root),
            "HOSTNAME": "example-host-test",
            "ENVOY_URL": ENVOY_URL,
            "CURL_LOG": str(self.curl_log),
            "ENVOY_CREDENTIAL_COMMAND": str(stub_dir / "credential"),
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def send(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return self.envoy("send", *args, **extra)

    def envoy(
        self, *args: str, stdin: str | None = None, **extra: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(ENVOY), *args],
            input=stdin,
            capture_output=True,
            text=True,
            env={**self.env, **extra},
            check=False,
            timeout=30,
        )

    def posted(self) -> tuple[str, dict[str, str]]:
        argv = self.curl_log.read_text(encoding="utf-8").split("\0")[:-1]
        url = argv[argv.index("POST") + 1]
        body = json.loads(argv[argv.index("-d") + 1])
        return url, body

    def test_source_envoy_publishes_as_envoy_without_a_session(self) -> None:
        result = self.send("--source", "envoy", TOPIC, "daily notice")
        self.assertEqual(result.returncode, 0, result.stderr)
        url, body = self.posted()
        self.assertEqual(url, f"{ENVOY_URL}/v1/messages/publish")
        self.assertEqual(body, {"topic": TOPIC, "message": "daily notice", "source": "envoy"})

    def test_source_envoy_drops_an_inherited_session_id(self) -> None:
        for marker in ("OMP_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
            with self.subTest(marker=marker):
                result = self.send(
                    "--source", "envoy", "--message-file", "-", TOPIC,
                    stdin="daily notice", **{marker: "x"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                _, body = self.posted()
                self.assertEqual(body["source"], "envoy")
                self.assertNotIn("source_session", body)

    def test_source_refuses_any_value_but_envoy(self) -> None:
        result = self.send("--source", "human", TOPIC, "daily notice")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("--source accepts only envoy", result.stderr)
        self.assertFalse(self.curl_log.exists(), "nothing may be posted")

    def test_without_the_flag_an_agent_session_sends_as_itself(self) -> None:
        result = self.send("--message-file", "-", TOPIC, stdin="hello", OMP_SESSION_ID="x")
        self.assertEqual(result.returncode, 0, result.stderr)
        url, body = self.posted()
        self.assertEqual(url, f"{ENVOY_URL}/v1/messages/publish")
        self.assertEqual(body["message"], "hello")
        self.assertEqual(body["source"], "agent")
        self.assertEqual(body["source_session"], "x")

    def test_a_session_address_is_sent_to_that_session_not_published(self) -> None:
        for target in (
            "01a27c74-ab7d-718f-b08c-01a5d5e21ec2",
            "subagent~MDFhMjdjNzQtYWI3ZC03MThmLWIwOGMtMDFhNWQ1ZTIxZWMy~01a2cc83-e9ad-7379-9209-2583f91331ee",
        ):
            with self.subTest(target=target):
                self.curl_log.unlink(missing_ok=True)
                result = self.send("--message-file", "-", target, stdin="hello", OMP_SESSION_ID="x")
                self.assertEqual(result.returncode, 0, result.stderr)
                url, body = self.posted()
                self.assertEqual(url, f"{ENVOY_URL}/v1/messages/send")
                self.assertEqual(body["target_session"], target)
                self.assertNotIn("topic", body)

    def test_a_malformed_subagent_address_is_published_as_a_topic(self) -> None:
        target = "subagent~not base64~01a2cc83-e9ad-7379-9209-2583f91331ee"
        result = self.send("--message-file", "-", target, stdin="hello", OMP_SESSION_ID="x")
        self.assertEqual(result.returncode, 0, result.stderr)
        url, body = self.posted()
        self.assertEqual(url, f"{ENVOY_URL}/v1/messages/publish")
        self.assertEqual(body["topic"], target)

    def test_notify_publishes_as_envoy_whatever_session_runs_it(self) -> None:
        result = self.envoy(
            "notify", "--message-file", "-", TOPIC, stdin="daily notice", OMP_SESSION_ID="x"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        url, body = self.posted()
        self.assertEqual(url, f"{ENVOY_URL}/v1/messages/publish")
        self.assertEqual(body, {"topic": TOPIC, "message": "daily notice", "source": "envoy"})

    def test_an_agent_session_may_not_give_the_body_on_the_command_line(self) -> None:
        for marker in ("OMP_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "OMPCODE", "CLAUDECODE"):
            for args in (
                ("send", TOPIC, "hello"),
                ("send", "--source", "envoy", TOPIC, "hello"),
                ("notify", TOPIC, "hello"),
                ("broadcast", "hello"),
            ):
                with self.subTest(marker=marker, args=args):
                    result = self.envoy(*args, **{marker: "x"})
                    self.assertEqual(result.returncode, 2, result.stdout)
                    lines = result.stderr.strip().splitlines()
                    self.assertEqual(len(lines), 1, result.stderr)
                    self.assertIn(f"({marker} is set)", lines[0])
                    self.assertIn("--message-file", lines[0])
                    self.assertFalse(self.curl_log.exists(), "nothing may be posted")

    def test_a_person_at_a_terminal_keeps_the_command_line_body(self) -> None:
        result = self.send(TOPIC, "hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        _, body = self.posted()
        self.assertEqual(body, {"topic": TOPIC, "message": "hello", "source": "human"})

    def test_an_agent_session_sends_a_file_body_verbatim(self) -> None:
        body_file = Path(self.temp_dir.name) / "message.txt"
        text = "line one\n`hostname` and $(id) are text\n"
        body_file.write_text(text, encoding="utf-8")
        for source in (["--message-file", str(body_file)], ["--message-file", "-"]):
            with self.subTest(source=source[1]):
                self.curl_log.unlink(missing_ok=True)
                result = self.send(
                    *source, TOPIC,
                    stdin=text if source[1] == "-" else None,
                    OMP_SESSION_ID="x",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                _, posted = self.posted()
                self.assertEqual(posted["message"], text)

    def test_notify_needs_a_topic_and_a_message(self) -> None:
        for args in ((TOPIC,), (TOPIC, "a", "b")):
            with self.subTest(args=args):
                result = self.envoy("notify", *args)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("Usage: envoy notify <topic> <message>", result.stderr)
                self.assertFalse(self.curl_log.exists(), "nothing may be posted")

    def test_a_role_message_the_listener_kept_fails_as_undelivered(self) -> None:
        kept = '{"event_id":"e1","kept":true,"kept_reason":"holder_lapsed","kept_until":1}'
        for args in (("send", "--source", "envoy"), ("notify",)):
            with self.subTest(args=args):
                result = self.envoy(
                    *args, "--message-file", "-", TOPIC,
                    stdin="daily notice", CURL_STATUS="202", CURL_BODY=kept,
                )
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertIn("answered POST /v1/messages/publish with HTTP 202, not 200", result.stderr)
                self.assertIn('"kept_reason":"holder_lapsed"', result.stderr)

    def test_a_message_a_session_took_prints_the_answer(self) -> None:
        result = self.envoy("notify", "--message-file", "-", TOPIC, stdin="daily notice")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"ok":true}\n')


class EnvoyStall(unittest.TestCase):
    """A listener that takes the connection and never answers, against the real curl."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        bin_dir = Path(self.temp_dir.name) / "bin"
        bin_dir.mkdir()
        link_bun(bin_dir)
        write_stub(bin_dir, "credential", CREDENTIAL_STUB)
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": self.temp_dir.name,
            "HOSTNAME": "example-host-test",
            "ENVOY_URL": f"http://127.0.0.1:{self.listener.getsockname()[1]}",
            "ENVOY_MAX_TIME": "2",
            "ENVOY_CREDENTIAL_COMMAND": str(bin_dir / "credential"),
        }

    def tearDown(self) -> None:
        self.listener.close()
        self.temp_dir.cleanup()

    def test_a_send_to_a_listener_that_never_answers_fails_instead_of_hanging(self) -> None:
        for args in (("send", TOPIC, "hello"), ("notify", TOPIC, "daily notice")):
            with self.subTest(args=args):
                started = time.monotonic()
                try:
                    result = subprocess.run(
                        [str(ENVOY), *args], capture_output=True, text=True, env=self.env, check=False, timeout=20
                    )
                except subprocess.TimeoutExpired:
                    self.fail("the send was still waiting on the listener after 20 s")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("failed POST /v1/messages/publish", result.stderr)
                self.assertLess(time.monotonic() - started, 20)


if __name__ == "__main__":
    unittest.main()
