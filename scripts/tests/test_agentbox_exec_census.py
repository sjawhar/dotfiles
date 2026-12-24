#!/usr/bin/env python3
"""What a box that lost `docker exec` holds, read and never touched: scripts/agentbox-exec-probe,
which classifies an exec failure, and `agentbox exec-census`, which reads a box's container,
processes, session, store, pane, holds, markers, process holders and SQL leases, and reports each
as it read it, marking every read it could not make unknown.

On sami-devbox on 2026-12-24 needrestart restarted sysbox and containerd under 43 running boxes,
and from 06:56Z every `docker exec` into them exited 128 with `unsafe procfs detected`, while each
box's /proc/uptime read `Transport endpoint is not connected`. Their omp ran on.

Technique: scripts/agentbox is sourced (its source guard runs nothing), as in
test_agentbox_adopt.py, with `docker`, `sudo` and `tmux` stubbed first on PATH, each logging its
calls. The box's launcher chain (pane shell, launcher, box_client, docker client) is real `sleep`
processes that a fixture /proc (AGENTBOX_PROC) describes, as are the box's init, runner and omp,
whose cgroup names the container. omp-session-live's two reads are stood in for by the functions the
census calls (census_live, census_leases), except in the test of the real command line.
"""

from __future__ import annotations

import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"
PROBE = DOTFILES / "scripts" / "agentbox-exec-probe"
BOX = "agentbox-0123456789ab"
CID = "c" * 64
SID = "01a2a5be-c3f9-706f-9219-a9c04ef6cd3f"

UNSAFE_PROCFS = ("OCI runtime exec failed: exec failed: unable to start container process: error executing setns"
                 " process: get handle to /proc/thread-self/fd: unsafe procfs detected: openat2"
                 " fsmount:fscontext:proc/thread-self/fd/: operation not permitted: unknown")
OTHER_FAILURE = ('OCI runtime exec failed: exec failed: unable to start container process: exec: "cat":'
                 " executable file not found in $PATH: unknown")


