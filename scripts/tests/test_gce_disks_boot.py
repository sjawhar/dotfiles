#!/usr/bin/env python3
"""Tests for what a dev box boot does after devbox/gce-disks: bind_tmp's set-aside of the
scratch /tmp and /var/tmp of earlier boots, the unit that deletes them later, the target that
starts what waits for the disks after each run of gce-disks.service that succeeds, and the lanes
gce-disks binds from DEVBOX_LANE_BINDS, which gce-host.sh writes to /etc/default/gce-disks.

At the 2026-12-28 boot bind_tmp deleted the earlier boots' scratch /tmp before the bind, ran past
gce-disks.service's 15-minute start limit twice, and every unit that asserts the ready file
(devbox/gce-disks-ready.conf) failed that assertion and was not started again. Now bind_tmp moves
those entries into /mnt/scratch/.gce-disks-trash (one rename each), gce-disks-trash.service deletes
them after the boot, and gce-disks.service starts gce-disks-ready.target after each run that
succeeds, which starts each of those units that is not running.

BindTmpTest runs the real bind_tmp, sourced from the script up to its root-only main part, in a
user and mount namespace of its own (`unshare -rm`): tmpfs file systems there stand for
/mnt/scratch and the boot disk's /var/tmp, and stand-ins log the bind mounts, systemd-tmpfiles and
systemctl, and say whether the machine is booting. Nothing outside the namespace changes.

LaneBindsTest runs gce-host.sh's own lines that write /etc/default/gce-disks, against a fixture
overlay and a fixture path for that file, then the real bind_lanes with the environment that file
gives the unit, and stand-ins that log each bind.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import final, override

DOTFILES = Path(__file__).resolve().parents[2]
DEVBOX = DOTFILES / "devbox"
SCRIPT = DEVBOX / "gce-disks"
GCE_HOST = DEVBOX / "gce-host.sh"
MAIN = '((EUID == 0)) || die "run as root (devbox/gce-disks.service)"\n'
UNITS = ("gce-disks-ready.target", "gce-disks-trash.service")


def unshare_works() -> bool:
    """Can this user mount a tmpfs in a user and mount namespace of its own?"""
    if shutil.which("unshare") is None:
        return False
    return subprocess.run(
        ["unshare", "-rm", "sh", "-c", 'd=$(mktemp -d) && mount -t tmpfs none "$d" && umount "$d" && rmdir "$d"'],
        capture_output=True, check=False,
    ).returncode == 0


def script_constant(name: str) -> str:
    """The value of the script's `readonly NAME=VALUE` line."""
    found: list[str] = re.findall(rf"(?m)^readonly {name}=(\S+)$", SCRIPT.read_text(encoding="utf-8"))
    assert len(found) == 1, f"{SCRIPT} sets {name} {len(found)} times, want once"
    return found[0]


def unit_settings(path: Path) -> dict[str, list[str]]:
    """Each KEY=VALUE of a unit file, by key, in order; comments and section names left out."""
    settings: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith(("#", ";", "[")):
            continue
        key, _, value = line.partition("=")
        settings.setdefault(key, []).append(value)
    return settings


def setting(path: Path, key: str) -> str:
    values = unit_settings(path).get(key, [])
    assert len(values) == 1, f"{path.name} sets {key}= {len(values)} times, want once"
    return values[0]


def tree(root: Path) -> dict[str, str]:
    """Each entry under root by its path relative to root: a directory as "dir", a file as its
    text."""
    return {
        str(path.relative_to(root)): "dir" if path.is_dir() else path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
    }


def lay_out(root: Path, files: dict[str, str]) -> None:
    """Makes each file of files (relative path: text) under root, a path ending in / a directory."""
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = root / name
        if name.endswith("/"):
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")


