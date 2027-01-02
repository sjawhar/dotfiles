#!/usr/bin/env python3
"""An agent's push takes this route when its environment lost the gh-app-routes include, as an omp eval kernel's
does: git runs the credential helper ~/.gitconfig names for github.com, `!gh auth git-credential`, which is shims/gh,
and the shim execs gh-app-token on the same request. Both are the real shims in real processes; only the broker client
(agent-secrets) and the secrets store (secrets) are stubs, the ones test_gh_app_token uses. The broker's release covers
other owners but not METR. This ~/.gitconfig names a fallback secret for the agent profile, and the push is still
refused: the repository's own .gitconfig defines that profile, and a profile it defines never answers with a personal
token. Each case runs under BoundedTestCase.launch, which gives the helper the request down a pipe in a session with no
controlling terminal, as git does."""
from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, write_executable

from test_gh_app_token import BROKER_RESPONSE, CLIENT_STUB, SECRETS_STUB

SHIMS = Path(__file__).resolve().parents[1]
DOTFILES = Path(__file__).resolve().parents[2]
SESSION = "019af3d2-6c41-7e58-a0b3-5f1d2c7e9a64"
REQUEST = "protocol=https\nhost=github.com\npath=METR/hawk.git\n\n"
GIST_REQUEST = "protocol=https\nhost=gist.github.com\npath=METR/hawk.git\n\n"
CALLER_TOKEN = "ghs_exported_by_the_caller"
OTHER_TOKEN = "ghs_the_other_variable"
GITCONFIG = """[gh-app "agent"]
    app-id = 123
    broker-secret = GITHUB_APP_SJAWHAR
    fallback-secret = FALLBACK_PAT_STUB
"""
USER_HELPER = (
    '[credential "https://github.com"]\n\thelper =\n\thelper = !gh auth git-credential\n'
    "[credential]\n\tuseHttpPath = true\n"
)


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
        secretsd_config = self.root / "secretsd" / "config.toml"
        secretsd_config.parent.mkdir()
        secretsd_config.write_text('[source.dotfiles]\npath = "~/.dotfiles"\n', encoding="utf-8")
        self.agent = {
            "PATH": os.pathsep.join([str(self.root / "bin"), str(SHIMS), "/usr/bin", "/bin"]),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "USER": "no-such-user-gh-app-token-test",
            "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "AGENT_SECRETS_KEY_DIR": str(self.root / "agent-secrets"),
            # The broker address comes from the private overlay, which a runner has not got: the
            # caller's value wins, and the stand-in client never dials it.
            "AGENT_SECRETS_URL": "https://broker.example.test",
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

    def test_a_push_to_an_owner_the_app_never_covered_is_refused_whatever_git_config_names(self) -> None:
        """On 2026-12-31 a review added gh-app.agent.fallback-secret to a git config other than the repository's
        .gitconfig, and git's request for an owner the App does not cover got the personal token. The agent profile
        reads no fallback secret from any git config: no personal token is read, from secretsd or the broker."""
        result: subprocess.CompletedProcess[str] = self.launch(
            ["gh", "auth", "git-credential", "get"], cwd=self.root, env=self.agent, input=REQUEST, timeout=60)
        self.assertEqual((result.returncode, result.stdout), (1, "quit=1\n"), result.stderr)
        self.assertIn("no App installation for owner METR, and profile agent answers with no personal token",
                      result.stderr)
        self.assertEqual(self.calls(self.secrets_log), [])
        self.assertEqual(
            self.calls(self.client_log),
            ["GITHUB_APP_SJAWHAR", "--reason", "gh-app-token metr", "--", "printenv", "GITHUB_APP_SJAWHAR"],
        )

    def fill(self, **exported: str) -> subprocess.CompletedProcess[str]:
        """git itself, through the helper ~/.gitconfig names, with EXPORTED added to the session's environment."""
        (self.home / ".gitconfig").write_text(GITCONFIG + USER_HELPER, encoding="utf-8")
        env = {**self.agent, "GIT_TERMINAL_PROMPT": "0", **exported}
        return self.launch(["git", "credential", "fill"], cwd=self.root, env=env, input=REQUEST, timeout=60)

    def forget_the_stub_calls(self) -> None:
        self.secrets_log.unlink(missing_ok=True)
        self.client_log.unlink(missing_ok=True)

    def test_a_fill_with_no_token_exported_still_gets_the_app_helpers_answer(self) -> None:
        """The control for the two cases below: with nothing exported the App helper answers, as it always has, and
        for METR its answer is the refusal, after it asked the broker."""
        result = self.fill()
        self.assertNotEqual(result.returncode, 0, f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}")
        self.assertNotIn("password=", result.stdout)
        self.assertIn("no App installation for owner METR, and profile agent answers with no personal token",
                      result.stderr)
        self.assertEqual(self.calls(self.secrets_log), [])
        self.assertEqual(
            self.calls(self.client_log),
            ["GITHUB_APP_SJAWHAR", "--reason", "gh-app-token metr", "--", "printenv", "GITHUB_APP_SJAWHAR"],
        )

    def test_a_fill_with_an_exported_token_returns_that_token(self) -> None:
        """A caller that exported a token chose an identity: the push must go out as that one, and no App token may be
        minted. On 2026-12-29 one was, and GitHub recorded the push as the session's own App."""
        for name in ("GH_TOKEN", "GITHUB_TOKEN"):
            with self.subTest(variable=name):
                self.forget_the_stub_calls()
                result = self.fill(**{name: CALLER_TOKEN})
                self.assertEqual(result.returncode, 0, f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}")
                self.assertIn(f"password={CALLER_TOKEN}", result.stdout.splitlines())
                self.assertIn("username=x-access-token", result.stdout.splitlines())
                self.assertNotIn("ghp_stub_upstream_token", result.stdout)
                self.assertEqual((self.calls(self.secrets_log), self.calls(self.client_log)), ([], []))
                self.assertIn(f"answered with the caller's {name}", result.stderr)

    def test_gh_token_is_read_before_github_token_as_gh_reads_it(self) -> None:
        result = self.fill(GH_TOKEN=CALLER_TOKEN, GITHUB_TOKEN=OTHER_TOKEN)
        self.assertEqual(result.returncode, 0, f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}")
        self.assertIn(f"password={CALLER_TOKEN}", result.stdout.splitlines())
        self.assertNotIn(OTHER_TOKEN, result.stdout)

    def test_an_exported_token_is_not_given_to_another_host(self) -> None:
        """~/.gitconfig names this helper for gist.github.com too, and the App helper answers nothing for any host
        but github.com. The request still reaches it whole: a truncated one makes it say it read no request."""
        result: subprocess.CompletedProcess[str] = self.launch(
            ["gh", "auth", "git-credential", "get"], cwd=self.root, env={**self.agent, "GH_TOKEN": CALLER_TOKEN},
            input=GIST_REQUEST, timeout=60)
        self.assertEqual(result.returncode, 0, f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}")
        self.assertEqual(result.stdout, "")
        self.assertNotIn("read no request", result.stderr)

    def test_store_and_erase_answer_nothing_with_a_token_exported(self) -> None:
        for verb in ("store", "erase"):
            with self.subTest(verb=verb):
                result: subprocess.CompletedProcess[str] = self.launch(
                    ["gh", "auth", "git-credential", verb], cwd=self.root,
                    env={**self.agent, "GH_TOKEN": CALLER_TOKEN}, input=REQUEST, timeout=60)
                self.assertEqual(result.returncode, 0, f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}")
                self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
