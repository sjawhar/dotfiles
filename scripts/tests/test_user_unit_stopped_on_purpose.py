#!/usr/bin/env python3
"""installers/lib.sh user_unit_stopped_on_purpose for a path unit.

installers/voxtype.sh links voxtype-vocabulary-reload.path and .service from ~/.dotfiles, outside
the unit search path. `systemctl --user disable` then removes the path unit's link, so a path unit
someone disabled reads not-found, and the link of its service, still to the unit in ~/.dotfiles, is
the sign it was armed here. A re-run of the installer must leave that unit off.

Technique: the systemctl stub of test_arm_user_timer, which answers is-enabled from $STUB_ENABLED and
is-active from $STUB_ACTIVE; HOME is a scratch directory with the ~/.dotfiles units.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_arm_user_timer import LIB, SYSTEMCTL_STUB, write_stub


class StoppedOnPurposePath(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.home = root / "home"
        self.units = self.home / ".dotfiles" / "voxtype"
        self.units.mkdir(parents=True)
        for suffix in ("path", "service"):
            (self.units / f"demo.{suffix}").write_text(f"[Unit]\nDescription=demo {suffix}\n")
        self.user_units = self.home / ".config" / "systemd" / "user"
        self.user_units.mkdir(parents=True)
        stub_dir = root / "bin"
        stub_dir.mkdir()
        write_stub(stub_dir, "systemctl", SYSTEMCTL_STUB)
        self.env = {"PATH": f"{stub_dir}:/usr/bin:/bin", "HOME": str(self.home),
                    "STUB_LOG": str(root / "systemctl.log")}

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def stopped(self, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", 'source "$1"; user_unit_stopped_on_purpose demo.path "$2"', "check", str(LIB),
             str(self.units)],
            capture_output=True, text=True, env={**self.env, **extra}, check=False, timeout=30)

    def test_a_disabled_path_unit_whose_service_link_remains_was_stopped(self) -> None:
        (self.user_units / "demo.service").symlink_to(self.units / "demo.service")
        result = self.stopped(STUB_ENABLED="not-found", STUB_ACTIVE="inactive")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("demo.path is disabled and not running", result.stdout)

    def test_a_new_path_unit_was_not_stopped(self) -> None:
        result = self.stopped(STUB_ENABLED="not-found", STUB_ACTIVE="inactive")
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_a_masked_unit_was_stopped_and_the_remedy_unmasks_it(self) -> None:
        # An installer that links over the mask's /dev/null link undoes the mask.
        for state in ("masked", "masked-runtime"):
            with self.subTest(state=state):
                result = self.stopped(STUB_ENABLED=state, STUB_ACTIVE="inactive")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("systemctl --user unmask demo.path", result.stdout)

    def test_an_enabled_or_running_path_unit_was_not_stopped(self) -> None:
        (self.user_units / "demo.service").symlink_to(self.units / "demo.service")
        for enabled, active in (("enabled", "inactive"), ("not-found", "active")):
            with self.subTest(enabled=enabled, active=active):
                result = self.stopped(STUB_ENABLED=enabled, STUB_ACTIVE=active)
                self.assertEqual(result.returncode, 1, result.stdout)


if __name__ == "__main__":
    unittest.main()
