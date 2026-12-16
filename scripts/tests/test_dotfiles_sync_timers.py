#!/usr/bin/env python3
"""scripts/dotfiles-sync's tools step arms every timer a dev box declares, after any update.

The dev box takes its updates through dotfiles-sync and dotfiles-publish, which both run the tools
step, and through no dotfiles-follow: devbox/install.sh retires it there. A change that moves a cleaner
to a new timer (box-cleanup's caps, hourly and reap passes, 2026-12-16) would otherwise stop that
cleaner until someone ran devbox/install.sh again. So on a dev box, which the step knows by a systemd
user unit linked into ~/.dotfiles/devbox, it runs installers/expected-timers.sh: it reloads the user
manager and arms each timer devbox/expected-timers.txt names. A machine with no such link arms
nothing.

Technique: a ~/.dotfiles under a HOME of its own, holding this checkout's installers/expected-timers.sh,
installers/lib.sh and devbox/, as an update to this head leaves it, on a box that armed box-cleanup and
unit-health-watch before; `dotfiles-sync --tools ~/.dotfiles`, the step alone, as dotfiles-publish
runs it. `systemctl` is a stub that keeps each unit's state, `mise` one that installs nothing.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import final, override

DOTFILES = Path(__file__).resolve().parents[2]
SYNC = DOTFILES / "scripts" / "dotfiles-sync"
IN_AGENTBOX = Path("/.dockerenv").exists()

# systemctl --user, for what installers/lib.sh and installers/expected-timers.sh ask: a unit is enabled
# and active once `enable --now` named it, or when STUB_PRE_ARMED lists it.
SYSTEMCTL_STUB = r"""#!/bin/bash
echo "$*" >>"$STUB_LOG"
unit="${*: -1}"
armed() { [[ -e "$STUB_STATE/$1" || " ${STUB_PRE_ARMED:-} " == *" $1 "* ]]; }
say() { [[ "$*" == *--quiet* ]] || echo "$1"; }
case "$*" in
    "--user daemon-reload") ;;
    "--user enable --now "*) : >"$STUB_STATE/$unit" ;;
    "--user is-enabled "*) if armed "$unit"; then say enabled; exit 0; fi; say not-found; exit 1 ;;
    "--user is-active "*) if armed "$unit"; then say active; exit 0; fi; say inactive; exit 3 ;;
    "--user list-timers --all "*) armed "$unit" && printf 'NEXT LEFT LAST PASSED UNIT ACTIVATES\n- - - - %s x\n' "$unit" ;;
    "--user show -p NextElapseUSecRealtime --value "*) echo "Thu 2026-12-17 00:00:00 UTC" ;;
    "--user cat "*) armed "$unit" ;;
