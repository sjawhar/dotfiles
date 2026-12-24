#!/usr/bin/env python3
"""installers/lib.sh ensure_needrestart_keeps: needrestart lists a service after an upgrade and
restarts none.

On 2026-12-24 needrestart, run by unattended-upgrades after a libc6 update, restarted sysbox and
containerd under 43 running agent boxes on sami-devbox, and `docker exec` into every one of them
failed from 06:56Z. installers/sysbox.sh calls this step for both.

Technique: INSTALL_ROOT holds /etc/needrestart and the systemd unit directories; a fake sudo runs
its command as the test user. The check reads needrestart.conf the way needrestart does, so each
test's needrestart.conf loads the conf.d of its INSTALL_ROOT, as the real one loads
/etc/needrestart/conf.d.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import final

LIB = Path(__file__).resolve().parents[2] / "installers" / "lib.sh"
SYSTEM_CONF = Path("/etc/needrestart/needrestart.conf")
WRITTEN = (
    "# Written by installers/lib.sh (ensure_needrestart_keeps): needrestart lists these services after an"
    + " upgrade and restarts none.\n"
    + "$nrconf{override_rc}{qr(^sysbox)} = 0;\n"
    + "$nrconf{override_rc}{qr(^containerd)} = 0;\n"
)
KEPT = "containerd.service: listed, not restarted; sysbox.service: listed, not restarted"
# needrestart.conf's own defaults that matter here, and its loader, word for word but for the path.
DEFAULTS = "$nrconf{override_rc} = {\n    qr(^dbus) => 0,\n    qr(^docker) => 0,\n};\n"
LOADER = """
# Read additional config snippets.
if(-d q(/etc/needrestart/conf.d)) {
      foreach my $fn (sort </etc/needrestart/conf.d/*.conf>) {
	      print STDERR "$LOGPREF eval $fn\\n" if($nrconf{verbosity} > 1);
	      eval do { local(@ARGV, $/) = $fn; <>};
	      die "Error parsing $fn: $@" if($@);
      }
}
"""
SYSBOX_UNITS = ("sysbox.service", "sysbox-fs.service", "sysbox-mgr.service", "containerd.service")


@final
class Machine:
    """A temporary INSTALL_ROOT with /etc/needrestart, and a PATH whose sudo is a fake."""

    def __init__(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.etc = self.root / "etc" / "needrestart"
        self.etc.mkdir(parents=True)
        self.conf = self.etc / "conf.d" / "50-sysbox.conf"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        sudo = bin_dir / "sudo"
        _ = sudo.write_text('#!/bin/bash\nexec "$@"\n')
        sudo.chmod(sudo.stat().st_mode | stat.S_IEXEC)
        self.path = f"{bin_dir}:/usr/bin:/bin"

    def close(self) -> None:
        self.temp_dir.cleanup()

    def needrestart_conf(self, text: str = DEFAULTS + LOADER) -> None:
        conf_d = str(self.etc / "conf.d")
        _ = (self.etc / "needrestart.conf").write_text(text.replace("/etc/needrestart/conf.d", conf_d))

    def snippet(self, name: str, text: str) -> None:
        self.conf.parent.mkdir(exist_ok=True)
        _ = (self.conf.parent / name).write_text(text)

    def units(self, *names: str) -> None:
        units = self.root / "lib" / "systemd" / "system"
        units.mkdir(parents=True, exist_ok=True)
        for name in names:
            _ = (units / name).write_text("[Service]\n")

    def keeps(self, *units: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", 'set -euo pipefail; source "$1"; shift; ensure_needrestart_keeps "$@"', "t", str(LIB),
             "50-sysbox", *(units or ("sysbox", "containerd"))],
            env={**os.environ, "INSTALL_ROOT": str(self.root), "PATH": self.path},
            capture_output=True, text=True, timeout=60, check=False,
        )


class EnsureNeedrestartKeeps(unittest.TestCase):
    def machine(self) -> Machine:
        machine = Machine()
        self.addCleanup(machine.close)
        return machine

    def test_writes_the_file_once_and_needrestart_restarts_neither(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(m.conf.read_text(), WRITTEN)
        self.assertEqual(stat.S_IMODE(m.conf.stat().st_mode), 0o644)
        self.assertIn(f"wrote {m.conf}", result.stdout)
        self.assertIn(KEPT, result.stdout)
        before = m.conf.stat()
        again = m.keeps()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("in place already", again.stdout)
        after = m.conf.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_every_installed_unit_the_rule_covers_is_checked(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        m.units(*SYSBOX_UNITS)
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        for unit in SYSBOX_UNITS:
            self.assertIn(f"{unit}: listed, not restarted", result.stdout)
        # Another snippet, read after ours, turns sysbox-fs's restart back on: needrestart takes the
        # first match in Perl's hash order, so this is a coin toss, and the step must fail.
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^sysbox-fs\\.service$)} = 1;\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sysbox-fs.service: would restart in plain ((?^:^sysbox-fs\\.service$))", result.stderr)

    def test_every_mode_needrestart_runs_in_is_checked(self) -> None:
        # apt's hook runs needrestart with -m u, and a snippet can read $opt_m.
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^sysbox)} = 1 if defined $opt_m && $opt_m eq 'u';\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sysbox.service: would restart in -m u ((?^:^sysbox))", result.stderr)

    def test_a_snippet_needrestart_cannot_parse_fails_the_step(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-later.conf", "$nrconf{override_rc}{\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("99-later.conf", result.stderr)
        # needrestart runs under `use strict`, and so does the check: an undeclared array fails it.
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^getty@tty3)} = 0;\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('Global symbol "@tty3"', result.stderr)

    def test_an_instance_unit_name_is_written_literally(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        result = m.keeps("getty@tty3.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("$nrconf{override_rc}{qr(^getty\\@tty3\\.service)} = 0;", m.conf.read_text())
        self.assertIn("getty@tty3.service: listed, not restarted", result.stdout)

    def test_a_file_that_differs_is_replaced_and_its_old_text_said(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        m.snippet("50-sysbox.conf", "$nrconf{override_rc}{qr(^sysbox)} = 1;\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("which held: $nrconf{override_rc}{qr(^sysbox)} = 1;", result.stdout)
        self.assertEqual(m.conf.read_text(), WRITTEN)

    def test_a_directory_in_the_files_place_fails_the_step(self) -> None:
        m = self.machine()
        m.conf.mkdir(parents=True)
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(list(m.conf.iterdir()), [])
        self.assertEqual([p.name for p in m.conf.parent.iterdir()], ["50-sysbox.conf"])

    def test_a_machine_without_needrestart_gets_the_file_for_later(self) -> None:
        m = self.machine()
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(m.conf.read_text(), WRITTEN)
        self.assertIn("needrestart is not installed", result.stdout)

    def test_only_unit_names_are_written(self) -> None:
        m = self.machine()
        result = m.keeps("sysbox)} = 1; #")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(m.conf.exists())

    @unittest.skipUnless(SYSTEM_CONF.is_file(), "this machine has no needrestart.conf")
    def test_this_machines_needrestart_conf_restarts_neither(self) -> None:
        m = self.machine()
        m.needrestart_conf(SYSTEM_CONF.read_text())
        m.units(*SYSBOX_UNITS)
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        for unit in SYSBOX_UNITS:
            self.assertIn(f"{unit}: listed, not restarted", result.stdout)
