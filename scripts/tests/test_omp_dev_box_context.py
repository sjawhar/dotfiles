#!/usr/bin/env python3
"""installers/omp.sh gives a dev box the omp context `theorem`.

On a machine with /etc/dev-box and no ${XDG_CONFIG_HOME:-$HOME/.config}/omp/context, the installer
writes `theorem` there, so a session that starts outside the launchers (a person's terminal, an ssh
command) loads the `theorem` entries of omp/scopes.yml, Slack among them, rather than none. A file
or a link that is there stays as it is, and a machine without the marker gets no file.

As test_omp_marketplace_installer.py does, the test extracts the installer's function and runs it
with a marker of its own, so it runs none of the installer's other steps.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[2] / "installers" / "omp.sh"
FUNCTION = "dev_box_omp_context"


def extract_function() -> str:
    source = INSTALLER.read_text(encoding="utf-8")
    matches = re.findall(rf"^{FUNCTION}\(\) \{{\n.*?^\}}\n", source, re.MULTILINE | re.DOTALL)
    if len(matches) != 1:
        raise AssertionError(f"{FUNCTION}: found {len(matches)} definitions")
    return matches[0]


class DevBoxContext(unittest.TestCase):
    root: Path
    home: Path
    marker: Path
    function: str

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.marker = self.root / "etc" / "dev-box"
        self.marker.mkdir(parents=True)
        self.function = extract_function()

    def run_function(self, **env: str) -> Path:
        """Run it as the installer does, under `set -euo pipefail`; the context file it reads."""
        script = f"set -euo pipefail\n{self.function}\n{FUNCTION} \"$1\"\n"
        result = subprocess.run(["bash", "-c", script, "_", str(self.marker)],
                                env={"HOME": str(self.home), "PATH": "/usr/bin:/bin", **env},
                                capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = Path(env.get("XDG_CONFIG_HOME", self.home / ".config"))
        return config / "omp" / "context"

    def test_a_dev_box_without_the_file_gets_theorem(self) -> None:
        context = self.run_function()
        self.assertEqual(context.read_text(encoding="utf-8"), "theorem\n")
        self.assertEqual(sorted(p.name for p in context.parent.iterdir()), ["context"])

    def test_it_writes_under_xdg_config_home(self) -> None:
        config = self.root / "xdg"
        context = self.run_function(XDG_CONFIG_HOME=str(config))
        self.assertEqual(context.read_text(encoding="utf-8"), "theorem\n")
        self.assertFalse((self.home / ".config").exists())

    def test_a_file_or_a_link_that_is_there_stays(self) -> None:
        context = self.home / ".config" / "omp" / "context"
        context.parent.mkdir(parents=True)
        for text in ("personal\n", "", "work\n"):
            with self.subTest(text=text):
                context.write_text(text, encoding="utf-8")
                self.run_function()
                self.assertEqual(context.read_text(encoding="utf-8"), text)
        context.unlink()
        context.symlink_to(self.root / "missing")
        self.run_function()
        self.assertTrue(context.is_symlink())
        self.assertFalse((self.root / "missing").exists())

    def test_a_machine_without_the_marker_gets_no_file(self) -> None:
        self.marker.rmdir()
        self.assertFalse(self.run_function().exists())

    def test_the_installer_asks_for_etc_dev_box(self) -> None:
        source = INSTALLER.read_text(encoding="utf-8")
        self.assertEqual(re.findall(rf"^{FUNCTION} .*$", source, re.MULTILINE), [f"{FUNCTION} /etc/dev-box"])


if __name__ == "__main__":
    unittest.main()
