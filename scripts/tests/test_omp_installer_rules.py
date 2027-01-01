#!/usr/bin/env python3
"""installers/omp.sh leaves ~/.omp/agent/SAMI-RULES.md to whoever installs Sami's rules.

The installer makes no link there: an absent path stays absent, and a link or a regular file that is there stays as
it is. The test runs the installer's lines before its `scripts/omp-link-rules` call in a scratch home, with the real
installers/lib.sh and a stub scripts/omp-models-build, and checks that the setup still makes the next link (lsp.json).
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[2] / "installers" / "omp.sh"
RULES = Path(".omp/agent/SAMI-RULES.md")


class InstallerRules(unittest.TestCase):
    def scratch_home(self) -> Path:
        home = Path(self.enterContext(tempfile.TemporaryDirectory())) / "home"
        (home / RULES).parent.mkdir(parents=True)
        return home

    def install(self, home: Path) -> None:
        dotfiles = home.parent / "dotfiles"
        # An existing context makes the setup independent of the host's /etc/dev-box.
        context = home / ".config" / "omp" / "context"
        context.parent.mkdir(parents=True)
        _ = context.write_text("personal\n", encoding="utf-8")

        shared_rules = dotfiles / ".claude" / "CLAUDE.md"
        shared_rules.parent.mkdir(parents=True)
        _ = shared_rules.write_text("checkout rules\n", encoding="utf-8")
        lsp = dotfiles / "omp" / "lsp.json"
        lsp.parent.mkdir(parents=True)
        _ = lsp.write_text("{}\n", encoding="utf-8")

        build_models = dotfiles / "scripts" / "omp-models-build"
        build_models.parent.mkdir(parents=True)
        _ = build_models.write_text("#!/bin/bash\nprintf '{}\\n' > \"$1\"\n", encoding="utf-8")
        build_models.chmod(0o755)

        installer = dotfiles / "installers" / "omp.sh"
        installer.parent.mkdir(parents=True)
        installer.with_name("lib.sh").symlink_to(INSTALLER.with_name("lib.sh"))
        prefix, stop, _ = INSTALLER.read_text(encoding="utf-8").partition(
            '\n"${DOTFILES_DIR}/scripts/omp-link-rules"\n',
        )
        self.assertTrue(stop, "could not find the end of the installer's initial setup")
        _ = installer.write_text(prefix + "\n", encoding="utf-8")

        result = subprocess.run(
            ["bash", str(installer)],
            env={"HOME": str(home), "PATH": "/usr/bin:/bin", "DOTFILES_DIR": str(dotfiles)},
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((home / ".omp" / "agent" / "lsp.json").readlink(), lsp)

    def test_install_leaves_absent_rules_absent(self) -> None:
        home = self.scratch_home()
        self.install(home)
        rules = home / RULES
        self.assertFalse(rules.exists() or rules.is_symlink())

    def test_install_preserves_a_private_rules_link(self) -> None:
        home = self.scratch_home()
        private_rules = home / "private-rules.md"
        _ = private_rules.write_text("private rules\n", encoding="utf-8")
        (home / RULES).symlink_to(private_rules)

        self.install(home)

        self.assertEqual((home / RULES).readlink(), private_rules)

    def test_install_preserves_a_regular_rules_file(self) -> None:
        home = self.scratch_home()
        rules = home / RULES
        original = b"local rules\n"
        _ = rules.write_bytes(original)

        self.install(home)

        self.assertFalse(rules.is_symlink())
        self.assertEqual(rules.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
