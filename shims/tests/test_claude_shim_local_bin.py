#!/usr/bin/env python3
"""shims/claude looks for claude in ~/.local/bin, where Claude Code's installer (installers/claude.sh) puts it.

.bashrc does not put ~/.local/bin on PATH: on 2026-12-21 the shell of dotfiles-sync's tools step on the laptop
(`ssh ... bash -s`, .bashrc sourced) lacked it, and every claude that step ran exited 127. For claude, the shim looks
there after the PATH entries past its own and before asking mise, under the same wrapper rules. Codex does not get
this step.

Technique: the real shim, through BoundedTestCase.launch, with a HOME of the test's own whose ~/.local/bin holds a
stand-in that prints its name, arguments and PATH; PATH is the shims dir and the system dirs, and DOTFILES_DIR and
MISE_DATA_DIR name empty scratch paths, so mise has nothing to offer.
"""

from __future__ import annotations

from pathlib import Path
from typing import override

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
STAND_IN = '#!/bin/bash\nprintf "%s\\n" "NAME=${0##*/}" "ARGS=$*" "PATH=$PATH"\n'


class ClaudeInItsInstallDir(BoundedTestCase):
    local_bin: Path = Path()
    path: str = ""
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.local_bin = self.home / ".local" / "bin"
        self.local_bin.mkdir(parents=True)
        self.path = f"{SHIMS}:/usr/bin:/bin"
        self.env = {
            "HOME": str(self.home),
            "PATH": self.path,
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "DOTFILES_DIR": str(self.root / "dotfiles"),
            "MISE_DATA_DIR": str(self.root / "mise"),
        }

    def test_claude_off_path_runs_from_claude_codes_install_dir(self) -> None:
        _ = write_executable(self.local_bin / "claude", STAND_IN)
        result = self.launch(["claude", "--version"], cwd=self.root, env=self.env)
        self.assertEqual((result.returncode, result.stdout), (0, f"NAME=claude\nARGS=--version\nPATH={self.path}\n"),
                         result.stderr)

    def test_a_wrapper_there_is_exit_127_not_a_loop(self) -> None:
        (self.local_bin / "claude").symlink_to(SHIMS / "claude")
        result = self.launch(["claude"], cwd=self.root, env=self.env)
        self.assertEqual(result.returncode, 127, result.stdout + result.stderr)
        self.assertIn(f"no claude on PATH past this shim or in {self.local_bin} other than a wrapper", result.stderr)

    def test_codex_off_path_is_not_taken_from_there(self) -> None:
        _ = write_executable(self.local_bin / "codex", STAND_IN)
        result = self.launch(["codex"], cwd=self.root, env=self.env)
        self.assertEqual(result.returncode, 127, result.stdout + result.stderr)
        self.assertIn("no codex on PATH past this shim other than a wrapper", result.stderr)
