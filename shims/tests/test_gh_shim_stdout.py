#!/usr/bin/env python3
"""A gh call through shims/gh in an agent session keeps gh's stdout byte for byte, including LEAK CHECK. The shim
and the public text gate write their own lines only to stderr. A session marker or the non-interactive SSH rule makes
each read an agent's call. Each case runs through BoundedTestCase.launch.

On 2026-11-25 a reader filtered a gh read's output with `grep -v LEAK` and lost GitHub's whole one-line JSON answer,
because the answer held that word. The shim's diagnostics and the public text gate's go to stderr, so a caller can
tell them from GitHub's data (dispatch://INFRA-7032)."""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
DOTFILES = SHIMS.parent
GH = SHIMS / "gh"
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
FAKE_GH = r"""#!/bin/bash
printf '%s\n' "$*" >> "$GH_LOG"
if [[ -n "${GH_ANSWER:-}" ]]; then cat -- "$GH_ANSWER"; fi
exit 0
"""
STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$STUB_LOG"
exit 0
"""
ANSWER = (
    b'{"body":"The review quotes a LEAK CHECK refusal."}\n'
    b"LEAK CHECK\n"
    b"\x00\xff\n"
    b"last line without a newline"
)


class GhShimStdout(BoundedTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.stub: Path
        self.gh_log: Path
        self.stub_log: Path
        self.sessions: dict[str, dict[str, str]]

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        write_executable(self.root / "bin" / "gh", FAKE_GH)
        self.stub = write_executable(self.root / "check", STUB)
        self.gh_log = self.root / "gh.log"
        self.stub_log = self.root / "stub.log"
        self.gh_log.touch()
        self.stub_log.touch()
        answer = self.root / "answer"
        answer.write_bytes(ANSWER)
        base = {
            "PATH": f"{self.root / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "TMPDIR": str(self.tmpdir),
            "LANG": "C.UTF-8",
            "DOTFILES_DIR": str(DOTFILES),
            "KNIVES_GH_BYPASS": "1",
            "GH_LOG": str(self.gh_log),
            "STUB_LOG": str(self.stub_log),
            "GH_ANSWER": str(answer),
        }
        self.sessions = {
            "marker": {**base, "OMP_SESSION_ID": SESSION},
            "ssh": {**base, "SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22"},
        }

    def test_a_read_reaches_the_caller_byte_for_byte(self) -> None:
        argv = ["pr", "view", "9", "-R", "o/r", "--json", "body"]
        for session, env in self.sessions.items():
            with self.subTest(session=session):
                self.gh_log.write_text("", encoding="utf-8")
                self.stub_log.write_text("", encoding="utf-8")
                result: subprocess.CompletedProcess[bytes] = self.launch(
                    [str(GH), *argv], cwd=self.root, env={**env, "PUBLIC_LEAK_CHECK": str(self.stub)},
                    text=False, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, ANSWER)
                self.assertEqual(self.gh_log.read_text(), "pr view 9 -R o/r --json body\n")
                self.assertEqual(self.stub_log.read_text(), "gh-guard pr view 9 -R o/r --json body\n")
                if session == "ssh":
                    self.assertIn(b"gh shim: non-interactive SSH", result.stderr)

    def test_the_shim_and_gate_write_their_own_lines_only_to_stderr(self) -> None:
        cases = (
            ("gate", ["pr", "comment", "9", "-R", "o/r", "--body", "x"], b'gh shim: refusing "gh pr comment'),
            ("shim", ["auth", "token"], b"gh shim: REFUSED"),
        )
        for source, argv, diagnostic in cases:
            with self.subTest(source=source):
                self.gh_log.write_text("", encoding="utf-8")
                result: subprocess.CompletedProcess[bytes] = self.launch(
                    [str(GH), *argv], cwd=self.root, env=self.sessions["marker"], text=False, timeout=60)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(diagnostic, result.stderr)
                self.assertEqual(self.gh_log.read_text(), "", "gh ran although the call was refused")


if __name__ == "__main__":
    unittest.main()