esac
exit 0
"""

NEW_TIMERS = ("box-cleanup-hourly.timer", "box-cleanup-reap.timer", "box-cleanup-caps.timer")


def write_stub(directory: Path, name: str, text: str) -> None:
    path = directory / name
    _ = path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@final
@unittest.skipIf(IN_AGENTBOX, "inside an agentbox the installer refuses by design")
class SyncArmsDeclaredTimers(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    checkout: Path = Path()
    user_units: Path = Path()
    log: Path = Path()
    state: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.checkout = self.home / ".dotfiles"
        (self.checkout / "installers").mkdir(parents=True)
        for name in ("expected-timers.sh", "lib.sh"):
            _ = shutil.copy2(DOTFILES / "installers" / name, self.checkout / "installers" / name)
        _ = shutil.copytree(DOTFILES / "devbox", self.checkout / "devbox", symlinks=True)
        self.user_units = self.home / ".config" / "systemd" / "user"
        self.log = self.root / "systemctl.log"
        self.state = self.root / "units"
        self.state.mkdir()
        stubs = self.root / "bin"
        stubs.mkdir()
        write_stub(stubs, "systemctl", SYSTEMCTL_STUB)
        write_stub(stubs, "systemd-detect-virt", "#!/bin/sh\necho none\n")
        write_stub(stubs, "mise", "#!/bin/sh\nexit 0\n")
        self.env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(self.home), "STUB_LOG": str(self.log),
                    "STUB_STATE": str(self.state), "MISE_DATA_DIR": str(self.root / "mise"),
                    "DOTFILES_TOOLS_TIMEOUT": "60",
                    # What the box ran before this update: devbox/install.sh's box-cleanup and
                    # unit-health-watch, and the distribution's launchpadlib timer.
                    "STUB_PRE_ARMED": "box-cleanup.timer unit-health-watch.timer launchpadlib-cache-clean.timer"}

    def link_old_units(self, relative: bool = False) -> None:
        """The links devbox/install.sh made before this update; RELATIVE makes each a relative link."""
        self.user_units.mkdir(parents=True)
        for unit in ("box-cleanup.service", "box-cleanup.timer", "unit-health-watch.service", "unit-health-watch.timer"):
            target = self.checkout / "devbox" / unit
            (self.user_units / unit).symlink_to(os.path.relpath(target, self.user_units) if relative else target)

    def sync_tools(self, checkout: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(SYNC), "--tools", str(checkout or self.checkout)], env=self.env,
                              capture_output=True, text=True, timeout=300, check=False)

    def systemctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.root / "bin" / "systemctl"), "--user", *args], env=self.env,
                              capture_output=True, text=True, check=False)

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def test_an_update_alone_leaves_every_new_pass_timer_armed_and_running(self) -> None:
        self.link_old_units()
        r = self.sync_tools()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tools: `expected-timers.sh` passed", r.stdout)
        calls = self.calls()
        self.assertIn("--user daemon-reload", calls)
        for timer in NEW_TIMERS:
            self.assertIn(f"--user enable --now {timer}", calls)
            self.assertEqual(self.systemctl("is-active", timer).stdout.strip(), "active", timer)
            for unit in (timer, timer.replace(".timer", ".service")):
                link = self.user_units / unit
                self.assertTrue(link.is_symlink() and link.samefile(self.checkout / "devbox" / unit), unit)
        # What was already armed is reloaded, not enabled again.
        self.assertNotIn("--user enable --now box-cleanup.timer", calls)

    def test_a_relative_unit_link_marks_a_dev_box(self) -> None:
        self.link_old_units(relative=True)
        r = self.sync_tools()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tools: `expected-timers.sh` passed", r.stdout)
        for timer in NEW_TIMERS:
            self.assertIn(f"--user enable --now {timer}", self.calls())

    def test_a_unit_link_through_another_name_of_the_checkout_marks_a_dev_box(self) -> None:
        # ~/.dotfiles is a symlink to the real checkout, and the units link to the real path. The step
        # is given ~/.dotfiles, then the real path.
        real = self.root / "src" / "dotfiles"
        real.parent.mkdir()
        _ = self.checkout.rename(real)
        self.checkout.symlink_to(real)
        self.user_units.mkdir(parents=True)
        for unit in ("box-cleanup.service", "box-cleanup.timer"):
            (self.user_units / unit).symlink_to(real / "devbox" / unit)
        for given in (self.checkout, real):
            # Each run starts from the box before the update: no new timer armed or linked.
            self.log.unlink(missing_ok=True)
            for armed in self.state.iterdir():
                armed.unlink()
            for timer in NEW_TIMERS:
                for unit in (timer, timer.replace(".timer", ".service")):
                    (self.user_units / unit).unlink(missing_ok=True)
            r = self.sync_tools(given)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("tools: `expected-timers.sh` passed", r.stdout, given)
            for timer in NEW_TIMERS:
                self.assertIn(f"--user enable --now {timer}", self.calls(), given)

    def test_a_machine_with_no_dev_box_unit_arms_nothing(self) -> None:
        r = self.sync_tools()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"tools: no systemd user unit here links into {self.checkout}/devbox; timers not armed",
                      r.stdout)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    _ = unittest.main()
