#!/usr/bin/env python3
"""installers/user-recover.sh: install a root-owned copy of devbox/user-recover and its unit template,
and enable and start user-recover@<uid>.service for a lingering user. installers/expected-timers.sh,
which scripts/dotfiles-sync runs after every update, runs it after the root timer's installer.

Technique: INSTALL_ROOT puts every path the installer reads or writes under a scratch directory; `sudo`
is a stub that drops `-n`, logs and runs the command as this user (or fails, with STUB_SUDO_FAIL);
`systemctl` is a stub that logs each call and answers the instance's state from STUB_STATE and
STUB_ACTIVE (STUB_STARTS=1 makes it active once started).
"""

from __future__ import annotations

import os
import pwd
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import final, override

from scripts.tests.test_arm_user_timer import IN_AGENTBOX, write_stub

DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers" / "user-recover.sh"
ME = pwd.getpwuid(os.getuid()).pw_name
UNIT = f"user-recover@{os.getuid()}.service"

SUDO_STUB = r"""
[[ "${1:-}" == -n ]] && shift
echo "sudo $*" >>"$STUB_LOG"
[[ -z "${STUB_SUDO_FAIL:-}" ]] || exit 1
exec "$@"
"""

SYSTEMCTL_STUB = r"""
echo "systemctl $*" >>"$STUB_LOG"
started="$(dirname "$STUB_LOG")/started"
case "$*" in
    "is-enabled user-recover@"*) echo "${STUB_STATE:-disabled}"; [[ "${STUB_STATE:-disabled}" == enabled ]] ;;
    "is-active user-recover@"*)
        if [[ -n "${STUB_STARTS:-}" && -e "$started" ]]; then echo active; exit 0; fi
        echo "${STUB_ACTIVE:-inactive}"; [[ "${STUB_ACTIVE:-inactive}" == active ]] ;;
    "start user-recover@"*|"restart user-recover@"*) touch "$started" ;;
esac
exit 0
"""

INSTALLED = {"devbox/user-recover": "usr/local/sbin/user-recover",
             "devbox/user-recover@.service": "etc/systemd/system/user-recover@.service"}