IN_NAMESPACE = r"""
set -euo pipefail
mount -t tmpfs none /mnt
mkdir /mnt/scratch
mount -t tmpfs none /mnt/scratch
mount -t tmpfs none /var/tmp
for dir in /mnt/scratch /var/tmp; do
    [[ "$(stat -f -c %T "$dir")" == tmpfs ]] || { echo "$dir is not this namespace's tmpfs" >&2; exit 99; }
done
cp -a "$ROOT/before/scratch/." /mnt/scratch/
cp -a "$ROOT/before/boot-var-tmp/." /var/tmp/
source "$GCE_DISKS_FUNCTIONS"
mountpoint() {
    if [[ "$2" == /mnt/scratch ]]; then
        command mountpoint "$@"
    else
        return 1
    fi
}
systemctl() {
    if [[ "$*" == "is-active --quiet multi-user.target" ]]; then
        [[ "$TEST_MULTI_USER_ACTIVE" == 1 ]]
        return
    fi
    echo "systemctl $*" >>"$ROOT/calls"
}
mount() { echo "mount $*" >>"$ROOT/calls"; }
systemd-tmpfiles() { echo "systemd-tmpfiles $*" >>"$ROOT/calls"; }
for ((boot = 1; boot <= TEST_BOOTS; boot++)); do
    if [[ -d "$ROOT/boot$boot/tmp" ]]; then
        cp -a "$ROOT/boot$boot/tmp/." /mnt/scratch/tmp/
    fi
    bind_tmp
done
mkdir -p "$ROOT/after/scratch" "$ROOT/after/boot-var-tmp"
cp -a /mnt/scratch/. "$ROOT/after/scratch/"
cp -a /var/tmp/. "$ROOT/after/boot-var-tmp/"
"""

OLD_TMP = {
    "old-file": "left by the earlier boot\n",
    ".hidden": "a dot file\n",
    "session/work/deep.txt": "three levels down\n",
}
OLD_PRIVATE = {"systemd-private-0123-chrony.service-AbCd/tmp/x": "an earlier boot's PrivateTmp\n"}
KEPT_VAR_TMP = {"kept-across-boots": "the scratch /var/tmp keeps this\n"}
BOOT_VAR_TMP = {
    "made-on-the-boot-disk": "moves to the scratch /var/tmp\n",
    "systemd-private-4567-resolved.service-EfGh/tmp/": "",
}
BINDS = [
    "mount --bind /mnt/scratch/tmp /tmp",
    "mount --bind /mnt/scratch/var-tmp /var/tmp",
    "systemd-tmpfiles --create --boot --prefix=/tmp --prefix=/var/tmp",
]


def with_dirs(files: dict[str, str]) -> dict[str, str]:
    """files as tree() reads them back: each parent directory as "dir", and a name ending in / as
    the directory it names."""
    out: dict[str, str] = {}
    for name, text in files.items():
        parts = Path(name.rstrip("/")).parts
        for depth in range(1, len(parts)):
            out[str(Path(*parts[:depth]))] = "dir"
        out[str(Path(*parts))] = "dir" if name.endswith("/") else text
    return out


def aside(name: str, files: dict[str, str]) -> list[tuple[str, str]]:
    """A trash directory as BindTmpTest.set_aside reads it: NAME holding files."""
    return sorted({name: "dir", **{f"{name}/{k}": v for k, v in with_dirs(files).items()}}.items())


