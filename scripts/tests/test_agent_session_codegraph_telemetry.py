#!/usr/bin/env python3
"""Every agent session runs CodeGraph with its usage telemetry off.

The codegraph CLI (pinned in mise.toml; omp's codegraph tool runs it) records each command and sends
the counts to telemetry.getcodegraph.com at its next init, index or sync, unless DO_NOT_TRACK or
CODEGRAPH_TELEMETRY=0 is set or `codegraph telemetry off` was run. scripts/agent-session (every host
launcher) exports CODEGRAPH_TELEMETRY=0. A value the caller set is kept.

Technique: as test_agent_session_gcloud_file_logging.py, agent-session launches a stand-in agent that
prints its environment or runs the pinned codegraph by its path; codegraph's own endpoint override
(CODEGRAPH_TELEMETRY_ENDPOINT) points at a listener in this test, under a HOME of the test's own
where no choice is stored. The control runs the same command without agent-session and must reach
the listener, so a quiet listener means codegraph sent nothing, not that it could not send.
"""

from __future__ import annotations

import http.server
import json
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from typing import cast

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts" / "agent-session"
USER = "agent-session-codegraph-telemetry-test-user"


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def pinned_codegraph() -> tuple[str | None, str]:
    """The codegraph whose `--version` prints the version mise.toml pins for github:colbymchenry/codegraph,
    or None, and the reason to skip without it: the version wanted and what was found. The one candidate is
    `mise which codegraph`, else the codegraph on PATH outside any shims directory."""
    pinned = cast(str, tomllib.loads(
        (DOTFILES / "mise.toml").read_text(encoding="utf-8"))["tools"]["github:colbymchenry/codegraph"]["version"])
    wanted = f"the codegraph mise.toml pins is {pinned}"
    found = subprocess.run(["mise", "which", "codegraph"], cwd=DOTFILES, capture_output=True, text=True, check=False) \
        if shutil.which("mise") else None
    if found is not None and found.returncode == 0 and found.stdout.strip():
        candidate: str | None = found.stdout.strip()
    else:
        path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if "shims" not in p)
        candidate = shutil.which("codegraph", path=path)
    if candidate is None:
        return None, f"{wanted}; no codegraph found by mise which or on PATH"
    try:
        version = subprocess.run([candidate, "--version"], capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, f"{wanted}; {candidate} --version did not run: {error}"
    printed = version.stdout.strip()
    if version.returncode != 0 or not printed:
        output = printed or version.stderr.strip() or "nothing"
        return None, f"{wanted}; {candidate} --version exited {version.returncode} and printed {output}"
    return (candidate if printed == pinned else None), f"{wanted}; {candidate} prints {printed}"


CODEGRAPH, CODEGRAPH_SKIP = pinned_codegraph()


class Listener:
    """An HTTP server on 127.0.0.1 that records each POST body."""

    def __init__(self) -> None:
        self.posts: list[bytes] = []
        posts = self.posts

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (the http.server name)
                posts.append(self.rfile.read(int(self.headers.get("content-length", "0"))))
                self.send_response(204)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}/v1/events"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class AgentSessionCodegraphTelemetry(unittest.TestCase):
    root: Path
    base: dict[str, str]

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-session-codegraph-telemetry-"))
        self.addCleanup(shutil.rmtree, self.root)
        dotfiles = self.root / "dotfiles"
        (dotfiles / "scripts").mkdir(parents=True)
        (dotfiles / "shims").mkdir()
        (dotfiles / "agent-spend").mkdir()
        executable(dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        if (DOTFILES / "scripts" / "agent-spend-env.sh").exists():
            shutil.copy(DOTFILES / "scripts" / "agent-spend-env.sh", dotfiles / "scripts" / "agent-spend-env.sh")
        nvme = self.root / "nvme" / USER
        nvme.mkdir(parents=True)
        self.base = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "USER": USER,
            "DOTFILES_DIR": str(dotfiles),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "AGENT_SESSION_NVME_HOME": str(nvme),
        }
        for name in ("CODEGRAPH_TELEMETRY", "DO_NOT_TRACK", "CODEGRAPH_TELEMETRY_ENDPOINT"):
            self.base.pop(name, None)

    def launch(self, body: str, env: dict[str, str] | None = None) -> str:
        agent = self.root / "omp"
        executable(agent, body)
        result = subprocess.run([str(SCRIPT), str(agent)], env={**self.base, **(env or {})}, cwd=self.root,
                                capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_the_session_exports_telemetry_off(self) -> None:
        out = self.launch('printf "TELEMETRY=%s\\n" "${CODEGRAPH_TELEMETRY-<unset>}"')
        self.assertIn("TELEMETRY=0", out.splitlines())

    def test_a_value_the_caller_set_is_kept(self) -> None:
        out = self.launch('printf "TELEMETRY=%s\\n" "${CODEGRAPH_TELEMETRY-<unset>}"', {"CODEGRAPH_TELEMETRY": "1"})
        self.assertIn("TELEMETRY=1", out.splitlines())

    @unittest.skipUnless(CODEGRAPH, CODEGRAPH_SKIP)
    def test_a_codegraph_index_in_a_session_sends_nothing_and_without_it_sends_its_event(self) -> None:
        assert CODEGRAPH is not None
        listener = Listener()
        self.addCleanup(listener.close)
        project = self.root / "project"
        project.mkdir()
        (project / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        command = f"{shlex.quote(CODEGRAPH)} init {shlex.quote(str(project))}"
        endpoint = {"CODEGRAPH_TELEMETRY_ENDPOINT": listener.endpoint}

        self.launch(command, endpoint)
        self.assertEqual(listener.posts, [], "codegraph sent telemetry from an agent session")
        self.assertFalse((self.root / ".codegraph").exists(), "codegraph recorded usage in an agent session")

        # The control: the same index, another HOME with no stored choice, no agent-session.
        shutil.rmtree(project / ".codegraph", ignore_errors=True)
        other_home = self.root / "control-home"
        other_home.mkdir()
        result = subprocess.run(["bash", "-c", command], env={**self.base, **endpoint, "HOME": str(other_home)},
                                capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        events = [event["event"] for body in listener.posts for event in json.loads(body)["events"]]
        self.assertIn("index", events, f"the control sent nothing, so the check above could not fail: {result.stderr}")


if __name__ == "__main__":
    unittest.main()
