#!/usr/bin/env python3
"""Every agent session names Theorem Bot's token as the secret Envoy's slack_post posts with.

slack_post posts with the broker secret SLACK_POST_SECRET_NAME names, and refuses to post where the
variable is unset (cybermonklabs/legion#14760, dispatch://INFRA-9191). The Legion Slack app's token
serves Legion's own pods alone. scripts/agent-session (every host launcher) and session_env in
scripts/agentbox (every box) set SLACK_POST_SECRET_NAME=THEOREM_BOT_SLACK_TOKEN, and replace a value
the caller set.

Technique: as test_agent_session_codegraph_telemetry.py, agent-session launches a stand-in agent that
prints the variable, and session_env is sourced from scripts/agentbox and its `-e` arguments read.
Each check also runs with the caller's value LEGION_SLACK_BOT_TOKEN, which must not survive.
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
NAME, WANT, LEGION = "SLACK_POST_SECRET_NAME", "THEOREM_BOT_SLACK_TOKEN", "LEGION_SLACK_BOT_TOKEN"


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class AgentSessionSlackPostSecret(unittest.TestCase):
    root: Path
    base: dict[str, str]

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-session-slack-post-secret-"))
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

    def launch(self, env: dict[str, str] | None = None) -> list[str]:
        agent = self.root / "omp"
        executable(agent, f'printf "{NAME}=%s\\n" "${{{NAME}-<unset>}}"')
        result = subprocess.run([str(SCRIPT), str(agent)], env={**self.base, **(env or {})}, cwd=self.root,
                                capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_the_session_names_theorem_bots_token(self) -> None:
        self.assertIn(f"{NAME}={WANT}", self.launch())

    def test_a_caller_naming_the_legion_token_is_replaced(self) -> None:
        out = self.launch({NAME: LEGION})
        self.assertIn(f"{NAME}={WANT}", out)
        self.assertNotIn(f"{NAME}={LEGION}", out)


class AgentboxSessionEnvSlackPostSecret(unittest.TestCase):
    def run_session_env(self, **env: str) -> list[str]:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        base = {**os.environ, "AGENTBOX_IDENTITY_FILE": str(root / "not-a-box"), "AGENTBOX_BOX": "",
                "AGENTBOX_HOST": "sami-devbox", "AGENTBOX_BOXES": str(root / "boxes"),
                "AGENTBOX_DISKS": str(root / "disks"), "AGENTBOX_CACHE_ROOT": str(root / "box-cache"),
                "XDG_CONFIG_HOME": str(root / "config"), "DOTFILES_DIR": str(AGENTBOX.parents[1])}
        base.pop(NAME, None)
        body = ("NETWORK_GATEWAY=172.31.0.1; forward_channels() { :; }; loopback_services() { :; }; "
                "session_env agentbox-slackposttest")
        result = subprocess.run(["bash", "-c", f"source {shlex.quote(str(AGENTBOX))}\n{body}"],
                                env={**base, **env}, text=True, capture_output=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_a_box_session_names_theorem_bots_token(self) -> None:
        args = self.run_session_env()
        self.assertTrue(args, "session_env printed nothing, so this test reads nothing")
        self.assertIn(f"{NAME}={WANT}", args)

    def test_a_launcher_naming_the_legion_token_is_replaced(self) -> None:
        args = self.run_session_env(**{NAME: LEGION})
        self.assertIn(f"{NAME}={WANT}", args)
        self.assertNotIn(f"{NAME}={LEGION}", args)


if __name__ == "__main__":
    unittest.main()
