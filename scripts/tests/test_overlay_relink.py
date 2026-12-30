#!/usr/bin/env python3
"""Tests for scripts/overlay-relink: a systemd user unit link to a file of the checkout that is gone,
and a link install.sh made to the checkout's gws/accounts.json or mailbox.toml, move to the private
overlay's copy when the overlay holds it, and stay, with one line, when it does not. Anything else
at a link's path is left alone.

Each case copies the real script, the installers/lib.sh and scripts/overlay-env.sh it sources into
a throwaway checkout at $HOME/.dotfiles (or a real path that $HOME/.dotfiles links to), and runs it
with DOTFILES_DIR set, as the tools steps of dotfiles-follow and dotfiles-sync run it.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = ("scripts/overlay-relink", "scripts/overlay-env.sh", "installers/lib.sh")
# (the link in $HOME, the file in the checkout and in the overlay, the overlay-missing sentence)
PAIRS = (
    (".config/gws/accounts.json", "gws/accounts.json", "gws's work account"),
    (".config/mailbox/config.toml", "mailbox.toml", "mailbox's work account"),
)


class OverlayRelink(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.dotfiles = self.home / ".dotfiles"
        self.make_checkout(self.dotfiles)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_checkout(self, checkout: Path) -> None:
        for name in FILES:
            (checkout / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, checkout / name)
        for _link, path, _what in PAIRS:
            (checkout / path).parent.mkdir(parents=True, exist_ok=True)
            (checkout / path).write_text(f"public {path}\n")

    def with_overlay(self, checkout: Path) -> None:
        for _link, path, _what in PAIRS:
            copy = checkout / ".secrets/dotfiles" / path
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_text(f"overlay {path}\n")

    def old_links(self, spelled: str) -> list[Path]:
        """The links installers/gws.sh and installers/mailbox.sh made at 83f41648."""
        links = []
        for link, path, _what in PAIRS:
            at = self.home / link
            at.parent.mkdir(parents=True, exist_ok=True)
            at.symlink_to(f"{spelled}/{path}")
            links.append(at)
        return links

    def run_relink(self, checkout: Path) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "DOTFILES_DIR": str(checkout)}
        result = subprocess.run(
            ["bash", str(checkout / "scripts/overlay-relink")],
            env=env, capture_output=True, text=True, check=False, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_a_link_to_the_checkout_file_moves_to_the_overlay_copy(self) -> None:
        real = self.root / "real-dotfiles"
        for name, checkout, spelled in (
            ("DOTFILES_DIR", self.dotfiles, str(self.dotfiles)),
            ("$HOME/.dotfiles", real, str(self.home / ".dotfiles")),
        ):
            with self.subTest(spelling=name):
                if checkout == real:
                    shutil.rmtree(self.dotfiles)
                    self.make_checkout(real)
                    self.dotfiles.symlink_to(real)
                    shutil.rmtree(self.home / ".config")
                self.with_overlay(checkout)
                links = self.old_links(spelled)
                result = self.run_relink(checkout)
                for at, (_link, path, _what) in zip(links, PAIRS):
                    self.assertEqual(os.readlink(at), str(checkout / ".secrets/dotfiles" / path))
                    self.assertEqual(at.read_text(), f"overlay {path}\n")
                    self.assertIn(f"overlay-relink: {at} now points at", result.stdout)
                self.assertEqual(result.stderr, "")
                again = self.run_relink(checkout)
                self.assertEqual((again.stdout, again.stderr), ("", ""), "a second run changes nothing")

    def test_without_the_overlay_copy_the_link_stays_and_one_line_says_so(self) -> None:
        links = self.old_links(str(self.dotfiles))
        result = self.run_relink(self.dotfiles)
        for at, (_link, path, what) in zip(links, PAIRS):
            self.assertEqual(os.readlink(at), f"{self.dotfiles}/{path}")
            self.assertEqual(result.stderr.count(f"{what} comes from the private overlay"), 1, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_a_file_a_foreign_link_or_no_link_is_left_alone(self) -> None:
        self.with_overlay(self.dotfiles)
        gws = self.home / PAIRS[0][0]
        gws.parent.mkdir(parents=True)
        gws.write_text("a file of the machine's own\n")
        mailbox = self.home / PAIRS[1][0]
        mailbox.parent.mkdir(parents=True)
        elsewhere = self.root / "elsewhere.toml"
        elsewhere.write_text("elsewhere\n")
        mailbox.symlink_to(elsewhere)
        result = self.run_relink(self.dotfiles)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertFalse(gws.is_symlink())
        self.assertEqual(gws.read_text(), "a file of the machine's own\n")
        self.assertEqual(os.readlink(mailbox), str(elsewhere))
        gws.unlink()
        mailbox.unlink()
        self.assertEqual(self.run_relink(self.dotfiles).stdout, "", "no link: nothing to move")
        self.assertFalse(gws.exists() or gws.is_symlink())

    def unit_link(self, name: str, target: Path) -> Path:
        units = self.home / ".config/systemd/user"
        units.mkdir(parents=True, exist_ok=True)
        link = units / name
        link.symlink_to(target)
        return link

    def test_a_dangling_unit_link_moves_to_the_overlay_copy(self) -> None:
        """The units installers/omp-session-dsn.sh linked at 83f41648 to omp/<unit>, which this change
        deletes: the overlay holds them at the same relative paths."""
        copy = self.dotfiles / ".secrets/dotfiles/omp/session.timer"
        copy.parent.mkdir(parents=True)
        copy.write_text("[Timer]\n")
        link = self.unit_link("session.timer", self.dotfiles / "omp/session.timer")
        wants = self.home / ".config/systemd/user/timers.target.wants"
        wants.mkdir()
        (wants / "session.timer").symlink_to(link)
        self.assertFalse(link.exists(), "control: the link dangles before the run")
        result = self.run_relink(self.dotfiles)
        self.assertEqual(os.readlink(link), str(copy))
        self.assertEqual((wants / "session.timer").read_text(), "[Timer]\n", "the enable link reads it again")
        self.assertIn(f"overlay-relink: {link} now points at {copy}", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_a_dangling_unit_link_the_overlay_lacks_stays_with_one_line(self) -> None:
        target = self.dotfiles / "omp/proxy.service"
        link = self.unit_link("proxy.service", target)
        result = self.run_relink(self.dotfiles)
        self.assertEqual(os.readlink(link), str(target), "left in place: enable links point at it")
        self.assertEqual(
            result.stderr.splitlines(),
            [f"overlay-relink: {link} points at {target}, which is gone, and the private overlay has no omp/proxy.service; left in place"],
        )

    def test_a_live_unit_link_or_one_outside_the_checkout_is_left_alone(self) -> None:
        (self.dotfiles / "omp").mkdir()
        (self.dotfiles / "omp/live.service").write_text("[Service]\n")
        live = self.unit_link("live.service", self.dotfiles / "omp/live.service")
        foreign = self.unit_link("foreign.service", self.root / "gone/foreign.service")
        copy = self.dotfiles / ".secrets/dotfiles/omp/live.service"
        copy.parent.mkdir(parents=True)
        copy.write_text("[Service]\n")
        result = self.run_relink(self.dotfiles)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertEqual(os.readlink(live), str(self.dotfiles / "omp/live.service"))
        self.assertEqual(os.readlink(foreign), str(self.root / "gone/foreign.service"))

    def test_a_relative_dangling_unit_link_moves_to_the_overlay_copy(self) -> None:
        """A relative target names the checkout's file from the link's directory, in the user
        directory and in a *.wants/ below it."""
        copy = self.dotfiles / ".secrets/dotfiles/omp/session.timer"
        copy.parent.mkdir(parents=True)
        copy.write_text("[Timer]\n")
        link = self.unit_link("session.timer", Path("../../../.dotfiles/omp/session.timer"))
        wants = self.home / ".config/systemd/user/timers.target.wants"
        wants.mkdir()
        enabled = wants / "session.timer"
        enabled.symlink_to("../../../../.dotfiles/omp/session.timer")
        self.assertFalse(link.exists() or enabled.exists(), "control: both links dangle before the run")
        result = self.run_relink(self.dotfiles)
        for at in (link, enabled):
            self.assertEqual(os.readlink(at), str(copy))
            self.assertEqual(at.read_text(), "[Timer]\n")
            self.assertIn(f"overlay-relink: {at} now points at {copy}", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_a_relative_dangling_unit_link_the_overlay_lacks_stays_with_one_line(self) -> None:
        link = self.unit_link("proxy.service", Path("../../../.dotfiles/omp/proxy.service"))
        result = self.run_relink(self.dotfiles)
        self.assertEqual(os.readlink(link), "../../../.dotfiles/omp/proxy.service", "left in place")
        self.assertEqual(
            result.stderr.splitlines(),
            [
                f"overlay-relink: {link} points at {self.dotfiles}/omp/proxy.service, which is gone, and the"
                " private overlay has no omp/proxy.service; left in place"
            ],
        )

    def test_a_relative_link_to_the_checkout_file_moves_to_the_overlay_copy(self) -> None:
        self.with_overlay(self.dotfiles)
        for link, path, _what in PAIRS:
            at = self.home / link
            at.parent.mkdir(parents=True, exist_ok=True)
            at.symlink_to(f"../../.dotfiles/{path}")
            self.assertEqual(at.read_text(), f"public {path}\n", "control: the link reads the checkout's file")
        result = self.run_relink(self.dotfiles)
        for link, path, _what in PAIRS:
            at = self.home / link
            self.assertEqual(os.readlink(at), str(self.dotfiles / ".secrets/dotfiles" / path))
            self.assertIn(f"overlay-relink: {at} now points at", result.stdout)
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
