#!/usr/bin/env python3
"""scripts/agent-new opens a tmux pane that starts omp on a request.

The pane runs in the tmux server's environment, so its command sets OMP_CONTEXT to the private
overlay's OMP_DEFAULT_CONTEXT (the caller's own value of that name first). Without one the command sets
no context, and agent-new says once where the work context comes from. tmux is a stub that records the
command of the pane it is asked to open.
"""
from __future__ import annotations

import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

AGENT_NEW = Path(__file__).resolve().parents[1] / "agent-new"
OVERLAY_NOTICE = "comes from the private overlay at"


class AgentNew(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.dotfiles = root / "dotfiles"
        self.dotfiles.mkdir()
        self.opened = root / "opened"
        stubs = root / "bin"
        stubs.mkdir()
        tmux = stubs / "tmux"
        _ = tmux.write_text(f'#!/bin/bash\ncase "$1" in\n    has-session) exit 1 ;;\n'
                            f'    new-session) printf "%s\\0" "$@" >"{self.opened}"; echo "%1" ;;\nesac\n',
                            encoding="utf-8")
        tmux.chmod(0o755)
        home = root / "home"
        home.mkdir()
        self.env = {"HOME": str(home), "PATH": f"{stubs}:/usr/bin:/bin", "DOTFILES_DIR": str(self.dotfiles),
                    "TMPDIR": str(root)}
        self.cwd = root

    def overlay(self, env: str) -> None:
        (self.dotfiles / ".secrets" / "dotfiles").mkdir(parents=True, exist_ok=True)
        _ = (self.dotfiles / ".secrets" / "dotfiles" / "env.sh").write_text(env, encoding="utf-8")

    def open_pane(self, request: str = "do the thing", **extra: str) -> tuple[list[str], str]:
        """The words of the pane's command, and agent-new's stderr."""
        result = subprocess.run([str(AGENT_NEW), "--host", "--session", "agents", "--name", "n", request],
                                capture_output=True, text=True, env={**self.env, **extra}, cwd=self.cwd,
                                check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = self.opened.read_text(encoding="utf-8").split("\0")[:-1]
        self.assertEqual(argv[-3:-1], ["bash", "-ic"], argv)
        return shlex.split(argv[-1]), result.stderr

    def test_the_pane_gets_the_overlays_work_context(self) -> None:
        self.overlay("OMP_DEFAULT_CONTEXT=work\n")
        words, stderr = self.open_pane()
        self.assertEqual(words[:4], ["export", "OMP_CONTEXT=work;", "omp", "do the thing"])
        self.assertNotIn(OVERLAY_NOTICE, stderr)

    def test_the_callers_default_wins_over_the_overlays(self) -> None:
        self.overlay("OMP_DEFAULT_CONTEXT=work\n")
        words, _ = self.open_pane(OMP_DEFAULT_CONTEXT="other")
        self.assertEqual(words[:3], ["export", "OMP_CONTEXT=other;", "omp"])

    def test_without_a_work_context_the_pane_sets_none_and_says_so(self) -> None:
        """No overlay, one without the name, or a value that is no context word (it would run in the
        pane's shell): the command starts omp with no OMP_CONTEXT, and one line says why."""
        for env in (None, "OTHER=1\n", "OMP_DEFAULT_CONTEXT=work;touch x\n"):
            with self.subTest(env=env):
                if env is not None:
                    self.overlay(env)
                words, stderr = self.open_pane()
                self.assertEqual(words[:2], ["omp", "do the thing"])
                self.assertFalse(any("OMP_CONTEXT" in word for word in words), words)
                notices = [line for line in stderr.splitlines() if OVERLAY_NOTICE in line]
                self.assertEqual(len(notices), 1, stderr)
                self.assertIn("OMP_DEFAULT_CONTEXT", notices[0])

    def test_an_issue_key_asks_the_agent_to_take_that_issue(self) -> None:
        self.overlay("OMP_DEFAULT_CONTEXT=work\n")
        words, _ = self.open_pane("ABC-12")
        self.assertTrue(words[3].startswith("Your task is issue ABC-12. Read it, claim it,"), words)


if __name__ == "__main__":
    unittest.main()
