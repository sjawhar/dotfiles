#!/usr/bin/env python3
"""installers/omp-session-dsn.sh selects SQL storage only beside agent-infra's --psc proxy unit."""

from __future__ import annotations

import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers" / "omp-session-dsn.sh"
LIB = DOTFILES / "installers" / "lib.sh"
UNIT_NAME = "cloud-sql-proxy-agents-postgres.service"
EXEC_START = "ExecStart=%h/.local/bin/cloud-sql-proxy {flag} --auto-iam-authn --address 127.0.0.1 --port 5432 theorem-agent-infra:us-west1:agents-postgres\n"


def write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class OmpSessionDsnInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.home = root / "home"
        dotfiles = self.home / ".dotfiles"
        for source in (INSTALLER, LIB):
            target = dotfiles / "installers" / source.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        for unit in ("omp-session-dsn.service", "omp-session-dsn.timer"):
            target = dotfiles / "omp" / unit
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text((DOTFILES / "omp" / unit).read_text(encoding="utf-8"), encoding="utf-8")
        write_executable(self.home / ".local" / "bin" / "cloud-sql-proxy", "exit 0")
        stubs = root / "bin"
        write_executable(stubs / "hostname", "echo sami-devbox")
        write_executable(stubs / "systemctl", "exit 0")
        self.installer = dotfiles / "installers" / INSTALLER.name
        self.units = self.home / ".config" / "systemd" / "user"
        self.marker = self.home / ".omp" / "session-sql-enabled"
        self.env = {"HOME": str(self.home), "PATH": f"{stubs}:/usr/bin:/bin"}

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def install(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(self.installer)], capture_output=True, text=True, env=self.env, check=False)

    def write_unit(self, flag: str) -> Path:
        unit = self.units / UNIT_NAME
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Service]\n" + EXEC_START.format(flag=flag), encoding="utf-8")
        return unit

    def assert_refused(self, result: subprocess.CompletedProcess[str], says: str) -> None:
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(says, result.stderr)
        self.assertFalse(self.marker.exists(), "SQL storage was selected")
        self.assertFalse((self.units / "omp-session-dsn.timer").exists(), "the timer was linked")

    def test_no_proxy_unit_selects_nothing(self) -> None:
        self.assert_refused(self.install(), "is missing or a link")

    def test_a_linked_proxy_unit_selects_nothing(self) -> None:
        target = self.write_unit("--psc").rename(self.home / "elsewhere.service")
        (self.units / UNIT_NAME).symlink_to(target)
        self.assert_refused(self.install(), "is missing or a link")

    def test_the_old_private_ip_unit_selects_nothing(self) -> None:
        self.write_unit("--private-ip")
        self.assert_refused(self.install(), "has no --psc")

    def test_the_psc_unit_selects_sql_storage_and_is_left_alone(self) -> None:
        unit = self.write_unit("--psc")
        before = unit.read_text(encoding="utf-8")
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(self.marker.is_file())
        self.assertEqual(unit.read_text(encoding="utf-8"), before)
        self.assertFalse(unit.is_symlink())
        for name in ("omp-session-dsn.service", "omp-session-dsn.timer"):
            self.assertEqual((self.units / name).readlink(), self.home / ".dotfiles" / "omp" / name)
        second = self.install()
        self.assertEqual(second.returncode, 0, second.stderr)


if __name__ == "__main__":
    unittest.main()
