#!/usr/bin/env python3
"""installers/expected-timers.sh: arm every timer devbox/expected-timers.txt names, except one someone
stopped on purpose, which it names, leaves alone and counts; disarm every timer still linked to a
unit file ~/.dotfiles no longer has, so an update that deletes a timer turns it off; and remove every
service link left leading to such a file, so an update that deletes a service leaves no link to it.

Technique: the stubs of test_arm_user_timer (`systemctl` logs each call and answers the unit's state
from $STUB_ENABLED and $STUB_ACTIVE until an `enable --now` succeeds); HOME is a scratch directory
whose ~/.dotfiles holds the list and the timer's units in omp/.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_arm_user_timer import IN_AGENTBOX, SYSTEMCTL_STUB, write_stub

INSTALLER = Path(__file__).resolve().parents[2] / "installers" / "expected-timers.sh"


@unittest.skipIf(IN_AGENTBOX, "inside an agentbox the installer refuses by design")
class ExpectedTimers(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.home = root / "home"
        dotfiles = self.home / ".dotfiles"
        (dotfiles / "devbox").mkdir(parents=True)
        (dotfiles / "devbox" / "expected-timers.txt").write_text("demo.timer  # owner: the test\n")
        self.units = dotfiles / "omp"
        self.units.mkdir()
        for suffix in ("service", "timer"):
            (self.units / f"demo.{suffix}").write_text(f"[Unit]\nDescription=demo {suffix}\n")
        stub_dir = root / "bin"
        stub_dir.mkdir()
        write_stub(stub_dir, "systemctl", SYSTEMCTL_STUB)
        write_stub(stub_dir, "systemd-detect-virt", "echo none")
        self.log = root / "systemctl.log"
        self.user_units = self.home / ".config" / "systemd" / "user"
        # INSTALL_ROOT holds no mnt/scratch/<user>, so installers/agent-clean-timer.sh, which this
        # installer runs last, installs nothing (test_agent_clean_timer.py covers it).
        self.env = {"PATH": f"{stub_dir}:/usr/bin:/bin", "HOME": str(self.home), "STUB_LOG": str(self.log),
                    "INSTALL_ROOT": str(root / "install-root"),
                    "STUB_LISTED": "NEXT LEFT LAST PASSED UNIT ACTIVATES\n- - - - demo.timer demo.service\n"}

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def install(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(INSTALLER), *args], capture_output=True, text=True,
                              env={**self.env, **extra}, check=False, timeout=30)

    def link_retired(self, how: str = "absolute") -> list[Path]:
        """The links devbox/install.sh made for a timer whose units this repository has since deleted:
        absolute, relative, or through another name of the checkout ("alias": ~/.dotfiles is a link
        to the real checkout, and the units link to the real path)."""
        self.user_units.mkdir(parents=True, exist_ok=True)
        dotfiles = self.home / ".dotfiles"
        if how == "alias":
            real = self.home / "real-dotfiles"
            _ = dotfiles.rename(real)
            dotfiles.symlink_to(real)
            dotfiles = real
        links: list[Path] = []
        for suffix in ("service", "timer"):
            link = self.user_units / f"gone.{suffix}"
            target = dotfiles / "devbox" / f"gone.{suffix}"
            link.symlink_to(os.path.relpath(target, self.user_units) if how == "relative" else target)
            links.append(link)
        wants = self.user_units / "timers.target.wants"
        wants.mkdir()
        (wants / "gone.timer").symlink_to(links[1])
        return [*links, wants / "gone.timer"]

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_a_timer_someone_stopped_is_left_alone_and_counted(self) -> None:
        # `systemctl --user disable --now demo.timer` took the timer's link and kept the service's.
        self.user_units.mkdir(parents=True)
        (self.user_units / "demo.service").symlink_to(self.units / "demo.service")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("someone stopped it on purpose", result.stdout)
        self.assertIn("0 already armed, 0 armed now, 1 left alone, 0 could not be armed", result.stdout)
        self.assertNotIn("--user enable --now demo.timer", self.calls())
        self.assertFalse((self.user_units / "demo.timer").exists())

    def test_a_timer_of_this_user_manager_someone_stopped_is_left_alone(self) -> None:
        # A lane's timer whose unit files stand in ~/.config/systemd/user, not in ~/.dotfiles.
        for path in self.units.iterdir():
            path.unlink()
        self.user_units.mkdir(parents=True)
        (self.user_units / "demo.timer").write_text("[Timer]\nOnCalendar=hourly\n")
        result = self.install(STUB_ENABLED="disabled")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("someone stopped it on purpose", result.stdout)
        self.assertIn("1 left alone", result.stdout)
        self.assertNotIn("--user enable --now demo.timer", self.calls())

    def test_a_new_timer_is_armed(self) -> None:
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--user enable --now demo.timer", self.calls())
        self.assertIn("0 already armed, 1 armed now, 0 left alone, 0 could not be armed", result.stdout)

    def assert_retired_timer_disarmed(self, how: str) -> None:
        links = self.link_retired(how)
        result = self.install(STUB_ACTIVE="active")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("--user stop gone.timer", self.calls())
        for link in links:
            self.assertFalse(link.is_symlink(), link)
        self.assertIn(", 1 retired timers disarmed", result.stdout)

    def test_a_timer_whose_units_were_deleted_is_disarmed(self) -> None:
        self.assert_retired_timer_disarmed("absolute")

    def test_a_relative_link_to_deleted_units_is_disarmed(self) -> None:
        # Sol's review of b21d8881: a relative link escaped retirement.
        self.assert_retired_timer_disarmed("relative")

    def test_a_link_through_another_name_of_the_checkout_is_disarmed(self) -> None:
        self.assert_retired_timer_disarmed("alias")

    def test_check_names_a_retired_timer_and_changes_nothing(self) -> None:
        links = self.link_retired()
        result = self.install("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gone.timer: ARMED, BUT ~/.dotfiles/devbox NO LONGER HAS ITS UNIT", result.stdout)
        for link in links:
            self.assertTrue(link.is_symlink(), link)
        self.assertNotIn("--user stop gone.timer", self.calls())

    def test_a_link_to_a_unit_outside_the_dotfiles_is_left_alone(self) -> None:
        self.user_units.mkdir(parents=True)
        link = self.user_units / "lane.timer"
        link.symlink_to(self.home / "elsewhere" / "lane.timer")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertIn(", 0 retired timers disarmed", result.stdout)

    def link_retired_service(self) -> list[Path]:
        """A service an installer linked with no timer (a box watch's .service, say), whose unit file
        this repository has since deleted: its link, the one `enable` made in a .wants directory to
        that link, and one in another .wants directory straight to the unit file."""
        self.user_units.mkdir(parents=True, exist_ok=True)
        target = self.home / ".dotfiles" / "devbox" / "gone-svc.service"
        link = self.user_units / "gone-svc.service"
        link.symlink_to(target)
        wants = self.user_units / "default.target.wants"
        wants.mkdir()
        (wants / "gone-svc.service").symlink_to(link)
        other = self.user_units / "multi-user.target.wants"
        other.mkdir()
        (other / "gone-svc.service").symlink_to(target)
        return [link, wants / "gone-svc.service", other / "gone-svc.service"]

    def link_kept_services(self) -> list[Path]:
        """The controls: a link to a service unit ~/.dotfiles still has, and a dangling link to a unit
        outside ~/.dotfiles, which is not this repository's to take back."""
        self.user_units.mkdir(parents=True, exist_ok=True)
        (self.units / "kept.service").write_text("[Unit]\nDescription=kept\n")
        live = self.user_units / "kept.service"
        live.symlink_to(self.units / "kept.service")
        elsewhere = self.user_units / "lane.service"
        elsewhere.symlink_to(self.home / "elsewhere" / "lane.service")
        return [live, elsewhere]

    def test_a_service_link_whose_unit_was_deleted_is_removed(self) -> None:
        links = self.link_retired_service()
        kept = self.link_kept_services()
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for link in links:
            self.assertFalse(link.is_symlink(), link)
            self.assertIn(f"gone-svc.service: removed {link}", result.stdout)
        for link in kept:
            self.assertTrue(link.is_symlink(), link)
        self.assertIn(", 3 retired service links removed", result.stdout)

    def test_check_names_a_retired_service_link_and_changes_nothing(self) -> None:
        links = self.link_retired_service()
        kept = self.link_kept_services()
        result = self.install("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gone-svc.service: LINKED, BUT ~/.dotfiles/devbox NO LONGER HAS ITS UNIT", result.stdout)
        for link in links + kept:
            self.assertTrue(link.is_symlink(), link)
        self.assertIn(", 0 retired service links removed", result.stdout)

    def test_a_running_service_whose_unit_was_deleted_keeps_its_links_and_is_named(self) -> None:
        # Stopping a running service is a person's call: the links stay and the run fails, saying so.
        links = self.link_retired_service()
        result = self.install(STUB_ACTIVE="active")
        self.assertNotEqual(result.returncode, 0)
        for link in links:
            self.assertTrue(link.is_symlink(), link)
        self.assertIn("gone-svc.service: is active, but ~/.dotfiles/devbox no longer has its unit", result.stderr)
        self.assertNotIn("--user stop gone-svc.service", self.calls())
        self.assertIn(", 0 retired service links removed", result.stdout)


if __name__ == "__main__":
    unittest.main()
