#!/usr/bin/env python3
"""scripts/dotfiles-sync's tools step settles the timers a dev box declares, after any update.

The dev box takes its updates through dotfiles-sync and dotfiles-publish, which both run the tools
step, and through no dotfiles-follow: devbox/install.sh retires it there. A change that adds a timer
would otherwise wait for someone to run devbox/install.sh again, and one that deletes a timer would
leave it armed on the box. So on a dev box, which the step knows by a systemd user unit linked into
~/.dotfiles/devbox, it runs installers/expected-timers.sh: it reloads the user manager, arms each timer
devbox/expected-timers.txt names, and disarms each timer still linked to a unit file the update
deleted, such as box-cleanup-caps.timer, the removed 15-minute cleaner. A machine with no such link
arms nothing.

Technique: a ~/.dotfiles under a HOME of its own, holding this checkout's installers/expected-timers.sh,
installers/lib.sh and devbox/, as an update to this head leaves it, on a box that armed box-cleanup,
box-cleanup-caps and unit-health-watch before; `dotfiles-sync --tools ~/.dotfiles`, the step alone, as
dotfiles-publish runs it. `systemctl` is a stub that keeps each unit's state, `mise` one that installs
nothing.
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
# and active once `enable --now` named it, or when STUB_PRE_ARMED lists it, until `stop` or
# `disable --now` names it.
SYSTEMCTL_STUB = r"""#!/bin/bash
echo "$*" >>"$STUB_LOG"
unit="${*: -1}"
armed() { [[ ! -e "$STUB_STATE/$1.off" ]] && [[ -e "$STUB_STATE/$1" || " ${STUB_PRE_ARMED:-} " == *" $1 "* ]]; }
say() { [[ "$*" == *--quiet* ]] || echo "$1"; }
case "$*" in
    "--user daemon-reload") ;;
    "--user enable --now "*) rm -f "$STUB_STATE/$unit.off"; : >"$STUB_STATE/$unit" ;;
    "--user stop "* | "--user disable --now "*) rm -f "$STUB_STATE/$unit"; : >"$STUB_STATE/$unit.off" ;;
    "--user is-enabled "*) if armed "$unit"; then say enabled; exit 0; fi; say not-found; exit 1 ;;
    "--user is-active "*) if armed "$unit"; then say active; exit 0; fi; say inactive; exit 3 ;;
    "--user list-timers --all "*) armed "$unit" && printf 'NEXT LEFT LAST PASSED UNIT ACTIVATES\n- - - - %s x\n' "$unit" ;;
    "--user show -p NextElapseUSecRealtime --value "*) echo "Thu 2026-12-17 00:00:00 UTC" ;;
    "--user cat "*) armed "$unit" ;;
