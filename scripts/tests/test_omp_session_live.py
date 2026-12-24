#!/usr/bin/env python3
"""No resume path starts a session whose omp is live (scripts/omp-session-live).

On 2026-11-03 a second tmux server's restore resumed 51 live sessions a second time (00:30Z;
36 on the host, 15 in new boxes), and a pane restarter resumed one whose omp was alive because a
child of it had died (00:37Z). scripts/agent-session (every host or in-box omp launch) and
`agentbox new` (a box launched on the host) now ask omp-session-live and refuse, exit 3 and 1.

A transcript path names one file, not every file of that session, and a path on a command line
counts for a bare id when its file name ends `_<id>.jsonl` wherever that file sits: a session
started with a `--session-dir` of any name was otherwise invisible (2026-11-04, 20:00Z).

Technique: a fixture /proc (OMP_SESSION_LIVE_PROC) with comm, cmdline, cwd and fd links; for
agent-session, a scratch DOTFILES_DIR as test_agent_session_moved.py builds it.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
LIVE = DOTFILES / "scripts" / "omp-session-live"
SESSION = DOTFILES / "scripts" / "agent-session"
AGENTBOX = DOTFILES / "scripts" / "agentbox"
SID = "01a19336-7537-7291-98db-3b4c6de1d7de"
OTHER = "01a19336-0000-7000-8000-000000000002"
BOX = "2f03dfecf19dab0cf93409361f42c0496fa2dd8c685498693a3061bc10e8086d"


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class OmpSessionLive(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="omp-session-live-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.transcript = self.root / ".omp/agent/sessions/-lane" / f"2026-11-02T09-18-52-000Z_{SID}.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text("{}\n", encoding="utf-8")
        self.real = os.path.realpath(self.transcript)
        self.copy = self.root / "copy-scratch" / self.transcript.name
        self.copy.parent.mkdir()
        shutil.copyfile(self.transcript, self.copy)
        self.other = self.root / ".omp/agent/sessions/-other" / f"2026-11-02T09-18-52-000Z_{OTHER}.jsonl"
        self.other.parent.mkdir(parents=True)
        self.other.write_text("{}\n", encoding="utf-8")

    def omp(self, pid: int, cmdline: list[str], holds: Path | None = None, comm: str = "omp",
            cwd: Path | None = None, reads: Path | None = None) -> None:
        """An omp in the fixture /proc. `holds` is the transcript it WRITES (fd 21, the flags
        omp's session writer has here: O_WRONLY|O_APPEND|O_CLOEXEC|O_LARGEFILE). `reads` is a
        transcript it holds open read-only (fd 22), as a tool call that reads one does."""
        d = self.proc / str(pid)
        (d / "fd").mkdir(parents=True)
        (d / "fdinfo").mkdir()
        (d / "comm").write_text(comm + "\n", encoding="utf-8")
        (d / "cmdline").write_text("".join(a + "\0" for a in cmdline), encoding="utf-8")
        _ = (d / "stat").write_text(f"{pid} ({comm}) S " + "0 " * 18 + "12345 0\n", encoding="utf-8")
        for fd, target, flags in ((21, holds, "02102001"), (22, reads, "02100000")):
            if not target:
                continue
            os.symlink(target, d / "fd" / str(fd))
            (d / "fdinfo" / str(fd)).write_text(f"pos:\t0\nflags:\t{flags}\nmnt_id:\t30\nino:\t1\n",
                                                encoding="utf-8")
        if cwd:
            os.symlink(cwd, d / "cwd")

    def box(self, pid: int, nspid: int, root: bool = False) -> Path:
        """Put omp PID in an agent box: its cgroup names the container, its status its pid there.
        A stub `docker` answers `docker exec BOX ...` from BOX's own /proc, box-proc/ here, where
        the omp writes the transcript on fd 32; it logs each call to DOCKER. A stub `sudo` logs
        each call to SUDO and refuses, as on a host where this user has no passwordless sudo;
        with ROOT it runs the command as root on the host would see /proc: the boxed omp's
        descriptors under its host pid, the same process's that box-proc holds under its pid in
        the box (root-proc/PID is a link to box-proc/NSPID)."""
        d = self.proc / str(pid)
        (d / "cgroup").write_text(f"0::/user.slice/user-1000.slice/user-1000-agentbox.slice/docker-{BOX}.scope/init.scope\n",
                                  encoding="utf-8")
        (d / "status").write_text(f"Name:\tomp\nNSpid:\t{pid}\t{nspid}\n", encoding="utf-8")
        box_proc = self.root / "box-proc" / str(nspid)
        (box_proc / "fd").mkdir(parents=True)
        (box_proc / "fdinfo").mkdir()
        os.symlink(self.transcript, box_proc / "fd" / "32")
        (box_proc / "fdinfo" / "32").write_text("pos:\t0\nflags:\t02102001\nmnt_id:\t30\nino:\t1\n",
                                                encoding="utf-8")
        (self.root / "root-proc").mkdir(exist_ok=True)
        os.symlink(box_proc, self.root / "root-proc" / str(pid))
        stubs = self.root / "stubs"
        stubs.mkdir()
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n'
                                     f'[[ "$1 $2" == "exec {BOX}" && ! -e "{self.root}/BOX_GONE" ]] || exit 1\n'
                                     f'shift 2\nexec "${{@//\\/proc\\//{self.root}/box-proc/}}"')
        self.sudo(stubs, root)
        return stubs

    def sudo(self, stubs: Path, root: bool) -> None:
        log = f'{{ printf "%q " "$@"; echo; }} >>"{self.root}/SUDO"\n'  # one line a call
        if root:
            executable(stubs / "sudo", log + '[[ "$1" == -n ]] || exit 99\nshift\n'
                                       + f'p="{self.proc}/"\nexec "${{@//"$p"/{self.root}/root-proc/}}"')
        else:
            executable(stubs / "sudo", log + 'echo "sudo: a password is required" >&2\nexit 1')

    def docker_exec_fails_as_into_sysbox(self, stubs: Path) -> None:
        """`docker exec` as it fails into every agent box on sami-devbox since 2026-12-24 06:56Z."""
        refusal = ("OCI runtime exec failed: exec failed: container_linux.go:439: starting container process caused:"
                   + " get handle to /proc/thread-self/fd: unsafe procfs detected: openat2"
                   + " fsmount:fscontext:proc/thread-self/fd/: operation not permitted: unknown")
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n[[ "$1" == exec ]] || exit 1\n'
                   + f'echo "{refusal}" >&2\nexit 128')

    def live(self, target: str, path: Path | None = None) -> subprocess.CompletedProcess[str]:
        # The run base is the fixture's, never the host's own boxes' session files.
        env = {**os.environ, "OMP_SESSION_LIVE_PROC": str(self.proc), "AGENTBOX_RUN_BASE": str(self.root / "run")}
        if path:
            env["PATH"] = f"{path}:{env['PATH']}"
        return subprocess.run([str(LIVE), target], env=env, capture_output=True, text=True, timeout=60, check=False)

    def boxed_census(self, stubs: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(LIVE), "--list", "--stdin"], input=f"{SID}\n{OTHER}\n",
            env={**os.environ, "OMP_SESSION_LIVE_PROC": str(self.proc),
                 "AGENTBOX_RUN_BASE": str(self.root / "run"), "PATH": f"{stubs}:{os.environ['PATH']}"},
            capture_output=True, text=True, timeout=15, check=False,
        )

    def test_box_exiting_during_exec_does_not_stop_the_census(self) -> None:
        self.omp(100, ["omp"])
        self.omp(101, ["omp"], holds=self.other)
        stubs = self.box(100, 12)
        executable(stubs / "docker", f'[[ "$1 $2" == "exec {BOX}" ]] || exit 99\n'
                   + f'rm -r "{self.proc}/100"\necho "No such container" >&2\nexit 1')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [OTHER])
        self.assertFalse((self.proc / "100").exists())

    def test_reused_pid_does_not_keep_an_exited_box_in_the_census(self) -> None:
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        replacement = "100 (replacement ) process) S " + "0 " * 18 + "67890 0"
        executable(stubs / "docker", f'[[ "$1 $2" == "exec {BOX}" ]] || exit 99\n'
                   + f'echo "{replacement}" >"{self.proc}/100/stat"\nexit 1')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual((self.proc / "100/stat").read_text(), replacement + "\n")

    def test_slow_box_answers_after_the_census_retries_with_a_scaled_timeout(self) -> None:
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        _ = (self.proc / "loadavg").write_text("8.00 1.00 1.00 1/100 101\n", encoding="utf-8")
        executable(stubs / "nproc", "echo 2")
        # Simulate a Docker exec that needs 20 seconds, without sleeping in the test.
        attempts = self.root / "attempts"
        executable(stubs / "timeout",
                   '[[ "$1" =~ ^[0-9]+$ && "$2 $3" == "docker exec" ]] || exit 99\n'
                   + f'echo "$1" >>"{attempts}"\n'
                   + '(( $1 >= 20 )) || exit 124\nshift\nexec "$@"')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [SID])
        self.assertEqual(attempts.read_text().splitlines(), ["10", "40"])

    def test_unreadable_live_box_exits_three_and_names_the_box_and_pid(self) -> None:
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        name = "agentbox-0123456789ab"
        docker = stubs / "docker"
        docker.rename(stubs / "docker-exec")
        executable(docker, f'if [[ "$*" == "inspect --format {{{{.Name}}}} {BOX}" ]]; then\n'
                   + f'    echo "/{name}"\nelse\n    exec "{stubs}/docker-exec" "$@"\nfi')
        executable(stubs / "timeout", '[[ "$2 $3" == "docker exec" ]] && exit 124\nshift\nexec "$@"')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn(BOX, result.stderr)
        self.assertIn(name, result.stderr)
        self.assertIn("PID 100", result.stderr)

    def test_box_descriptor_directory_missing_while_host_pid_is_live_refuses(self) -> None:
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        # A readable directory with no descriptors is a successful lookup.
        fd_dir = self.root / "box-proc/12/fd"
        (fd_dir / "32").unlink()
        self.assertEqual(self.boxed_census(stubs).returncode, 0)
        fd_dir.rmdir()
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn(BOX, result.stderr)
        self.assertIn("PID 100", result.stderr)

    def test_census_reads_boxes_as_root_on_the_host_when_docker_exec_fails(self) -> None:
        """Since 2026-12-24 06:56Z `docker exec` into every agent box on sami-devbox fails (exit
        128, `unsafe procfs detected`), and the census refused every resume: it asked each box.
        Root on the host reads a boxed omp's descriptors by its host pid, for every box in one
        sudo, and a box root cannot read either is still refused."""
        self.omp(100, ["omp"])
        self.omp(101, ["omp"], holds=self.other)
        stubs = self.box(100, 12, root=True)
        # A second box, another container whose omp has the same pid in its box, 12, and holds
        # no transcript: root reads each omp by its host pid, never by its pid in a box.
        self.omp(102, ["omp"])
        _ = (self.proc / "102/cgroup").write_text(
            f"0::/user.slice/user-1000.slice/user-1000-agentbox.slice/docker-{'b' * 64}.scope/init.scope\n")
        _ = (self.proc / "102/status").write_text("Name:\tomp\nNSpid:\t102\t12\n")
        (self.root / "box2-proc/12/fd").mkdir(parents=True)
        (self.root / "box2-proc/12/fdinfo").mkdir()
        os.symlink(self.root / "box2-proc/12", self.root / "root-proc/102")
        self.docker_exec_fails_as_into_sysbox(stubs)
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), [SID, OTHER])
        self.assertEqual(len((self.root / "SUDO").read_text().splitlines()), 1, "one sudo for every box")
        self.assertFalse((self.root / "DOCKER").exists(), "no box was asked")
        # Control: the boxed omp holds the transcript read-only, as a tool reading it does.
        _ = (self.root / "box-proc/12/fdinfo/32").write_text("pos:\t0\nflags:\t02100000\nmnt_id:\t30\nino:\t1\n")
        result = self.boxed_census(stubs)
        self.assertEqual((result.returncode, result.stdout.splitlines()), (0, [OTHER]), result.stderr)
        # A descriptor root cannot judge leaves its omp to the box, as the box's own rule does:
        # here one whose fdinfo cannot be read while its link is there.
        info = self.root / "box-proc/12/fdinfo/32"
        held = info.read_text()
        info.unlink()
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        _ = info.write_text(held)
        # The box names a descriptor's target, and a target can hold a newline: it is never framed
        # raw, so a box cannot pass off a line of its own, naming another box's descriptor, as a
        # writer of this session.
        forged = self.root / "box-proc/12/fd/33"
        os.symlink(f"/x\n{self.root}/root-proc/102/fd/34\t/y_{SID}.jsonl", forged)
        _ = (self.root / "box-proc/12/fdinfo/33").write_text("pos:\t0\nflags:\t02102001\n")
        os.symlink(self.other, self.root / "box2-proc/12/fd/34")
        _ = (self.root / "box2-proc/12/fdinfo/34").write_text("pos:\t0\nflags:\t02102001\n")
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertNotIn(SID, result.stdout)
        forged.unlink()
        result = self.boxed_census(stubs)
        self.assertEqual((result.returncode, result.stdout.splitlines()), (0, [OTHER]), result.stderr)
        # A read cut off before its end proves nothing, since it could have hidden a writer: the
        # box is asked, and as it does not answer, the census refuses.
        executable(stubs / "sudo", f'shift\np="{self.proc}/"\n"${{@//"$p"/{self.root}/root-proc/}}" | grep -vx E')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("PID 100", result.stderr)
        # Neither root nor the box can read it: refused, naming the box, the pid and both reads.
        self.sudo(stubs, root=False)
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn(BOX, result.stderr)
        self.assertIn("PID 100", result.stderr)
        self.assertIn("sudo -n", result.stderr)
        self.assertIn("docker exec", result.stderr)

    def test_root_reads_only_what_it_read_whole(self) -> None:
        """Root's read counts only when it saw every box to the end in time; else the box is asked
        (which fails here, as on sami-devbox since 06:56Z) and the census refuses or retries."""
        self.omp(100, ["omp"])
        self.omp(101, ["omp"], holds=self.other)
        stubs = self.box(100, 12, root=True)
        self.docker_exec_fails_as_into_sysbox(stubs)
        sudo_log = self.root / "SUDO"
        once = self.root / "ONCE"
        # find fails part-way through the boxes, here losing the writer's link: refused, as it
        # fails again on the retry...
        executable(stubs / "find", '[[ "$*" == *root-proc* ]] || exec /usr/bin/find "$@"\n'
                   + f'[[ -e "{once}" ]] && exec /usr/bin/find "$@"\n'
                   + '/usr/bin/find "$@" | grep -v "/fd/32$"\nexit 1')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(len(sudo_log.read_text().splitlines()), 2, "one retry")
        # ...and read whole by the retry when the failure passed (a process that exited mid-read).
        sudo_log.unlink()
        executable(stubs / "find", '[[ "$*" == *root-proc* ]] || exec /usr/bin/find "$@"\n'
                   + f'[[ -e "{once}" ]] && exec /usr/bin/find "$@"\ntouch "{once}"\n'
                   + '/usr/bin/find "$@" | grep -v "/fd/32$"\nexit 1')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), [SID, OTHER])
        self.assertEqual(len(sudo_log.read_text().splitlines()), 2)
        (stubs / "find").unlink()
        # A read that ran out of time proves nothing even if its end arrived: retried.
        sudo_log.unlink()
        once.unlink()
        executable(stubs / "timeout", f'if [[ "$2" == sudo && ! -e "{once}" ]]; then\n'
                   + f'    touch "{once}"; shift; "$@" | grep -v "^W"; exit 124\nfi\nshift\nexec "$@"')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), [SID, OTHER])
        self.assertEqual(len(sudo_log.read_text().splitlines()), 2)
        (stubs / "timeout").unlink()
        # A descriptor held read-only is no writer, whatever its target: it makes nothing unsure.
        os.symlink(f"/dir\twith-tab/z_{OTHER}.jsonl", self.root / "box-proc/12/fd/35")
        _ = (self.root / "box-proc/12/fdinfo/35").write_text("pos:\t0\nflags:\t02100000\n")
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), [SID, OTHER])

    def test_adopt_refusal_includes_census_stderr(self) -> None:
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        executable(stubs / "timeout", '[[ "$2 $3" == "docker exec" ]] && exit 124\nshift\nexec "$@"')
        dsn = self.root / "dsn"
        _ = dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        executable(stubs / "psql", "cat >/dev/null")
        result = subprocess.run(
            ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "prepare",
             "--session-dir", str(self.transcript.parent), "--dry-run"],
            env={"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(self.root),
                 "OMP_SESSION_LIVE_PROC": str(self.proc), "AGENTBOX_RUN_BASE": str(self.root / "run"),
                 "OMP_SESSION_SQL_DSN_FILE": str(dsn)},
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot enumerate live sessions", result.stderr)
        self.assertIn(BOX, result.stderr)
        self.assertIn("PID 100", result.stderr)

    def box_session_report(self) -> str:
        name = "agentbox-0123456789ab"
        run_user = self.root / "run" / name / "run-user"
        run_user.mkdir(parents=True)
        _ = (run_user / "agentbox-session").write_text(
            f"version=1\npid=12\nsession={SID}\nfile={self.transcript}\n", encoding="utf-8")
        return name

    def test_docker_list_timeout_retries_to_verify_the_box_session_report(self) -> None:
        # The argv filter must not mask a report from a real omp with this path.
        self.omp(100, ["omp", "--session-dir", "/work/__omp_worker-notes"])
        stubs = self.box(100, 12)
        name = self.box_session_report()
        _ = (self.proc / "loadavg").write_text("8.00 1.00 1.00 1/100 101\n", encoding="utf-8")
        executable(stubs / "nproc", "echo 2")
        executable(stubs / "timeout", 'if [[ "$2 $3" == "docker ps" ]]; then\n'
                   + '    [[ "$1" =~ ^[0-9]+$ ]] || exit 99\n    (( $1 >= 20 )) || exit 124\n'
                   + f'    printf "%s\\t%s\\n" "{name}" "{BOX}"\n    exit 0\nfi\nshift\nexec "$@"')
        # The agent box's report is the only source for this session ID.
        (self.root / "box-proc/12/fd/32").unlink()
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [SID])

    def test_docker_list_failure_only_refuses_if_the_report_could_name_a_live_omp(self) -> None:
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        name = self.box_session_report()
        (self.root / "box-proc/12/fd/32").unlink()
        executable(stubs / "timeout", '[[ "$2 $3" == "docker ps" ]] && exit 124\nshift\nexec "$@"')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn(name, result.stderr)
        self.assertIn("PID 100", result.stderr)

        attempted = self.root / "attempted-list"
        executable(stubs / "timeout", 'if [[ "$2 $3" == "docker ps" ]]; then\n'
                   + f'    if [[ -e "{attempted}" ]]; then rm -r "{self.proc}/100"; fi\n'
                   + f'    touch "{attempted}"\n    exit 124\nfi\nshift\nexec "$@"')
        result = self.boxed_census(stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.proc / "100").exists())

    def test_list_names_all_live_ids_in_one_pass(self) -> None:
        self.omp(100, ["omp", "--continue", SID])
        self.omp(101, ["omp"], holds=self.other)
        self.omp(102, ["omp", "__omp_worker_daemon_broker", "01a19336-0000-7000-8000-000000000003"])
        self.omp(103, ["bash", "--resume", "01a19336-0000-7000-8000-000000000004"], comm="bash")
        result = self.live("--list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), [SID, OTHER])

    def test_bulk_host_census_finds_a_writer_in_a_second_proc(self) -> None:
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        result = self.live("--list", stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [SID])
        dsn = self.root / "dsn"
        dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        executable(stubs / "psql", 'cat >"$HOME/sql-read"')
        result = subprocess.run(
            ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "prepare",
             "--session-dir", str(self.transcript.parent), "--dry-run"],
            env={"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(self.root),
                 "OMP_SESSION_LIVE_PROC": str(self.proc), "AGENTBOX_RUN_BASE": str(self.root / "run"),
                 "OMP_SESSION_SQL_DSN_FILE": str(dsn)},
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"live": 1', result.stdout)
        self.assertIn('"adopted": 0', result.stdout)
        self.assertIn("BEGIN READ ONLY", (self.root / "sql-read").read_text())

    def test_a_session_is_live_by_its_resume_argument_its_path_or_the_file_it_holds(self) -> None:
        self.omp(100, ["omp", "--resume", SID])
        self.assertEqual(self.live(SID).returncode, 0)
        self.assertIn("100\tits command line names", self.live(str(self.transcript)).stdout)
        self.assertEqual(self.live(SID[:13]).returncode, 0)
        shutil.rmtree(self.proc / "100")
        self.omp(101, ["omp"], holds=self.transcript)
        self.assertIn(f"101\tit holds {self.transcript} open", self.live(SID).stdout)

    def test_a_helper_another_session_and_another_program_are_not_it(self) -> None:
        self.omp(200, ["omp", "__omp_worker_daemon_broker", SID])
        self.omp(201, ["omp", "--resume", OTHER])
        self.omp(202, ["bash", "--resume", SID], comm="bash")
        result = self.live(SID)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout, "")

    def test_adoption_census_uses_writers_not_uuid_arguments(self) -> None:
        self.omp(203, ["omp", "--resume", OTHER, "--append-system-prompt", SID], holds=self.other)

        def writers() -> list[str]:
            result = subprocess.run(
                [str(LIVE), "--list", "--stdin"], input=f"{SID}\n{OTHER}\n",
                env={**os.environ, "OMP_SESSION_LIVE_PROC": str(self.proc),
                     "AGENTBOX_RUN_BASE": str(self.root / "run")},
                capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()

        self.assertEqual(writers(), [OTHER])
        self.omp(204, ["omp", f"--resume={SID}"], holds=self.transcript)
        self.assertCountEqual(writers(), [SID, OTHER])

    def test_an_omp_that_only_reads_another_sessions_transcript_does_not_make_it_live(self) -> None:
        """An omp opens ANOTHER session's transcript read-only when a tool reads it: at
        2026-11-03 05:59:13Z omp 2559955 (session 01a170df) held 01a170e0's transcript that way,
        and omp-dup-watch, which used this rule, called 01a170e0 run twice. Only a writer runs a
        transcript: omp's session writer keeps its file open O_WRONLY|O_APPEND for its life."""
        self.omp(210, ["omp", "--resume", OTHER], holds=self.other, reads=self.transcript)
        self.assert_not_live(SID)
        self.assert_not_live(SID[:13])
        self.assert_not_live(str(self.transcript))
        resumed = self.resume("--resume", SID)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn(f"LAUNCHED --resume {SID}", resumed.stdout)

    def scratch_dotfiles(self) -> Path:
        dotfiles = self.root / "dotfiles"
        (dotfiles / "scripts").mkdir(parents=True)
        (dotfiles / "shims").mkdir()
        executable(dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        executable(dotfiles / "scripts" / "gh-agent-config", "echo /nonexistent")
        (dotfiles / "scripts" / "agent-spend-env.sh").write_text("agent_spend_env() { :; }\n", encoding="utf-8")
        shutil.copy(LIVE, dotfiles / "scripts" / "omp-session-live")
        return dotfiles

    def resume(self, *args: str) -> subprocess.CompletedProcess[str]:
        """agent-session launching a stub omp that prints LAUNCHED and its arguments."""
        dotfiles = self.root / "dotfiles"
        agent = self.root / "bin" / "omp"
        if not dotfiles.exists():
            self.scratch_dotfiles()
            agent.parent.mkdir()
            executable(agent, 'echo LAUNCHED "$@"')
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "DOTFILES_DIR": str(dotfiles),
               "XDG_CONFIG_HOME": str(self.root / "config"), "OMP_SESSION_LIVE_PROC": str(self.proc),
               "AGENT_SESSION_LIVE_WAIT": "0"}
        return subprocess.run([str(SESSION), str(agent), *args], env=env, cwd=self.root,
                              capture_output=True, text=True, timeout=60, check=False)

    def assert_refused(self, result: subprocess.CompletedProcess[str], how: str) -> None:
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertNotIn("LAUNCHED", result.stdout)
        self.assertIn(how, result.stderr)

    def assert_not_live(self, target: str) -> None:
        result = self.live(target)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)

    def test_agent_session_refuses_to_resume_a_live_session_and_resumes_a_gone_one(self) -> None:
        self.omp(300, ["omp", "--resume", SID])
        self.assert_refused(self.resume("--resume", SID),
                            f"session {SID} is running already on this machine (300: its command line names")
        shutil.rmtree(self.proc / "300")
        resumed = self.resume("--resume", SID)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn("LAUNCHED --resume", resumed.stdout)

    def test_a_copy_of_a_live_transcript_is_not_live_by_its_own_path(self) -> None:
        """The live omp names the original path and holds it open; a copy of that file elsewhere
        is a different file, so a path that names the copy is nobody's live session."""
        self.omp(500, ["omp", "--resume", str(self.transcript)], holds=self.transcript)
        self.assert_not_live(str(self.copy))
        self.omp(521, ["omp", "--resume", str(self.transcript)])
        self.omp(522, ["omp", "--resume", f"./{self.transcript.name}"], cwd=self.transcript.parent)
        self.assertEqual(self.live(SID).stdout,
                         f"500\tits command line names {SID}\n521\tits command line names {SID}\n"
                         f"522\tits command line names {SID}\n")

    def test_a_session_dir_not_named_sessions_is_still_found_by_id(self) -> None:
        """`--session-dir` (and PI_CODING_AGENT_SESSION_DIR) can name any directory, and the id is
        in the file name either way. Until 2026-11-04 a path counted for a bare id only inside a
        folder named `sessions`, so a session resumed from `.../RefreezeAM17/session/<stamp>_<id>
        .jsonl` was reported dead while it worked: 2 of the 103 ids that agent boxes' own `ps`
        named on sami-devbox at 20:00Z, 01a1a682-6912 and -6922, and every resume path asks this
        script before it starts an omp."""
        for n, folder in enumerate(("session", "RefreezeAM17", "s"), start=530):
            elsewhere = self.root / folder / self.transcript.name
            elsewhere.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.transcript, elsewhere)
            self.omp(n, ["omp", "--resume", str(elsewhere)])
            self.assertIn(f"{n}\tits command line names {SID}", self.live(SID).stdout)
            self.assertIn(f"{n}\tits command line names {SID}", self.live(SID[:13]).stdout)
            shutil.rmtree(self.proc / str(n))
        # The same for an omp that only HOLDS such a file open, named by no argument of its own.
        held = self.root / "session" / self.transcript.name
        self.omp(540, ["omp"], holds=held)
        self.assertIn(f"540\tit holds {held} open", self.live(SID).stdout)
        shutil.rmtree(self.proc / "540")

    def test_the_live_transcript_is_live_by_any_spelling_of_its_path(self) -> None:
        self.omp(500, ["omp", "--resume", str(self.transcript)], holds=self.transcript)
        link = self.root / "link-to-lane"
        link.symlink_to(self.transcript.parent)
        for spelling in (self.transcript, link / self.transcript.name):
            self.assertIn(f"500\tits command line names {self.real}", self.live(str(spelling)).stdout)
        self.assert_refused(self.resume("--resume", str(link / self.transcript.name)),
                            f"is running already on this machine (500: its command line names {self.real}")

    def test_a_relative_path_on_a_command_line_is_read_from_that_omps_directory(self) -> None:
        self.omp(510, ["omp", "--resume", f"./{self.transcript.name}"], cwd=self.transcript.parent)
        self.assertIn(f"510\tits command line names {self.real}", self.live(str(self.transcript)).stdout)
        self.assert_not_live(str(self.copy))

    def test_an_omp_resumed_by_id_runs_the_file_it_holds_and_not_a_copy(self) -> None:
        self.omp(600, ["omp", "--resume", SID], holds=self.transcript)
        self.assert_refused(self.resume("--resume", SID),
                            f"session {SID} is running already on this machine (600: its command line names {SID}")
        self.assertIn(f"600\tit holds {self.real} open", self.live(str(self.transcript)).stdout)
        self.assert_not_live(str(self.copy))
        copied = self.resume("-p", "--session-dir", str(self.copy.parent), "--resume", str(self.copy))
        self.assertEqual(copied.returncode, 0, copied.stderr)
        self.assertIn("LAUNCHED -p", copied.stdout)

    def test_a_boxed_omp_resumed_by_id_is_asked_in_its_box_which_file_it_holds(self) -> None:
        """A boxed omp runs under the box's uid: the host cannot read its fd links, so the box
        is asked (rounds 213 and 214 interviewed 01a175f1 and 01a19225, both boxed, both resumed by id)."""
        self.omp(620, ["omp", "--resume", SID])
        stubs = self.box(620, 884)
        self.assertIn(f"620\tit holds {self.real} open in its box", self.live(str(self.transcript), stubs).stdout)
        result = self.live(str(self.copy), stubs)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        # The box is asked for the descriptors of pid 884 AND for their access mode.
        asked = (self.root / "DOCKER").read_text(encoding="utf-8")
        self.assertIn(f"exec {BOX} sh -c", asked)
        self.assertIn('/proc/884/fd/', asked)
        self.assertIn("/proc/884/fdinfo/", asked)

    def test_a_boxed_omp_resumed_by_id_is_read_as_root_on_the_host_when_docker_exec_fails(self) -> None:
        self.omp(620, ["omp", "--resume", SID])
        stubs = self.box(620, 884, root=True)
        self.docker_exec_fails_as_into_sysbox(stubs)
        self.assertIn(f"620\tit holds {self.real} open in its box", self.live(str(self.transcript), stubs).stdout)
        result = self.live(str(self.copy), stubs)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertFalse((self.root / "DOCKER").exists(), "no box was asked")
        # A tab in the path it writes breaks no line here, where root prints a device and inode:
        # the copy is still not it.
        tabbed = self.root / "tab\tdir" / self.transcript.name
        tabbed.parent.mkdir()
        _ = shutil.copyfile(self.transcript, tabbed)
        (self.root / "box-proc/884/fd/32").unlink()
        os.symlink(tabbed, self.root / "box-proc/884/fd/32")
        result = self.live(str(self.copy), stubs)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertIn(f"620\tit holds {tabbed} open in its box", self.live(str(tabbed), stubs).stdout)
        (self.root / "box-proc/884/fd/32").unlink()
        os.symlink(self.transcript, self.root / "box-proc/884/fd/32")
        # It also writes a copy of the transcript, and root cannot stat the one asked about: the
        # copy alone is no answer, so the box is asked, and as it fails, the command line counts.
        os.symlink(self.copy, self.root / "box-proc/884/fd/33")
        _ = (self.root / "box-proc/884/fdinfo/33").write_text("pos:\t0\nflags:\t02102001\n")
        executable(stubs / "stat", '[[ "$*" == *root-proc/620/fd/32* ]] && exit 1\nexec /usr/bin/stat "$@"')
        result = self.live(str(self.transcript), stubs)
        self.assertEqual((result.returncode, result.stdout), (0, f"620\tits command line names {SID}\n"),
                         result.stderr)

    def test_an_omp_resumed_by_id_whose_transcript_cannot_be_seen_may_run_any_file_of_it(self) -> None:
        """No transcript of it in sight: an omp just started has not opened one yet, and a box
        that does not answer shows none. Its command line is all there is."""
        self.omp(610, ["omp", "--resume", SID])
        self.assertIn(f"610\tits command line names {SID}", self.live(str(self.transcript)).stdout)
        self.assertIn(f"610\tits command line names {SID}", self.live(str(self.copy)).stdout)
        stubs = self.box(610, 885)
        (self.root / "BOX_GONE").touch()
        self.assertIn(f"610\tits command line names {SID}", self.live(str(self.copy), stubs).stdout)
        asked = (self.root / "DOCKER").read_text(encoding="utf-8")
        self.assertIn(f"exec {BOX} sh -c", asked)
        self.assertIn('/proc/885/fd/', asked)

    def test_resuming_a_live_session_is_refused_after_a_child_dies(self) -> None:
        """A child ending does not make the session's own live omp safe to resume."""
        self.omp(700, ["omp", "--resume", SID], holds=self.transcript)
        self.omp(701, ["bash", "-c", "sleep 1"], comm="bash")
        self.assert_refused(self.resume("--resume", SID), "(700: its command line names")
        shutil.rmtree(self.proc / "701")
        self.assert_refused(self.resume("--resume", SID, "."), "(700: its command line names")
        self.assert_refused(self.resume("--resume", str(self.transcript)), "is running already on this machine (700: ")

    def test_agentbox_new_starts_no_box_for_a_live_session(self) -> None:
        self.omp(400, ["omp", "--resume", str(self.transcript)])
        lane = self.root / "lane"
        lane.mkdir()
        stubs = self.root / "stubs"
        stubs.mkdir()
        executable(stubs / "docker", f'echo "docker $*" >>"{self.root}/DOCKER"; exit 0')
        result = subprocess.run(
            ["bash", "-c", f'source "{AGENTBOX}"\ncmd_new --dir "{lane}" -- omp --resume "{self.transcript}"'],
            env={"HOME": str(self.root), "PATH": f"{stubs}:/usr/bin:/bin", "DOTFILES_DIR": str(DOTFILES),
                 "AGENTBOX_BOXES": str(self.root / "boxes"), "AGENTBOX_DISK": "0",
                 "OMP_SESSION_LIVE_PROC": str(self.proc), "AGENT_SESSION_LIVE_WAIT": "0"},
            capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"session {self.transcript} is running already on this machine (400:", result.stderr)
        self.assertFalse((self.root / "DOCKER").exists())

    def test_session_live_names_a_boxed_session(self) -> None:
        """A box started after dispatch://INFRA-1720 names its session in its session file,
        whatever its command line names: a fresh `-- omp` box's command line names no id, so this
        script called a live boxed session dead (dispatch://INFRA-1890), and every resume path
        that asks it could start the session a second time. It prints the HOST's pid of that omp,
        found through the box's cgroup and NSpid, and counts only a box that runs: the session
        file of a box whose container is gone names nobody."""
        box_name = "agentbox-0123456789ab"
        self.omp(900, ["omp"])
        self.box(900, 42)
        # The box's own /proc answers nothing: the omp holds no transcript a reader could see.
        shutil.rmtree(self.root / "box-proc")
        run_user = self.root / "run" / box_name / "run-user"
        run_user.mkdir(parents=True)
        (run_user / "agentbox-session").write_text(
            f"version=1\npid=42\nsession={SID}\nfile={self.transcript}\n", encoding="utf-8")
        stubs = self.root / "stubs"
        running = self.root / "RUNNING"
        running.touch()
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n'
                                     f'[[ "$1" == inspect && -e "{running}" ]] || exit 1\n'
                                     f'case "$*" in *.State.Running*) echo true ;; *.Id*) echo {BOX} ;; esac')
        for target in (SID, SID[:13], str(self.transcript)):
            with self.subTest(target=target):
                result = self.live(target, stubs)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"900\tthe session file of box {box_name} names {SID}\n")
        # Another session, and a copy of the transcript, are not it.
        for target in (OTHER, str(self.copy)):
            with self.subTest(target=target):
                result = self.live(target, stubs)
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        # The omp the file names is not the box's omp (pid 41 in the box): nothing to point at.
        (run_user / "agentbox-session").write_text(
            f"version=1\npid=41\nsession={SID}\nfile={self.transcript}\n", encoding="utf-8")
        result = self.live(SID, stubs)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        # A box that does not run.
        (run_user / "agentbox-session").write_text(
            f"version=1\npid=42\nsession={SID}\nfile={self.transcript}\n", encoding="utf-8")
        running.unlink()
        result = self.live(SID, stubs)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        # An exited box, whose container docker still knows: no running process's cgroup names its
        # id. Another box's omp (pid 900, in the cgroup of container BOX) has the same pid in its
        # box, 42, and is not the omp this file names.
        running.touch()
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n'
                                     f'[[ "$1" == inspect ]] || exit 1\n'
                                     f'case "$*" in *.State.Running*) echo false ;; *.Id*) echo {"e" * 64} ;; esac')
        result = self.live(SID, stubs)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n'
                                     f'[[ "$1" == inspect && -e "{running}" ]] || exit 1\n'
                                     f'case "$*" in *.State.Running*) echo true ;; *.Id*) echo {BOX} ;; esac')
        # A command line that names the session is still its own route, as today.
        running.touch()
        self.omp(901, ["omp", "--resume", SID])
        result = self.live(SID, stubs)
        self.assertIn(f"901\tits command line names {SID}", result.stdout)
        self.assertIn(f"900\tthe session file of box {box_name} names {SID}", result.stdout)
        # Prefer the verified box name even when this omp also names the ID in argv.
        (self.proc / "900/cmdline").write_bytes(f"omp\0--resume\0{SID}\0".encode())
        result = self.live(SID, stubs)
        self.assertIn(f"900\tthe session file of box {box_name} names {SID}", result.stdout)
        self.assertNotIn("900\tits command line", result.stdout)

    def test_a_boxed_session_whose_transcript_was_deleted_is_still_live(self) -> None:
        """The descriptor of a transcript deleted under its omp reads `<path> (deleted)`, so no
        reading by open transcript sees that omp (devbox-offbox-act's two scans match
        `-lname '*.jsonl'`). A boxed session is still live here by its box's session file, which
        names the session whatever became of the transcript, and devbox-offbox-act's `live` asks
        this script for every id: the watch does not restart a boxed session for a deleted
        transcript."""
        box_name = "agentbox-0123456789ab"
        self.omp(900, ["omp"])
        self.box(900, 42)
        shutil.rmtree(self.root / "box-proc")
        run_user = self.root / "run" / box_name / "run-user"
        run_user.mkdir(parents=True)
        (run_user / "agentbox-session").write_text(
            f"version=1\npid=42\nsession={SID}\nfile={self.transcript}\n", encoding="utf-8")
        self.transcript.unlink()
        stubs = self.root / "stubs"
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n'
                                     f'[[ "$1" == inspect ]] || exit 1\n'
                                     f'case "$*" in *.State.Running*) echo true ;; *.Id*) echo {BOX} ;; esac')
        result = self.live(SID, stubs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, f"900\tthe session file of box {box_name} names {SID}\n")


if __name__ == "__main__":
    unittest.main()
