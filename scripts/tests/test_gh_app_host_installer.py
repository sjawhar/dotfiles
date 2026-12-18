#!/usr/bin/env python3
"""installers/gh-app-host.sh: on a Google VM the machine's own git config names the App profile for
host git and includes github-https.gitconfig, so SSH GitHub remotes go over https; the two literal
url rewrites an earlier run wrote there are removed, since the file is their one source; and a rerun
changes nothing. Off a Google VM nothing changes. scripts/on-google-vm is a stub here, and the
installer runs from a copy of the checkout's layout under a HOME of its own."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
OLD_LINES = '[url "https://github.com/"]\n\tinsteadOf = git@github.com:\n\tinsteadOf = ssh://git@github.com/\n'


class GhAppHostInstallerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.checkout = self.tmp / "checkout"
        (self.checkout / "installers").mkdir(parents=True)
        (self.checkout / "scripts").mkdir()
        shutil.copy(DOTFILES / "installers" / "gh-app-host.sh", self.checkout / "installers" / "gh-app-host.sh")
        shutil.copy(DOTFILES / "github-https.gitconfig", self.checkout / "github-https.gitconfig")
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.config = self.home / ".config" / "git" / "config"
        kept = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "XDG_"))}
        self.env = {**kept, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
                    "GIT_CONFIG_NOSYSTEM": "1"}
        self.on_google_vm(True)

    def on_google_vm(self, yes: bool) -> None:
        stub = self.checkout / "scripts" / "on-google-vm"
        stub.write_text(f"#!/bin/sh\nexit {0 if yes else 1}\n", encoding="utf-8")
        stub.chmod(0o755)

    def install(self) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(["bash", str(self.checkout / "installers" / "gh-app-host.sh")], env=self.env,
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def git(self, *argv: str) -> str:
        return subprocess.run(["git", *argv], env=self.env, cwd=self.tmp, capture_output=True, text=True,
                              timeout=60, check=False).stdout.strip()

    def urls(self) -> list[str]:
        return [self.git("ls-remote", "--get-url", url) for url in ("git@github.com:o/r.git", "ssh://git@github.com/o/r.git")]

    def literal_rewrites(self) -> list[str]:
        return self.git("config", "--file", str(self.config), "--get-all", "url.https://github.com/.insteadOf").splitlines()

    def test_on_a_google_vm_ssh_remotes_go_to_https_through_the_included_file(self) -> None:
        # The control: before the run, git keeps each SSH form.
        self.assertEqual(self.urls(), ["git@github.com:o/r.git", "ssh://git@github.com/o/r.git"])
        self.install()
        self.assertEqual(self.urls(), ["https://github.com/o/r.git"] * 2)
        self.assertEqual(self.git("config", "--file", str(self.config), "--get-all", "include.path").splitlines(),
                         [str(self.checkout / "github-https.gitconfig")])
        self.assertEqual(self.literal_rewrites(), [])
        self.assertEqual(self.git("config", "--file", str(self.config), "--get", "gh-app.host-profile"), "agent")

    def test_the_lines_an_earlier_run_wrote_go_and_a_rerun_changes_nothing(self) -> None:
        self.config.parent.mkdir(parents=True)
        self.config.write_text('[gh-app]\n\thost-profile = agent\n' + OLD_LINES
                               + '[url "https://mirror.example/"]\n\tinsteadOf = https://example.org/\n', encoding="utf-8")
        result = self.install()
        self.assertIn("drops its own url git@github.com:", result.stdout)
        self.assertEqual(self.literal_rewrites(), [])
        self.assertEqual(self.urls(), ["https://github.com/o/r.git"] * 2)
        # A rewrite of another URL is not this installer's and stays.
        self.assertEqual(self.git("config", "--file", str(self.config), "--get", "url.https://mirror.example/.insteadOf"),
                         "https://example.org/")
        before = self.config.read_bytes()
        again = self.install()
        self.assertEqual(again.stdout, "")
        self.assertEqual(self.config.read_bytes(), before)

    def test_off_a_google_vm_nothing_changes(self) -> None:
        self.on_google_vm(False)
        result = self.install()
        self.assertIn("not a Google VM", result.stdout)
        self.assertFalse(self.config.exists())


if __name__ == "__main__":
    unittest.main()
