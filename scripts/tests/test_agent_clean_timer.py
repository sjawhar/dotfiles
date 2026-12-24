#!/usr/bin/env python3
"""installers/agent-clean-timer.sh: install a root-owned copy of devbox/agent-clean and its units,
and arm agent-clean.timer, which runs the service's steps as root every 6 hours.
installers/expected-timers.sh, which scripts/dotfiles-sync runs after every update, runs it last.

Technique: INSTALL_ROOT puts every path the installer writes under a scratch directory; `sudo` is a
stub that drops `-n`, logs and runs the command as this user (or fails, with STUB_SUDO_FAIL);
`systemctl` is a stub that logs each call and answers the timer's state from STUB_STATE and
STUB_ACTIVE, and lists it unless STUB_UNLISTED is set.
"""

from __future__ import annotations

import os
import pwd
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import final, override

from scripts.tests.test_arm_user_timer import IN_AGENTBOX, write_stub

DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers" / "agent-clean-timer.sh"
ME = pwd.getpwuid(os.getuid()).pw_name

SUDO_STUB = r"""
[[ "${1:-}" == -n ]] && shift
echo "sudo $*" >>"$STUB_LOG"
[[ -z "${STUB_SUDO_FAIL:-}" ]] || exit 1
exec "$@"
"""

SYSTEMCTL_STUB = r"""
echo "systemctl $*" >>"$STUB_LOG"
case "$*" in
    "is-enabled agent-clean.timer") echo "${STUB_STATE:-disabled}"; [[ "${STUB_STATE:-disabled}" == enabled ]] ;;
    "is-active agent-clean.timer") echo "${STUB_ACTIVE:-inactive}"; [[ "${STUB_ACTIVE:-inactive}" == active ]] ;;
    "list-timers --all agent-clean.timer")
        echo "NEXT LEFT LAST PASSED UNIT ACTIVATES"
        [[ -n "${STUB_UNLISTED:-}" ]] || echo "- - - - agent-clean.timer agent-clean.service" ;;
    "show -p NextElapseUSecRealtime --value agent-clean.timer") echo "Thu 2026-12-17 00:00:00 UTC" ;;
esac
exit 0
"""

INSTALLED = {"devbox/agent-clean": "usr/local/sbin/agent-clean",
             "devbox/agent-clean.service": "etc/systemd/system/agent-clean.service",
             "devbox/agent-clean.timer": "etc/systemd/system/agent-clean.timer"}
DROPIN = "etc/systemd/system/agent-clean.service.d/50-user.conf"


