#!/usr/bin/env python3
"""An agent's push takes this route when its environment lost the gh-app-routes include, as an omp eval kernel's
does: git runs the credential helper ~/.gitconfig names for github.com, `!gh auth git-credential`, which is shims/gh,
and the shim execs gh-app-token on the same request. Both are the real shims in real processes; only the broker client
(agent-secrets) and the secrets store (secrets) are stubs, the ones test_gh_app_token uses. The broker's release covers
other owners but not METR, so the push gets the profile's fallback token. Each case runs under BoundedTestCase.launch,
which gives the helper the request down a pipe in a session with no controlling terminal, as git does."""
from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, write_executable

# Only constants: a TestCase class imported here would run a second time from this file.
from test_gh_app_token import BROKER_RESPONSE, CLIENT_STUB, SECRETS_STUB

SHIMS = Path(__file__).resolve().parents[1]
DOTFILES = Path(__file__).resolve().parents[2]
SESSION = "019af3d2-6c41-7e58-a0b3-5f1d2c7e9a64"
REQUEST = "protocol=https\nhost=github.com\npath=METR/hawk.git\n\n"
GITCONFIG = """[gh-app "agent"]
    app-id = 123
    broker-secret = GITHUB_APP_SJAWHAR
    fallback-secret = SAMI_GH_PUBLIC_REPO_PAT
"""


class GhPushCredential(BoundedTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.secrets_log: Path
        self.client_log: Path
        self.agent: dict[str, str]

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        (self.home / ".gitconfig").write_text(GITCONFIG, encoding="utf-8")
        write_executable(self.root / "bin" / "secrets", SECRETS_STUB)
        write_executable(self.root / "bin" / "agent-secrets", CLIENT_STUB)
        self.secrets_log = self.root / "secrets.log"
        self.client_log = self.root / "agent-secrets.log"
        # secretsd's config, which a sami-devbox session has: gh-app-token reads the fallback token through
        # secretsd where that config exists, and from the broker where it does not, as in a pod (7c157d56;
        # test_gh_app_token covers the pod's way). This case is the box's push, so the config is there.
        secretsd_config = self.root / "secretsd" / "config.toml"
        secretsd_config.parent.mkdir()
        secretsd_config.write_text('[source.dotfiles]\npath = "~/.dotfiles"\n', encoding="utf-8")
        # An agent session's environment, and nothing else. shims/gh execs gh-app-token by name, and gh-app-token's
        # git is then shims/git, as in an agent session; the stubs come first. USER names no user, so gh-app-token
        # keeps its cache under this HOME and off /mnt/nvme/<user>.
        self.agent = {
            "PATH": os.pathsep.join([str(self.root / "bin"), str(SHIMS), "/usr/bin", "/bin"]),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "USER": "no-such-user-gh-app-token-test",
            "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "AGENT_SECRETS_KEY_DIR": str(self.root / "agent-secrets"),
            "SECRETS_STUB_LOG": str(self.secrets_log),
            "SECRETSD_CONFIG": str(secretsd_config),
            "CLIENT_STUB_LOG": str(self.client_log),
            "CLIENT_STUB_RESPONSE": BROKER_RESPONSE,
            "DOTFILES_DIR": str(DOTFILES),
            "OMP_SESSION_ID": SESSION,
        }

    @staticmethod
    def calls(log: Path) -> list[str]:
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def test_a_push_to_an_owner_the_app_never_covered_gets_the_fallback_token(self) -> None:
        result: subprocess.CompletedProcess[str] = self.launch(
            ["gh", "auth", "git-credential", "get"], cwd=self.root, env=self.agent, input=REQUEST, timeout=60)
        self.assertEqual(result.returncode, 0, f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}")
        self.assertEqual(
            result.stdout.splitlines(),
            ["protocol=https", "host=github.com", "username=x-access-token", "password=ghp_stub_upstream_token"],
        )
        self.assertIn("using the personal token SAMI_GH_PUBLIC_REPO_PAT", result.stderr)
        self.assertNotIn("refusing", result.stderr)
        self.assertEqual(self.calls(self.secrets_log), ["get SAMI_GH_PUBLIC_REPO_PAT --value"])
        self.assertEqual(
            self.calls(self.client_log),
            ["GITHUB_APP_SJAWHAR", "--reason", "gh-app-token metr", "--", "printenv", "GITHUB_APP_SJAWHAR"],
        )


if __name__ == "__main__":
    unittest.main()
