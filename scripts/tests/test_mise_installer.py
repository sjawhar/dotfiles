#!/usr/bin/env python3
"""installers/mise.sh writes ~/.miserc.toml so that mise ends its config search below this home.

A test that runs a command with HOME set to a temporary directory and the caller's PATH reaches a
mise shim. With the working directory under the real home, mise looked for project config in each
parent directory, found ~/.config/mise/config.toml, loaded it as a project config that is not
trusted under that HOME, and exited 1. On 2026-12-31 that failed 78 agent-infra Go test cases in
legion/dbsnapshot and TestTheLeanKitSetupCommand in a worktree under /home/sami, which passed in a
tree under /mnt/scratch. A ceiling at the home stops the search below it, and mise reads
~/.miserc.toml from any directory under the home when the caller's HOME is outside the home.

Technique: DOTFILES_DIR points the installer at a scratch dotfiles tree whose bin/mise is a stand-in
that does nothing, and HOME at a scratch home. The real mise then loads config under two HOMEs:
the scratch home (the owner), and another directory (a test's HOME).
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_dotfiles_sync import real_binary

INSTALLER = Path(__file__).resolve().parents[2] / "installers/mise.sh"
MARKER = "# Written by installers/mise.sh in the dotfiles. Delete this line to keep your own edits."


class MiseInstallerCeiling(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.other = self.root / "other-home"
        self.work = self.home / "src" / "project"
        for d in (self.home, self.other, self.work):
            d.mkdir(parents=True)
        self.dotfiles = self.root / "dotfiles"
        (self.dotfiles / "bin").mkdir(parents=True)
        (self.dotfiles / "mise").mkdir()
        # [env] makes mise require trust before it loads the file as a project config.
        (self.dotfiles / "mise.toml").write_text('[env]\nFROM_GLOBAL = "1"\n')
        (self.dotfiles / "mise" / "mise.conf").write_text("")
        stand_in = self.dotfiles / "bin" / "mise"
        stand_in.write_text("#!/bin/sh\nexit 0\n")
        stand_in.chmod(0o755)
        self.miserc = self.home / ".miserc.toml"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def install(self, home: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(home or self.home), "PATH": "/usr/bin:/bin", "DOTFILES_DIR": str(self.dotfiles)}
        r = subprocess.run(["bash", str(INSTALLER), "--skip-mise"], capture_output=True, text=True, env=env,
                           cwd=self.root, check=False, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def mise_env(self, home: Path) -> subprocess.CompletedProcess[str]:
        mise = real_binary("mise")
        return subprocess.run([mise, "env"], capture_output=True, text=True, cwd=self.work,
                              env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, check=False, timeout=60)

    def test_writes_a_ceiling_at_the_home(self) -> None:
        self.install()
        self.assertEqual(self.miserc.read_text(), f"{MARKER}\nceiling_paths = ['{self.home}']\n")

    def test_a_second_run_changes_nothing(self) -> None:
        self.install()
        before = self.miserc.stat()
        r = self.install()
        after = self.miserc.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        self.assertNotIn("wrote", r.stdout)

    def test_rewrites_its_own_file_and_leaves_another(self) -> None:
        self.miserc.write_text(f"{MARKER}\nceiling_paths = ['/elsewhere']\n")
        self.install()
        self.assertEqual(self.miserc.read_text(), f"{MARKER}\nceiling_paths = ['{self.home}']\n")
        own = "env = ['development']\n"
        self.miserc.write_text(own)
        r = self.install()
        self.assertEqual(self.miserc.read_text(), own)
        self.assertIn(f"{self.miserc} was not written here", r.stderr)

    def test_a_home_toml_cannot_quote_is_left_alone(self) -> None:
        odd = self.root / "it's-home"
        odd.mkdir()
        r = self.install(odd)
        self.assertFalse((odd / ".miserc.toml").exists())
        self.assertIn("is left alone", r.stderr)

    def test_a_foreign_home_under_this_home_no_longer_reads_the_global_config(self) -> None:
        self.install()
        self.miserc.rename(self.root / "kept.toml")
        # Control: without the ceiling, the failure this installer step exists for.
        r = self.mise_env(self.other)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("are not trusted", r.stderr)
        (self.root / "kept.toml").rename(self.miserc)
        r = self.mise_env(self.other)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FROM_GLOBAL", r.stdout)
        # The owner still loads the file as the global config.
        r = self.mise_env(self.home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("FROM_GLOBAL=1", r.stdout)

    def test_a_home_with_a_newline_is_left_alone(self) -> None:
        odd = self.root / "new\nline"
        odd.mkdir()
        r = self.install(odd)
        self.assertFalse((odd / ".miserc.toml").exists())
        self.assertIn("is left alone", r.stderr)

    def test_a_home_reached_through_a_symlink_gets_its_real_path(self) -> None:
        # mise compares the ceiling with the working directory's real path; a ceiling at the
        # link's path does not stop the search.
        link = self.root / "link-home"
        link.symlink_to(self.home)
        self.install(link)
        self.assertEqual(self.miserc.read_text(), f"{MARKER}\nceiling_paths = ['{self.home}']\n")
        r = self.mise_env(self.other)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FROM_GLOBAL", r.stdout)


if __name__ == "__main__":
    unittest.main()
