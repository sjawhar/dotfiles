#!/usr/bin/env python3
"""devbox/gce-host.sh's journald cap and sudoers steps keep the names a host already has:
/etc/systemd/journald.conf.d/50-sami-devbox.conf and /etc/sudoers.d/90-sami-devbox-operator.
sami-devbox is Sami's own host name, so the removal of the employer's material leaves these names as
they are. On a host whose cap is installed under that name a run installs nothing and restarts no
journald, and the sudoers step writes its one file, whose comment names no work record.

Technique: each step's own lines from gce-host.sh (from its first line to the next blank line), with
every /etc/ path moved under a fixture root, run by bash with stand-ins that log each call to
install, rm, systemctl, journalctl and visudo; install and rm also act on the fixture.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import final, override

DOTFILES = Path(__file__).resolve().parents[2]
DEVBOX = DOTFILES / "devbox"
GCE_HOST = DEVBOX / "gce-host.sh"
JOURNALD = "etc/systemd/journald.conf.d/50-sami-devbox.conf"
SUDOERS = "etc/sudoers.d/90-sami-devbox-operator"
STAND_INS = """set -euo pipefail
die() { echo "gce-host.sh: $*" >&2; exit 1; }
install() { echo "install $*" >>"$CALLS"; command install "$@"; }
rm() { echo "rm $*" >>"$CALLS"; command rm "$@"; }
systemctl() { echo "systemctl $*" >>"$CALLS"; }
journalctl() { echo "journalctl $*" >>"$CALLS"; }
visudo() { echo "visudo $*" >>"$CALLS"; }
"""


def step(first: str) -> str:
    """gce-host.sh's lines from the one line that starts with FIRST to the next blank line."""
    lines = GCE_HOST.read_text(encoding="utf-8").splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.startswith(first)]
    if len(starts) != 1:
        raise AssertionError(f"{GCE_HOST} has {len(starts)} lines that start with {first!r}")
    end = next(i for i in range(starts[0], len(lines)) if not lines[i].strip())
    return "".join(lines[starts[0]:end])


@final
class KeptNames(unittest.TestCase):
    root: Path = Path()
    calls: Path = Path()

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "root"
        self.calls = Path(tmp.name) / "calls"

    def run_step(self, first: str) -> list[str]:
        """Run the step that starts with FIRST under the fixture root; the calls it made."""
        script = STAND_INS + step(first).replace("/etc/", f"{self.root}/etc/")
        done = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=60, check=False,
            env={**os.environ, "CALLS": str(self.calls), "DEVBOX_DIR": str(DEVBOX), "devbox_user": "devbox"},
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []

    def test_a_host_whose_cap_is_installed_changes_nothing(self) -> None:
        installed = self.root / JOURNALD
        installed.parent.mkdir(parents=True)
        _ = installed.write_bytes((DEVBOX / "journald-cap.conf").read_bytes())
        self.assertEqual(self.run_step("journald_conf="), ["journalctl --disk-usage"])
        self.assertEqual(sorted(p.name for p in installed.parent.iterdir()), [installed.name])

    def test_a_host_without_the_cap_installs_it_under_its_name(self) -> None:
        installed = self.root / JOURNALD
        self.assertEqual(self.run_step("journald_conf="), [
            f"install -D -m 644 {DEVBOX}/journald-cap.conf {installed}",
            "systemctl restart systemd-journald.service",
            "journalctl --disk-usage",
        ])
        self.assertEqual(installed.read_bytes(), (DEVBOX / "journald-cap.conf").read_bytes())
        self.assertEqual(sorted(p.name for p in installed.parent.iterdir()), [installed.name])

    def test_the_sudoers_file_keeps_its_name_and_its_comment_names_no_work_record(self) -> None:
        written = self.root / SUDOERS
        written.parent.mkdir(parents=True)
        _ = written.write_text("# devbox, the devbox operator (an earlier run).\ndevbox ALL=(ALL:ALL) NOPASSWD:ALL\n")
        self.assertEqual(self.run_step("sudoers="), [f"visudo -cqf {written}.new"])
        self.assertEqual(sorted(p.name for p in written.parent.iterdir()), [written.name])
        self.assertEqual(written.read_text(encoding="utf-8"),
                         "# devbox, the devbox operator (devbox/gce-host.sh).\ndevbox ALL=(ALL:ALL) NOPASSWD:ALL\n")
        self.assertEqual(stat.S_IMODE(written.stat().st_mode), 0o440)


if __name__ == "__main__":
    _ = unittest.main()
