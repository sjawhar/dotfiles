#!/usr/bin/env python3
"""The launchers start no session with a secret name for Envoy's slack_post to post with.

slack_post posts with the broker secret SLACK_POST_SECRET_NAME names. Where the variable is unset or
empty it asks the broker nothing and says nothing was posted (cybermonklabs/legion
packages/envoy-client/src/slack-post.ts, dispatch://INFRA-9191). A person approves each grant of
Theorem Bot's token, and the Legion Slack app's token serves Legion's own pods alone. So
scripts/agent-session (every host launcher, and omp in a box) unsets the variable after it reads the
person's agent-session/env file, scripts/agent-secrets-session unsets it again after it reads
~/.config/agent-secrets/env.local, session_env in scripts/agentbox (every box) passes no -e for it,
and `agentbox new` refuses `-e SLACK_POST_SECRET_NAME[=VALUE]`.

Technique: as test_agent_session_codegraph_telemetry.py, agent-session launches a stand-in agent that
prints the variable, and session_env is sourced from scripts/agentbox and its `-e` arguments read.
Each check runs with no caller value, with the caller's THEOREM_BOT_SLACK_TOKEN (a box profile line
that agent-infra's first-boot.sh writes), with LEGION_SLACK_BOT_TOKEN (a Legion tmux pane's) and with
a settings file that exports the name beside a marker, which shows the file was read. The env.local
case runs the real agent-secrets-session with a stand-in agent-secrets that reports no login, so the
session registers nothing.
"""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts" / "agent-session"
AGENTBOX = DOTFILES / "scripts" / "agentbox"
USER = "agent-session-slack-post-secret-test-user"
NAME = "SLACK_POST_SECRET_NAME"
MARKER = "SLACK_POST_SECRET_TEST_ENV_FILE"
SETTINGS = f"export {NAME}=THEOREM_BOT_SLACK_TOKEN\nexport {MARKER}=read\n"
CALLERS: dict[str, dict[str, str]] = {
    "no caller value": {},
    "Theorem Bot": {NAME: "THEOREM_BOT_SLACK_TOKEN"},
    "Legion": {NAME: "LEGION_SLACK_BOT_TOKEN"},
}


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def write_settings(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SETTINGS, encoding="utf-8")
    path.chmod(0o600)


