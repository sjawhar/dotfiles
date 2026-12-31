#!/usr/bin/env python3
"""installers/omp.sh on a Mac, which keeps omp 18 until release 2.

omp_viewport_link (installers/lib.sh) links the viewport extension on Darwin, where omp 18 loads it, and removes the
link elsewhere, where omp 19's TUI lacks what it imports. installers/omp.sh calls it, and so does
scripts/omp-link-rules, which dotfiles-sync runs on every sync: a Linux host that linked viewport.ts before omp 19
loses the link without a reinstall. It removes only a link the dotfiles made: one to the dotfiles' viewport.ts, or a
dangling one into the dotfiles. A user's own viewport.ts, or a link of theirs to another file, stays.
omp_config_copy turns a linked ~/.omp/agent/config.yml into a copy with the cp both GNU and BSD have (BSD cp has no
--remove-destination).

As test_omp_dev_box_context.py does, the test extracts each installers/omp.sh function and runs it with
installers/lib.sh, under `set -euo pipefail`, with a stand-in uname or cp first on PATH.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
INSTALLER = REPO / "installers" / "omp.sh"
LINK_RULES = REPO / "scripts" / "omp-link-rules"
BSD_CP = """#!/bin/bash
for arg in "$@"; do
    case $arg in --*) echo "cp: illegal option -- ${arg#--}" >&2; exit 64 ;; esac