esac
exit 0
"""

# The timer this head deleted, armed on the box before the update.
RETIRED = "box-cleanup-caps"
PRE_ARMED = f"box-cleanup.timer {RETIRED}.timer unit-health-watch.timer launchpadlib-cache-clean.timer"


def link_units(user_units: Path, devbox: Path, relative: bool = False) -> None:
    """The links devbox/install.sh made before this update, the retired timer's included, which now point at
    files the update deleted; RELATIVE makes each a relative link."""
    user_units.mkdir(parents=True, exist_ok=True)
    for unit in ("box-cleanup.service", "box-cleanup.timer", "unit-health-watch.service", "unit-health-watch.timer",
                 f"{RETIRED}.service", f"{RETIRED}.timer"):
        target = devbox / unit
        (user_units / unit).symlink_to(os.path.relpath(target, user_units) if relative else target)
    wants = user_units / "timers.target.wants"
    wants.mkdir(exist_ok=True)
    (wants / f"{RETIRED}.timer").symlink_to(user_units / f"{RETIRED}.timer")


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
                    "DOTFILES_TOOLS_TIMEOUT": "60", "STUB_PRE_ARMED": PRE_ARMED}

    def sync_tools(self, checkout: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(SYNC), "--tools", str(checkout or self.checkout)], env=self.env,
                              capture_output=True, text=True, timeout=300, check=False)

    def systemctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.root / "bin" / "systemctl"), "--user", *args], env=self.env,
                              capture_output=True, text=True, check=False)

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def test_an_update_alone_disarms_the_timer_it_deleted(self) -> None:
        link_units(self.user_units, self.checkout / "devbox")
        r = self.sync_tools()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tools: `expected-timers.sh` passed", r.stdout)
        calls = self.calls()
        self.assertIn("--user daemon-reload", calls)
        self.assertIn(f"--user stop {RETIRED}.timer", calls)
        self.assertEqual(self.systemctl("is-active", f"{RETIRED}.timer").stdout.strip(), "inactive")
        for link in (self.user_units / f"{RETIRED}.timer", self.user_units / f"{RETIRED}.service",
                     self.user_units / "timers.target.wants" / f"{RETIRED}.timer"):
            self.assertFalse(link.is_symlink(), link)
        # What is still declared stays armed: reloaded, not enabled again.
        self.assertEqual(self.systemctl("is-active", "box-cleanup.timer").stdout.strip(), "active")
        self.assertNotIn("--user enable --now box-cleanup.timer", calls)

    def test_a_relative_unit_link_marks_a_dev_box_and_is_disarmed(self) -> None:
        link_units(self.user_units, self.checkout / "devbox", relative=True)
        r = self.sync_tools()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tools: `expected-timers.sh` passed", r.stdout)
        self.assertIn("--user daemon-reload", self.calls())
        self.assertIn(f"--user stop {RETIRED}.timer", self.calls())
        self.assertFalse((self.user_units / f"{RETIRED}.timer").is_symlink())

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
            self.log.unlink(missing_ok=True)
            r = self.sync_tools(given)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("tools: `expected-timers.sh` passed", r.stdout, given)
            self.assertIn("--user daemon-reload", self.calls(), given)

    def test_a_machine_with_no_dev_box_unit_arms_nothing(self) -> None:
        r = self.sync_tools()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"tools: no systemd user unit here links into {self.checkout}/devbox; timers not armed",
                      r.stdout)
        self.assertEqual(self.calls(), [])


# The line of the tools step that runs installers/expected-timers.sh. A checkout whose step lacks it
# stands for the commit before #474, which sami-devbox ran when `dotfiles-sync local` moved it onto #474
# at 08:06Z on 2026-12-16 and armed nothing.
TIMERS_LINE = 'tools_run "expected-timers.sh" "$dir" "$limit" bash "$dir/installers/expected-timers.sh" || timers_status=$?'


@final
@unittest.skipIf(IN_AGENTBOX, "inside an agentbox the installer refuses by design")
class LocalSyncArmsTheMovedCheckoutsTimers(unittest.TestCase):
    """`dotfiles-sync local`, run from ~/.dotfiles as on the box, runs the tools step of the commit it moved
    onto, not of the script that made the move.

    Technique: a bare origin whose main is this checkout's dotfiles-sync, installers and devbox/ (commit B),
    one commit after the same files with a tools step that arms no timer (commit A); a plain git ~/.dotfiles
    cloned from it, on A or on B, with box-cleanup and the deleted box-cleanup-caps linked and armed as
    devbox/install.sh left them. The systemctl and mise stubs are the ones above.
    """

    root: Path = Path()
    home: Path = Path()
    checkout: Path = Path()
    log: Path = Path()
    state: Path = Path()
    env: dict[str, str] = {}
    old: str = ""
    new: str = ""
    work: Path = Path()
    origin: Path = Path()

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.checkout = self.home / ".dotfiles"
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
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
                    "STUB_PRE_ARMED": PRE_ARMED}
        origin = self.root / "origin.git"
        _ = self.git("init", "-q", "--bare", str(origin), cwd=self.root)
        work = self.root / "work"
        work.mkdir()
        _ = self.git("init", "-q", cwd=work)
        (work / "scripts").mkdir()
        (work / "installers").mkdir()
        for name in ("expected-timers.sh", "lib.sh"):
            _ = shutil.copy2(DOTFILES / "installers" / name, work / "installers" / name)
        _ = shutil.copytree(DOTFILES / "devbox", work / "devbox", symlinks=True)
        text = SYNC.read_text(encoding="utf-8")
        self.assertEqual(text.count(TIMERS_LINE), 1)
        script = work / "scripts" / "dotfiles-sync"
        _ = script.write_text(text.replace(TIMERS_LINE, "printf 'tools: this step arms no timer\\n'"), encoding="utf-8")
        script.chmod(0o755)
        _ = self.git("add", "-A", cwd=work)
        _ = self.git("commit", "-q", "-m", "A: a tools step that arms no timer", cwd=work)
        self.old = self.git("rev-parse", "HEAD", cwd=work)
        _ = script.write_text(text, encoding="utf-8")
        _ = self.git("commit", "-q", "-am", "B: the tools step arms the declared timers", cwd=work)
        self.new = self.git("rev-parse", "HEAD", cwd=work)
        _ = self.git("push", "-q", str(origin), "HEAD:refs/heads/main", cwd=work)
        _ = self.git("clone", "-q", str(origin), str(self.checkout), cwd=self.root)
        self.work, self.origin = work, origin

    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main", *args], cwd=cwd,
                              env=self.env, capture_output=True, text=True, check=True).stdout.strip()

    def box_on(self, commit: str) -> None:
        """~/.dotfiles on COMMIT, its main tracking origin's, with the units devbox/install.sh linked."""
        _ = self.git("checkout", "-q", "-B", "main", commit, cwd=self.checkout)
        _ = self.git("branch", "-q", "--set-upstream-to=origin/main", "main", cwd=self.checkout)
        link_units(self.home / ".config" / "systemd" / "user", self.checkout / "devbox")

    def sync_local(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.checkout / "scripts" / "dotfiles-sync"), "local"], cwd=self.home, env=self.env,
                              capture_output=True, text=True, timeout=300, check=False)

    def is_active(self, unit: str) -> str:
        return subprocess.run([str(self.root / "bin" / "systemctl"), "--user", "is-active", unit], env=self.env,
                              capture_output=True, text=True, check=False).stdout.strip()

    def assert_timers_settled(self, r: subprocess.CompletedProcess[str], head: str = "") -> None:
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.checkout), head or self.new)
        self.assertIn("tools: `expected-timers.sh` passed", r.stdout)
        calls = self.log.read_text(encoding="utf-8").splitlines()
        self.assertIn("--user daemon-reload", calls)
        self.assertIn(f"--user stop {RETIRED}.timer", calls)
        self.assertEqual(self.is_active("box-cleanup.timer"), "active")
        self.assertEqual(self.is_active(f"{RETIRED}.timer"), "inactive")
        self.assertFalse((self.home / ".config" / "systemd" / "user" / f"{RETIRED}.timer").is_symlink())

    def test_a_move_onto_a_step_that_settles_the_timers_settles_them_in_the_same_run(self) -> None:
        self.box_on(self.old)
        r = self.sync_local()
        self.assertNotIn("this step arms no timer", r.stdout)
        self.assert_timers_settled(r)

    def test_a_run_that_moves_nothing_settles_them_too(self) -> None:
        self.box_on(self.new)
        self.assert_timers_settled(self.sync_local())

    def test_a_move_onto_a_script_without_the_tools_mode_runs_the_running_scripts_step(self) -> None:
        # Main goes back to a dotfiles-sync from before its --tools mode (#56), which would take --tools for
        # a host name and sync over ssh. The script that made the move runs its own step instead.
        self.box_on(self.new)
        calls = self.root / "old-sync-calls"
        _ = (self.work / "scripts" / "dotfiles-sync").write_text(f'#!/bin/bash\necho "$*" >>{calls}\nexit 1\n',
                                                                 encoding="utf-8")
        _ = self.git("commit", "-q", "-am", "C: a dotfiles-sync with no --tools mode", cwd=self.work)
        older = self.git("rev-parse", "HEAD", cwd=self.work)
        _ = self.git("push", "-q", str(self.origin), "HEAD:refs/heads/main", cwd=self.work)
        r = self.sync_local()
        self.assertFalse(calls.exists(), r.stdout + r.stderr)
        self.assert_timers_settled(r, head=older)


if __name__ == "__main__":
    _ = unittest.main()