class AgentSessionSlackPostSecret(unittest.TestCase):
    root: Path
    dotfiles: Path
    base: dict[str, str]

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-session-slack-post-secret-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.dotfiles = self.root / "dotfiles"
        (self.dotfiles / "scripts").mkdir(parents=True)
        (self.dotfiles / "shims").mkdir()
        (self.dotfiles / "agent-spend").mkdir()
        executable(self.dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        if (DOTFILES / "scripts" / "agent-spend-env.sh").exists():
            shutil.copy(DOTFILES / "scripts" / "agent-spend-env.sh", self.dotfiles / "scripts" / "agent-spend-env.sh")
        nvme = self.root / "nvme" / USER
        nvme.mkdir(parents=True)
        self.base = {
            "PATH": os.defpath,
            "AGENT_SESSION_SCRATCH_HOME": str(self.root / "scratch"),
            "HOME": str(self.root),
            "USER": USER,
            "DOTFILES_DIR": str(self.dotfiles),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "AGENT_SESSION_NVME_HOME": str(nvme),
        }

    def launch(self, env: dict[str, str]) -> list[str]:
        agent = self.root / "omp"
        executable(agent, f'printf "%s=%s\\n" {NAME} "${{{NAME}-<unset>}}" {MARKER} "${{{MARKER}-<unset>}}"')
        result = subprocess.run([str(SCRIPT), str(agent)], env={**self.base, **env}, cwd=self.root,
                                capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_the_session_has_no_secret_name(self) -> None:
        for caller, env in CALLERS.items():
            with self.subTest(caller=caller):
                self.assertIn(f"{NAME}=<unset>", self.launch(env))

    def test_the_agent_session_env_file_names_none(self) -> None:
        write_settings(self.root / "config" / "agent-session" / "env")
        out = self.launch({})
        self.assertIn(f"{MARKER}=read", out, "agent-session did not read the agent-session/env file")
        self.assertIn(f"{NAME}=<unset>", out)

    def test_env_local_names_none(self) -> None:
        shutil.copy(DOTFILES / "scripts" / "agent-secrets-session", self.dotfiles / "scripts" / "agent-secrets-session")
        shutil.copytree(DOTFILES / "agent-secrets", self.dotfiles / "agent-secrets")
        unit = self.root / ".config" / "systemd" / "user" / "agent-secrets-helper.service"
        unit.parent.mkdir(parents=True)
        unit.touch()
        write_settings(self.root / ".config" / "agent-secrets" / "env.local")
        stand_ins = self.root / "bin"
        stand_ins.mkdir()
        executable(stand_ins / "agent-secrets", "exit 0")  # login-status prints no state: nothing registers.
        out = self.launch({"PATH": f"{stand_ins}{os.pathsep}{os.defpath}"})
        self.assertIn(f"{MARKER}=read", out, "agent-secrets-session did not read env.local")
        self.assertIn(f"{NAME}=<unset>", out)


class AgentboxSlackPostSecret(unittest.TestCase):
    root: Path
    base: dict[str, str]

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for tool in ("curl", "docker", "sudo"):
            executable(self.root / tool, "exit 1")  # No service probe, container or privileged step.
        self.base = {
            "HOME": str(self.root),
            "PATH": f"{self.root}{os.pathsep}{os.defpath}",
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "DOTFILES_DIR": str(DOTFILES),
            "AGENTBOX_SCRATCH": str(self.root / "scratch"),
            "AGENTBOX_HOST": "sami-devbox",
            "AGENTBOX_BOXES": str(self.root / "boxes"),
            "AGENTBOX_DISKS": str(self.root / "disks"),
            "AGENTBOX_CACHE_ROOT": str(self.root / "box-cache"),
        }

    def agentbox(self, body: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", "-c", f"source {shlex.quote(str(AGENTBOX))}\n{body}"],
                              env={**self.base, **env}, cwd=self.root, text=True, capture_output=True,
                              timeout=60, check=False)

    def session_env(self, env: dict[str, str]) -> list[str]:
        result = self.agentbox("NETWORK_GATEWAY=172.31.0.1; forward_channels() { :; }; loopback_services() { :; }; "
                               "session_env agentbox-slackposttest", env)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = result.stdout.splitlines()
        values = [args[i + 1] for i in range(len(args) - 1) if args[i] == "-e"]
        self.assertTrue(values, "session_env printed no -e arguments")
        return values

    def assert_names_none(self, values: list[str]) -> None:
        # `-e NAME=value` sets the box's value; `-e NAME` alone copies the caller's.
        named = [v for v in values if v == NAME or v.startswith(f"{NAME}=")]
        self.assertEqual(named, [], "session_env passes SLACK_POST_SECRET_NAME into the box")

    def test_a_box_session_gets_no_secret_name(self) -> None:
        for caller, env in CALLERS.items():
            with self.subTest(caller=caller):
                self.assert_names_none(self.session_env(env))

    def test_the_agent_session_env_file_names_none(self) -> None:
        write_settings(self.root / "config" / "agent-session" / "env")
        values = self.session_env({})
        self.assertIn(f"{MARKER}=read", values, "session_env did not read the agent-session/env file")
        self.assert_names_none(values)

    def test_new_refuses_the_name(self) -> None:
        for option in (NAME, f"{NAME}=THEOREM_BOT_SLACK_TOKEN"):
            with self.subTest(option=option):
                result = self.agentbox(f"cmd_new -e {option} -- true", {NAME: "LEGION_SLACK_BOT_TOKEN"})
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(f"agentbox: -e {NAME}: no session names a Slack token", result.stderr)


if __name__ == "__main__":
    unittest.main()