@final
@unittest.skipIf(IN_AGENTBOX, "inside an agentbox the installer refuses by design")
class AgentCleanTimer(unittest.TestCase):
    root: Path = Path()
    install_root: Path = Path()
    log: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.install_root = self.root / "install-root"
        self.install_root.mkdir()
        stubs = self.root / "bin"
        stubs.mkdir()
        write_stub(stubs, "sudo", SUDO_STUB)
        write_stub(stubs, "systemctl", SYSTEMCTL_STUB)
        write_stub(stubs, "systemd-detect-virt", "echo none")
        self.log = self.root / "calls.log"
        # As this user the stub sudo cannot make a file root's, so INSTALL_OWNER is this user here.
        self.env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(self.root / "home"), "STUB_LOG": str(self.log),
                    "INSTALL_ROOT": str(self.install_root), "INSTALL_OWNER": f"{os.getuid()}:{os.getgid()}"}

    def on_the_box(self) -> None:
        (self.install_root / "mnt" / "scratch" / ME).mkdir(parents=True)

    def install(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(INSTALLER), *args], capture_output=True, text=True,
                              env={**self.env, **extra}, check=False, timeout=60)

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def test_a_box_without_its_scratch_disk_gets_nothing(self) -> None:
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"no /mnt/scratch/{ME} here; agent-clean.timer not installed", r.stdout)
        self.assertEqual(self.calls(), [])
        self.assertEqual(list(self.install_root.iterdir()), [])

    def test_it_installs_root_owned_copies_and_arms_the_timer(self) -> None:
        self.on_the_box()
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for src, dest in INSTALLED.items():
            self.assertEqual((self.install_root / dest).read_bytes(), (DOTFILES / src).read_bytes(), dest)
        self.assertTrue((self.install_root / INSTALLED["devbox/agent-clean"]).stat().st_mode & stat.S_IXOTH)
        self.assertEqual((self.install_root / DROPIN).read_text(encoding="utf-8"),
                         f"[Service]\nEnvironment=AGENT_CLEAN_USER={ME}\n")
        calls = self.calls()
        self.assertIn("systemctl daemon-reload", calls)
        self.assertEqual(calls[-4:-2], ["sudo systemctl enable --now agent-clean.timer",
                                        "systemctl enable --now agent-clean.timer"])
        self.assertIn("agent-clean.timer: armed (Thu 2026-12-17 00:00:00 UTC)", r.stdout)
        # A second run finds every file in place: nothing written, no reload, the timer enabled again.
        self.log.unlink()
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("wrote", r.stdout)
        self.assertNotIn("systemctl daemon-reload", self.calls())
        self.assertIn("systemctl enable --now agent-clean.timer", self.calls())

    def test_a_copy_with_the_right_bytes_but_an_unsafe_mode_is_installed_again(self) -> None:
        # Sol's review of 7792a501: a user-owned 0777 script with matching bytes stayed, and root runs it.
        self.on_the_box()
        _ = self.install()
        script = self.install_root / INSTALLED["devbox/agent-clean"]
        script.chmod(0o777)
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"wrote {script}", r.stdout)
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o755)
        self.assertEqual(self.install("--check", STUB_STATE="enabled", STUB_ACTIVE="active").returncode, 0)
        script.chmod(0o777)
        r = self.install("--check", STUB_STATE="enabled", STUB_ACTIVE="active")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{script} differs from", r.stdout)

    def test_without_sudo_nothing_is_installed(self) -> None:
        self.on_the_box()
        r = self.install(STUB_SUDO_FAIL="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("sudo -n failed; agent-clean.timer not installed or updated", r.stderr)
        self.assertFalse((self.install_root / "etc").exists())

    def test_a_masked_timer_is_left_alone(self) -> None:
        self.on_the_box()
        r = self.install(STUB_STATE="masked")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("agent-clean.timer: masked on purpose; left alone", r.stdout)
        self.assertFalse([c for c in self.calls() if c.startswith("sudo")])

    def test_a_timer_that_does_not_register_fails(self) -> None:
        self.on_the_box()
        r = self.install(STUB_UNLISTED="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("agent-clean.timer: did not register", r.stderr)

    def test_check_says_what_differs_and_changes_nothing(self) -> None:
        self.on_the_box()
        r = self.install("--check")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{self.install_root}/usr/local/sbin/agent-clean differs", r.stdout)
        self.assertIn("agent-clean.timer: NOT ARMED (disabled/inactive)", r.stdout)
        self.assertFalse((self.install_root / "usr").exists())
        _ = self.install()
        r = self.install("--check", STUB_STATE="enabled", STUB_ACTIVE="active")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_expected_timers_runs_it_after_the_user_timers(self) -> None:
        self.on_the_box()
        devbox = self.root / "home" / ".dotfiles" / "devbox"
        devbox.mkdir(parents=True)
        _ = (devbox / "expected-timers.txt").write_text("# no user timer\n", encoding="utf-8")
        r = subprocess.run(["bash", str(DOTFILES / "installers" / "expected-timers.sh")], capture_output=True, text=True,
                           env=self.env, check=False, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("agent-clean.timer: armed", r.stdout)
        self.assertTrue((self.install_root / INSTALLED["devbox/agent-clean.service"]).exists())

    def test_the_unit_runs_the_five_root_steps_every_6_hours(self) -> None:
        service = (DOTFILES / "devbox" / "agent-clean.service").read_text(encoding="utf-8")
        timer = (DOTFILES / "devbox" / "agent-clean.timer").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^ExecStart=(.*)$", service),
                         ["/usr/local/sbin/agent-clean docker-volumes session-tmp scratch-mktemp stale-tmp bazel-orphans --apply"])
        self.assertIn("AGENT_CLEAN_LOG=/var/lib/agent-clean/log.jsonl AGENT_CLEAN_NOTIFY=1", service)
        self.assertIn("StateDirectory=agent-clean", service)
        self.assertIn("Environment=AGENT_CLEAN_BUDGET_SECONDS=14400", service)
        # The lowest priority, and its own caches reclaimed first.
        for line in ("Nice=19", "IOSchedulingClass=idle", "CPUSchedulingPolicy=idle", "MemoryHigh=8G"):
            self.assertIn(f"\n{line}\n", service)
        self.assertEqual(re.findall(r"(?m)^OnCalendar=(.*)$", timer), ["00/6:00"])
        usage = subprocess.run(["python3", str(DOTFILES / "devbox" / "agent-clean"), "nosuch"], capture_output=True,
                               text=True, check=False).stderr
        for step in ("docker-volumes", "session-tmp", "scratch-mktemp", "stale-tmp", "bazel-orphans"):
            self.assertIn(step, usage.replace(",", " ").split())


if __name__ == "__main__":
    _ = unittest.main()
