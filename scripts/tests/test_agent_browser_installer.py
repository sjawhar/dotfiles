#!/usr/bin/env python3
"""The browser installer links the idle timeout before it downloads Chrome.

A second run keeps the existing link unchanged and still runs the browser install command.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "installers/agent-browser.sh"
CONFIG = ROOT / "agent-browser/config.json"


class AgentBrowserInstaller(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tmp: tempfile.TemporaryDirectory[str]
        self.home: Path
        self.stub_dir: Path
        self.log: Path
        self.link: Path

    def setUp(self) -> None:  # pyright: ignore[reportImplicitOverride]
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.stub_dir = root / "bin"
        self.stub_dir.mkdir()
        self.log = root / "agent-browser.log"
        browser = self.stub_dir / "agent-browser"
        # The stub records whether the link was there when the installer ran it.
        stub = (
            "#!/bin/sh\n"
            + 'if [ -L "$HOME/.agent-browser/config.json" ]; then linked=yes; else linked=no; fi\n'
            + f"printf '%s linked=%s\\n' \"$*\" \"$linked\" >> {shlex.quote(str(self.log))}\n"
        )
        _ = browser.write_text(stub)
        browser.chmod(0o755)
        sysctl = self.stub_dir / "sysctl"
        _ = sysctl.write_text("#!/bin/sh\nprintf '0\\n'\n")
        sysctl.chmod(0o755)
        self.link = self.home / ".agent-browser/config.json"

    def tearDown(self) -> None:  # pyright: ignore[reportImplicitOverride]
        self.tmp.cleanup()

    def install(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(INSTALLER)],
            env={"HOME": str(self.home), "PATH": f"{self.stub_dir}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
        )

    def test_fresh_home_links_config_and_installs_browser(self) -> None:
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.link.is_symlink())
        self.assertEqual(os.readlink(self.link), str(CONFIG))
        self.assertEqual(json.loads(self.link.read_text()), {"idleTimeout": "20m"})
        self.assertEqual(self.log.read_text().splitlines(), ["install linked=yes"])

    def test_second_run_keeps_link_and_installs_again(self) -> None:
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stderr)
        before = os.lstat(self.link)
        second = self.install()
        self.assertEqual(second.returncode, 0, second.stderr)
        after = os.lstat(self.link)
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.log.read_text().splitlines(), ["install linked=yes", "install linked=yes"])


if __name__ == "__main__":
    _ = unittest.main()
