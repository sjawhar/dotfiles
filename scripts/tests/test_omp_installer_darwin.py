#!/usr/bin/env python3
"""installers/omp.sh with a Mac's cp.

omp_config_copy turns a linked ~/.omp/agent/config.yml into a copy with the cp both GNU and BSD have (BSD cp has no
--remove-destination).

As test_omp_dev_box_context.py does, the test extracts the installers/omp.sh function and runs it with
installers/lib.sh, under `set -euo pipefail`, with a stand-in cp first on PATH.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
INSTALLER = REPO / "installers" / "omp.sh"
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
        script = f'set -euo pipefail\nsource "{REPO}/installers/lib.sh"\n{extract_function(name)}\n{name} "$1"\n'
        return subprocess.run(["bash", "-c", script, "_", str(arg)], env=self.env(),
                              capture_output=True, text=True, timeout=30, check=False)

    def env(self) -> dict[str, str]:
        return {"HOME": str(self.root / "home"), "PATH": f"{self.bin}:/usr/bin:/bin", "DOTFILES_DIR": str(REPO)}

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

    def test_the_installer_calls_it(self) -> None:
        source = INSTALLER.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^omp_config_copy .*$", source, re.MULTILINE), ['omp_config_copy "${OMP_AGENT_DIR}/config.yml"'])


if __name__ == "__main__":
    unittest.main()