done
exec /bin/cp "$@"
"""


def extract_function(name: str) -> str:
    source = INSTALLER.read_text(encoding="utf-8")
    matches = re.findall(rf"^{name}\(\) \{{\n.*?^\}}\n", source, re.MULTILINE | re.DOTALL)
    if len(matches) != 1:
        raise AssertionError(f"{name}: found {len(matches)} definitions")
    return matches[0]


class OmpInstallerOnDarwin(unittest.TestCase):
    root: Path
    bin: Path
    agent: Path

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.agent = self.root / "home" / ".omp" / "agent"
        (self.agent / "extensions").mkdir(parents=True)

    def stub(self, name: str, text: str) -> None:
        path = self.bin / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)

    def run_function(self, name: str, arg: Path) -> subprocess.CompletedProcess[str]:
        own = "" if name == "omp_viewport_link" else extract_function(name)
        script = f'set -euo pipefail\nsource "{REPO}/installers/lib.sh"\n{own}\n{name} "$1"\n'
        return subprocess.run(["bash", "-c", script, "_", str(arg)], env=self.env(),
                              capture_output=True, text=True, timeout=30, check=False)

    def env(self) -> dict[str, str]:
        return {"HOME": str(self.root / "home"), "PATH": f"{self.bin}:/usr/bin:/bin", "DOTFILES_DIR": str(REPO)}

    def test_darwin_links_the_viewport_extension_and_linux_removes_it(self) -> None:
        link = self.agent / "extensions" / "viewport.ts"
        for system, linked in (("Darwin", True), ("Linux", False), ("Darwin", True)):
            with self.subTest(system=system):
                self.stub("uname", f'#!/bin/bash\n[ "$*" = -s ] && echo {system}\n')
                result = self.run_function("omp_viewport_link", self.agent / "extensions")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(link.is_symlink(), linked)
                if linked:
                    self.assertEqual(link.resolve(), (REPO / "omp" / "extensions" / "viewport.ts").resolve())
                    self.assertTrue(link.resolve().is_file())

    def test_every_sync_links_the_viewport_on_darwin_and_removes_it_elsewhere(self) -> None:
        link = self.agent / "extensions" / "viewport.ts"
        link.symlink_to(REPO / "omp" / "extensions" / "viewport.ts")
        for system, linked in (("Linux", False), ("Darwin", True), ("Linux", False)):
            with self.subTest(system=system):
                self.stub("uname", f'#!/bin/bash\n[ "$*" = -s ] && echo {system}\n')
                result = subprocess.run([str(LINK_RULES)], env=self.env(), capture_output=True, text=True, timeout=30,
                                        check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(link.is_symlink(), linked)
                self.assertTrue((self.agent / "rules" / "slack-shared-channels.md").is_symlink())

    def test_linux_removes_only_a_viewport_link_the_dotfiles_made(self) -> None:
        self.stub("uname", '#!/bin/bash\n[ "$*" = -s ] && echo Linux\n')
        self.stub("realpath", '#!/bin/sh\necho "realpath: illegal option -- m" >&2\nexit 64\n')
        link = self.agent / "extensions" / "viewport.ts"
        mine = self.root / "mine.ts"
        _ = mine.write_text("mine\n", encoding="utf-8")
        ours = REPO / "omp" / "extensions"
        live = self.root / "home" / ".dotfiles" / "omp" / "extensions"
        live.mkdir(parents=True)
        (live / "outside-alias.ts").symlink_to(self.root / "gone.ts")
        alias = self.root / "alias.ts"
        alias.symlink_to(ours / "viewport.ts")
        rows: tuple[tuple[str, Path | str | None, bool], ...] = (
            ("a user's file", "mine\n", True),
            ("a link to the user's file", mine, True),
            ("a dangling link elsewhere", self.root / "gone.ts", True),
            ("a dangling link out of the dotfiles", ours / ".." / ".." / ".." / "gone.ts", True),
            ("a dangling link out of the dotfiles past a missing directory",
             ours / "missing" / ".." / ".." / ".." / ".." / "gone.ts", True),
            ("a dangling link through a dotfiles link to elsewhere", live / "outside-alias.ts", True),
            ("the dotfiles' link", ours / "viewport.ts", False),
            ("a link through the user's link to the dotfiles' viewport", alias, False),
            ("the live checkout's link", live / "viewport.ts", False),
            ("a dangling link into the dotfiles", ours / "gone.ts", False),
            ("a dangling link elsewhere in the dotfiles", REPO / "omp" / "gone.ts", False),
            ("nothing", None, False),
        )
        for entry in ("omp_viewport_link", "omp-link-rules"):
            for name, made, kept in rows:
                with self.subTest(entry=entry, row=name):
                    if link.is_symlink() or link.exists():
                        link.unlink()
                    if isinstance(made, str):
                        _ = link.write_text(made, encoding="utf-8")
                    elif made is not None:
                        link.symlink_to(made)
                    if entry == "omp_viewport_link":
                        result = self.run_function(entry, self.agent / "extensions")
                    else:
                        result = subprocess.run([str(LINK_RULES)], env=self.env(), capture_output=True, text=True,
                                                timeout=30, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(link.is_symlink() or link.exists(), kept)
                    if isinstance(made, str):
                        self.assertEqual(link.read_text(encoding="utf-8"), made)
                    elif kept:
                        self.assertEqual(os.readlink(link), str(made))

    def test_a_linked_config_becomes_a_copy_with_bsd_cp(self) -> None:
        self.stub("cp", BSD_CP)
        source = self.root / "shared-config.yml"
        source.write_text("theme:\n  dark: titanium\n", encoding="utf-8")
        config = self.agent / "config.yml"
        config.symlink_to(source)
        result = self.run_function("omp_config_copy", config)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(config.is_symlink())
        self.assertEqual(config.read_text(encoding="utf-8"), "theme:\n  dark: titanium\n")
        self.assertEqual(source.read_text(encoding="utf-8"), "theme:\n  dark: titanium\n")
        self.assertEqual(sorted(p.name for p in self.agent.iterdir()), ["config.yml", "extensions"])

    def test_a_file_stays_and_a_missing_config_is_written_empty(self) -> None:
        config = self.agent / "config.yml"
        self.assertEqual(self.run_function("omp_config_copy", config).returncode, 0)
        self.assertEqual(config.read_text(encoding="utf-8"), "{}\n")
        config.write_text("mine: true\n", encoding="utf-8")
        self.assertEqual(self.run_function("omp_config_copy", config).returncode, 0)
        self.assertEqual(config.read_text(encoding="utf-8"), "mine: true\n")

    def test_a_dangling_link_stops_the_install(self) -> None:
        self.stub("cp", BSD_CP)
        config = self.agent / "config.yml"
        config.symlink_to(self.root / "missing.yml")
        result = self.run_function("omp_config_copy", config)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "missing.yml").exists())

    def test_the_installer_calls_both_functions(self) -> None:
        source = INSTALLER.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^omp_config_copy .*$", source, re.MULTILINE), ['omp_config_copy "${OMP_AGENT_DIR}/config.yml"'])
        self.assertEqual(re.findall(r"^omp_viewport_link .*$", source, re.MULTILINE), ['omp_viewport_link "${OMP_AGENT_DIR}/extensions"'])
        self.assertNotIn("viewport.ts", "".join(re.findall(r"^rm -f .*$", source, re.MULTILINE)))


if __name__ == "__main__":
    unittest.main()
