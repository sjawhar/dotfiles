#!/usr/bin/env python3
"""devbox/sami-devbox-check's dispatch_read_check: does the box read Dispatch through the plugin's dispatch?

The box half reads dispatch://INFRA-993 with the `dispatch` of the omp plugin and wants the first line of the
issue, `Title: sami-devbox ...`. It reads the issue as `dispatch read INFRA-993`: the form with `--issue` is
retired (dispatch://INFRA-3469), and a retired form exits 2 with a refusal, which FAILs the line.

Technique, as test_sami_devbox_check_logins.py: the real script sourced without its dispatch and the function run
alone, with DOTFILES_DIR a temporary directory that holds a stub plugin `dispatch`. The stub answers only
`read INFRA-993`; any other words get a refusal and exit 2.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "devbox" / "sami-devbox-check"

DISPATCH = """#!/bin/bash
if [[ "$*" != "read INFRA-993" ]]; then
    echo "dispatch $*: this form is retired; use dispatch read INFRA-993" >&2
    exit 2
fi
printf '%s\\n' "$TITLE_LINE" 'Status: done'
"""


class DispatchReadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dotfiles = Path(self.tmp.name)
        cli = self.dotfiles / "omp" / "plugins" / "node_modules" / "@sjawhar" / "pi-dispatch" / "bin" / "dispatch"
        cli.parent.mkdir(parents=True)
        cli.write_text(DISPATCH, encoding="utf-8")
        cli.chmod(0o755)

    def run_line(self, title: str) -> tuple[list[str], int]:
        body = f"source <(sed '/^case \"${{1:-}}\" in/,$d' {SCRIPT}); dispatch_read_check; echo \"fails=$fails\""
        env = dict(os.environ, DOTFILES_DIR=str(self.dotfiles), TITLE_LINE=title)
        out = subprocess.run(["bash", "-c", body], env=env, cwd=self.dotfiles, capture_output=True, text=True,
                             timeout=60)
        lines = [line for line in out.stdout.splitlines() if "Dispatch:" in line]
        fails = int(out.stdout.rsplit("fails=", 1)[1].strip())
        return lines, fails

    def test_the_issue_title_passes(self) -> None:
        lines, fails = self.run_line("Title: sami-devbox: a dev box for Sami")
        self.assertEqual(lines, ["ok   Dispatch: dispatch read INFRA-993 -> Title: sami-devbox: a dev box for Sami"])
        self.assertEqual(fails, 0)

    def test_another_first_line_fails(self) -> None:
        lines, fails = self.run_line("Title: another issue")
        self.assertEqual(lines, ["FAIL Dispatch: dispatch read INFRA-993 -> Title: another issue"])
        self.assertEqual(fails, 1)


if __name__ == "__main__":
    unittest.main()
