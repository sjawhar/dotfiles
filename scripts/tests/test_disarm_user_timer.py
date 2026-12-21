#!/usr/bin/env python3
"""installers/lib.sh disarm_user_timer: take back a user timer that arm_user_timer armed.

devbox/install.sh arms box-cleanup.timer, which runs the daily sweeps, and disarms the timers it no
longer arms: the daily cleaners' own and the timers whose units this repository removed, the 15-minute
caps pass and the cleaners it ran. A timer whose unit file is gone can no longer be `disable`d, so its
.wants link goes by hand.

Technique: the stubs of test_arm_user_timer (`systemctl` logs each call, `systemd-detect-virt`
answers $STUB_VIRT); HOME is a scratch directory with the ~/.dotfiles units and the links
arm_user_timer would have made.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_arm_user_timer import IN_AGENTBOX, LIB, SYSTEMCTL_STUB, write_stub

DOTFILES = Path(__file__).resolve().parents[2]


class DisarmUserTimer(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.home = root / "home"
        self.units = self.home / ".dotfiles" / "timers"
        self.units.mkdir(parents=True)
        for suffix in ("service", "timer"):
            (self.units / f"demo.{suffix}").write_text(f"[Unit]\nDescription=demo {suffix}\n")
        stub_dir = root / "bin"
        stub_dir.mkdir()
        write_stub(stub_dir, "systemctl", SYSTEMCTL_STUB)
        write_stub(stub_dir, "systemd-detect-virt", 'echo "${STUB_VIRT:-none}"')
        self.log = root / "systemctl.log"
        self.user_units = self.home / ".config" / "systemd" / "user"
        self.user_units.mkdir(parents=True)
        self.env = {"PATH": f"{stub_dir}:/usr/bin:/bin", "HOME": str(self.home), "STUB_LOG": str(self.log),
                    "STUB_LISTED": ""}

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def link(self, suffix: str, target: Path | None = None) -> Path:
        path = self.user_units / f"demo.{suffix}"
        path.symlink_to(target or self.units / f"demo.{suffix}")
        return path

    def disarm(self, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", 'set -euo pipefail; source "$1"; disarm_user_timer timers demo', "disarm", str(LIB)],
            capture_output=True, text=True, env={**self.env, **extra}, check=False, timeout=30)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_disables_the_timer_and_removes_both_links(self) -> None:
        timer, service = self.link("timer"), self.link("service")
        result = self.disarm()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--user disable --now demo.timer", self.calls())
        self.assertEqual(self.calls()[-1], "--user daemon-reload")
        self.assertFalse(timer.is_symlink())
        self.assertFalse(service.is_symlink())
        self.assertIn("disarming it", result.stdout)
        self.assertTrue((self.units / "demo.timer").exists(), "the unit in ~/.dotfiles stays")

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_a_box_that_never_armed_it_changes_nothing(self) -> None:
        result = self.disarm()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((result.stdout, self.calls()), ("", []))

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_a_unit_of_the_same_name_from_elsewhere_is_left_alone(self) -> None:
        other = self.home / "elsewhere"
        other.mkdir()
        (other / "demo.timer").write_text("[Unit]\n")
        timer = self.link("timer", other / "demo.timer")
        result = self.disarm()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertTrue(timer.is_symlink())

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_a_failed_disable_fails_it_and_keeps_the_links(self) -> None:
        timer = self.link("timer")
        stub = Path(self.env["PATH"].split(":")[0]) / "systemctl"
        stub.write_text(stub.read_text().replace('"--user enable --now "*)', '"--user disable --now "*) exit 1 ;;\n'
                                                 '    "--user enable --now "*)'))
        result = self.disarm()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(timer.is_symlink())

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_a_link_that_cannot_be_resolved_stays_and_fails_it(self) -> None:
        # Sol's review of 2461c423: with both realpath calls failing, two empty answers matched and a
        # foreign link was removed.
        other = self.home / "elsewhere"
        other.mkdir()
        (other / "demo.timer").write_text("[Unit]\n")
        timer = self.link("timer", other / "demo.timer")
        write_stub(Path(self.env["PATH"].split(":")[0]), "realpath", "exit 1")
        result = self.disarm()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot resolve", result.stderr)
        self.assertTrue(timer.is_symlink())
        self.assertEqual(self.calls(), [])

    def test_refuses_inside_an_agentbox(self) -> None:
        self.link("timer")
        result = self.disarm(STUB_VIRT="docker")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_a_timer_whose_unit_file_is_gone_is_stopped_and_unlinked(self) -> None:
        timer, service = self.link("timer"), self.link("service")
        wants = self.user_units / "timers.target.wants"
        wants.mkdir()
        (wants / "demo.timer").symlink_to(timer)
        for suffix in ("service", "timer"):
            (self.units / f"demo.{suffix}").unlink()
        # The timer runs and its oneshot service is between runs, as a live timer's usually is.
        result = self.disarm(STUB_ACTIVE="active", STUB_INACTIVE_UNITS="demo.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--user stop demo.timer", self.calls())
        self.assertNotIn("--user disable --now demo.timer", self.calls())
        self.assertEqual(self.calls()[-1], "--user daemon-reload")
        for link in (timer, service, wants / "demo.timer"):
            self.assertFalse(link.is_symlink(), link)

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_a_stopped_timer_whose_unit_file_is_gone_is_only_unlinked(self) -> None:
        timer = self.link("timer")
        (self.units / "demo.timer").unlink()
        result = self.disarm()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--user stop demo.timer", self.calls())
        self.assertFalse(timer.is_symlink())

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_a_timer_whose_state_cannot_be_read_keeps_its_links(self) -> None:
        # Sol's probe: a manager that cannot be reached read as "not running", and the links went.
        timer = self.link("timer")
        (self.units / "demo.timer").unlink()
        result = self.disarm(STUB_ACTIVE="Failed to connect to bus")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot tell whether demo.timer runs", result.stderr)
        self.assertTrue(timer.is_symlink())

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_a_relative_link_to_a_gone_unit_is_taken_back(self) -> None:
        # Sol's review of b21d8881: a relative link escaped retirement.
        for suffix in ("timer", "service"):
            self.link(suffix, Path(os.path.relpath(self.units / f"demo.{suffix}", self.user_units)))
            (self.units / f"demo.{suffix}").unlink()
        result = self.disarm()
        self.assertEqual(result.returncode, 0, result.stderr)
        for suffix in ("timer", "service"):
            self.assertFalse((self.user_units / f"demo.{suffix}").is_symlink(), suffix)

    @unittest.skipIf(IN_AGENTBOX, "inside an agentbox the helper refuses by design")
    def test_a_wants_link_of_the_same_name_to_another_unit_stays(self) -> None:
        # Sol's review of b21d8881: a .wants link was matched by its name alone.
        timer = self.link("timer")
        (self.units / "demo.timer").unlink()
        other = self.home / "elsewhere" / "demo.timer"
        other.parent.mkdir()
        _ = other.write_text("[Timer]\n")
        mine, theirs = self.user_units / "timers.target.wants", self.user_units / "default.target.wants"
        for wants, target in ((mine, timer), (theirs, other)):
            wants.mkdir()
            (wants / "demo.timer").symlink_to(target)
        result = self.disarm()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((mine / "demo.timer").is_symlink())
        self.assertTrue((theirs / "demo.timer").is_symlink())


class DevboxInstallCleaners(unittest.TestCase):
    """devbox/install.sh arms box-cleanup's timer, and disarms every cleaner's own and every retired one."""

    def test_arms_box_cleanup_and_disarms_the_rest(self) -> None:
        install = (DOTFILES / "devbox" / "install.sh").read_text()
        steps = re.findall(r'^\s*"([a-z0-9-]+)\|/', (DOTFILES / "devbox" / "box-cleanup").read_text(), re.M)
        # The steps that once ran from a timer of their own.
        timed = [s for s in steps if (DOTFILES / "devbox" / f"{s}.timer").exists()]
        self.assertEqual(len(timed), 3, timed)
        armed = re.findall(r"^\s*arm_user_timer devbox ([a-z0-9-]+)\s*$", install, re.M)
        self.assertIn("box-cleanup", armed)
        self.assertEqual([s for s in steps if s in armed], [], "a step box-cleanup runs has its own timer armed")
        loop = re.search(r"^for retired in (.*?); do\n\s*disarm_user_timer devbox \"\$retired\"\ndone$",
                         install, re.M | re.S)
        self.assertIsNotNone(loop, "no disarm loop over the retired timers")
        assert loop is not None
        retired = loop.group(1).replace("\\\n", " ").split()
        for name in timed:
            self.assertIn(name, retired)
        for name in ("box-cleanup-caps", "gocache-cap", "nvme-cache-cap", "docker-cap", "session-scratch-reap"):
            self.assertIn(name, retired)
            self.assertFalse((DOTFILES / "devbox" / f"{name}.timer").exists(), name)
        self.assertEqual([name for name in retired if name in armed], [])


if __name__ == "__main__":
    unittest.main()
