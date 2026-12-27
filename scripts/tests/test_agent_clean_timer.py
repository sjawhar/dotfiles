#!/usr/bin/env python3
"""installers/agent-clean-timer.sh: install a root-owned copy of devbox/agent-clean and its units,
and arm agent-clean.timer, which runs the service's steps as root every 6 hours.
installers/expected-timers.sh, which scripts/dotfiles-sync runs after every update, runs it last.

Technique: INSTALL_ROOT puts every path the installer writes under a scratch directory; `sudo` is a
stub that refuses a call without `-n` (the installer promises every write uses it), logs and runs
the command as this user (or fails, with STUB_SUDO_FAIL); `systemctl` is a stub that logs each call,
answers the timer's state from STUB_STATE and STUB_ACTIVE, fails `enable --now` when
STUB_ENABLE_FAIL is set, and lists the timer unless STUB_UNLISTED is set.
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
from scripts.tests.test_needrestart_keeps import DEFAULTS, DEFAULTS_SNIPPET, LOADER, NEEDRESTART_HEAD, run_in_own_group

DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers" / "agent-clean-timer.sh"
ME = pwd.getpwuid(os.getuid()).pw_name

SUDO_STUB = r"""
if [[ "${1:-}" != -n ]]; then echo "sudo without -n: $*" >>"$STUB_LOG"; exit 1; fi
shift
echo "sudo $*" >>"$STUB_LOG"
[[ -z "${STUB_SUDO_FAIL:-}" ]] || exit 1
exec "$@"
"""

SYSTEMCTL_STUB = r"""
echo "systemctl $*" >>"$STUB_LOG"
case "$*" in
    "is-enabled agent-clean.timer") echo "${STUB_STATE:-disabled}"; [[ "${STUB_STATE:-disabled}" == enabled ]] ;;
    "is-active agent-clean.timer") echo "${STUB_ACTIVE:-inactive}"; [[ "${STUB_ACTIVE:-inactive}" == active ]] ;;
    "enable --now agent-clean.timer") [[ -z "${STUB_ENABLE_FAIL:-}" ]] ;;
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
# The timer as a run that armed it leaves it: the stub answers from these, not from what it did.
ARMED = {"STUB_STATE": "enabled", "STUB_ACTIVE": "active"}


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

    def needrestart_conf(self, *snippets: str) -> Path:
        """Install needrestart: its needrestart.conf loads the conf.d of INSTALL_ROOT, as the real
        one loads /etc/needrestart/conf.d, and its usr/sbin/needrestart is NEEDRESTART_HEAD. Each
        snippet goes in conf.d, read after 60-agent-clean.conf. Returns the path agent-clean's own
        file goes to."""
        etc = self.install_root / "etc" / "needrestart"
        (etc / "conf.d").mkdir(parents=True)
        _ = (etc / "needrestart.conf").write_text(
            (DEFAULTS + LOADER).replace("/etc/needrestart/conf.d", str(etc / "conf.d")), encoding="utf-8")
        sbin = self.install_root / "usr" / "sbin"
        sbin.mkdir(parents=True)
        _ = (sbin / "needrestart").write_text(NEEDRESTART_HEAD, encoding="utf-8")
        for i, snippet in enumerate(snippets):
            _ = (etc / "conf.d" / f"9{i}-later.conf").write_text(snippet, encoding="utf-8")
        return etc / "conf.d" / "60-agent-clean.conf"

    def install(self, *args: str, timeout: float = 60, armed: bool = False, **extra: str) -> subprocess.CompletedProcess[str]:
        """Run the installer; with armed, the stub says the timer is enabled and active (ARMED)."""
        return run_in_own_group(["bash", str(INSTALLER), *args], {**self.env, **(ARMED if armed else {}), **extra}, timeout)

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
        enable = calls.index("sudo systemctl enable --now agent-clean.timer")
        self.assertEqual(calls[enable + 1], "systemctl enable --now agent-clean.timer")
        # The files, then needrestart's file, then the timer.
        needrestart = min(i for i, c in enumerate(calls) if c.startswith("sudo mktemp ") and "/etc/needrestart/" in c)
        self.assertLess(calls.index("systemctl daemon-reload"), needrestart)
        self.assertLess(needrestart, enable)
        self.assertIn("agent-clean.timer: armed (Thu 2026-12-17 00:00:00 UTC)", r.stdout)
        # A second run finds every file in place: nothing written, no reload, the timer enabled again.
        self.log.unlink()
        r = self.install(armed=True)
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
        r = self.install(armed=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"wrote {script}", r.stdout)
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o755)
        self.assertEqual(self.install("--check", armed=True).returncode, 0)
        script.chmod(0o777)
        r = self.install("--check", armed=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{script} differs from", r.stdout)

    def test_each_copy_takes_its_place_in_one_rename(self) -> None:
        # GNU install unlinks the old copy, then writes the new one: a start of the service in between
        # finds no script, or part of one. dotfiles-sync runs this installer while a run may be going.
        # Sol's review of 3caab0e3 (PR #941): only the script was made to need an update, so main's
        # direct `install` of the service, the timer and the drop-in passed. Each of the four is made
        # stale here (the script by its mode, the others by their bytes), and each must take its place
        # by one rename from the same directory, with no `install` onto its path.
        self.on_the_box()
        _ = self.install()
        script = self.install_root / INSTALLED["devbox/agent-clean"]
        wanted = {self.install_root / dest: (DOTFILES / src).read_bytes() for src, dest in INSTALLED.items()}
        wanted[self.install_root / DROPIN] = f"[Service]\nEnvironment=AGENT_CLEAN_USER={ME}\n".encode()
        modes = {path: stat.S_IMODE(path.stat().st_mode) for path in wanted}
        script.chmod(0o777)
        for path in wanted:
            if path != script:
                _ = path.write_bytes(b"an old copy\n")
        self.log.unlink()
        r = self.install(armed=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.calls()
        for path, content in wanted.items():
            with self.subTest(path=path.name):
                self.assertEqual([c for c in calls if c.startswith("sudo install") and c.endswith(f" {path}")], [], calls)
                moves = [c for c in calls if c.startswith("sudo mv -fT -- ") and c.endswith(f" {path}")]
                self.assertEqual(len(moves), 1, calls)
                staged = Path(moves[0].removeprefix("sudo mv -fT -- ").removesuffix(f" {path}"))
                self.assertEqual(staged.parent, path.parent)
                self.assertFalse(staged.exists())
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), modes[path])
                self.assertEqual(path.read_bytes(), content)
        self.assertEqual(modes[script], 0o755)

    def test_a_signal_as_a_staged_copy_is_made_leaves_none(self) -> None:
        # Sol's review of d4b6d2bb (PR #941): `staged="$(sudo -n mktemp ...)"` made the staged copy
        # before the shell knew its name, so a SIGTERM in between (mktemp killed after it made the
        # file and before it printed the name) left the copy beside the installed script, where the
        # EXIT trap could not find it. The stub runs the command that makes the staged copy, whichever
        # it is, keeps what it prints from the shell, as such a kill would, and sends SIGTERM to the
        # installer's group.
        self.on_the_box()
        _ = self.install()
        script = self.install_root / INSTALLED["devbox/agent-clean"]
        _ = script.write_bytes(b"the old script\n")
        write_stub(self.root / "bin", "sudo", r"""
if [[ "${1:-}" != -n ]]; then echo "sudo without -n: $*" >>"$STUB_LOG"; exit 1; fi
shift
echo "sudo $*" >>"$STUB_LOG"
target="${!#}"
if [[ "$1" == mktemp || "$1" == install ]] && [[ "$target" == "$INSTALL_ROOT/usr/local/sbin/".* ]]; then
    "$@" >/dev/null
    echo "signalled after: $*" >>"$STUB_LOG"
    kill -TERM 0
    exit 1
fi
exec "$@"
""")
        r = self.install(armed=True)
        calls = self.calls()
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len([c for c in calls if c.startswith("signalled after: ")]), 1, calls)
        self.assertEqual(script.read_bytes(), b"the old script\n")
        self.assertEqual(sorted(p.name for p in script.parent.iterdir()), ["agent-clean"], calls)

    def test_a_hangup_to_the_installer_alone_waits_for_its_copy_and_leaves_none(self) -> None:
        # Sol's review of 4077ade6 (PR #941): the installer trapped TERM and INT but not HUP, so a
        # SIGHUP to the installer alone, as its `install` child ran, ran the EXIT trap at once; the
        # trap removed a staged copy not yet made, and the child made it after, beside the installed
        # script. A trapped HUP waits for the child, then exits through the EXIT trap. The stub sends
        # SIGHUP to the installer's pid only, waits, then makes the staged copy.
        self.on_the_box()
        _ = self.install()
        script = self.install_root / INSTALLED["devbox/agent-clean"]
        _ = script.write_bytes(b"the old script\n")
        write_stub(self.root / "bin", "sudo", r"""
if [[ "${1:-}" != -n ]]; then echo "sudo without -n: $*" >>"$STUB_LOG"; exit 1; fi
shift
echo "sudo $*" >>"$STUB_LOG"
target="${!#}"
if [[ "$1" == install ]] && [[ "$target" == "$INSTALL_ROOT/usr/local/sbin/".* ]]; then
    kill -HUP "$PPID"
    sleep 0.5
    echo "made after the hangup: $*" >>"$STUB_LOG"
    exec "$@"
fi
exec "$@"
""")
        r = self.install(armed=True)
        calls = self.calls()
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len([c for c in calls if c.startswith("made after the hangup: ")]), 1, calls)
        self.assertEqual(script.read_bytes(), b"the old script\n")
        self.assertEqual(sorted(p.name for p in script.parent.iterdir()), ["agent-clean"], calls)

    def test_a_drop_in_that_cannot_be_removed_leaves_no_staged_copy(self) -> None:
        # Sol's review of a21bd725 (PR #941): the EXIT trap removed the drop-in first, under set -e, so
        # a failed unlink of it (its TMPDIR no longer writable) ended the trap before it removed the
        # staged copy, which stayed beside the installed script. The stub makes the staged copy, then
        # writes other bytes into it (the cmp fails) and takes write permission off the TMPDIR.
        self.on_the_box()
        tmp = self.root / "dropin-tmp"
        tmp.mkdir()
        self.addCleanup(tmp.chmod, 0o700)
        _ = self.install(TMPDIR=str(tmp))
        script = self.install_root / INSTALLED["devbox/agent-clean"]
        _ = script.write_bytes(b"the old script\n")
        self.log.unlink()
        write_stub(self.root / "bin", "sudo", r"""
if [[ "${1:-}" != -n ]]; then echo "sudo without -n: $*" >>"$STUB_LOG"; exit 1; fi
shift
echo "sudo $*" >>"$STUB_LOG"
target="${!#}"
if [[ "$1" == install ]] && [[ "$target" == "$INSTALL_ROOT/usr/local/sbin/".* ]]; then
    "$@" || exit 1
    printf 'part of a copy\n' >"$target"
    chmod a-w "$TMPDIR"
    exit 0
fi
exec "$@"
""")
        r = self.install(armed=True, TMPDIR=str(tmp))
        calls = self.calls()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("could not write", r.stderr)
        self.assertEqual(script.read_bytes(), b"the old script\n")
        self.assertEqual(sorted(p.name for p in script.parent.iterdir()), ["agent-clean"], calls)
        self.assertEqual(len([c for c in calls if c.startswith("sudo rm -f -- ")]), 1, calls)

    def test_needrestart_lists_agent_clean_and_never_restarts_it(self) -> None:
        # 2026-12-25 06:09Z: needrestart, run by unattended-upgrades after a libexpat1 update,
        # restarted agent-clean.service in the middle of its session-tmp step.
        self.on_the_box()
        units = self.install_root / "usr" / "lib" / "systemd" / "system"
        units.mkdir(parents=True)
        for other in ("agent-cleanup.service", "agent-clean.service-shadow.service"):
            _ = (units / other).write_text("[Service]\n", encoding="utf-8")
        conf = self.needrestart_conf()
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # The check read needrestart's configuration, and for agent-clean.service alone.
        self.assertIn("\nensure_needrestart_keeps: agent-clean.service: listed, not restarted\n", r.stdout)
        self.assertEqual(conf.read_text(encoding="utf-8"),
                         "# Written by installers/lib.sh (ensure_needrestart_keeps): needrestart lists these"
                         + " services after an upgrade and restarts none.\n"
                         + "$nrconf{override_rc}{qr(^agent-clean\\.service$)} = 0;\n")
        r = self.install(armed=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"ensure_needrestart_keeps: {conf} is in place already", r.stdout)

    def test_every_sudo_call_is_sudo_n_the_needrestart_files_too(self) -> None:
        # The stub refuses `sudo` without -n, as sudo does where it would ask for a password.
        self.on_the_box()
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.install_root / "etc" / "needrestart" / "conf.d" / "60-agent-clean.conf").is_file())
        self.assertTrue([c for c in self.calls() if c.startswith("sudo ")])
        self.assertEqual([c for c in self.calls() if c.startswith("sudo without -n")], [])

    def test_every_sudo_call_finds_the_same_sudo(self) -> None:
        # installers/lib.sh puts ~/.local/bin first on PATH: sourced after the first sudo, it would
        # send later calls to another sudo than the first.
        self.on_the_box()
        home_bin = self.root / "home" / ".local" / "bin"
        home_bin.mkdir(parents=True)
        home_sudo = SUDO_STUB.replace('echo "sudo $*"', 'echo "home-sudo $*"')
        self.assertNotEqual(home_sudo, SUDO_STUB)
        write_stub(home_bin, "sudo", home_sudo)
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("home-sudo true", self.calls())
        self.assertEqual([c for c in self.calls() if c.startswith("sudo")], [])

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

    def test_a_timer_that_does_not_register_still_gets_needrestarts_file(self) -> None:
        # NrReview2: the timer step ran before needrestart's, so its failure left no protection.
        self.on_the_box()
        conf = self.needrestart_conf()
        r = self.install(STUB_UNLISTED="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("agent-clean.timer: did not register", r.stderr)
        self.assertIn("$nrconf{override_rc}{qr(^agent-clean\\.service$)} = 0;", conf.read_text(encoding="utf-8"))
        self.assertIn("agent-clean.service: listed, not restarted", r.stdout)

    def test_a_disabled_timer_after_a_failed_first_enable_is_armed_on_the_next_run(self) -> None:
        # NrReview2 on f77701d6: with disabled, inactive timers left alone, a first `enable --now`
        # that failed left a timer the next run never armed. Only a masked timer is left alone.
        self.on_the_box()
        r = self.install(STUB_ENABLE_FAIL="1")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.install_root / INSTALLED["devbox/agent-clean.timer"]).is_file())
        self.log.unlink()
        r = self.install(STUB_STATE="disabled", STUB_ACTIVE="inactive")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("sudo systemctl enable --now agent-clean.timer", self.calls())
        self.assertIn("agent-clean.timer: armed", r.stdout)

    def test_check_says_what_differs_and_changes_nothing(self) -> None:
        self.on_the_box()
        r = self.install("--check")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{self.install_root}/usr/local/sbin/agent-clean differs", r.stdout)
        self.assertIn("agent-clean.timer: NOT ARMED (disabled/inactive)", r.stdout)
        self.assertFalse((self.install_root / "usr").exists())
        _ = self.install()
        r = self.install("--check", armed=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_needrestart_conflict_fails_the_run_after_agent_clean_is_installed(self) -> None:
        # Another snippet still restarts agent-clean.service: the run fails, but only after
        # agent-clean's files and timer are in place, so a conflict never leaves it uninstalled.
        self.on_the_box()
        _ = self.needrestart_conf("$nrconf{override_rc}{qr(^agent-clean)} = 1;\n")
        r = self.install()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("agent-clean.service: would restart in plain ((?^:^agent-clean))", r.stderr)
        for dest in [*INSTALLED.values(), DROPIN]:
            self.assertTrue((self.install_root / dest).is_file(), dest)
        self.assertIn("sudo systemctl enable --now agent-clean.timer", self.calls())
        self.assertIn("agent-clean.timer: armed", r.stdout)

    def test_check_fails_unless_needrestart_keeps_agent_clean(self) -> None:
        self.on_the_box()
        conf = self.needrestart_conf()
        _ = self.install()
        r = self.install("--check", armed=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("agent-clean.service: listed, not restarted", r.stdout)
        self.log.unlink()
        conf.unlink()
        r = self.install("--check", armed=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"ensure_needrestart_keeps: {conf} is missing", r.stdout)
        self.assertNotIn("restart in", r.stderr)
        self.assertFalse(conf.exists())
        _ = conf.write_text("$nrconf{override_rc}{qr(^agent-clean\\.service)} = 1;\n", encoding="utf-8")
        r = self.install("--check", armed=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"ensure_needrestart_keeps: {conf} is not in place", r.stdout)
        self.assertEqual(conf.read_text(encoding="utf-8"), "$nrconf{override_rc}{qr(^agent-clean\\.service)} = 1;\n")
        self.assertEqual([c for c in self.calls() if c.startswith("sudo")], [])

    def test_check_fails_for_each_snippet_that_would_still_restart_it(self) -> None:
        # NrProof2 and NrReview2: snippets that read needrestart's own defaults or unattended-upgrade's
        # environment restarted agent-clean in the real apt hook while --check passed; a snippet that
        # blacklists the unit keeps it from restarting, and --check says it is not listed.
        self.on_the_box()
        conf = self.needrestart_conf()
        _ = self.install()
        later = conf.parent / "99-later.conf"
        _ = later.write_text(DEFAULTS_SNIPPET, encoding="utf-8")
        r = self.install("--check", armed=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("agent-clean.service: would restart in -m u ((?^:^agent-clean\\.service))", r.stderr)
        _ = later.write_text('$nrconf{override_rc}{qr(^agent-clean)} = 1 if ($ENV{DEBIAN_FRONTEND} // "") eq "noninteractive";\n',
                             encoding="utf-8")
        r = self.install("--check", armed=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("agent-clean.service: would restart in -m u under unattended-upgrade ((?^:^agent-clean))", r.stderr)
        _ = later.write_text("push @{$nrconf{blacklist_rc}}, qr(^agent-clean\\.service$);\n", encoding="utf-8")
        r = self.install("--check", armed=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("agent-clean.service: not listed (blacklist_rc), not restarted", r.stdout)

    def test_a_fifo_in_needrestarts_files_place_fails_check_and_is_replaced(self) -> None:
        # NrProof2: --check read a FIFO at the path and waited for a writer that never came.
        self.on_the_box()
        conf = self.needrestart_conf()
        _ = self.install()
        conf.unlink()
        os.mkfifo(conf)
        r = self.install("--check", timeout=20, armed=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{conf} is not a regular file (fifo, ", r.stdout)
        r = self.install(timeout=20, armed=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(stat.S_ISREG(conf.lstat().st_mode))

    def test_a_fifo_in_a_copys_place_fails_check_and_is_replaced(self) -> None:
        # The same hang in the installer's own comparison of each copy, which cmp read.
        self.on_the_box()
        _ = self.install()
        dropin = self.install_root / DROPIN
        dropin.unlink()
        os.mkfifo(dropin)
        r = self.install("--check", timeout=20, armed=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{dropin} differs from", r.stdout)
        r = self.install(timeout=20, armed=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(dropin.read_text(encoding="utf-8"), f"[Service]\nEnvironment=AGENT_CLEAN_USER={ME}\n")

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

    def test_the_unit_runs_the_seven_root_steps_every_6_hours(self) -> None:
        service = (DOTFILES / "devbox" / "agent-clean.service").read_text(encoding="utf-8")
        timer = (DOTFILES / "devbox" / "agent-clean.timer").read_text(encoding="utf-8")
        # gocache-trim, so the shared GOCACHE stops growing between Go's own 5-day trims; second, as it
        # takes minutes, and a step after a long one may not run before the budget ends the run.
        # cache-dirs last: it walks every cache directory it may remove, and what it leaves at the
        # budget waits for the next run.
        self.assertEqual(re.findall(r"(?m)^ExecStart=(.*)$", service),
                         ["/usr/local/sbin/agent-clean docker-volumes gocache-trim session-tmp scratch-mktemp stale-tmp "
                          + "bazel-orphans cache-dirs --apply"])
        self.assertIn("AGENT_CLEAN_LOG=/var/lib/agent-clean/log.jsonl AGENT_CLEAN_NOTIFY=1", service)
        self.assertIn("StateDirectory=agent-clean", service)
        self.assertIn("Environment=AGENT_CLEAN_BUDGET_SECONDS=14400", service)
        # The lowest priority, and its own caches reclaimed first.
        for line in ("Nice=19", "IOSchedulingClass=idle", "CPUSchedulingPolicy=idle", "MemoryHigh=8G"):
            self.assertIn(f"\n{line}\n", service)
        self.assertEqual(re.findall(r"(?m)^OnCalendar=(.*)$", timer), ["00/6:00"])
        usage = subprocess.run(["python3", str(DOTFILES / "devbox" / "agent-clean"), "nosuch"], capture_output=True,
                               text=True, check=False).stderr
        for step in ("docker-volumes", "gocache-trim", "session-tmp", "scratch-mktemp", "stale-tmp", "bazel-orphans",
                     "cache-dirs"):
            self.assertIn(step, usage.replace(",", " ").split())


if __name__ == "__main__":
    _ = unittest.main()