@final
@unittest.skipIf(IN_AGENTBOX, "inside an agentbox the installer refuses by design")
class UserRecoverInstaller(unittest.TestCase):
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
                    "INSTALL_ROOT": str(self.install_root), "INSTALL_OWNER": f"{os.getuid()}:{os.getgid()}",
                    "STUB_STARTS": "1"}

    def lingers(self) -> None:
        linger = self.install_root / "var" / "lib" / "systemd" / "linger"
        linger.mkdir(parents=True)
        (linger / ME).touch()

    def install(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(INSTALLER), *args], capture_output=True, text=True,
                              env={**self.env, **extra}, check=False, timeout=60)

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def test_a_user_who_does_not_linger_gets_nothing(self) -> None:
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{ME} does not linger here; {UNIT} not installed", r.stdout)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.install_root / "usr").exists())

    def test_it_installs_root_owned_copies_and_starts_the_instance(self) -> None:
        self.lingers()
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for src, dest in INSTALLED.items():
            self.assertEqual((self.install_root / dest).read_bytes(), (DOTFILES / src).read_bytes(), dest)
        self.assertEqual(stat.S_IMODE((self.install_root / INSTALLED["devbox/user-recover"]).stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((self.install_root / INSTALLED["devbox/user-recover@.service"]).stat().st_mode), 0o644)
        calls = self.calls()
        self.assertIn("sudo systemctl daemon-reload", calls)
        self.assertIn(f"sudo systemctl enable {UNIT}", calls)
        self.assertIn(f"sudo systemctl restart {UNIT}", calls)
        self.assertIn(f"{UNIT}: running", r.stdout)
        # A second run finds every file in place: nothing written, no reload, no restart.
        self.log.unlink()
        r = self.install(STUB_STATE="enabled")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("wrote", r.stdout)
        self.assertNotIn("sudo systemctl daemon-reload", self.calls())
        self.assertNotIn(f"sudo systemctl restart {UNIT}", self.calls())
        self.assertIn(f"sudo systemctl start {UNIT}", self.calls())

    def test_a_changed_script_restarts_the_running_instance(self) -> None:
        self.lingers()
        _ = self.install()
        script = self.install_root / INSTALLED["devbox/user-recover"]
        _ = script.write_text("old\n", encoding="utf-8")
        self.log.unlink()
        r = self.install(STUB_STATE="enabled", STUB_ACTIVE="active")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"wrote {script}", r.stdout)
        self.assertIn(f"sudo systemctl restart {UNIT}", self.calls())

    def test_a_copy_with_the_right_bytes_but_an_unsafe_mode_is_installed_again(self) -> None:
        self.lingers()
        _ = self.install()
        script = self.install_root / INSTALLED["devbox/user-recover"]
        script.chmod(0o777)
        r = self.install("--check", STUB_STATE="enabled", STUB_ACTIVE="active")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{script} differs from", r.stdout)
        r = self.install(STUB_STATE="enabled")
        self.assertIn(f"wrote {script}", r.stdout)
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o755)

    def test_without_sudo_nothing_is_installed(self) -> None:
        self.lingers()
        r = self.install(STUB_SUDO_FAIL="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"sudo -n failed; {UNIT} not installed or updated", r.stderr)
        self.assertFalse((self.install_root / "etc").exists())

    def test_a_masked_instance_is_left_alone(self) -> None:
        self.lingers()
        r = self.install(STUB_STATE="masked")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{UNIT}: masked on purpose; left alone", r.stdout)
        self.assertFalse([c for c in self.calls() if c.startswith("sudo")])

    def test_an_instance_someone_disabled_and_stopped_is_left_alone(self) -> None:
        self.lingers()
        _ = self.install()
        self.log.unlink()
        r = self.install(STUB_STATE="disabled", STUB_ACTIVE="inactive", STUB_STARTS="")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{UNIT}: disabled and stopped on purpose; left alone", r.stdout)
        self.assertFalse([c for c in self.calls() if c.startswith("sudo")])

    def test_an_instance_that_does_not_start_fails(self) -> None:
        self.lingers()
        r = self.install(STUB_STARTS="")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{UNIT}: did not start (inactive)", r.stderr)

    def test_check_says_what_differs_and_changes_nothing(self) -> None:
        self.lingers()
        r = self.install("--check")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{self.install_root}/usr/local/sbin/user-recover differs", r.stdout)
        self.assertIn(f"{UNIT}: NOT RUNNING (disabled/inactive)", r.stdout)
        self.assertFalse((self.install_root / "usr").exists())
        _ = self.install()
        r = self.install("--check", STUB_STATE="enabled", STUB_ACTIVE="active")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_expected_timers_runs_it(self) -> None:
        self.lingers()
        devbox = self.root / "home" / ".dotfiles" / "devbox"
        devbox.mkdir(parents=True)
        _ = (devbox / "expected-timers.txt").write_text("# no user timer\n", encoding="utf-8")
        r = subprocess.run(["bash", str(DOTFILES / "installers" / "expected-timers.sh")], capture_output=True, text=True,
                           env=self.env, check=False, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{UNIT}: running", r.stdout)
        self.assertTrue((self.install_root / INSTALLED["devbox/user-recover@.service"]).exists())

    def test_the_unit_holds_the_runtime_directory_and_runs_the_root_copy(self) -> None:
        unit = (DOTFILES / "devbox" / "user-recover@.service").read_text(encoding="utf-8")
        for line in ("Wants=user-runtime-dir@%i.service", "ExecStart=/usr/local/sbin/user-recover --uid %i",
                     "Restart=always", "StateDirectory=user-recover", "WantedBy=multi-user.target"):
            self.assertIn(f"\n{line}\n", unit)


if __name__ == "__main__":
    _ = unittest.main()
