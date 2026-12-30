#!/usr/bin/env python3
"""shims/gh expands a GitHub CLI alias (scripts/gh-expand-aliases) before its own rules read the
command: an agent's alias of `run watch` or `auth token` is refused as the command is, and on a
host-profile machine an alias gets the App token of the owner its command targets. Each case has a
control with no alias configured, where the alias's name reaches gh unexpanded, so the case can see
an expansion that did not happen. knives, gh and gh-app-token are stubs; nothing reaches GitHub."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override

SHIMS = Path(__file__).parents[1]
DOTFILES = SHIMS.parent
GH = SHIMS / "gh"

KNIVES = """#!/bin/bash
shift; [[ "${1:-}" == -- ]] && shift
exec "$KNIVES_REAL_GH" "$@"
"""
REAL_GH = """#!/bin/bash
printf 'token=%s args=%s\\n' "${GH_TOKEN:-none}" "$*" >> "$GH_LOG"
"""
APP_TOKEN = """#!/bin/bash
while (($#)); do [[ "$1" == --owner ]] && { echo "ghs_$2"; exit 0; }; shift; done
exit 1
"""
ALIASES = {
    "who": "api user",
    "pr mine": "pr list --author @me",
    "say": "pr comment -R o/r $1 --body '$2'",
    "wait-build": "run watch",
    "tok": "auth token",
    "shell-list": "!gh pr list",
    "legion-prs": "pr list -R cybermonklabs/legion",
}


class GhAliasExpansion(unittest.TestCase):
    tmp: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    log: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    config: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    work: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    base: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable]
    agent: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        # gh-app-token's stub must come before the shims directory, which holds the real one; gh's
        # must come after it, since the shim hands a call to the first gh past its own PATH entry.
        tokens, binaries = self.tmp / "tokens", self.tmp / "bin"
        for directory, name, text in ((binaries, "knives", KNIVES), (binaries, "gh", REAL_GH),
                                      (tokens, "gh-app-token", APP_TOKEN)):
            directory.mkdir(exist_ok=True)
            _ = (directory / name).write_text(text)
            (directory / name).chmod(0o755)
        self.log = self.tmp / "gh.log"
        self.config = self.tmp / "config"
        (self.config / "gh-agent").mkdir(parents=True)
        _ = (self.config / "gh-agent" / "hosts.yml").write_text("github.com:\n    oauth_token: placeholder\n")
        (self.config / "gh").mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.base = {
            "PATH": os.pathsep.join([str(tokens), str(SHIMS), str(binaries), "/usr/bin", "/bin"]),
            "HOME": str(self.tmp / "home"),
            "USER": "no-such-user-gh-alias-test",
            "DOTFILES_DIR": str(DOTFILES),
            "XDG_CONFIG_HOME": str(self.config),
            "GH_LOG": str(self.log),
            "TMPDIR": str(self.tmp),
            "GIT_CEILING_DIRECTORIES": str(self.tmp),
        }
        self.agent = {**self.base, "OMP_SESSION_ID": "01a0fa64-b3a5-7415-b143-c2a338b5da8b", "GH_TOKEN": "ghs_caller"}

    @override
    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def aliases(self, profile: str, configured: bool) -> None:
        _ = (self.config / profile / "config.yml").write_text(json.dumps({"aliases": ALIASES}) if configured else "")

    def gh(self, env: dict[str, str], *args: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        _ = self.log.write_text("")
        result = subprocess.run([str(GH), *args], capture_output=True, text=True, check=False, timeout=120,
                                cwd=self.work, env=env, stdin=subprocess.DEVNULL)
        return result, self.log.read_text().splitlines()

    def test_an_alias_reaches_gh_as_the_command_it_stands_for(self) -> None:
        cases = ((("who",), "api user"),
                 (("pr", "mine"), "pr list --author @me"),
                 (("say", "17", "two words"), "pr comment -R o/r 17 --body two words"))
        for configured in (True, False):
            self.aliases("gh-agent", configured)
            for argv, expanded in cases:
                with self.subTest(argv=argv, configured=configured):
                    result, calls = self.gh(self.agent, *argv)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(calls, [f"token=ghs_caller args={expanded if configured else ' '.join(argv)}"])

    def test_an_agents_alias_of_a_refused_command_is_refused(self) -> None:
        for argv in (("wait-build", "10"), ("tok",)):
            with self.subTest(argv=argv):
                self.aliases("gh-agent", True)
                result, calls = self.gh(self.agent, *argv)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("gh shim: REFUSED", result.stderr)
                self.assertEqual(calls, [], "the refused command reached gh")
                self.aliases("gh-agent", False)
                result, calls = self.gh(self.agent, *argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [f"token=ghs_caller args={' '.join(argv)}"])

    def test_a_shell_alias_is_refused(self) -> None:
        self.aliases("gh-agent", True)
        result, calls = self.gh(self.agent, "shell-list")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("gh shim: A shell alias runs commands this shim never sees.", result.stderr)
        self.assertEqual(calls, [])

    def test_a_host_profile_alias_gets_the_token_of_the_owner_it_targets(self) -> None:
        git = self.config / "git"
        git.mkdir()
        _ = (git / "config").write_text("[gh-app]\n\thost-profile = agent\n")
        for configured, owner, args in ((True, "cybermonklabs", "pr list -R cybermonklabs/legion"),
                                        (False, "theorem-labs", "legion-prs")):
            with self.subTest(configured=configured):
                self.aliases("gh", configured)
                result, calls = self.gh(self.base, "legion-prs")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [f"token=ghs_{owner} args={args}"])


if __name__ == "__main__":
    _ = unittest.main()