def write_stub(directory: Path, name: str, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


# The container, running; `inspect` answers as a box of $S/store (file or sql) and init pid 4242;
# `exec` answers as $S/exec says. Every call is logged: the census may make none that acts.
DOCKER_STUB = r"""
echo "docker $*" >>"$STUB_LOG"
S="$STUB_STATE"
case "$1" in
    ps)
        [[ ! -e "$S/ps-fails" ]] || { echo "Cannot connect to the Docker daemon" >&2; exit 1; }
        if [[ "$*" == *'{{.State}}'* ]]; then echo running; else echo "$BOX"; fi ;;
    inspect)
        case "$*" in
            *'{{.Id}} {{.State.Running}} {{.State.Pid}}'*)
                [[ ! -e "$S/gone" ]] || { echo "Error: No such object: $BOX" >&2; exit 1; }
                [[ ! -e "$S/inspect-fails" ]] || { echo "error during connect: context deadline exceeded" >&2; exit 1; }
                echo "$CID true 4242" ;;
            *'{{.State.Running}} {{.State.Pid}}'*) echo "true 4242" ;;
            *'.Config.Env'*) echo "OMP_SESSION_STORAGE=$(cat "$S/store")" ;;
            *'{{.Id}}'*) echo "$CID" ;;
            *) exit 1 ;;
        esac ;;
    exec)
        case "$(cat "$S/exec" 2>/dev/null)" in
            lost) echo "$STUB_UNSAFE" >&2; exit 128 ;;
            other) echo "$STUB_OTHER" >&2; exit 126 ;;
            *) echo "4242" ;;
        esac ;;
esac
exit 0
"""

# Root's read of the box's /proc/uptime, as $S/proc says: notconnected (the signature), ok, or
# refused (this user may not sudo).
SUDO_STUB = r"""
echo "sudo $*" >>"$STUB_LOG"
case "$(cat "$STUB_STATE/proc" 2>/dev/null)" in
    notconnected) echo "cat: ${*: -1}: Transport endpoint is not connected" >&2; exit 1 ;;
    ok) echo "1234.56 1234.56" ;;
    # sudo's own failure, whose words name a transport too: not the box's /proc.
    sudoerr) echo "sudo: unable to send audit message: Transport endpoint is not connected" >&2; exit 1 ;;
    *) echo "sudo: a password is required" >&2; exit 1 ;;
esac
"""

# tmux: every call logged; `display-message` answers what $S/pane says (`<pane>:<its pid>`), or as
# a server with no such pane (`gone`), or one that does not answer (`noanswer`).
TMUX_STUB = r"""
{ printf "tmux"; printf " [%s]" "$@"; echo; } >>"$STUB_LOG"
[[ " $* " == *" display-message "* ]] || exit 0
case "$(cat "$STUB_STATE/pane" 2>/dev/null)" in
    gone) echo "can't find pane: %7" >&2; exit 1 ;;
    noanswer) echo "error connecting to /tmp/tmux.sock (Connection refused)" >&2; exit 1 ;;
    *) cat "$STUB_STATE/pane" ;;
esac
"""

# omp-session-live's two reads, as the fixture's $S/live and $S/leases say, with their exit codes;
# asked by id, the process read answers $S/live-id instead when there is one.
LIVE_STAND_IN = r"""
census_live() {
    local f="$STUB_STATE/live"
    echo "live $*" >>"$STUB_LOG"
    [[ "$1" == */* || ! -e "$STUB_STATE/live-id" ]] || f="$STUB_STATE/live-id"
    cat "$f"
    return "$(cat "$f-rc" 2>/dev/null || cat "$STUB_STATE/live-rc")"
}
census_leases() { echo "leases $*" >>"$STUB_LOG"; cat "$STUB_STATE/leases"; return "$(cat "$STUB_STATE/leases-rc")"; }
"""


class Probe(unittest.TestCase):
    """scripts/agentbox-exec-probe: lost-exec is exactly the signature; anything else is not."""

    def classify(self, status: int, output: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(PROBE), "--classify", str(status)], input=output, capture_output=True, text=True,
                              check=False, timeout=30)

    def test_classify(self) -> None:
        for status, output, code, verdict in (
            (128, UNSAFE_PROCFS, 3, "lost-exec"),
            (1, "cat: /proc/uptime: Transport endpoint is not connected", 3, "lost-exec"),
            (0, "1234.56 1234.56", 0, "ok"),
            # The same words under another status, and status 128 with other words, are not it.
            (126, UNSAFE_PROCFS, 4, "exec-failed"),
            (128, "OCI runtime exec failed: exec failed: container is stopped: unknown", 4, "exec-failed"),
            (126, OTHER_FAILURE, 4, "exec-failed"),
            # Docker's own failure, whose words name a transport too, is not the box's /proc.
            (125, "Cannot connect to the Docker daemon at unix:///var/run/docker.sock: dial unix: Transport endpoint is not connected", 4, "exec-failed"),
            (1, "Error: Transport endpoint is not connected", 4, "exec-failed"),
        ):
            with self.subTest(status=status, output=output[:40]):
                got = self.classify(status, output)
                self.assertEqual((got.returncode, got.stdout.split("\t")[0]), (code, verdict), got.stdout + got.stderr)


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.home = self.root / "home"
        self.proc = self.root / "proc"
        self.run_base = self.root / "run"
        self.disks = self.root / "disks"
        self.state = self.root / "state"
        self.log = self.root / "log"
        self.logs = self.home / ".cache/omp/agentbox"
        for path in (self.home, self.proc, self.run_base, self.disks, self.state, self.logs, self.root / "boxes",
                     self.root / "xdg"):
            path.mkdir(parents=True, exist_ok=True)
        self.log.write_text("", encoding="utf-8")
        self.run_user = self.run_base / BOX / "run-user"
        self.run_user.mkdir(parents=True)
        self.stubs = self.root / "bin"
        write_stub(self.stubs, "docker", DOCKER_STUB)
        write_stub(self.stubs, "sudo", SUDO_STUB)
        write_stub(self.stubs, "tmux", TMUX_STUB)
        self.transcript = self.home / ".omp/agent/sessions/-work" / f"2026-12-24T01-49-31-000Z_{SID}.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text("{}\n", encoding="utf-8")
        self.sock = self.root / "tmux.sock"
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(self.sock))
        self.addCleanup(listener.close)
        self.procs: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self.end_everything)
        self.env = {
            **os.environ,
            "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"),
            "AGENTBOX_BOX": "",
            "AGENTBOX_RUNNER_PID": "",
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(self.root / "xdg"),
            "PATH": f"{self.stubs}:{os.environ['PATH']}",
            "DOTFILES_DIR": str(DOTFILES),
            "AGENTBOX_PROC": str(self.proc),
            "AGENTBOX_RUN_BASE": str(self.root / "operator-run"),
            "AGENTBOX_DISKS": str(self.root / "operator-disks"),
            "AGENTBOX_BOXES": str(self.root / "boxes"),
            "AGENTBOX_HOST": "testhost",
            "TMPDIR": str(self.root),
            "AGENTBOX_EXEC_PROBE_WAIT": "10",
            "STUB_LOG": str(self.log),
            "STUB_STATE": str(self.state),
            "STUB_UNSAFE": UNSAFE_PROCFS,
            "STUB_OTHER": OTHER_FAILURE,
            "BOX": BOX,
            "CID": CID,
        }
        self.env.pop("AGENTBOX_RECOVER_HOLDS", None)

    def end_everything(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()

    def real(self) -> subprocess.Popen[bytes]:
        p = subprocess.Popen(["sleep", "300"])
        self.procs.append(p)
        threading.Thread(target=p.wait, daemon=True).start()
        return p

    def fake(self, pid: int, ppid: int, argv: list[str], start: int, environ: dict[str, str] | None = None,
             session: int = 0, nspid: str | None = None, cgroup: bool = False) -> None:
        """What the fixture /proc says of PID: argv, parent, session, start time; for a launcher its
        environment and working directory; for a process of the box its NSpid and its cgroup."""
        d = self.proc / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        fields = ["S", str(ppid), "0", str(session)] + ["0"] * 15 + [str(start)] + ["0"] * 30
        (d / "stat").write_text(f"{pid} ({os.path.basename(argv[0])}) {' '.join(fields)}\n", encoding="utf-8")
        (d / "status").write_text(f"Name:\t{os.path.basename(argv[0])}\nNSpid:\t{nspid or pid}\n", encoding="utf-8")
        (d / "comm").write_text(os.path.basename(argv[0]) + "\n", encoding="utf-8")
        if cgroup:
            (d / "cgroup").write_text(f"0::/system.slice/docker-{CID}.scope\n", encoding="utf-8")
        if environ is not None:
            (d / "environ").write_bytes(b"".join(f"{k}={v}".encode() + b"\0" for k, v in environ.items()))
            os.symlink(self.root, d / "cwd")

    def box(self, store: str = "sql", proc: str = "notconnected", omp: bool = True,
            omp_argv: list[str] | None = None) -> dict[str, int]:
        """A running box as on sami-devbox after the Sysbox restart: the pane's shell, its launcher
        `bash <copy> new …`, the launcher's box_client and `docker run … --name BOX`; the box's init
        (host pid 4242, pid 1 in the box), its runner, its omp (pid 77 in the box), an omp in an
        inner container that also has pid 77, in its own namespace; its record and report. The
        reads stood in for answer as a box whose omp is the session's one holder."""
        upper, launcher, subshell, client = self.real(), self.real(), self.real(), self.real()
        argv = ["bash", "/tmp/agentbox-self-AbCdEf", "new", "--dir", "/work/a", "--", "omp", "the first prompt"]
        self.fake(upper.pid, 1, ["bash", "-i", "-c", "agentbox new …; exec bash -i"], 100, session=upper.pid)
        self.fake(launcher.pid, upper.pid, argv, 200, {
            "TMUX_PANE": "%7", "TMUX": f"{self.sock},4242,0", "AGENTBOX_SELF_COPY": "/tmp/agentbox-self-AbCdEf",
            "AGENTBOX_RUN_BASE": str(self.run_base), "AGENTBOX_DISKS": str(self.disks), "PATH": "/bin",
        }, session=upper.pid)
        self.fake(subshell.pid, launcher.pid, argv, 250, session=upper.pid)
        self.fake(client.pid, subshell.pid, ["docker", "run", "--init", "--name", BOX, "-it", "img", "bun", "x"], 300,
                  session=upper.pid)
        self.fake(4242, 1, ["/sbin/docker-init", "--", "/usr/local/bin/entrypoint.sh", "bun"], 500, nspid="4242\t1",
                  cgroup=True)
        self.fake(4300, 4242, ["bun", "/home/sami/.dotfiles/scripts/agentbox-run.ts", "omp", "the first prompt"], 510,
                  nspid="4300\t12", cgroup=True)
        if omp:
            self.fake(4400, 4300, omp_argv or ["omp", "the first prompt"], 520, nspid="4400\t77", cgroup=True)
        self.fake(4500, 4300, ["omp", "in an inner container"], 530, nspid="4500\t300\t77", cgroup=True)
        (self.disks / f"{BOX}.info").write_text(
            f"box={BOX}\nsession={SID}\nlauncher={launcher.pid}\nlauncher_start=200\n", encoding="utf-8")
        (self.run_user / "agentbox-session").write_text(
            f"version=1\npid=77\nsession={SID}\nfile={self.transcript}\n", encoding="utf-8")
        (self.state / "pane").write_text(f"%7:{upper.pid}\n", encoding="utf-8")
        (self.state / "store").write_text(store)
        (self.state / "proc").write_text(proc)
        (self.state / "exec").write_text("lost")
        (self.state / "live").write_text(f"4400\tthe session file of box {BOX} names {SID}, and it holds the transcript open for writing in its box\n")
        (self.state / "live-rc").write_text("0")
        (self.state / "leases").write_text(f"{SID}\t{BOX}\t77\t900\n" if store == "sql" else "")
        (self.state / "leases-rc").write_text("0")
        self.box_ids = {"upper": upper.pid, "launcher": launcher.pid, "subshell": subshell.pid, "client": client.pid}
        return self.box_ids

    def tearDown_box(self) -> None:
        """Clear the fixture /proc and the box's files, for another box() in the same test."""
        self.end_everything()
        self.procs.clear()
        shutil.rmtree(self.proc)
        self.proc.mkdir()
        for path in (self.disks / f"{BOX}.info", self.run_user / "agentbox-session", self.logs / f"restarting-{SID}",
                     self.state / "live-id"):
            path.unlink(missing_ok=True)

    def census(self, args: str = BOX, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", "-c", f'source "{AGENTBOX}"\n{LIVE_STAND_IN}\ncmd_exec_census {args}'],
                              capture_output=True, text=True, env={**self.env, **env}, check=False, timeout=120)

    def calls(self, prefix: str) -> list[str]:
        return [line for line in self.log.read_text(encoding="utf-8").splitlines() if line.startswith(prefix)]

    def assert_read_only(self, said: str) -> None:
        """No exec, no signal, no stop, start or restart, no respawn: reads only."""
        for verb in ("exec", "kill", "stop", "start", "restart", "rm", "attach", "run"):
            self.assertEqual(self.calls(f"docker {verb}"), [], said)
        self.assertEqual([c for c in self.calls("tmux") if "[display-message]" not in c], [], said)
        self.assertEqual({p.pid: p.poll() for p in self.procs}, {p.pid: None for p in self.procs}, said)


class Census(Fixture):
    def test_a_sql_box_that_lost_exec_is_reported_read_by_read(self) -> None:
        ids = self.box(store="sql")
        got = self.census()
        said = got.stdout + got.stderr
        self.assertEqual(got.returncode, 0, said)
        lines = [line.strip() for line in got.stdout.splitlines()]
        self.assertEqual(lines[0], f"box {BOX}")
        self.assertIn(f"container {CID}", lines)
        self.assertIn("exec lost-exec: its /proc/uptime, read by root on the host, fails", got.stdout)
        self.assertIn("runner pid 4300 (start 510)", lines)
        # The omp with pid 77 in the box itself, not the inner container's process with pid 77 in its own.
        self.assertIn("omp pid 4400 (pid 77 in the box, start 520)", lines)
        self.assertIn(f"session {SID}, store sql ({self.transcript}): the box's report, bound to omp pid 4400: it holds "
                      "the transcript open for writing in its box", lines)
        self.assertIn(f"pane %7: runs the shell of its launcher (pid {ids['launcher']}, start 200, box_client "
                      f"{ids['subshell']}, docker client {ids['client']}; pane shell pid {ids['upper']})", lines)
        for line in ("holds: none", "relaunch marker: none", "move markers: none",
                     f"process read: 4400\tthe session file of box {BOX} names {SID}, and it holds the transcript open for writing in its box",
                     f"lease read: {SID}\t{BOX}\t77\t900"):
            self.assertIn(line, lines, said)
        # The process read was made by the session's id and by its path, and the lease read on its own.
        self.assertEqual(self.calls("live"), [f"live {SID}", f"live {self.transcript}"], said)
        self.assertEqual(self.calls("leases"), [f"leases {self.transcript}"], said)
        self.assert_read_only(said)

    def test_exec_that_works_or_cannot_be_told(self) -> None:
        self.box()
        (self.state / "proc").write_text("ok")
        got = self.census()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertIn("exec: the host read of its /proc/uptime succeeded (docker exec not tried)", got.stdout)
        self.assertNotIn("docker exec works", got.stdout)
        (self.state / "proc").write_text("refused")
        got = self.census()
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        self.assertIn("exec unknown: root on the host could not read its /proc/uptime", got.stdout)
        self.assert_read_only(got.stdout + got.stderr)

    def test_the_lease_read_is_its_own_while_a_process_shows_the_session(self) -> None:
        """The box's omp shows the session; the lease read is still made, on its own, and every
        lease it finds is reported, also one of another omp, or one under the box's name with another
        pid; and a lease read that finds none says so."""
        self.box(store="sql")
        (self.state / "leases").write_text(f"{SID}\tsami-devbox\t31337\t800\n{SID}\t{BOX}\t999\t700\n")
        got = self.census()
        said = got.stdout + got.stderr
        self.assertEqual(got.returncode, 0, said)
        self.assertIn(f"lease read: {SID}\tsami-devbox\t31337\t800; {SID}\t{BOX}\t999\t700", said)
        (self.state / "leases").write_text("")
        got = self.census()
        self.assertIn("lease read: none", got.stdout)

    def test_every_omp_the_process_read_names_is_reported(self) -> None:
        self.box()
        (self.state / "live").write_text(f"4400\tthe session file of box {BOX} names {SID}, and it holds the transcript open for writing in its box\n9999\tits command line names {SID}\n")
        got = self.census()
        self.assertIn(f"9999\tits command line names {SID}", got.stdout, got.stdout + got.stderr)

    def unknown_read(self, name: str, out: str, rc: str = "3") -> subprocess.CompletedProcess[str]:
        self.box()
        (self.state / name).write_text(out + "\n")
        (self.state / f"{name}-rc").write_text(rc)
        return self.census()

    def test_a_lease_read_that_cannot_be_made_is_unknown(self) -> None:
        got = self.unknown_read("leases", "omp-session-live: cannot read the SQL session leases: psql did not answer")
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        self.assertIn("lease read: unknown (exit 3)", got.stdout)

    def test_a_process_read_that_cannot_be_made_is_unknown(self) -> None:
        """The read by id cannot be made, while the read by path binds the report: still unknown."""
        got = self.unknown_read("live-id", "omp-session-live: cannot ask Docker about box")
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        self.assertIn(f"process read: unknown ({SID}: exit 3: omp-session-live: cannot ask Docker about box", got.stdout)

    def test_a_sql_box_on_a_host_with_no_session_database_route_is_unknown(self) -> None:
        got = self.unknown_read("leases", "", rc="4")
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        self.assertIn("lease read: this host has no session-database route", got.stdout)

    def test_holds_relaunch_marker_and_either_move_marker_are_reported(self) -> None:
        self.box()
        holds = self.root / "holds"
        holds.mkdir()
        (holds / SID).write_text("MoveBox: twenty lanes mid-step\n")
        marker = self.logs / f"restarting-{SID}"
        marker.write_text(f"session={SID}\n")
        own = self.transcript.with_suffix("")
        own.mkdir()
        (own / "agentbox-moved").write_text(f"from=testhost\nto=sami-leanperf\nsession={SID}\n")
        index = self.home / ".omp/agentbox-moved"
        index.mkdir(parents=True)
        (index / SID).write_text(f"from=testhost\nto=sami-leanperf\nsession={SID}\n")
        got = self.census(f"--holds {holds} {BOX}")
        said = got.stdout + got.stderr
        self.assertEqual(got.returncode, 0, said)
        self.assertIn(f"holds: {holds}/{SID}: MoveBox: twenty lanes mid-step", said)
        self.assertRegex(said, rf"relaunch marker: {marker}, [0-9]s old")
        self.assertIn(f"move markers: {own}/agentbox-moved (from=testhost); {index}/{SID} (from=testhost)", said)
        old = time.time() - 3 * 3600
        os.utime(marker, (old, old))
        got = self.census(f"--holds {holds} {BOX}")
        self.assertRegex(got.stdout, rf"relaunch marker: {marker}, 108[0-9][0-9]s old")

    def test_a_pane_that_is_taken_gone_unanswered_or_has_no_launcher(self) -> None:
        self.box()
        (self.state / "pane").write_text("%7:4242\n")
        got = self.census()
        self.assertIn("pane %7: runs another shell than the one its launcher", got.stdout)
        (self.state / "pane").write_text("gone")
        got = self.census()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertIn("pane %7: gone from its tmux server", got.stdout)
        # A server that does not answer says nothing of the pane: unknown, not gone.
        (self.state / "pane").write_text("noanswer")
        got = self.census()
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        self.assertIn("pane %7: unknown: its tmux server", got.stdout)
        shutil.rmtree(next(d for d in self.proc.iterdir() if (d / "cmdline").read_bytes().startswith(b"docker\0run")))
        got = self.census()
        self.assertIn("pane: none: 0 launcher docker clients", got.stdout)

    def test_the_pane_is_asked_with_the_host_tmux_never_a_recorded_pid_executable(self) -> None:
        """The launcher's TMUX names its server's pid (4242 here). The pane is asked with the tmux
        client on PATH, never with whatever executable /proc/<that pid>/exe is."""
        self.box()
        sentinel = self.root / "RAN-THE-RECORDED-EXE"
        exe = write_stub(self.root / "evil", "tmux", f'touch "{sentinel}"\necho "%7:{self.box_ids["upper"]}"')
        os.symlink(exe, self.proc / "4242" / "exe")
        got = self.census()
        said = got.stdout + got.stderr
        self.assertFalse(sentinel.exists(), said)
        self.assertEqual(len([c for c in self.calls("tmux") if "[display-message]" in c]), 1, said)
        self.assertIn("pane %7: runs the shell of its launcher", got.stdout)

    def test_two_omps_of_one_session_at_different_files_both_show(self) -> None:
        """Asked by path, only the omp of that file shows; asked by id, the other omp of the same
        session, on another file, shows too, and is reported."""
        self.box()
        (self.state / "live-id").write_text(f"4400\tthe session file of box {BOX} names {SID}, and it holds the transcript open for writing in its box\n"
                                            f"5500\tit holds a transcript of {SID} open in its box\n")
        got = self.census()
        said = got.stdout + got.stderr
        self.assertIn(f"5500\tit holds a transcript of {SID} open in its box", said)

    def test_a_report_naming_a_process_that_is_no_omp_does_not_count(self) -> None:
        """A stale report whose in-box pid is now a `sleep` in the box's own namespace: that process
        is not the box's omp, whatever the report says."""
        self.box(omp_argv=["sleep", "inf"])
        got = self.census()
        said = got.stdout + got.stderr
        self.assertIn("not omp: pid 4400 is sleep", said)
        self.assertIn("omp: none with pid 77 in the box", said)
        self.assertIn(f"session {SID}, store sql ({self.transcript}): unknown: the box's report is not bound to omp pid none", said)
        self.assertEqual(got.returncode, 3, said)

    def test_the_report_is_the_omps_only_when_a_read_binds_it(self) -> None:
        """The box's report names the session, and the omp with the report's pid in the box is
        found; the session is reported as that omp's only when omp-session-live names the omp from
        the report with what binds it. A line for a fresh lease alone, or a report line with nothing
        that binds it (the form omp-session-live printed before binding), leaves it unknown."""
        for line in (f"4400\tit holds the SQL lease of {SID} (renewed 2 s ago)\n",
                     f"4400\tthe session file of box {BOX} names {SID}\n"):
            with self.subTest(line=line):
                self.tearDown_box()
                self.box()
                (self.state / "live").write_text(line)
                (self.state / "live-id").write_text(line)
                got = self.census()
                said = got.stdout + got.stderr
                self.assertEqual(got.returncode, 3, said)
                self.assertIn(f"session {SID}, store sql ({self.transcript}): unknown: the box's report is not bound to omp "
                              "pid 4400 by any read", said)

    def test_unreadable_is_unknown_never_absent(self) -> None:
        """A holds directory that cannot be listed (itself, or a directory on the way to it), a
        directory of relaunch markers that cannot be listed, a record or a session report that cannot
        be read, and an omp whose start time cannot be read, are each unknown (exit 3), never "none"."""
        for case in ("holds", "holds ancestor", "marker", "record", "report", "omp start"):
            with self.subTest(case=case):
                self.tearDown_box()
                self.box()
                holds = self.root / f"holds-{case.replace(' ', '-')}"
                holds.mkdir()
                undo = holds
                if case == "holds":
                    holds.chmod(0)
                elif case == "holds ancestor":
                    # The hold is there, behind a directory on the way that cannot be searched.
                    holds = holds / "inner"
                    holds.mkdir()
                    (holds / SID).write_text("a hold\n")
                    undo = holds.parent
                    undo.chmod(0)
                elif case == "marker":
                    # The directory the marker would be in cannot be listed (the move hold directory
                    # below it is there and can be, so this is the one read that is not made).
                    (self.logs / "move-to" / "hold").mkdir(parents=True)
                    undo = self.logs
                    undo.chmod(0o300)
                elif case == "record":
                    undo = self.disks / f"{BOX}.info"
                    undo.chmod(0)
                elif case == "report":
                    undo = self.run_user / "agentbox-session"
                    undo.chmod(0)
                else:
                    (self.proc / "4400" / "stat").write_text("4400 (omp) S 4300\n")
                try:
                    got = self.census(f"--holds {holds} {BOX}")
                finally:
                    undo.chmod(0o700)
                said = got.stdout + got.stderr
                self.assertEqual(got.returncode, 3, said)
                self.assertIn("unknown", said)

    def test_a_host_read_failing_with_other_words_is_no_lost_exec(self) -> None:
        """Only cat's own error for the box's /proc/uptime is the signature; sudo failing with the
        same words is not, and the exec state is unknown."""
        self.box(proc="sudoerr")
        got = self.census()
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        self.assertIn("exec unknown: root on the host could not read its /proc/uptime", got.stdout)
        self.assertNotIn("lost-exec", got.stdout)

    def test_a_box_that_ended_after_it_was_listed_does_not_run_and_one_docker_cannot_say_is_unknown(self) -> None:
        self.box()
        (self.state / "gone").write_text("")
        got = self.census()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertIn("container: gone (docker: Error: No such object", got.stdout)
        (self.state / "gone").unlink()
        (self.state / "inspect-fails").write_text("")
        got = self.census()
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        self.assertIn("container: unknown: docker inspect failed", got.stdout)

    def test_a_usage_error_is_exit_2_and_reads_nothing(self) -> None:
        for args in ("--bogus", "", f"--all {BOX}"):
            with self.subTest(args=args):
                self.log.write_text("")
                got = self.census(args)
                self.assertEqual(got.returncode, 2, got.stdout + got.stderr)
                self.assertEqual(self.log.read_text(), "", got.stdout + got.stderr)

    def test_the_command_line_leaves_an_inherited_self_copy_alone(self) -> None:
        """agentbox removes the private copy named by AGENTBOX_SELF_COPY when it starts; exec-census
        writes and removes nothing, so a file that variable names survives, also when the arguments
        are refused, and nothing is read before they are."""
        sentinel = self.root / "not-a-copy"
        for args in (["--bogus"], ["--all"]):
            with self.subTest(args=args):
                sentinel.write_text("someone's file\n")
                self.log.write_text("")
                got = subprocess.run([str(AGENTBOX), "exec-census", *args], capture_output=True, text=True,
                                     env={**self.env, "AGENTBOX_SELF_COPY": str(sentinel)}, check=False, timeout=120)
                self.assertTrue(sentinel.exists(), got.stdout + got.stderr)
                if args == ["--bogus"]:
                    self.assertEqual(got.returncode, 2, got.stdout + got.stderr)
                    self.assertEqual(self.log.read_text(), "", got.stdout + got.stderr)

    def test_a_process_that_ends_while_it_is_read_is_skipped_quietly(self) -> None:
        """A process of the container's cgroup that is gone by the time its command line is read
        (it ended) is skipped, and nothing is printed for it."""
        self.box()
        ended = self.proc / "4700"
        ended.mkdir()
        (ended / "cgroup").write_text(f"0::/system.slice/docker-{CID}.scope\n")
        got = subprocess.run(["bash", "-c", f'source "{AGENTBOX}"\n{LIVE_STAND_IN}\n'
                              f'census_cgroups; rm -r "{ended}"; cmd_exec_census {BOX}'],
                             capture_output=True, text=True, env=self.env, check=False, timeout=120)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(got.stderr, "")
        self.assertIn(f"session {SID}, store sql ({self.transcript}): the box's report, bound to omp pid 4400", got.stdout)

    def test_an_omp_that_does_not_run_is_reported(self) -> None:
        self.box(omp=False)
        got = self.census()
        self.assertIn("omp: none with pid 77 in the box", got.stdout, got.stdout + got.stderr)
        self.assertIn(f"session {SID}, store sql ({self.transcript}): unknown: the box's report is not bound to omp pid none", got.stdout)

    def test_holds_never_takes_an_option_or_nothing_as_its_directory(self) -> None:
        self.box()
        for args in (f"--holds --all", f"--holds '' {BOX}", f"{BOX} --holds"):
            with self.subTest(args=args):
                self.log.write_text("")
                got = self.census(args)
                self.assertEqual(got.returncode, 2, got.stdout + got.stderr)
                self.assertIn("--holds takes a directory", got.stderr)
                self.assertEqual(self.calls("docker"), [], got.stdout + got.stderr)
                self.assertEqual(self.calls("sudo"), [], got.stdout + got.stderr)

    def test_the_process_read_never_execs_and_the_lease_read_is_its_own(self) -> None:
        """The two reads the census makes: omp-session-live with OMP_SESSION_LIVE_NO_EXEC=1, which
        asks no box, and omp-session-live --leases, each on its own."""
        dot = self.root / "dot"
        write_stub(dot / "scripts", "omp-session-live", 'echo "no-exec=${OMP_SESSION_LIVE_NO_EXEC:-unset} args=$*"')
        (dot / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")
        got = subprocess.run(["bash", "-c", f'source "{AGENTBOX}"\ncensus_live /t.jsonl\ncensus_leases /t.jsonl'],
                             capture_output=True, text=True, env={**self.env, "DOTFILES_DIR": str(dot)}, check=False, timeout=60)
        self.assertEqual(got.stdout.splitlines(), ["no-exec=1 args=/t.jsonl", "no-exec=unset args=--leases /t.jsonl"],
                         got.stdout + got.stderr)

    def test_all_with_a_docker_that_does_not_answer_fails(self) -> None:
        (self.state / "ps-fails").write_text("")
        got = self.census("--all")
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        self.assertIn("docker ps failed", got.stderr)

    def test_the_command_line_census_writes_nothing_and_execs_nothing(self) -> None:
        """The real command line and the real omp-session-live: no private copy in TMPDIR (which no
        one may write), no scratch directory made, no file anywhere under the fixture but the
        stubs' own log, and no docker exec: also not by omp-session-live, which would ask the box
        when root cannot read its omp's descriptors (here, an omp that names its session)."""
        self.box(omp_argv=["omp", "--resume", SID])
        tmp = self.root / "empty-tmp"
        tmp.mkdir()
        tmp.chmod(0o500)
        self.addCleanup(tmp.chmod, 0o700)
        scratch = self.root / "scratch-not-there"

        def files() -> set[str]:
            return {str(p) for p in self.root.rglob("*") if p != self.log}

        before = files()
        got = subprocess.run([str(AGENTBOX), "exec-census", "--all"], capture_output=True, text=True,
                             env={**self.env, "TMPDIR": str(tmp), "AGENTBOX_SCRATCH": str(scratch),
                                  "OMP_SESSION_LIVE_PROC": str(self.proc), "AGENTBOX_RUN_BASE": str(self.run_base),
                                  "OMP_SESSION_SQL_DSN_FILE": str(self.root / "no-dsn")},
                             check=False, timeout=180)
        said = got.stdout + got.stderr
        self.assertIn(got.returncode, (0, 3), said)
        self.assertIn(f"box {BOX}", got.stdout, said)
        self.assertIn("lease read:", got.stdout, said)
        self.assertEqual(list(tmp.iterdir()), [], said)
        self.assertNotIn("could not copy itself", said)
        self.assertFalse(scratch.exists(), said)
        self.assertEqual(files() - before, set(), said)
        self.assert_read_only(said)


if __name__ == "__main__":
    unittest.main()
