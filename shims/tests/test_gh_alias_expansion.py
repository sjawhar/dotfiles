#!/usr/bin/env python3
"""shims/gh expands a GitHub CLI alias (scripts/gh-expand-aliases) before its own rules read the
command: an agent's alias of `run watch` or `auth token` is refused as the command is, and on a
host-profile machine an alias gets the App token of the owner its command targets. Each case has a
control with no alias configured, where the alias's name reaches gh unexpanded, so the case can see
an expansion that did not happen. knives, gh and gh-app-token are stubs; nothing reaches GitHub."""

import json
import os
import subprocess
from pathlib import Path
from typing import override

from bounded_launch import BoundedTestCase, ROOT, write_executable

GH = ROOT / "shims" / "gh"

KNIVES = """#!/bin/bash
shift; [[ "${1:-}" == -- ]] && shift
exec "$KNIVES_REAL_GH" "$@"
"""
# One line per call: the token, then each argument, NUL-separated, so a split or joined argument shows.
REAL_GH = """#!/bin/bash
{ printf '%s' "${GH_TOKEN:-none}"; printf '\\0%s' "$@"; printf '\\n'; } >> "$GH_LOG"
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
Call = tuple[str, list[str]]


class GhAliasExpansion(BoundedTestCase):
    log: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    config: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    work: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    base: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable]
    agent: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        # gh-app-token's stub must come before the shims directory, which holds the real one; gh's
        # must come after it, since the shim hands a call to the first gh past its own PATH entry.
        tokens, binaries = self.root / "tokens", self.root / "bin"
        _ = write_executable(binaries / "knives", KNIVES)
        _ = write_executable(binaries / "gh", REAL_GH)
        _ = write_executable(tokens / "gh-app-token", APP_TOKEN)
        self.log = self.root / "gh.log"
        self.config = self.root / "config"
        (self.config / "gh-agent").mkdir(parents=True)
        _ = (self.config / "gh-agent" / "hosts.yml").write_text("github.com:\n    oauth_token: placeholder\n")
        (self.config / "gh").mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        self.base = {
            "PATH": os.pathsep.join([str(tokens), str(ROOT / "shims"), str(binaries), "/usr/bin", "/bin"]),
            "HOME": str(self.root / "home"),
            "USER": "no-such-user-gh-alias-test",
            "DOTFILES_DIR": str(ROOT),
            "XDG_CONFIG_HOME": str(self.config),
            "GH_LOG": str(self.log),
            "TMPDIR": str(self.root),
            "GIT_CEILING_DIRECTORIES": str(self.root),
        }
        self.agent = {**self.base, "OMP_SESSION_ID": "01a0fa64-b3a5-7415-b143-c2a338b5da8b", "GH_TOKEN": "ghs_caller"}

    def aliases(self, profile: str, configured: bool) -> None:
        _ = (self.config / profile / "config.yml").write_text(json.dumps({"aliases": ALIASES}) if configured else "")

    def gh(self, env: dict[str, str], *args: str) -> tuple[subprocess.CompletedProcess[str], list[Call]]:
        _ = self.log.write_text("")
        result: subprocess.CompletedProcess[str] = self.launch([str(GH), *args], cwd=self.work, env=env)
        calls: list[Call] = []
        for line in self.log.read_text().splitlines():
            token, *argv = line.split("\0")
            calls.append((token, argv))
        return result, calls

    def test_an_alias_reaches_gh_as_the_command_it_stands_for(self) -> None:
        cases = ((["who"], ["api", "user"]),
                 (["pr", "mine"], ["pr", "list", "--author", "@me"]),
                 (["say", "17", "two words"], ["pr", "comment", "-R", "o/r", "17", "--body", "two words"]))
        for configured in (True, False):
            self.aliases("gh-agent", configured)
            for argv, expanded in cases:
                with self.subTest(argv=argv, configured=configured):
                    result, calls = self.gh(self.agent, *argv)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(calls, [("ghs_caller", expanded if configured else argv)])

    def test_each_spelling_of_the_aliases_key_reaches_gh_expanded(self) -> None:
        """shims/gh starts the helper only for a config whose text holds `aliases`, a backslash or a NUL
        (test_gh_alias_helper_starts.py). The helper's YAML reader takes each config here as one alias, so each must
        still reach gh expanded."""
        config = self.config / "gh-agent" / "config.yml"
        for name, text in (
            ("a block mapping", b'version: "1"\naliases:\n    who: api user\n'),
            ("a quoted key", b"'aliases': {who: api user}\n"),
            ("a hex escape", b'"\\x61liases": {who: api user}\n'),
            ("a unicode escape", b'"\\u0061liases": {who: api user}\n'),
            ("an escaped line break", b'? "ali\\\n  ases"\n: {who: api user}\n'),
            ("a byte-order mark and CRLF", b"\xef\xbb\xbfaliases:\r\n    who: api user\r\n"),
            ("UTF-16", "\ufeffaliases:\n    who: api user\n".encode("utf-16-le")),
        ):
            with self.subTest(config=name):
                _ = config.write_bytes(text)
                result, calls = self.gh(self.agent, "who")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [("ghs_caller", ["api", "user"])])

    def test_an_agents_alias_of_a_refused_command_is_refused(self) -> None:
        for argv in (["wait-build", "10"], ["tok"]):
            with self.subTest(argv=argv):
                self.aliases("gh-agent", True)
                result, calls = self.gh(self.agent, *argv)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("gh shim: REFUSED", result.stderr)
                self.assertEqual(calls, [], "the refused command reached gh")
                self.aliases("gh-agent", False)
                result, calls = self.gh(self.agent, *argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [("ghs_caller", argv)])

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
        for configured, owner, argv in ((True, "cybermonklabs", ["pr", "list", "-R", "cybermonklabs/legion"]),
                                        (False, "theorem-labs", ["legion-prs"])):
            with self.subTest(configured=configured):
                self.aliases("gh", configured)
                result, calls = self.gh(self.base, "legion-prs")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [(f"ghs_{owner}", argv)])


if __name__ == "__main__":
    import unittest

    _ = unittest.main()