@final
@unittest.skipUnless(unshare_works(), "needs `unshare -rm` to mount a tmpfs without root")
class BindTmpTest(unittest.TestCase):
    """What bind_tmp does with the scratch /tmp and /var/tmp an earlier boot left."""

    root: Path = Path()
    functions: Path = Path()
    scratch: Path = Path()
    trash: Path = Path()

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        lines = SCRIPT.read_text(encoding="utf-8").splitlines(keepends=True)
        self.assertEqual(lines.count(MAIN), 1, f"{SCRIPT} holds {MAIN.strip()!r} {lines.count(MAIN)} times, want once")
        self.functions = self.root / "gce-disks-functions"
        _ = self.functions.write_text("".join(lines[: lines.index(MAIN)]), encoding="utf-8")
        lay_out(self.root / "before" / "scratch" / "tmp", OLD_TMP)
        lay_out(self.root / "before" / "scratch" / "var-tmp", {**OLD_PRIVATE, **KEPT_VAR_TMP})
        lay_out(self.root / "before" / "boot-var-tmp", BOOT_VAR_TMP)
        self.scratch = self.root / "after" / "scratch"
        self.trash = self.scratch / Path(script_constant("TRASH")).relative_to("/mnt/scratch")

    def boot(self, boots: int = 1, multi_user_active: bool = False) -> list[str]:
        """Runs bind_tmp once for each boot, and returns the stand-ins' calls."""
        done = subprocess.run(
            ["unshare", "-rm", "bash", "-c", IN_NAMESPACE],
            capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
            env={**os.environ, "ROOT": str(self.root), "GCE_DISKS_FUNCTIONS": str(self.functions),
                 "TEST_BOOTS": str(boots), "TEST_MULTI_USER_ACTIVE": "1" if multi_user_active else "0"},
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        calls = self.root / "calls"
        return calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []

    def assert_open_tmp(self, path: Path) -> None:
        self.assertTrue(path.is_dir(), path)
        self.assertEqual(path.stat().st_mode & 0o7777, 0o1777, path)

    def set_aside(self) -> list[list[tuple[str, str]]]:
        """What each directory under the trash holds (one per call of set_aside: a boot makes one
        for tmp and one for var-tmp), sorted, so a test need not know their random names."""
        self.assertTrue(self.trash.is_dir(), f"no {self.trash}: the earlier boot's entries were deleted, not moved")
        self.assertEqual(self.trash.stat().st_mode & 0o777, 0o700)
        return sorted(sorted(tree(entry).items()) for entry in self.trash.iterdir())

    def test_a_boot_moves_the_earlier_boots_entries_aside_then_binds(self) -> None:
        self.assertEqual(self.boot(), BINDS)
        self.assert_open_tmp(self.scratch / "tmp")
        self.assertEqual(tree(self.scratch / "tmp"), {})
        self.assert_open_tmp(self.scratch / "var-tmp")
        self.assertEqual(tree(self.scratch / "var-tmp"),
                         with_dirs({**KEPT_VAR_TMP, "made-on-the-boot-disk": BOOT_VAR_TMP["made-on-the-boot-disk"]}))
        self.assertEqual(tree(self.root / "after" / "boot-var-tmp"),
                         with_dirs({"systemd-private-4567-resolved.service-EfGh/tmp/": ""}))
        self.assertEqual(self.set_aside(), sorted([aside("tmp", OLD_TMP), aside("var-tmp", OLD_PRIVATE)]))

    def test_a_second_boot_before_the_trash_is_emptied_keeps_both(self) -> None:
        lay_out(self.root / "boot2" / "tmp", {"second-boot-file": "left by the second boot\n"})
        self.assertEqual(self.boot(boots=2), BINDS + BINDS)
        self.assert_open_tmp(self.scratch / "tmp")
        self.assertEqual(tree(self.scratch / "tmp"), {})
        self.assertEqual(self.set_aside(), sorted([
            aside("tmp", OLD_TMP), aside("var-tmp", OLD_PRIVATE),
            aside("tmp", {"second-boot-file": "left by the second boot\n"}), aside("var-tmp", {}),
        ]))

    def test_a_running_machine_moves_nothing_and_binds_nothing(self) -> None:
        self.assertEqual(self.boot(multi_user_active=True), [])
        self.assertEqual(tree(self.scratch / "tmp"), with_dirs(OLD_TMP))
        self.assertEqual(tree(self.scratch / "var-tmp"), with_dirs({**OLD_PRIVATE, **KEPT_VAR_TMP}))
        self.assertFalse(self.trash.exists())


@final
class TrashUnitTest(unittest.TestCase):
    """gce-disks-trash.service deletes what bind_tmp set aside, and only that."""

    UNIT = DEVBOX / "gce-disks-trash.service"

    def test_it_names_the_scripts_trash_on_the_scratch_disk(self) -> None:
        trash = script_constant("TRASH")
        self.assertEqual(setting(self.UNIT, "ConditionPathIsDirectory"), trash)
        self.assertEqual(setting(self.UNIT, "ConditionPathIsMountPoint"), str(Path(trash).parent))
        self.assertEqual(shlex.split(setting(self.UNIT, "ExecStart"))[-1], trash)

    def test_it_runs_after_the_boot_and_gce_disks_at_the_lowest_priority(self) -> None:
        self.assertEqual(setting(self.UNIT, "After").split(), ["multi-user.target", "gce-disks.service"])
        self.assertEqual(setting(self.UNIT, "WantedBy"), "multi-user.target")
        self.assertEqual(setting(self.UNIT, "Nice"), "19")
        self.assertEqual(setting(self.UNIT, "IOSchedulingClass"), "idle")

    def test_its_command_deletes_the_trash_and_nothing_beside_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trash = Path(tmp) / "trash"
            lay_out(trash / "AbCdEfGh" / "tmp", OLD_TMP)
            lay_out(trash / "AbCdEfGh" / "var-tmp", OLD_PRIVATE)
            lay_out(trash / "IjKlMnOp" / "tmp", {"other": "x\n"})
            lay_out(trash, {".a-dot-entry": "x\n"})
            lay_out(Path(tmp) / "tmp", {"live-file": "the scratch /tmp of this boot\n"})
            command = [trash.as_posix() if word == script_constant("TRASH") else word
                       for word in shlex.split(setting(self.UNIT, "ExecStart"))]
            self.assertIn(trash.as_posix(), command)
            done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertFalse(trash.exists())
            self.assertEqual(tree(Path(tmp)), {"tmp": "dir", "tmp/live-file": "the scratch /tmp of this boot\n"})


@final
class ReadyUnitsTest(unittest.TestCase):
    """gce-host.sh installs the target and the trash unit; gce-disks.service starts the target after
    each run that succeeds, and the target wants every unit that asserts the ready file."""

    def install_calls(self) -> list[str]:
        """The install and systemctl calls of gce-host.sh's gce-disks step, from the script's install
        to the line before the restart of gce-disks.service, run with stand-ins that log them."""
        lines = GCE_HOST.read_text(encoding="utf-8").splitlines(keepends=True)
        first = 'install -m 755 "$DEVBOX_DIR/gce-disks" /usr/local/sbin/gce-disks\n'
        self.assertEqual(lines.count(first), 1, f"{GCE_HOST} holds {first.strip()!r} {lines.count(first)} times")
        start = lines.index(first)
        end = next(i for i in range(start, len(lines)) if lines[i].startswith("systemctl restart gce-disks.service"))
        uids: list[str] = re.findall(r"(?m)^DEVBOX_UID=(\d+)$", "".join(lines))
        [uid] = uids
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            stand_ins = 'install() { echo "install $*" >>"$CALLS"; }\nsystemctl() { echo "systemctl $*" >>"$CALLS"; }\n'
            done = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + stand_ins + "".join(lines[start:end])],
                capture_output=True, text=True, timeout=60, check=False,
                env={**os.environ, "CALLS": str(calls), "DEVBOX_DIR": str(DEVBOX), "DEVBOX_UID": uid},
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            return calls.read_text(encoding="utf-8").splitlines()

    def test_gce_host_installs_and_enables_the_units(self) -> None:
        calls = self.install_calls()
        reload = calls.index("systemctl daemon-reload")
        for unit in ("gce-disks.service", *UNITS):
            install = f"install -m 644 {DEVBOX / unit} /etc/systemd/system/{unit}"
            self.assertIn(install, calls)
            self.assertLess(calls.index(install), reload, install)
        enabled = [unit for call in calls[reload:] if call.startswith("systemctl enable ") for unit in call.split()[2:]]
        self.assertEqual(sorted(enabled), ["gce-disks-trash.service", "gce-disks.service"])

    def test_the_target_wants_every_unit_that_asserts_the_ready_file(self) -> None:
        drop_in = re.compile(re.escape(f"install -C -m 644 {DEVBOX}/gce-disks-ready.conf /etc/systemd/system/")
                             + r"(\S+)\.d/50-gce-disks-ready\.conf")
        asserting = [m[1] for call in self.install_calls() if (m := drop_in.fullmatch(call))]
        self.assertIn("user@1000.service", asserting)
        wants = setting(DEVBOX / "gce-disks-ready.target", "Wants").split()
        self.assertEqual(sorted(set(asserting) - set(wants)), [])
        self.assertIn("sysbox.service", wants)

    def test_each_run_that_succeeds_starts_the_target(self) -> None:
        service = DEVBOX / "gce-disks.service"
        self.assertEqual(shlex.split(setting(service, "ExecStartPost")),
                         ["/usr/bin/systemctl", "--no-block", "start", "gce-disks-ready.target"])
        self.assertTrue((DEVBOX / "gce-disks-ready.target").is_file())
        self.assertEqual(setting(DEVBOX / "gce-disks-ready.conf", "AssertPathExists"), script_constant("READY"))

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd-analyze")
    def test_systemd_accepts_the_units(self) -> None:
        done = subprocess.run(["systemd-analyze", "verify", *(str(DEVBOX / unit) for unit in UNITS)],
                              capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        ours = [line for line in (done.stdout + done.stderr).splitlines() if any(unit in line for unit in UNITS)]
        self.assertEqual(ours, [])

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd-analyze")
    def test_the_boot_and_the_target_start_without_an_ordering_cycle(self) -> None:
        """The units as gce-host.sh installs them, in a unit directory searched before the host's:
        a start of multi-user.target and of gce-disks-ready.target has no ordering cycle. verify
        exits 0 when it breaks a cycle by deleting a job, so its output is what is checked."""
        drop_in = re.compile(re.escape(f"install -C -m 644 {DEVBOX}/gce-disks-ready.conf /etc/systemd/system/")
                             + r"(\S+)\.d/50-gce-disks-ready\.conf")
        asserting = [m[1] for call in self.install_calls() if (m := drop_in.fullmatch(call))]
        self.assertIn("user@1000.service", asserting)
        with tempfile.TemporaryDirectory() as tmp:
            units = Path(tmp)
            service = (DEVBOX / "gce-disks.service").read_text(encoding="utf-8")
            self.assertEqual(service.count("\nExecStart=/usr/local/sbin/gce-disks\n"), 1)
            _ = (units / "gce-disks.service").write_text(
                service.replace("\nExecStart=/usr/local/sbin/gce-disks\n", "\nExecStart=/usr/bin/true\n"), encoding="utf-8")
            for unit in UNITS:
                _ = shutil.copy2(DEVBOX / unit, units / unit)
            for unit in asserting:
                (units / f"{unit}.d").mkdir()
                _ = shutil.copy2(DEVBOX / "gce-disks-ready.conf", units / f"{unit}.d" / "50-gce-disks-ready.conf")
            (units / "multi-user.target.wants").mkdir()
            for unit in ("gce-disks.service", "gce-disks-trash.service"):
                (units / "multi-user.target.wants" / unit).symlink_to(f"../{unit}")
            done = subprocess.run(["systemd-analyze", "verify", "multi-user.target", "gce-disks-ready.target"],
                                  capture_output=True, text=True, timeout=120, check=False,
                                  env={**os.environ, "SYSTEMD_UNIT_PATH": f"{units}:"})
        said = done.stdout + done.stderr
        self.assertNotIn("ordering cycle", said)
        self.assertNotIn("deleted to break", said)


OVERLAY_ENV = DOTFILES / "scripts" / "overlay-env.sh"
DEFAULTS = "/etc/default/gce-disks"
DEFAULTS_LINE = f"gce_disks_defaults={DEFAULTS}\n"
MISSING = ("DEVBOX_LANE_BINDS (the lanes gce-disks binds from the state disk) comes from the private overlay at "
           "{dotfiles}/.secrets/dotfiles")
BIND_LANES = r"""
source "$GCE_DISKS_FUNCTIONS"
mountpoint() { return 0; }
getent() { echo "box:x:1000:1000::/home/box:/bin/bash"; }
install() { echo "install $*" >>"$CALLS"; }
bind_data() { echo "bind_data $*" >>"$CALLS"; }
bind_lanes
for step in "${failed[@]}"; do echo "failed $step" >>"$CALLS"; done
"""


def environment_file(path: Path) -> dict[str, str]:
    """NAME=VALUE lines as systemd's EnvironmentFile= reads the form gce-host.sh writes: comments
    and blank lines left out, one pair of double quotes around a value taken off."""
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith(("#", ";")):
            continue
        name, _, value = line.partition("=")
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        values[name] = value
    return values


@final
class LaneBindsTest(unittest.TestCase):
    """gce-host.sh writes DEVBOX_LANE_BINDS from the private overlay to the file gce-disks.service
    reads, and gce-disks binds /NAME from /mnt/nvme/NAME for each lane it names, and no other."""

    root: Path = Path()
    dotfiles: Path = Path()
    defaults: Path = Path()

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dotfiles = self.root / "dotfiles"
        self.dotfiles.mkdir()
        self.defaults = self.root / "etc-default" / "gce-disks"
        self.defaults.parent.mkdir()

    def overlay(self, env_sh: str) -> None:
        lay_out(self.dotfiles / ".secrets" / "dotfiles", {"env.sh": env_sh})

    def write_defaults(self, **env: str) -> subprocess.CompletedProcess[str]:
        """gce-host.sh's lines from its gce_disks_defaults= line to the one before home_was_bound=,
        with the fixture path in place of /etc/default/gce-disks."""
        lines = GCE_HOST.read_text(encoding="utf-8").splitlines(keepends=True)
        self.assertEqual(lines.count(DEFAULTS_LINE), 1, f"{GCE_HOST} sets {DEFAULTS_LINE.strip()!r} {lines.count(DEFAULTS_LINE)} times")
        start = lines.index(DEFAULTS_LINE)
        end = lines.index('home_was_bound=""\n', start)
        step = "".join(['gce_disks_defaults="$TEST_DEFAULTS"\n', *lines[start + 1 : end]])
        prelude = 'set -euo pipefail\ndie() { echo "gce-host.sh: $*" >&2; exit 1; }\n. "$OVERLAY_ENV"\n'
        inherited = {k: v for k, v in os.environ.items() if k != "DEVBOX_LANE_BINDS"}
        return subprocess.run(
            ["bash", "-c", prelude + step], capture_output=True, text=True, timeout=60, check=False,
            env={**inherited, "HOME": str(self.root), "DOTFILES_DIR": str(self.dotfiles),
                 "OVERLAY_ENV": str(OVERLAY_ENV), "TEST_DEFAULTS": str(self.defaults), **env},
        )

    def boot(self, unit_env: dict[str, str]) -> list[str]:
        """bind_lanes, sourced from gce-disks up to its root-only main part, in the environment the
        unit gives it; returns each bind, install and failed step."""
        lines = SCRIPT.read_text(encoding="utf-8").splitlines(keepends=True)
        self.assertEqual(lines.count(MAIN), 1)
        functions = self.root / "gce-disks-functions"
        _ = functions.write_text("".join(lines[: lines.index(MAIN)]), encoding="utf-8")
        calls = self.root / "calls"
        inherited = {k: v for k, v in os.environ.items() if k != "DEVBOX_LANE_BINDS"}
        done = subprocess.run(
            ["bash", "-c", BIND_LANES], capture_output=True, text=True, timeout=60, check=False,
            env={**inherited, "GCE_DISKS_FUNCTIONS": str(functions), "CALLS": str(calls), **unit_env},
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        said = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        if not [call for call in said if call.startswith("bind_data ")]:
            self.assertIn("gce-disks: lanes: none bound", done.stdout)
        return [call for call in said if not call.startswith("install ")]

    def test_the_unit_reads_the_file_gce_host_writes(self) -> None:
        self.assertEqual(setting(DEVBOX / "gce-disks.service", "EnvironmentFile"), f"-{DEFAULTS}")

    def test_lanes_go_from_the_overlay_through_the_file_to_the_binds(self) -> None:
        self.overlay('KUBE_PROJECT=example-project\nDEVBOX_LANE_BINDS="lane-a lane-b.ext4"\n')
        done = self.write_defaults()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr, "")
        self.assertEqual(self.defaults.read_text(encoding="utf-8").splitlines()[1:], ['DEVBOX_LANE_BINDS="lane-a lane-b.ext4"'])
        self.assertEqual(self.defaults.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.boot(environment_file(self.defaults)),
                         ["bind_data lane-a /lane-a", "bind_data lane-b.ext4 /lane-b.ext4"])

    def test_with_no_overlay_and_no_file_no_lane_is_bound(self) -> None:
        done = self.write_defaults()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(MISSING.format(dotfiles=self.dotfiles), done.stderr)
        self.assertIn("so gce-disks binds no lane", done.stdout)
        self.assertFalse(self.defaults.exists())
        self.assertEqual(self.boot({}), [])

    def test_an_overlay_without_the_name_binds_no_lane_either(self) -> None:
        self.overlay("KUBE_PROJECT=example-project\n")
        done = self.write_defaults()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(MISSING.format(dotfiles=self.dotfiles), done.stderr)
        self.assertFalse(self.defaults.exists())

    def test_an_empty_value_writes_a_file_that_binds_no_lane(self) -> None:
        self.overlay("KUBE_PROJECT=example-project\nDEVBOX_LANE_BINDS=\n")
        done = self.write_defaults()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(environment_file(self.defaults), {"DEVBOX_LANE_BINDS": ""})
        self.assertEqual(self.boot(environment_file(self.defaults)), [])

    def test_with_no_overlay_the_file_an_earlier_install_wrote_stays(self) -> None:
        earlier = '# an earlier install\nDEVBOX_LANE_BINDS="lane-a"\n'
        _ = self.defaults.write_text(earlier, encoding="utf-8")
        done = self.write_defaults()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(MISSING.format(dotfiles=self.dotfiles), done.stderr)
        self.assertIn('stays as an earlier install wrote it: DEVBOX_LANE_BINDS="lane-a"', done.stdout)
        self.assertEqual(self.defaults.read_text(encoding="utf-8"), earlier)
        self.assertEqual(self.boot(environment_file(self.defaults)), ["bind_data lane-a /lane-a"])

    def test_the_callers_value_wins_over_the_overlay(self) -> None:
        self.overlay('DEVBOX_LANE_BINDS="lane-a lane-b"\n')
        done = self.write_defaults(DEVBOX_LANE_BINDS="lane-c")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(environment_file(self.defaults), {"DEVBOX_LANE_BINDS": "lane-c"})

    def test_a_value_the_file_cannot_hold_is_refused_before_it_is_written(self) -> None:
        for value in ('lane-a "lane-b"', "lane-a ../etc", "lane-$HOME"):
            with self.subTest(value=value):
                done = self.write_defaults(DEVBOX_LANE_BINDS=value)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn("gce-host.sh: DEVBOX_LANE_BINDS holds a character other than", done.stderr)
                self.assertFalse(self.defaults.exists())

    def test_a_lane_that_is_not_a_name_fails_alone(self) -> None:
        self.assertEqual(self.boot({"DEVBOX_LANE_BINDS": "lane-a .. lane-b"}),
                         ["bind_data lane-a /lane-a", "bind_data lane-b /lane-b", "failed bind_lane .."])


if __name__ == "__main__":
    _ = unittest.main()
