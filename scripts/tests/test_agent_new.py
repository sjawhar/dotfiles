#!/usr/bin/env python3
"""scripts/agent-new: the first message of a session started on an issue key teaches the reads it needs.

An issue key as REQUEST gives omp a message that names the Dispatch command that reads the issue. The
command is `dispatch read KEY`: `dispatch read --issue KEY` is retired (dispatch://INFRA-3469).

Technique: a stub tmux on PATH has no session, so agent-new opens one with `tmux new-session ... bash -ic
PANE_CMD`; the stub runs PANE_CMD with bash, where a stub omp writes its message to a file.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENT_NEW = DOTFILES / "scripts" / "agent-new"

TMUX = """#!/bin/bash
case "$1" in
    has-session) exit 1 ;;
    new-session) bash -c "${@: -1}" </dev/null; echo '%1' ;;
    *) exit 2 ;;
esac
"""
OMP = """#!/bin/bash
printf '%s' "$1" >"$STUB_DIR/omp-message"
"""


def write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class IssueKeyMessage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stubs = self.root / "bin"
        self.stubs.mkdir()
        write_stub(self.stubs, "tmux", TMUX)
        write_stub(self.stubs, "omp", OMP)

    def message(self, request: str) -> str:
        env = {k: v for k, v in os.environ.items() if k != "TMUX_PANE"}
        env.update(PATH=f"{self.stubs}{os.pathsep}{env.get('PATH', '')}", STUB_DIR=str(self.root),
                   HOME=str(self.root))
        result = subprocess.run([str(AGENT_NEW), "--host", "--session", "agents", request], cwd=self.root,
                                env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return (self.root / "omp-message").read_text(encoding="utf-8")

    def test_an_issue_key_is_read_with_the_positional_form(self) -> None:
        message = self.message("INFRA-1")
        self.assertIn("dispatch://INFRA-1", message)
        self.assertIn("`dispatch read INFRA-1`", message)
        self.assertNotIn("--issue", message)


if __name__ == "__main__":
    unittest.main()
