#!/usr/bin/env python3
"""Tests for installers/docker.sh's DOCKER_IP_FORWARD step and devbox/docker-ip-forward.conf.

The Google image's /etc/sysctl.d/60-gce-network-security.conf sets net.ipv4.ip_forward = 0. dockerd
turns forwarding on at its start, and sets iptables' FORWARD policy to DROP only when it does so
itself; a later run of systemd-sysctl applied the Google file again and turned it off (sami-devbox,
2026-12-29 01:15:32Z to 03:26:05Z). The step installs a docker.service drop-in whose ExecStartPost
writes /run/sysctl.d/90-docker-ip-forward.conf, which sorts after the Google file, and writes that
file at once while dockerd runs. It puts nothing in /etc/sysctl.d, so at boot the Google file still
leaves forwarding off for dockerd to turn on.

The installer runs in test_docker_installer.py's Machine: fakes for sudo and systemctl, every path
under INSTALL_ROOT. The fake systemctl's daemon-reload keeps a copy of the drop-in as systemd's
loaded one, so a test reads what systemd has. The step decides on a reload from its own record in
/run, written after each reload that succeeds, and asks systemd nothing for it. The boot order is systemd's own,
`systemd-analyze cat-config --root=INSTALL_ROOT sysctl.d` (test_ensure_sysctl_conf.boot_setters).
The drop-in's command is run as systemd would run it, with /run/sysctl.d moved into the test's
directory, and `systemd-analyze verify` reads the drop-in on a stand-in docker.service.
gce-host.sh's command that runs docker.sh runs as bash parses it, with a stand-in docker.sh.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from scripts.tests.test_docker_installer import IP_FORWARD_DROP_IN, VERSION, InstallerCase, Machine, real_tool
from scripts.tests.test_ensure_sysctl_conf import boot_setters, gce_host_parsed, top_level

KEY = "net.ipv4.ip_forward"
GCE_FILE = "/etc/sysctl.d/60-gce-network-security.conf"
# The lines of sami-devbox's /etc/sysctl.d/60-gce-network-security.conf (google-compute-engine)
# around its forwarding setting.
GCE_LINES = (
    "# Don't pass traffic between networks or act as a router\n"
    + "net.ipv4.ip_forward = 0\n"
    + "net.ipv4.conf.all.send_redirects = 0\n"
)
RUN_FILE = "/run/sysctl.d/90-docker-ip-forward.conf"
# systemctl calls that change nothing; every other one the step makes must be daemon-reload.
QUERIES = {"is-active", "is-enabled", "show"}


def exec_start_post() -> list[str]:
    """The drop-in's one Exec line: it must be ExecStartPost, in [Service], with the "-" that keeps
    its failure from failing dockerd's start. systemd reads a line without its leading blanks, and
    an empty ExecStartPost= clears the list, so any second Exec line fails here. Returns its command
    line, split as systemd splits this one (one single-quoted argument)."""
    section = ""
    found: list[tuple[str, str, str]] = []
    for raw in IP_FORWARD_DROP_IN.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            section = line
        elif line.startswith("Exec"):
            key, _, value = line.partition("=")
            found.append((section, key.strip(), value.strip()))
    assert len(found) == 1, f"{IP_FORWARD_DROP_IN} has {len(found)} Exec lines, want one: {found}"
    [(section, key, value)] = found
    assert (section, key) == ("[Service]", "ExecStartPost"), found
    assert value.startswith("-/"), f"ExecStartPost without its leading '-': {value}"
    return shlex.split(value.removeprefix("-"))


def run_drop_in(run_dir: Path) -> None:
    """Runs the drop-in's command as dockerd's start would, with /run/sysctl.d at *run_dir*."""
    command = exec_start_post()
    script = command[-1]
    assert "/run/sysctl.d/" in script, script
    command[-1] = script.replace("/run/sysctl.d", str(run_dir))
    _ = subprocess.run(command, check=True, capture_output=True, text=True, timeout=60)


class IpForward(InstallerCase):
    def gce_image(self, m: Machine) -> None:
        path = m.install_root / GCE_FILE.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(GCE_LINES, encoding="utf-8")

    def assert_changes_only_by_daemon_reload(self, m: Machine, reloads: int) -> None:
        verbs = [call.split()[1] for call in m.calls_of("systemctl ")]
        self.assertEqual([verb for verb in verbs if verb not in QUERIES], ["daemon-reload"] * reloads, verbs)
        self.assertEqual(m.calls_of("sudo systemctl"), ["sudo systemctl daemon-reload"] * reloads)
        self.assertEqual(m.calls_of("sysctl "), [])

    def test_installs_the_drop_in_and_restarts_nothing(self) -> None:
        m = self.machine()

        result = m.install(DOCKER_IP_FORWARD="1")

        self.assert_ok(result)
        self.assertEqual(m.ip_forward_drop_in.read_bytes(), IP_FORWARD_DROP_IN.read_bytes())
        self.assert_mode(m.ip_forward_drop_in, 0o644)
        self.assert_changes_only_by_daemon_reload(m, 1)
        # dockerd is not running: its next start writes the /run file.
        self.assertFalse(m.ip_forward_run_conf.exists())
        self.assertFalse(m.sysctl_dir.exists())

    def test_second_run_writes_nothing_and_reloads_nothing(self) -> None:
        m = self.machine()
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1", DOCKER_ACTIVE="1"))
        drop_in, run_conf = m.ip_forward_drop_in.stat(), m.ip_forward_run_conf.stat()

        result = m.install(DOCKER_IP_FORWARD="1", DOCKER_ACTIVE="1")

        self.assert_ok(result)
        self.assertIn("in place already", result.stdout)
        self.assertEqual(m.calls_of("sudo "), [])
        self.assertEqual((m.ip_forward_drop_in.stat().st_ino, m.ip_forward_drop_in.stat().st_mtime_ns),
                         (drop_in.st_ino, drop_in.st_mtime_ns))
        self.assertEqual((m.ip_forward_run_conf.stat().st_ino, m.ip_forward_run_conf.stat().st_mtime_ns),
                         (run_conf.st_ino, run_conf.st_mtime_ns))

    def change_drop_in_after_a_failed_reload(self, m: Machine) -> None:
        """systemd has the drop-in loaded; then the repository's file changes, and the run that
        writes the new one fails at its daemon-reload."""
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        _ = m.ip_forward_source.write_text(IP_FORWARD_DROP_IN.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
        self.assert_failed(m.install(DOCKER_IP_FORWARD="1", DAEMON_RELOAD_FAILS="1"))
        self.assertEqual(m.ip_forward_drop_in.read_bytes(), m.ip_forward_source.read_bytes())
        self.assertNotEqual(m.systemd_loaded.read_bytes(), m.ip_forward_drop_in.read_bytes())

    @staticmethod
    def state_line(path: Path) -> str:
        """`stat -c '%d %i %.9Z'` of the path itself, not of what a symlink names."""
        st = path.lstat()
        return f"{st.st_dev} {st.st_ino} {st.st_ctime_ns // 10**9}.{st.st_ctime_ns % 10**9:09d}\n"

    def assert_systemd_has_the_drop_in(self, m: Machine) -> None:
        """systemd's copy is the drop-in, and the step's record is the drop-in's state now."""
        self.assertEqual(m.systemd_loaded.read_bytes(), m.ip_forward_drop_in.read_bytes())
        self.assertEqual(m.ip_forward_loaded.read_text(encoding="utf-8"),
                         self.state_line(m.ip_forward_drop_in.parent) + self.state_line(m.ip_forward_drop_in)
                         + m.ip_forward_drop_in.read_text(encoding="utf-8"))
        self.assert_mode(m.ip_forward_loaded, 0o644)

    def test_a_run_after_a_failed_daemon_reload_reloads(self) -> None:
        """The first run writes the drop-in and its daemon-reload fails: the next run finds the file in
        place, and reloads because the step has no record of a reload of it. (systemd 255 answers
        NeedDaemonReload=no here when docker.service.d is newer than its last load.)"""
        m = self.machine()
        self.assert_failed(m.install(DOCKER_IP_FORWARD="1", DAEMON_RELOAD_FAILS="1"))
        self.assertEqual(m.ip_forward_drop_in.read_bytes(), IP_FORWARD_DROP_IN.read_bytes())
        self.assertFalse(m.systemd_loaded.exists())

        result = m.install(DOCKER_IP_FORWARD="1")

        self.assert_ok(result)
        self.assertIn("in place already", result.stdout)
        self.assert_changes_only_by_daemon_reload(m, 1)
        self.assert_systemd_has_the_drop_in(m)
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        self.assert_changes_only_by_daemon_reload(m, 0)

    def test_a_changed_drop_in_after_a_failed_reload_reloads(self) -> None:
        """systemd holds the old drop-in: the run reloads. (systemd 255 can answer
        NeedDaemonReload=no here when another drop-in of the unit is newer.)"""
        m = self.machine()
        self.change_drop_in_after_a_failed_reload(m)

        result = m.install(DOCKER_IP_FORWARD="1")

        self.assert_ok(result)
        self.assert_changes_only_by_daemon_reload(m, 1)
        self.assert_systemd_has_the_drop_in(m)
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        self.assert_changes_only_by_daemon_reload(m, 0)

    def test_the_first_run_after_a_boot_reloads_once(self) -> None:
        """A boot empties /run, so the step's record is gone: one reload, then none."""
        m = self.machine()
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        m.ip_forward_loaded.unlink()

        result = m.install(DOCKER_IP_FORWARD="1")

        self.assert_ok(result)
        self.assertIn("in place already", result.stdout)
        self.assert_changes_only_by_daemon_reload(m, 1)
        self.assert_systemd_has_the_drop_in(m)
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        self.assert_changes_only_by_daemon_reload(m, 0)

    def test_a_reinstall_after_a_rollback_that_left_the_record_reloads(self) -> None:
        """The drop-in is deleted and systemd reloaded without it, but the step's record stays. The
        run that writes the drop-in again deletes the record before the write, so when its reload
        fails, the next run reloads."""
        m = self.machine()
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        m.ip_forward_drop_in.unlink()
        m.systemd_loaded.unlink()
        self.assertTrue(m.ip_forward_loaded.exists())

        failed = m.install(DOCKER_IP_FORWARD="1", DAEMON_RELOAD_FAILS="1")

        self.assert_failed(failed)
        self.assertIn(f"docker.sh: wrote {m.ip_forward_drop_in}\n", failed.stdout)
        self.assertFalse(m.ip_forward_loaded.exists())
        self.assertFalse(m.systemd_loaded.exists())
        result = m.install(DOCKER_IP_FORWARD="1")
        self.assert_ok(result)
        self.assert_changes_only_by_daemon_reload(m, 1)
        self.assert_systemd_has_the_drop_in(m)

    def test_a_drop_in_changed_during_the_reload_gets_no_record(self) -> None:
        """Another run changes the drop-in after systemd read it: the step records nothing, so the
        next run reloads."""
        for hook in ("DROP_IN_CHANGES_DURING_RELOAD", "DROP_IN_RESTORED_DURING_RELOAD"):
            with self.subTest(hook):
                m = self.machine()

                result = m.install(DOCKER_IP_FORWARD="1", **{hook: "1"})

                self.assert_ok(result)
                self.assertIn("changed during the daemon-reload; the next run reloads again", result.stdout)
                self.assertNotEqual(m.systemd_loaded.read_bytes(), m.ip_forward_drop_in.read_bytes())
                self.assertFalse(m.ip_forward_loaded.exists())
                self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
                self.assert_changes_only_by_daemon_reload(m, 1)
                self.assert_systemd_has_the_drop_in(m)

    def test_a_drop_in_replaced_outside_the_step_reloads(self) -> None:
        """Someone copies the repository's new drop-in into place by hand: the step writes nothing,
        and reloads because its record holds the old bytes."""
        m = self.machine()
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        _ = m.ip_forward_source.write_text(IP_FORWARD_DROP_IN.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
        _ = shutil.copyfile(m.ip_forward_source, m.ip_forward_drop_in)

        result = m.install(DOCKER_IP_FORWARD="1")

        self.assert_ok(result)
        self.assertIn("in place already", result.stdout)
        self.assert_changes_only_by_daemon_reload(m, 1)
        self.assert_systemd_has_the_drop_in(m)

    def test_a_drop_in_changed_reloaded_and_restored_by_hand_reloads(self) -> None:
        """Someone changes the drop-in, reloads systemd, then renames the old bytes back into place
        with their old modification time: the bytes match the record, the inode does not."""
        m = self.machine()
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        old = m.ip_forward_drop_in.stat()
        staged = m.ip_forward_drop_in.with_name(".50-ip-forward.conf.old")
        _ = shutil.copyfile(m.ip_forward_drop_in, staged)
        _ = m.ip_forward_drop_in.write_text(IP_FORWARD_DROP_IN.read_text(encoding="utf-8") + "# by hand\n", encoding="utf-8")
        _ = shutil.copyfile(m.ip_forward_drop_in, m.systemd_loaded)
        os.utime(staged, ns=(old.st_atime_ns, old.st_mtime_ns))
        os.replace(staged, m.ip_forward_drop_in)
        self.assertEqual(m.ip_forward_drop_in.read_bytes(), IP_FORWARD_DROP_IN.read_bytes())

        result = m.install(DOCKER_IP_FORWARD="1")

        self.assert_ok(result)
        self.assertIn("in place already", result.stdout)
        self.assert_changes_only_by_daemon_reload(m, 1)
        self.assert_systemd_has_the_drop_in(m)

    def test_a_symlinked_drop_in_is_written_as_a_file(self) -> None:
        """Someone puts a symlink to the repository's bytes in place of the drop-in, after a link to
        other bytes was loaded: the step writes the file and reloads. A link can be pointed
        elsewhere and back with no change to the file it names, so no record can stand for it."""
        m = self.machine()
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        target = m.install_root / "srv/50-ip-forward.conf"
        target.parent.mkdir(parents=True)
        _ = shutil.copyfile(m.ip_forward_drop_in, target)
        _ = m.systemd_loaded.write_text(IP_FORWARD_DROP_IN.read_text(encoding="utf-8") + "# by hand\n", encoding="utf-8")
        link = m.ip_forward_drop_in.with_name(".50-ip-forward.conf.link")
        link.symlink_to(target)
        os.replace(link, m.ip_forward_drop_in)

        result = m.install(DOCKER_IP_FORWARD="1")

        self.assert_ok(result)
        self.assertIn(f"docker.sh: wrote {m.ip_forward_drop_in}\n", result.stdout)
        self.assertFalse(m.ip_forward_drop_in.is_symlink())
        self.assert_mode(m.ip_forward_drop_in, 0o644)
        self.assertEqual(target.read_bytes(), IP_FORWARD_DROP_IN.read_bytes())
        self.assert_changes_only_by_daemon_reload(m, 1)
        self.assert_systemd_has_the_drop_in(m)
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        self.assert_changes_only_by_daemon_reload(m, 0)

    def test_a_drop_in_directory_swapped_reloaded_and_put_back_reloads(self) -> None:
        """Someone renames docker.service.d aside, renames another one into its place, reloads
        systemd, then puts the first one back. The drop-in in the first directory never changed, so
        only the directory's identity shows it."""
        m = self.machine()
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        self.assert_systemd_has_the_drop_in(m)
        d = m.ip_forward_drop_in.parent
        other = m.install_root / "srv/other.service.d"
        other.mkdir(parents=True)
        _ = (other / m.ip_forward_drop_in.name).write_text(
            IP_FORWARD_DROP_IN.read_text(encoding="utf-8") + "# by hand\n", encoding="utf-8")
        kept = d.with_name("docker.service.d.kept")
        _ = d.rename(kept)
        _ = other.rename(d)
        _ = shutil.copyfile(m.ip_forward_drop_in, m.systemd_loaded)
        _ = d.rename(other)
        _ = kept.rename(d)
        self.assertEqual(m.ip_forward_drop_in.read_bytes(), IP_FORWARD_DROP_IN.read_bytes())

        result = m.install(DOCKER_IP_FORWARD="1")

        self.assert_ok(result)
        self.assertIn("in place already", result.stdout)
        self.assert_changes_only_by_daemon_reload(m, 1)
        self.assert_systemd_has_the_drop_in(m)
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        self.assert_changes_only_by_daemon_reload(m, 0)

    def test_a_symlinked_drop_in_directory_reloads_on_each_run(self) -> None:
        """docker.service.d is a symlink. The directory behind it, or a link in its chain, can be
        swapped, loaded and put back with no change the record can hold, so each run reloads: also
        after the directory behind the link was swapped and put back."""
        m = self.machine()
        d = m.ip_forward_drop_in.parent
        real = m.install_root / "srv/docker.service.d"
        real.mkdir(parents=True)
        d.parent.mkdir(parents=True, exist_ok=True)
        d.symlink_to(real, target_is_directory=True)
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        self.assert_systemd_has_the_drop_in(m)
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        self.assert_changes_only_by_daemon_reload(m, 1)
        other = m.install_root / "srv/other.service.d"
        other.mkdir()
        _ = (other / m.ip_forward_drop_in.name).write_text(
            IP_FORWARD_DROP_IN.read_text(encoding="utf-8") + "# by hand\n", encoding="utf-8")
        kept = real.with_name("docker.service.d.kept")
        _ = real.rename(kept)
        _ = other.rename(real)
        _ = shutil.copyfile(m.ip_forward_drop_in, m.systemd_loaded)
        _ = real.rename(other)
        _ = kept.rename(real)
        self.assertEqual(m.ip_forward_drop_in.read_bytes(), IP_FORWARD_DROP_IN.read_bytes())

        result = m.install(DOCKER_IP_FORWARD="1")

        self.assert_ok(result)
        self.assertIn("in place already", result.stdout)
        self.assert_changes_only_by_daemon_reload(m, 1)
        self.assert_systemd_has_the_drop_in(m)

    def test_a_byte_identical_sibling_reinstall_changes_nothing(self) -> None:
        """devbox/gce-host.sh copies 50-gce-disks-ready.conf into docker.service.d with `install -C`
        on each run. A byte-identical copy then leaves the directory as it is, so the step does not
        reload. A plain `install` replaces the file, which moves the directory's change time: the
        control, which reloads."""
        tool = real_tool("install")
        m = self.machine()
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
        sibling = m.ip_forward_drop_in.with_name("50-gce-disks-ready.conf")
        src = IP_FORWARD_DROP_IN.with_name("gce-disks-ready.conf")
        for argv, reloads in (([tool, "-C", "-m", "644"], 1), ([tool, "-C", "-m", "644"], 0), ([tool, "-m", "644"], 1)):
            with self.subTest(argv=argv[1:], reloads=reloads):
                _ = subprocess.run([*argv, str(src), str(sibling)], check=True, timeout=60)
                self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))
                self.assert_changes_only_by_daemon_reload(m, reloads)
                self.assert_systemd_has_the_drop_in(m)

    def test_a_dockerd_started_during_the_run_gets_the_file(self) -> None:
        """dockerd is inactive when the step starts and active after its daemon-reload: it started
        without the drop-in, so the step writes the /run file."""
        m = self.machine()

        result = m.install(DOCKER_IP_FORWARD="1", DOCKER_STARTS_BEFORE_RELOAD="1")

        self.assert_ok(result)
        self.assertEqual(m.ip_forward_run_conf.read_text(encoding="utf-8"), "net.ipv4.ip_forward = 1\n")
        self.assert_changes_only_by_daemon_reload(m, 1)

    def test_a_disabled_and_inactive_docker_is_left_alone(self) -> None:
        m = self.machine()

        result = m.install(DOCKER_IP_FORWARD="1", DOCKER_DISABLED="1")

        self.assert_ok(result)
        self.assertIn("disabled and inactive", result.stdout)
        self.assertFalse(m.ip_forward_drop_in.exists())
        self.assertFalse(m.ip_forward_run_conf.exists())
        self.assert_changes_only_by_daemon_reload(m, 0)

    def test_a_disabled_docker_that_runs_gets_the_step(self) -> None:
        m = self.machine()

        self.assert_ok(m.install(DOCKER_IP_FORWARD="1", DOCKER_DISABLED="1", DOCKER_ACTIVE="1"))

        self.assertEqual(m.ip_forward_drop_in.read_bytes(), IP_FORWARD_DROP_IN.read_bytes())
        self.assertTrue(m.ip_forward_run_conf.exists())
        self.assert_changes_only_by_daemon_reload(m, 1)

    def test_a_dockerd_still_activating_gets_no_file(self) -> None:
        """A dockerd that is not ready yet may not have turned forwarding on: the step installs the
        drop-in, whose ExecStartPost writes the file once dockerd is ready, and writes no file now."""
        m = self.machine()

        self.assert_ok(m.install(DOCKER_IP_FORWARD="1", DOCKER_STATE="activating"))

        self.assertEqual(m.ip_forward_drop_in.read_bytes(), IP_FORWARD_DROP_IN.read_bytes())
        self.assertFalse(m.ip_forward_run_conf.exists())

    def test_a_reloading_dockerd_gets_the_file(self) -> None:
        m = self.machine()

        self.assert_ok(m.install(DOCKER_IP_FORWARD="1", DOCKER_STATE="reloading"))

        self.assertTrue(m.ip_forward_run_conf.exists())

    def test_an_unanswered_unit_query_fails_before_writing(self) -> None:
        """systemctl gives no answer for docker.service's state (no system bus): the step fails,
        rather than reading that as disabled and inactive, and writes nothing."""
        m = self.machine()

        result = m.install(DOCKER_IP_FORWARD="1", UNIT_QUERY_FAILS="1")

        self.assert_failed(result)
        self.assertIn("gave no answer", result.stderr)
        self.assertNotIn("disabled", result.stdout)
        self.assertFalse(m.ip_forward_drop_in.exists())
        self.assert_changes_only_by_daemon_reload(m, 0)

    def test_no_docker_unit_fails_before_writing(self) -> None:
        """systemd answers an empty UnitFileState for a unit it does not have: no answer either."""
        m = self.machine()

        result = m.install(DOCKER_IP_FORWARD="1", DOCKER_UNIT_MISSING="1")

        self.assert_failed(result)
        self.assertIn("-p UnitFileState gave no answer", result.stderr)
        self.assertFalse(m.ip_forward_drop_in.exists())

    def test_an_unanswered_state_after_the_reload_fails(self) -> None:
        """dockerd runs, and its state gets no answer after the daemon-reload: the step fails rather
        than leave a running dockerd without the /run file and report success."""
        m = self.machine()

        result = m.install(DOCKER_IP_FORWARD="1", DOCKER_ACTIVE="1", ACTIVE_STATE_FAILS_AFTER_RELOAD="1")

        self.assert_failed(result)
        self.assertIn("gave no answer", result.stderr)
        self.assertFalse(m.ip_forward_run_conf.exists())

    def test_a_running_dockerd_gets_the_file_its_start_would_write(self) -> None:
        m = self.machine()

        result = m.install(DOCKER_IP_FORWARD="1", DOCKER_ACTIVE="1")

        self.assert_ok(result)
        self.assert_mode(m.ip_forward_run_conf, 0o644)
        with tempfile.TemporaryDirectory() as tmp:
            run_drop_in(Path(tmp) / "sysctl.d")
            self.assertEqual(m.ip_forward_run_conf.read_bytes(), (Path(tmp) / "sysctl.d" / Path(RUN_FILE).name).read_bytes())
        self.assert_changes_only_by_daemon_reload(m, 1)

    def test_the_drop_in_replaces_the_file_whole(self) -> None:
        """Each start replaces the /run file by a rename (a new inode), never by writing into it, so a
        sysctl run at that moment cannot read it empty; nothing else is left in the directory."""
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "sysctl.d"
            run_drop_in(run_dir)
            first = (run_dir / Path(RUN_FILE).name).stat().st_ino

            run_drop_in(run_dir)

            self.assertNotEqual((run_dir / Path(RUN_FILE).name).stat().st_ino, first)
            self.assertEqual(sorted(p.name for p in run_dir.iterdir()), [Path(RUN_FILE).name])

    def test_off_unless_asked(self) -> None:
        m = self.machine()
        m.set_installed(VERSION)

        result = m.install(DOCKER_LIVE_RESTORE="1", DOCKER_CE_VERSION=VERSION, DOCKER_ACTIVE="1")

        self.assert_ok(result)
        self.assertFalse(m.ip_forward_drop_in.exists())
        self.assertFalse(m.ip_forward_run_conf.exists())
        self.assertEqual(m.calls_of("systemctl daemon-reload"), [])

    def test_at_boot_dockerd_still_finds_forwarding_off(self) -> None:
        """The step adds no sysctl.d file that a boot applies: the Google file stays the last setter,
        so dockerd turns forwarding on itself and sets the FORWARD policy to DROP."""
        m = self.machine()
        self.gce_image(m)

        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))

        self.assertEqual(boot_setters(m.install_root, KEY), [(GCE_FILE, "0")])

    def test_after_dockerd_starts_a_later_sysctl_run_keeps_forwarding_on(self) -> None:
        m = self.machine()
        self.gce_image(m)
        self.assert_ok(m.install(DOCKER_IP_FORWARD="1"))

        run_drop_in(m.install_root / "run/sysctl.d")

        self.assertEqual(boot_setters(m.install_root, KEY), [(GCE_FILE, "0"), (RUN_FILE, "1")])

    def test_the_installer_s_file_for_a_running_dockerd_sorts_after_the_google_file(self) -> None:
        m = self.machine()
        self.gce_image(m)

        self.assert_ok(m.install(DOCKER_IP_FORWARD="1", DOCKER_ACTIVE="1"))

        self.assertEqual(boot_setters(m.install_root, KEY), [(GCE_FILE, "0"), (RUN_FILE, "1")])

    def test_systemd_accepts_the_drop_in(self) -> None:
        """`systemd-analyze verify` of a stand-in docker.service with the drop-in, alone on the unit
        path: it exits 0 after a warning too, so its output must be empty."""
        with tempfile.TemporaryDirectory() as tmp:
            units = Path(tmp)
            _ = (units / "docker.service").write_text(
                "[Unit]\nDescription=stand-in for Docker's unit\nDefaultDependencies=no\n"
                + "[Service]\nType=oneshot\nExecStart=/bin/true\n",
                encoding="utf-8",
            )
            (units / "docker.service.d").mkdir()
            _ = shutil.copy2(IP_FORWARD_DROP_IN, units / "docker.service.d" / "50-ip-forward.conf")
            done = subprocess.run(
                [real_tool("systemd-analyze"), "--no-pager", "verify", "docker.service"],
                capture_output=True, text=True, timeout=120, check=False,
                env={**os.environ, "SYSTEMD_UNIT_PATH": str(units), "SYSTEMD_COLORS": "0"},
            )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stdout + done.stderr, "")

    def test_gce_host_turns_the_step_on(self) -> None:
        """devbox/gce-host.sh's one command that runs installers/docker.sh, at its top level as bash
        parses it, runs with a stand-in docker.sh that records the DOCKER_IP_FORWARD it gets."""
        commands = [line for line in gce_host_parsed() if "/installers/docker.sh" in line]
        self.assertEqual(len(commands), 1, commands)
        self.assertTrue(top_level(commands[0]), commands[0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "installers").mkdir()
            _ = (root / "installers" / "docker.sh").write_text(
                'printf %s "${DOCKER_IP_FORWARD-unset}" > "$SEEN"\n', encoding="utf-8"
            )
            seen = root / "seen"
            _ = subprocess.run(
                [real_tool("bash"), "-c", commands[0].strip().removesuffix(";")],
                check=True, capture_output=True, text=True, timeout=60,
                env={"PATH": os.environ["PATH"], "DOTFILES_DIR": str(root), "devbox_user": "tester",
                     "docker_ce_version": VERSION, "SEEN": str(seen)},
            )
            self.assertEqual(seen.read_text(encoding="utf-8"), "1")
