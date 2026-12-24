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

import atexit
import functools
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, unquote, urlsplit

DOTFILES = Path(__file__).resolve().parents[2]
LIVE = DOTFILES / "scripts" / "omp-session-live"
SESSION = DOTFILES / "scripts" / "agent-session"
AGENTBOX = DOTFILES / "scripts" / "agentbox"
SID = "01a19336-7537-7291-98db-3b4c6de1d7de"
OTHER = "01a19336-0000-7000-8000-000000000002"
BOX = "2f03dfecf19dab0cf93409361f42c0496fa2dd8c685498693a3061bc10e8086d"
# The database's clock in a lease read (ms since the epoch), and the fixture's hostname.
NOW = 1_798_100_000_000
HOST = "testhost"


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class Server(NamedTuple):
    """A PostgreSQL server the lease read runs against, and a database there to connect to for
    CREATE and DROP DATABASE."""
    host: str
    port: int
    user: str
    password: str
    admin: str


@functools.cache
def postgres() -> Server:
    """A PostgreSQL server, so the server itself runs the lease read: its clock, its key filter,
    its end line and psql's stop on an error are the server's and psql's own, not a stub's. In CI
    the disposable one .github/workflows/scripts-tests.yml starts and names in OMP_TEST_DSN_FILE
    (never point that at a session database in use: each test makes a database of its own there
    and drops it). Without it, a private cluster on 127.0.0.1 where the server's binaries are
    installed (superuser `test`, trust login). Skipped with neither."""
    dsn_file = os.environ.get("OMP_TEST_DSN_FILE")
    if dsn_file:
        url = urlsplit(Path(dsn_file).read_text(encoding="utf-8").strip())
        return Server(url.hostname or "127.0.0.1", url.port or 5432, unquote(url.username or "postgres"),
                      unquote(url.password or ""), url.path.lstrip("/") or "postgres")
    initdb = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
    if not initdb:
        raise unittest.SkipTest("no PostgreSQL: neither OMP_TEST_DSN_FILE nor /usr/lib/postgresql/*/bin/initdb")
    bindir = initdb[-1].parent
    root = Path(tempfile.mkdtemp(prefix="omp-session-live-pg-"))
    _ = subprocess.run([str(bindir / "initdb"), "-D", str(root / "data"), "-A", "trust", "-U", "test",
                        "--no-sync", "-E", "UTF8"], check=True, capture_output=True, timeout=120)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    pg_ctl = str(bindir / "pg_ctl")
    _ = subprocess.run([pg_ctl, "-D", str(root / "data"), "-l", str(root / "log"), "-w", "-o",
                        f"-c listen_addresses=127.0.0.1 -p {port} -c unix_socket_directories='' -F", "start"],
                       check=True, capture_output=True, timeout=120)
    atexit.register(lambda: (subprocess.run([pg_ctl, "-D", str(root / "data"), "-m", "immediate", "stop"],
                                            capture_output=True, check=False),
                             shutil.rmtree(root, ignore_errors=True)))
    return Server("127.0.0.1", port, "test", "", "postgres")


def sql(server: Server, statement: str, database: str) -> None:
    env = {**os.environ, "PGHOST": server.host, "PGPORT": str(server.port), "PGUSER": server.user,
           "PGDATABASE": database}
    if server.password:
        env["PGPASSWORD"] = server.password
    # 180 s: on a heavily loaded host a run with 60 s here ended at 60 s with its DROP DATABASE never
    # reaching the server, and left the test's database behind.
    _ = subprocess.run(["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-c", statement], env=env, check=True,
                       capture_output=True, timeout=180)


# unittest constructs tests before it initializes their fixtures in setUp().
# pyright: reportUninitializedInstanceVariable=false
class OmpSessionLive(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="omp-session-live-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        # The fixture's session database: none until a test writes it (lease_db).
        self.dsn = self.root / "dsn"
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

    def ask(self, *args: str, path: Path | str | None = None, stdin: str | None = None,
            env: dict[str, str | None] | None = None, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        # The run base is the fixture's, never the host's own boxes' session files, and so is the
        # session database: never the one this session's own environment names. None unsets.
        full = {**os.environ, "OMP_SESSION_LIVE_PROC": str(self.proc), "AGENTBOX_RUN_BASE": str(self.root / "run"),
                "OMP_SESSION_SQL_DSN_FILE": str(self.dsn)}
        for key, value in (env or {}).items():
            if value is None:
                _ = full.pop(key, None)
            else:
                full[key] = value
        if path:
            full["PATH"] = f"{path}:{full['PATH']}"
        return subprocess.run([str(LIVE), *args], env=full, input=stdin, capture_output=True, text=True,
                              timeout=timeout, check=False)

    def live(self, target: str, path: Path | str | None = None) -> subprocess.CompletedProcess[str]:
        return self.ask(target, path=path)

    def boxed_census(self, stubs: Path) -> subprocess.CompletedProcess[str]:
        return self.ask("--list", "--stdin", path=stubs, stdin=f"{SID}\n{OTHER}\n", timeout=15)

    def hostname(self, name: str) -> None:
        """This machine's kernel hostname, as /proc/sys/kernel/hostname gives it."""
        (self.proc / "sys/kernel").mkdir(parents=True, exist_ok=True)
        _ = (self.proc / "sys/kernel/hostname").write_text(name + "\n", encoding="utf-8")

    def boot(self, btime_s: int = NOW // 1000 - 3600) -> int:
        """The host's boot time (btime in /proc/stat), so an omp's start (field 22 of its stat, 12345
        ticks in every fixture omp) reads as a time; returns that start in ms since the epoch."""
        _ = (self.proc / "stat").write_text(f"cpu  1 2 3 4\nbtime {btime_s}\nprocesses 1\n", encoding="utf-8")
        return btime_s * 1000 + 12345 * 1000 // os.sysconf("SC_CLK_TCK")

    def lease_db(self, rows: list[tuple[str, str, int, int] | tuple[str, str, int, int, int]], psql: str | None = None,
                 dsn: str = "postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable") -> Path:
        """The session database at the psql boundary: the DSN file, and a directory to put first on
        the PATH whose stub psql answers the lease read with ROWS, each (session id, host, pid,
        how many ms before the database's clock NOW its heartbeat was, and when its holder acquired it,
        in ms since the epoch: by default a minute before that heartbeat). Like the server it keeps
        the rows whose id starts with the `key` variable; the script judges each heartbeat. Each
        call's arguments go to PSQL, one line a call, its PG* environment to PSQL-ENV and its
        lease read to PSQL-IN; any other read (omp-session-adopt's own) gets no rows. PSQL
        replaces the stub's answer to a lease read; leases.tsv holds the rows as it reads them."""
        _ = self.dsn.write_text(dsn + "\n")
        # A lease is attributed to an omp only when it started before the lease was taken, so the
        # host's boot time must be there to read an omp's start.
        if not (self.proc / "stat").exists():
            _ = self.boot()
        pg = self.root / "pg"
        pg.mkdir(exist_ok=True)
        _ = (self.root / "leases.tsv").write_text(
            "".join(f"{r[0]}\t{r[1]}\t{r[2]}\t{NOW - r[3]}\t{r[4] if len(r) > 4 else NOW - r[3] - 60_000}\t{NOW}\n"
                    for r in rows))
        answer = psql or (
            'key=""\n'
            'while (( $# )); do [[ "$1" == -v && "${2:-}" == key=* ]] && key="${2#key=}"; shift; done\n'
            'while IFS=$\'\\t\' read -r sid host pid beat acq now; do\n'
            '    [[ "$sid" == "$key"* ]] && printf "L\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n" "$sid" "$host" "$pid" "$beat" "$acq" "$now"\n'
            f'done <"{self.root}/leases.tsv"\n'
            'echo E')
        # PSQL-CHAIN: the command line of psql, of its parent and of that one's parent, read while
        # it runs, as any user can read them.
        executable(pg / "psql", f'{{ printf "%q " "$@"; echo; }} >>"{self.root}/PSQL"\n'
                   + 'p=$$\nfor _ in 1 2 3; do tr "\\0" " " </proc/$p/cmdline; echo; p=$(awk \'/^PPid:/ {print $2}\' /proc/$p/status); done'
                   + f' >"{self.root}/PSQL-CHAIN"\n'
                   + f'env | LC_ALL=C sort | while IFS= read -r v; do [[ "$v" != PG* ]] || printf "%s\\n" "$v"; done >"{self.root}/PSQL-ENV"\n'
                   + 'q="$(cat)"\n[[ "$q" == *omp_session_leases* ]] || exit 0\n'
                   + f'printf "%s\\n" "$q" >"{self.root}/PSQL-IN"\n' + answer)
        return pg

    def test_no_exec_single_target_is_unknown_when_root_cannot_read_a_boxed_omp(self) -> None:
        """OMP_SESSION_LIVE_NO_EXEC=1 with one target (agentbox exec-census asks by id and by
        path): a boxed omp root cannot read is not known not to run the session, so the answer is
        unknown (exit 3), never "nothing runs it" (1) nor the argv fallback's "it runs" (0), and no
        box is asked. When root reads it, its descriptors decide."""
        def fresh(argv: list[str], root: bool) -> Path:
            for p in (self.proc / "100", self.root / "box-proc", self.root / "root-proc", self.root / "stubs"):
                shutil.rmtree(p, ignore_errors=True)
            (self.root / "DOCKER").unlink(missing_ok=True)
            self.omp(100, argv)
            return self.box(100, 12, root=root)

        # An omp whose command line names no session, asked by id or by path; and one whose command
        # line names the id, asked by path, which the id on a command line does not answer (it names
        # no file): each unknown. (Asked by id, a command line that names the id is the rule's own
        # evidence, and it runs: exit 0.)
        for argv, targets in ((["omp"], (SID, str(self.transcript))), (["omp", "--resume", SID], (str(self.transcript),))):
            with self.subTest(argv=argv):
                stubs = fresh(argv, root=False)
                for target in targets:
                    result = self.ask(target, path=stubs, env={"OMP_SESSION_LIVE_NO_EXEC": "1"})
                    self.assertEqual(result.returncode, 3, f"{target}: {result.stdout}{result.stderr}")
                    self.assertIn("docker exec is not used (OMP_SESSION_LIVE_NO_EXEC)", result.stderr)
                docker = self.root / "DOCKER"
                self.assertNotIn("exec", docker.read_text() if docker.exists() else "", "no box was asked")
        # Root reads the boxed omp: it holds the transcript for writing, so it runs the session.
        stubs = fresh(["omp"], root=True)
        for target in (SID, str(self.transcript)):
            result = self.ask(target, path=stubs, env={"OMP_SESSION_LIVE_NO_EXEC": "1"})
            self.assertEqual(result.returncode, 0, f"{target}: {result.stdout}{result.stderr}")
            self.assertIn("open in its box", result.stdout)

    def test_no_exec_reads_each_boxed_omp_alone_when_a_read_of_all_fails(self) -> None:
        """A read of every boxed omp at once fails whole when one of them exits while it runs (find
        cannot read a directory that went, here: a read of two fails); each is then read alone, so
        the answer is still made, and not unknown."""
        self.omp(100, ["omp"])
        stubs = self.box(100, 12, root=True)
        self.omp(101, ["omp"])
        d = self.proc / "101"
        (d / "cgroup").write_text((self.proc / "100" / "cgroup").read_text())
        (d / "status").write_text("Name:\tomp\nNSpid:\t101\t13\n")
        box13 = self.root / "box-proc" / "13"
        (box13 / "fd").mkdir(parents=True)
        (box13 / "fdinfo").mkdir()
        os.symlink(box13, self.root / "root-proc" / "101")
        executable(stubs / "find", 'n=0\nfor a in "$@"; do [[ "$a" == */fd ]] && n=$((n + 1)); done\n'
                   + '(( n > 1 )) && exit 1\nexec /usr/bin/find "$@"')
        result = self.ask(SID, path=stubs, env={"OMP_SESSION_LIVE_NO_EXEC": "1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, f"100\tit holds a transcript of {SID} open in its box\n")
        self.assertEqual(len((self.root / "SUDO").read_text().splitlines()), 4, "two reads of both, then one of each")

    def test_no_exec_retries_a_lone_read_that_fails_in_a_bad_moment(self) -> None:
        """A busy omp's descriptors change under find (seen on sami-devbox on 2026-12-24: two lone
        reads of one omp failed, and twelve in a row after succeeded): its lone read is tried up to
        three times. Here find fails three times (the read of all, its retry, the first lone read),
        then succeeds; and when every read fails the answer is unknown and names why."""
        self.omp(100, ["omp"])
        stubs = self.box(100, 12, root=True)
        count = self.root / "FIND-CALLS"
        executable(stubs / "find", '[[ "$*" == *root-proc* ]] || exec /usr/bin/find "$@"\n'
                   + f'n=$(( $(cat "{count}" 2>/dev/null || echo 0) + 1 )); echo "$n" >"{count}"\n'
                   + '(( n <= ${FIND_FAILS:-3} )) && exit 1\nexec /usr/bin/find "$@"')
        result = self.ask(SID, path=stubs, env={"OMP_SESSION_LIVE_NO_EXEC": "1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len((self.root / "SUDO").read_text().splitlines()), 4)
        count.unlink()
        result = self.ask(SID, path=stubs, env={"OMP_SESSION_LIVE_NO_EXEC": "1", "FIND_FAILS": "99"})
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("(sudo -n: the read failed (status 3))", result.stderr)

    def test_an_omp_whose_command_line_cannot_be_read_is_skipped_only_once_it_exited(self) -> None:
        """The reviewer's fixture: the box's omp (100) holds the transcript and root reads it; an
        opaque omp in a second box (101), whose descriptors root cannot read, makes the no-exec
        answer unknown. Making only 101's command line unreadable must keep it unknown, not drop
        101 and answer from 100 alone; and once 101 has exited (its /proc entry gone), it is
        skipped."""
        self.omp(100, ["omp"])
        stubs = self.box(100, 12, root=True)
        self.omp(101, ["omp"])
        d = self.proc / "101"
        (d / "cgroup").write_text(f"0::/user.slice/docker-{'d' * 64}.scope/init.scope\n", encoding="utf-8")
        (d / "status").write_text("Name:\tomp\nNSpid:\t101\t13\n", encoding="utf-8")
        env = {"OMP_SESSION_LIVE_NO_EXEC": "1"}
        result = self.ask(SID, path=stubs, env=env)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("(host PID 101)", result.stderr)
        (d / "cmdline").chmod(0)
        result = self.ask(SID, path=stubs, env=env)
        self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
        self.assertIn("cannot read the command line of omp PID 101, which still runs", result.stderr)
        # The same in default (exec-allowed) mode: no command line, no answer.
        result = self.ask(SID, path=stubs)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        # A live omp whose cgroup cannot be read could be a box's: no answer either.
        (d / "cmdline").chmod(0o600)
        (d / "cgroup").chmod(0)
        result = self.ask(SID, path=stubs, env=env)
        self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
        self.assertIn("its cgroup cannot be read", result.stderr)
        (d / "cgroup").chmod(0o600)
        # Once it has exited (its /proc entry gone), it is skipped.
        shutil.rmtree(d)
        result = self.ask(SID, path=stubs, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, f"100\tit holds a transcript of {SID} open in its box\n")

    def test_a_reread_replaces_what_an_earlier_read_recorded(self) -> None:
        """The reviewer's fixture: a first root read that ends whole but cannot judge one descriptor
        of omp 100 (a U row) also listed it holding a transcript (a W row); the retry reads it whole
        and finds no writer. Nothing from the first read is kept: no omp runs the session."""
        self.omp(100, ["omp"])
        stubs = self.box(100, 12, root=True)
        count = self.root / "SUDO-CALLS"
        executable(stubs / "sudo", f'n=$(( $(cat "{count}" 2>/dev/null || echo 0) + 1 )); echo "$n" >"{count}"\n'
                   + 'if (( n == 1 )); then printf "R\\t100\\nW\\t100\\t1:2\\nU\\t100\\nE\\n"; '
                   + 'else printf "R\\t100\\nE\\n"; fi')
        result = self.ask(SID, path=stubs, env={"OMP_SESSION_LIVE_NO_EXEC": "1"})
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertEqual(count.read_text().strip(), "2")

    def test_a_psql_row_never_passes_for_an_error(self) -> None:
        """psql's rows and its errors come back tagged by the stream each came on: a row that reads
        like an error (`!…`) after the end line is a row after the end, and the read fails closed;
        and a real error line is still set aside as one."""
        self.hostname(HOST)
        pg = self.lease_db([], psql="echo E\necho '!unexpected'")
        result = self.ask(SID, path=pg)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("psql printed a line after its end line: !unexpected", result.stderr)
        pg = self.lease_db([], psql="echo 'NOTICE:  a notice psql printed' >&2\necho E")
        result = self.ask(SID, path=pg)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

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
        # The census's lease read finds no lease, so the box it cannot read is the only refusal.
        executable(stubs / "psql", 'q="$(cat)"\n[[ "$q" != *omp_session_leases* ]] || echo E')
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
        # adopt's own read is recorded; the census's lease read finds no lease.
        executable(stubs / "psql", 'q="$(cat)"\n'
                   + 'if [[ "$q" == *omp_session_leases* ]]; then echo E; else printf "%s" "$q" >"$HOME/sql-read"; fi')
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
            result = self.ask("--list", "--stdin", stdin=f"{SID}\n{OTHER}\n", timeout=10)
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

    def resume(self, *args: str, env: dict[str, str] | None = None,
               path: Path | None = None) -> subprocess.CompletedProcess[str]:
        """agent-session launching a stub omp that prints LAUNCHED and its arguments; PATH puts
        PATH first, and ENV adds to its environment."""
        dotfiles = self.root / "dotfiles"
        agent = self.root / "bin" / "omp"
        if not dotfiles.exists():
            self.scratch_dotfiles()
            agent.parent.mkdir()
            executable(agent, 'echo LAUNCHED "$@"')
        full = {"PATH": f"{path}:{os.environ['PATH']}" if path else os.environ["PATH"], "HOME": str(self.root),
                "DOTFILES_DIR": str(dotfiles), "XDG_CONFIG_HOME": str(self.root / "config"),
                "OMP_SESSION_LIVE_PROC": str(self.proc), "AGENT_SESSION_LIVE_WAIT": "0", **(env or {})}
        return subprocess.run([str(SESSION), str(agent), *args], env=full, cwd=self.root,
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
        # A box that does not run is gone to Docker, which says so (a failure that says nothing could
        # be a Docker that did not answer: test_a_box_docker_cannot_say_about_is_no_answer).
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n'
                                     f'[[ "$1" == inspect ]] || exit 1\n'
                                     f'[[ -e "{running}" ]] || {{ echo "Error: No such object: {box_name}" >&2; exit 1; }}\n'
                                     f'case "$*" in *.State.Running*) echo true ;; *.Id*) echo {BOX} ;; esac')
        # Nothing binds the report to omp 900 (its command line names no session, neither root nor
        # its box can read its descriptors, and there is no lease): a pid in a box is reused, so the
        # answer is unknown, never "it runs" nor "nothing runs it".
        for target in (SID, SID[:13], str(self.transcript)):
            with self.subTest(target=target):
                result = self.live(target, stubs)
                self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
                self.assertIn(f"the session file of box {box_name} names {SID} and pid 42 in the box, but that report "
                              "is not bound to omp PID 900", result.stderr)
        # The session's live SQL lease names the box and pid 42, acquired after omp 900 started: bound.
        started = self.boot()
        pg = self.lease_db([(SID, box_name, 42, 1_000, started + 5_000)])
        shutil.copy(pg / "psql", stubs / "psql")
        for target in (SID, SID[:13], str(self.transcript)):
            with self.subTest(target=target, bound="lease"):
                result = self.live(target, stubs)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"900\tthe session file of box {box_name} names {SID}, and its SQL "
                                 f"lease names box {box_name} and pid 42, acquired at {started + 5_000}, after it started "
                                 f"at {started}\n")
        # The lease goes: the rest is about the report alone.
        (stubs / "psql").unlink()
        self.dsn.unlink()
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
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"901\tits command line names {SID}", result.stdout)
        # 900's report is bound to nothing, so 900 is not named; the session is live by 901.
        self.assertNotIn("900\t", result.stdout)
        self.assertIn("that report is not bound to omp PID 900", result.stderr)
        # 900's own command line names the session: that binds the report to it.
        (self.proc / "900/cmdline").write_bytes(f"omp\0--resume\0{SID}\0".encode())
        result = self.live(SID, stubs)
        self.assertIn(f"900\tthe session file of box {box_name} names {SID}, and its command line names {SID}", result.stdout)
        self.assertNotIn("900\tits command line", result.stdout)

    def test_a_boxed_session_whose_transcript_was_deleted_is_still_live(self) -> None:
        """The descriptor of a transcript deleted under its omp reads `<path> (deleted)`, so no
        reading by open transcript sees that omp (devbox-offbox-act's two scans match
        `-lname '*.jsonl'`). A boxed session is never called dead here by its box's session file,
        which names the session whatever became of the transcript: with nothing that binds the
        report to the omp the answer is unknown (exit 3), on which devbox-offbox-act's `live` says
        `unknown` and the watch restarts nothing; with its lease it is live."""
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
        self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
        started = self.boot()
        shutil.copy(self.lease_db([(SID, box_name, 42, 1_000, started + 1)]) / "psql", stubs / "psql")
        result = self.live(SID, stubs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith(f"900\tthe session file of box {box_name} names {SID}, and its SQL lease"))

    def test_a_report_is_bound_only_to_the_omp_that_wrote_it(self) -> None:
        """The reviewer's fixture: the old report and a fresh lease are left in place, and the
        report's in-box pid now belongs to an omp whose command line names another session, which
        holds no transcript of this one. The lease was acquired before that omp started, so it is an
        earlier process's: the report is not bound to it, and the answer is unknown, not "it runs".
        The same lease acquired after it started binds it; and its own command line, or a transcript
        root sees it hold, binds it whatever the lease says."""
        box_name = "agentbox-0123456789ab"
        self.omp(900, ["omp", "--resume", OTHER])
        stubs = self.box(900, 42, root=True)
        os.unlink(self.root / "box-proc/42/fd/32")
        run_user = self.root / "run" / box_name / "run-user"
        run_user.mkdir(parents=True)
        (run_user / "agentbox-session").write_text(
            f"version=1\npid=42\nsession={SID}\nfile={self.transcript}\n", encoding="utf-8")
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n[[ "$1" == inspect ]] || exit 1\n'
                                     f'case "$*" in *.State.Running*) echo true ;; *.Id*) echo {BOX} ;; esac')
        started = self.boot()
        # The lease was taken before omp 900 started: the session is live by its fresh lease, but
        # neither the report nor the lease is 900's, so 900 is not named.
        shutil.copy(self.lease_db([(SID, box_name, 42, 1_000, started - 1_000)]) / "psql", stubs / "psql")
        for target in (SID, str(self.transcript)):
            result = self.live(target, stubs)
            self.assertEqual(result.returncode, 0, f"{target}: {result.stdout}{result.stderr}")
            self.assertNotIn("900\t", result.stdout)
            self.assertIn(f"omp PID 900 has that pid now, and it started at {started}, after the lease was taken", result.stdout)
            self.assertIn(f"acquired at {started - 1_000}, before it started at {started}", result.stderr)
        # Taken after it started: the lease binds the report to it.
        shutil.copy(self.lease_db([(SID, box_name, 42, 1_000, started + 1_000)]) / "psql", stubs / "psql")
        for target in (SID, str(self.transcript)):
            result = self.live(target, stubs)
            self.assertEqual(result.returncode, 0, f"{target}: {result.stdout}{result.stderr}")
            self.assertIn(f"900\tthe session file of box {box_name} names {SID}, and its SQL lease names box", result.stdout)
        # Its transcript, held for writing and read by root, binds it with no lease at all.
        self.dsn.unlink()
        os.symlink(self.transcript, self.root / "box-proc/42/fd/32")
        result = self.live(str(self.transcript), stubs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"names {SID}, and it holds {self.transcript} open for writing in its box", result.stdout)

    def test_a_box_docker_cannot_say_about_is_no_answer(self) -> None:
        """A boxed omp its box's session file names is found through `docker inspect`. One that
        fails (a timeout) could hide that omp, so the answer is 3, never 1, which agentbox
        exec-census would take for "nothing runs it"; only Docker saying the box is gone is 1."""
        box_name = "agentbox-0123456789ab"
        self.omp(900, ["omp"])
        self.box(900, 42)
        shutil.rmtree(self.root / "box-proc")
        run_user = self.root / "run" / box_name / "run-user"
        run_user.mkdir(parents=True)
        (run_user / "agentbox-session").write_text(
            f"version=1\npid=42\nsession={SID}\nfile={self.transcript}\n", encoding="utf-8")
        stubs = self.root / "stubs"
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n'
                   + 'echo "error during connect: context deadline exceeded" >&2\nexit 1')
        result = self.live(SID, stubs)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn(f"cannot ask Docker about box {box_name}", result.stderr)
        executable(stubs / "docker", f'echo "Error: No such object: {box_name}" >&2\nexit 1')
        self.assertEqual(self.live(SID, stubs).returncode, 1)

    def test_leases_names_every_holder_even_while_a_process_shows_the_session(self) -> None:
        """The process answer reads no lease while it sees a process. agentbox exec-census asks
        --leases beside it: a lease another holder renews is a second run of the session all the
        same. A failed read is 3; a machine with no session-database route is 4, never 0."""
        self.hostname(HOST)
        self.omp(800, ["omp", "--resume", SID])
        pg = self.lease_db([(SID, "sami-leanperf", 4242, 1_000), (OTHER, HOST, 7, 1_000)])
        result = self.live(SID, pg)
        self.assertEqual((result.returncode, result.stdout), (0, f"800\tits command line names {SID}\n"), result.stderr)
        for target in (SID, str(self.transcript)):
            with self.subTest(target=target):
                result = self.ask("--leases", target, path=pg)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([line.split("\t")[:3] for line in result.stdout.splitlines()],
                                 [[SID, "sami-leanperf", "4242"]])
        failing = self.lease_db([], psql="exit 2")
        self.assertEqual(self.ask("--leases", SID, path=failing).returncode, 3)
        self.dsn.unlink()
        result = self.ask("--leases", SID, path=pg)
        self.assertEqual((result.returncode, result.stdout), (4, ""), result.stderr)

    def test_a_lease_read_makes_no_file(self) -> None:
        """The lease read writes nothing: under a TMPDIR no one may write it still reads the
        leases, and psql's errors still come back (agentbox exec-census reads under such a TMPDIR)."""
        self.hostname(HOST)
        tmp = self.root / "no-writes"
        tmp.mkdir()
        tmp.chmod(0o500)
        self.addCleanup(tmp.chmod, 0o700)
        pg = self.lease_db([(SID, "sami-leanperf", 4242, 1_000)])
        result = self.ask(SID, path=pg, env={"TMPDIR": str(tmp)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pid 4242 on sami-leanperf holds the SQL lease", result.stdout)
        failing = self.lease_db([], psql='echo "FATAL:  the database is starting up" >&2\nexit 2')
        result = self.ask(SID, path=failing, env={"TMPDIR": str(tmp)})
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("psql exited 2: FATAL:  the database is starting up", result.stderr)
        self.assertEqual(list(tmp.iterdir()), [])

    def test_no_exec_never_execs_into_a_box(self) -> None:
        """OMP_SESSION_LIVE_NO_EXEC=1 (agentbox exec-census): a box whose omp root cannot read is
        read no further, and no answer is made of it: exit 3, and no `docker exec` at all."""
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        result = self.ask("--list", "--stdin", path=stubs, stdin=f"{SID}\n", timeout=15,
                          env={"OMP_SESSION_LIVE_NO_EXEC": "1"})
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("docker exec is not used (OMP_SESSION_LIVE_NO_EXEC)", result.stderr)
        docker = self.root / "DOCKER"
        calls = docker.read_text().splitlines() if docker.exists() else []
        self.assertEqual([c for c in calls if c.startswith("exec ")], [])

    # -- SQL session leases --------------------------------------------------------------------

    def prompt_omp(self, pid: int = 800) -> None:
        """The measured shape: an omp on SQL storage started from a prompt. Its command line names
        no session, and it holds no transcript open, since SQL storage writes none."""
        self.omp(pid, ["omp", "You own the conflicting pull requests of Dispatch issue INFRA-3570."])

    def test_an_omp_started_from_a_prompt_is_live_by_its_sql_lease(self) -> None:
        """At 08:23Z on 2026-12-24, 16 such sessions on sami-devbox exited 1 for their own ids and
        were missing from --list: only omp's own lease wait stood between them and a second
        resume."""
        self.hostname(HOST)
        self.prompt_omp(800)
        # No database to read, as before leases counted: nothing shows it.
        self.assert_not_live(SID)
        self.assertEqual(self.ask("--list").stdout, "")
        pod = "agent-session-01a2a724-43fd-7b22-9c92-a5ae76e1f493"
        pg = self.lease_db([(SID, HOST, 800, 3_000), (OTHER, pod, 1, 9_000)])
        for target in (SID, SID[:13], str(self.transcript)):
            with self.subTest(target=target):
                result = self.live(target, pg)
                self.assertEqual((result.returncode, result.stdout),
                                 (0, f"800\tit holds the SQL lease of {SID} (renewed 3.0 s ago)\n"), result.stderr)
        result = self.ask("--list", path=pg)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), [SID, OTHER])
        result = self.ask("--list", "--stdin", path=pg, stdin=f"{SID}\n01a19336-0000-7000-8000-000000000009\n")
        self.assertEqual((result.returncode, result.stdout.splitlines()), (0, [SID]), result.stderr)
        # One read-only read of the database a run, the connection in the environment, never on
        # the command line, and psql stopping at its first error.
        calls = (self.root / "PSQL").read_text().splitlines()
        self.assertEqual(len(calls), 5)
        self.assertTrue((self.root / "PSQL-IN").read_text().startswith("BEGIN READ ONLY;\n"))
        self.assertIn("-v ON_ERROR_STOP=1", calls[0])
        self.assertIn(f"-v key={SID} ", calls[0])
        self.assertNotIn("postgres://", "".join(calls))
        self.assertEqual((self.root / "PSQL-ENV").read_text().splitlines(),
                         ["PGCONNECT_TIMEOUT=10", "PGDATABASE=omp_sessions", "PGHOST=127.0.0.1", "PGPORT=5432",
                          "PGSSLMODE=disable", "PGUSER=test"])

    def test_a_lease_counts_until_omp_would_take_it_over(self) -> None:
        """omp takes a lease over once its heartbeat is more than 30 s behind or ahead of the
        database's clock (`stale` in sql-session-storage.ts); until then its session is live."""
        self.hostname(HOST)
        self.prompt_omp(800)
        for age, live in ((31_000, False), (30_001, False), (30_000, True), (0, True),
                          (-30_000, True), (-30_001, False), (-31_000, False)):
            with self.subTest(age=age):
                pg = self.lease_db([(SID, HOST, 800, age)])
                result = self.live(SID, pg)
                self.assertEqual(result.returncode, 0 if live else 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout == "", not live, result.stdout)
                listed = self.ask("--list", path=pg)
                self.assertEqual((listed.returncode, SID in listed.stdout.splitlines()), (0, live), listed.stderr)

    def test_a_lease_read_that_fails_is_no_answer(self) -> None:
        """With a session database here, a session no process shows is not called dead on a read
        that failed, ran out of time, or could have been cut short, or on an answer of any other
        shape than lease rows and one end line: exit 3, naming why."""
        self.hostname(HOST)
        self.prompt_omp(800)
        refused = ('echo "psql: error: connection to server at \\"127.0.0.1\\", port 5432 failed: Connection refused"'
                   + ' >&2\nexit 2')
        row = f'L\\t{SID}\\t{HOST}\\t800\\t{NOW}\\t{NOW - 60_000}\\t{NOW}\\n'
        good = "postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable"
        unpassable = "its connection string cannot be passed outside psql's command line"
        cases: dict[str, tuple[str | None, str, str]] = {
            "refused": (refused, "psql exited 2: psql: error: connection to server at", good),
            "silent": ("exit 0", "psql printed no end line", good),
            "cut short": (f'printf "{row}"', "psql printed no end line", good),
            "unreadable row": (f'printf "L\\tnot-an-id\\t{HOST}\\t800\\t{NOW}\\t{NOW - 60_000}\\t{NOW}\\nE\\n"',
                               "psql printed a line this cannot read: L?not-an-id?", good),
            "a line of another kind": ('printf "X\\tsomething\\nE\\n"', "psql printed a line this cannot read: X?something", good),
            "an end line with more": ('printf "E\\textra\\n"', "psql printed a line this cannot read: E?extra", good),
            "a row after the end": (f'printf "E\\n{row}"', "psql printed a line after its end line: L?", good),
            "two end lines": ('printf "E\\nE\\n"', "psql printed a line after its end line: E", good),
            "slow": ("sleep 600", "psql did not answer within 10 s", good),
            "unreadable dsn": (None, "the file cannot be read", good),
            "not a url": (None, f"{unpassable}: it is not a postgres:// URL", "host=127.0.0.1 dbname=omp_sessions"),
            "a bracketed host": (None, f"{unpassable}: it is not a postgres:// URL", "postgres://test@[::1]:5432/omp_sessions"),
            "a parameter libpq has no variable for": (
                None, f"{unpassable}: its parameter keepalives has no libpq environment variable",
                f"{good}&keepalives=1"),
            "a malformed escape": (None, f"{unpassable}: it holds a malformed %-escape", "postgres://te%zzst@127.0.0.1/omp_sessions"),
        }
        for name, (answer, why, dsn) in cases.items():
            pg = self.lease_db([(SID, HOST, 800, 1_000)], psql=answer, dsn=dsn)
            if name == "slow":
                executable(pg / "timeout", 'if [[ "$2" == psql ]]; then exit 124; fi\nshift\nexec "$@"')
            if name == "unreadable dsn":
                self.dsn.chmod(0)
            for args, stdin in (((SID,), None), (("--list",), None), (("--list", "--stdin"), f"{SID}\n")):
                with self.subTest(case=name, args=args):
                    result = self.ask(*args, path=pg, stdin=stdin)
                    self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
                    self.assertIn(why, result.stderr)
                    self.assertIn(f"the database {self.dsn} names", result.stderr)
            self.dsn.chmod(0o600)
            (pg / "timeout").unlink(missing_ok=True)
        # A connection string psql cannot be given outside its command line never reaches it.
        self.assertNotIn("keepalives", (self.root / "PSQL").read_text())
        # What psql says on its error stream is no line of its answer: a notice there leaves a
        # good answer good.
        pg = self.lease_db([], psql=f'echo "psql:<stdin>:3: NOTICE:  something" >&2\nprintf "{row}E\\n"')
        result = self.live(SID, pg)
        self.assertEqual((result.returncode, result.stdout),
                         (0, f"800\tit holds the SQL lease of {SID} (renewed 0.0 s ago)\n"), result.stderr)
        # Where a process shows the session live, the lease cannot change the answer: a single id
        # is not even asked, and a census whose every candidate is proven stands; only one that
        # lists everything (no --stdin) cannot know it is whole.
        pg = self.lease_db([], psql=refused)
        asked = len((self.root / "PSQL").read_text().splitlines())
        # A writer of its transcript, since a census of candidates (--stdin) reads writers alone.
        self.omp(801, ["omp", "--resume", SID], holds=self.transcript)
        result = self.live(SID, pg)
        self.assertEqual((result.returncode, result.stdout), (0, f"801\tits command line names {SID}\n"), result.stderr)
        self.assertEqual(len((self.root / "PSQL").read_text().splitlines()), asked)
        result = self.ask("--list", "--stdin", path=pg, stdin=f"{SID}\n")
        self.assertEqual((result.returncode, result.stdout), (0, f"{SID}\n"), result.stderr)
        result = self.ask("--list", path=pg)
        self.assertEqual((result.returncode, result.stdout), (3, f"{SID}\n"), result.stderr)

    def test_a_census_whose_candidates_all_hold_leases_reads_no_box(self) -> None:
        """Since 06:56Z on 2026-12-24 no `docker exec` reaches a box on sami-devbox. A census whose
        every candidate holds a live lease has its answer before it reads a box, so a box that
        nobody can read does not refuse it."""
        self.hostname(HOST)
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        self.docker_exec_fails_as_into_sysbox(stubs)
        # With no lease to read, the box nobody can read refuses the census.
        self.assertEqual(self.boxed_census(stubs).returncode, 3)
        (self.root / "SUDO").unlink()
        (self.root / "DOCKER").unlink()
        pg = self.lease_db([(SID, HOST, 800, 1_000), (OTHER, "agentbox-0123456789ab", 12, 1_000)])
        result = self.ask("--list", "--stdin", path=f"{stubs}:{pg}", stdin=f"{SID}\n{OTHER}\n", timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), [SID, OTHER])
        self.assertFalse((self.root / "SUDO").exists(), "root read no box")
        self.assertFalse((self.root / "DOCKER").exists(), "no box was asked")

    def test_with_no_session_database_no_lease_is_read(self) -> None:
        self.hostname(HOST)
        self.prompt_omp(800)
        pg = self.lease_db([(SID, HOST, 800, 1_000)])
        for state in ("missing", "empty"):
            with self.subTest(dsn=state):
                if state == "missing":
                    self.dsn.unlink()
                else:
                    _ = self.dsn.write_text("")
                result = self.live(SID, pg)
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                result = self.ask("--list", path=pg)
                self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertFalse((self.root / "PSQL").exists())
        # Found where the launchers find it: $XDG_RUNTIME_DIR's, with no OMP_SESSION_SQL_DSN_FILE...
        runtime = self.root / "runtime"
        (runtime / "omp-session-sql").mkdir(parents=True)
        _ = (runtime / "omp-session-sql/dsn").write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        result = self.ask(SID, path=pg, env={"OMP_SESSION_SQL_DSN_FILE": None, "XDG_RUNTIME_DIR": str(runtime)})
        self.assertEqual((result.returncode, result.stdout),
                         (0, f"800\tit holds the SQL lease of {SID} (renewed 1.0 s ago)\n"), result.stderr)
        # ...and for a HOME that is not the user's own, with no runtime directory, none, as
        # agent-session finds none there.
        result = self.ask(SID, path=pg, env={"OMP_SESSION_SQL_DSN_FILE": None, "XDG_RUNTIME_DIR": None,
                                             "HOME": str(self.root)})
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        # In an agent box a DSN file in its runtime directory is no route (scripts/agent-session):
        # only the file the box's environment names is read, as a box made with the route has.
        asked = len((self.root / "PSQL").read_text().splitlines())
        result = self.ask(SID, path=pg, env={"OMP_SESSION_SQL_DSN_FILE": None, "XDG_RUNTIME_DIR": str(runtime),
                                             "AGENTBOX_BOX": "agentbox-0123456789ab"})
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertEqual(len((self.root / "PSQL").read_text().splitlines()), asked)
        result = self.ask(SID, path=pg, env={"OMP_SESSION_SQL_DSN_FILE": str(runtime / "omp-session-sql/dsn"),
                                             "AGENTBOX_BOX": "agentbox-0123456789ab"})
        self.assertEqual((result.returncode, result.stdout),
                         (0, f"800\tit holds the SQL lease of {SID} (renewed 1.0 s ago)\n"), result.stderr)

    def test_a_dsn_under_a_directory_this_user_may_not_search_is_no_answer(self) -> None:
        """A DSN file this user cannot look for is not a DSN file that is not there: whether SQL
        storage is in use cannot be told, so a session no process shows is not called dead."""
        self.hostname(HOST)
        self.prompt_omp(800)
        pg = self.lease_db([(SID, HOST, 800, 1_000)])
        locked = self.root / "locked"
        (locked / "omp-session-sql").mkdir(parents=True)
        dsn = locked / "omp-session-sql/dsn"
        _ = shutil.copyfile(self.dsn, dsn)
        locked.chmod(0o600)  # listable, not searchable
        self.addCleanup(locked.chmod, 0o700)
        env: dict[str, str | None] = {"OMP_SESSION_SQL_DSN_FILE": str(dsn)}
        for args, stdin in (((SID,), None), (("--list",), None), (("--list", "--stdin"), f"{SID}\n")):
            with self.subTest(args=args):
                result = self.ask(*args, path=pg, stdin=stdin, env=env)
                self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
                self.assertIn(f"whether it exists cannot be told, since this user may not search {locked}", result.stderr)
        self.assertFalse((self.root / "PSQL").exists())
        # A symbolic link this user cannot follow is no answer either: to that file, through a
        # linked directory into that directory, or to nothing at all.
        (self.root / "links").mkdir()
        (self.root / "links/dsn").symlink_to(dsn)
        (self.root / "links/dir").symlink_to(locked / "omp-session-sql")
        (self.root / "links/dangling").symlink_to(self.root / "nothing")
        unfollowable = {self.root / "links/dsn": self.root / "links/dsn",
                        self.root / "links/dir/dsn": self.root / "links/dir",
                        self.root / "links/dangling": self.root / "links/dangling"}
        for path, link in unfollowable.items():
            with self.subTest(path=path):
                result = self.ask(SID, path=pg, env={"OMP_SESSION_SQL_DSN_FILE": str(path)})
                self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
                self.assertIn(f"whether it exists cannot be told, since {link} is a symbolic link this user"
                              " cannot follow", result.stderr)
        self.assertFalse((self.root / "PSQL").exists())
        # Searchable, the same file is read, by its path or a link; and a file that is not there,
        # under a directory that may be searched, is none.
        locked.chmod(0o700)
        for path in (dsn, self.root / "links/dsn", self.root / "links/dir/dsn"):
            with self.subTest(readable=path):
                result = self.ask(SID, path=pg, env={"OMP_SESSION_SQL_DSN_FILE": str(path)})
                self.assertEqual((result.returncode, result.stdout),
                                 (0, f"800\tit holds the SQL lease of {SID} (renewed 1.0 s ago)\n"), result.stderr)
        result = self.ask(SID, path=pg, env={"OMP_SESSION_SQL_DSN_FILE": str(locked / "omp-session-sql/none")})
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)

    def test_a_password_goes_to_psql_in_its_environment_and_never_on_its_command_line(self) -> None:
        """Every user can read /proc/<pid>/cmdline, and only its owner /proc/<pid>/environ
        (scripts/AGENTS.md: a secret never goes in a command's arguments)."""
        self.hostname(HOST)
        self.prompt_omp(800)
        pg = self.lease_db([(SID, HOST, 800, 1_000)],
                           dsn="postgres://lease%40reader:s3cr%2Ft%25x@db.internal/omp_sessions"
                               "?sslmode=require&application_name=live%20check")
        # A libpq variable of the caller's own (here one naming another database) does not reach
        # psql: only the DSN file's connection does.
        result = self.ask(SID, path=pg, env={"PGSERVICE": "elsewhere", "PGDATABASE": "postgres"})
        self.assertEqual((result.returncode, result.stdout),
                         (0, f"800\tit holds the SQL lease of {SID} (renewed 1.0 s ago)\n"), result.stderr)
        calls = (self.root / "PSQL").read_text()
        for part in ("s3cr", "lease", "db.internal", "omp_sessions", "require"):
            self.assertNotIn(part, calls)
        self.assertEqual((self.root / "PSQL-ENV").read_text().splitlines(),
                         ["PGAPPNAME=live check", "PGCONNECT_TIMEOUT=10", "PGDATABASE=omp_sessions",
                          "PGHOST=db.internal", "PGPASSWORD=s3cr/t%x", "PGSSLMODE=require", "PGUSER=lease@reader"])
        # Nor on the command line of any process of the read, as it runs: psql, the timeout that
        # bounds it, and omp-session-live itself. No `env` stands between them to carry it.
        chain = (self.root / "PSQL-CHAIN").read_text().splitlines()
        self.assertEqual(len(chain), 3, chain)
        self.assertIn("/pg/psql -XqAt", chain[0])
        self.assertTrue(chain[1].startswith("timeout 10 psql -XqAt"), chain)
        self.assertIn(f"omp-session-live {SID}", chain[2])
        for line in chain:
            for part in ("s3cr", "PGPASSWORD", "PGUSER", "lease@reader", "lease%40reader", "db.internal", "omp_sessions"):
                self.assertNotIn(part, line)

    def test_the_server_runs_the_lease_read_itself(self) -> None:
        """Against a real PostgreSQL (CI's, or a private cluster): the clock that judges a heartbeat,
        the filter by session id, the end line and psql's stop at its first error are the server's
        and psql's own, not a stub's, and the connection comes from libpq's environment alone. The
        test makes a database of its own on that server and drops it."""
        server = postgres()
        database = f"omp_session_live_{uuid.uuid4().hex[:12]}"
        sql(server, f"CREATE DATABASE {database}", server.admin)
        self.addCleanup(sql, server, f"DROP DATABASE {database} WITH (FORCE)", server.admin)
        sql(server, "CREATE TABLE public.omp_session_leases (session_id text PRIMARY KEY, holder text NOT NULL,"
                    " host text NOT NULL, pid bigint NOT NULL, acquired_at bigint NOT NULL,"
                    " heartbeat_at bigint NOT NULL)", database)
        self.hostname(HOST)
        self.prompt_omp(800)
        # omp 800 started before its lease was taken (acquired_at, the server's clock, a second ago).
        _ = self.boot()
        third = "01a19336-0000-7000-8000-000000000003"
        fourth = "01a19336-9999-7000-8000-000000000004"
        now = "(extract(epoch FROM clock_timestamp()) * 1000)::bigint"
        # Far from the 30 s edges (the stub tests hold those), so a slow run reads the same.
        sql(server, "INSERT INTO public.omp_session_leases VALUES "
                    f"('{SID}', 'h1', '{HOST}', 800, {now} - 1000, {now} - 100), "
                    f"('{OTHER}', 'h2', '{HOST}', 801, 0, {now} - 3600000), "
                    f"('{third}', 'h3', '{HOST}', 802, 0, {now} + 3600000), "
                    f"('{fourth}', 'h4', 'agent-session-x', 1, 0, {now} - 200), "
                    f"('#omp-lease-sweep', 'h5', '{HOST}', 1, 0, {now})", database)
        password = f":{quote(server.password, safe='')}" if server.password else ""
        _ = self.dsn.write_text(f"postgres://{quote(server.user, safe='')}{password}@{server.host}:{server.port}"
                                f"/{database}?sslmode=disable\n")
        result = self.live(SID)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, rf"^800\tit holds the SQL lease of {SID} \(renewed \d+\.\d s ago\)\n$")
        for expired in (OTHER, third):  # an hour behind the server's clock, and an hour ahead of it
            with self.subTest(target=expired):
                result = self.live(expired)
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        result = self.ask("--list")
        self.assertEqual((result.returncode, sorted(result.stdout.splitlines())), (0, sorted([SID, fourth])),
                         result.stderr)
        # psql stops at its first error, and the census names it.
        sql(server, "ALTER TABLE public.omp_session_leases RENAME TO gone", database)
        result = self.live(SID)
        self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
        self.assertIn('relation "public.omp_session_leases" does not exist', result.stderr)

    def test_a_psql_that_does_not_answer_is_cut_off(self) -> None:
        self.hostname(HOST)
        self.prompt_omp(800)
        pg = self.lease_db([], psql="exec sleep 60")
        start = time.monotonic()
        result = self.ask(SID, path=pg, timeout=40)
        self.assertLess(time.monotonic() - start, 30)
        self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
        self.assertIn("psql did not answer within 10 s", result.stderr)

    def test_agent_session_resumes_only_on_an_answer_that_no_omp_runs_it(self) -> None:
        """Exit 1 alone says no omp runs a session; a lease read that failed (exit 3) is no answer,
        and a resume on it could start a session a second time."""
        self.hostname(HOST)
        self.prompt_omp(800)
        env = {"OMP_SESSION_SQL_DSN_FILE": str(self.dsn)}
        pg = self.lease_db([], psql='echo "psql: error: connection refused" >&2\nexit 2')
        self.assert_refused(self.resume("--resume", SID, env=env, path=pg),
                            f"could not check whether session {SID} is running on this machine (omp-session-live exited 3")
        pg = self.lease_db([(SID, HOST, 800, 1_000)])
        self.assert_refused(self.resume("--resume", SID, env=env, path=pg),
                            f"session {SID} is running already on this machine (800: it holds the SQL lease of {SID}")
        pg = self.lease_db([])
        resumed = self.resume("--resume", SID, env=env, path=pg)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn(f"LAUNCHED --resume {SID}", resumed.stdout)

    def test_both_resume_guards_ask_a_subagents_path_under_its_parents_lease(self) -> None:
        """A subagent's transcript sits in its parent's directory and is under its parent's lease
        (sessionLeaseRoot). `agentbox new` and omp-session-adopt each cut such a path to its own
        id before they asked, so a resume of it passed both while its parent's omp ran."""
        self.hostname(HOST)
        self.prompt_omp(800)
        child = self.transcript.with_suffix("") / f"2026-11-02T09-20-00-000Z_{OTHER}.jsonl"
        child.parent.mkdir()
        _ = child.write_text("{}\n", encoding="utf-8")
        pg = self.lease_db([(SID, HOST, 800, 1_000)])
        held = f"(800: it holds the SQL lease of {SID} (renewed 1.0 s ago))"
        lane = self.root / "lane"
        lane.mkdir()
        stubs = self.root / "stubs"
        stubs.mkdir()
        executable(stubs / "docker", f'echo "docker $*" >>"{self.root}/DOCKER"; exit 0')
        result = subprocess.run(
            ["bash", "-c", f'source "{AGENTBOX}"\ncmd_new --dir "{lane}" -- omp --resume "{child}"'],
            env={"HOME": str(self.root), "PATH": f"{stubs}:{pg}:/usr/bin:/bin", "DOTFILES_DIR": str(DOTFILES),
                 "AGENTBOX_BOXES": str(self.root / "boxes"), "AGENTBOX_DISK": "0",
                 "OMP_SESSION_LIVE_PROC": str(self.proc), "AGENT_SESSION_LIVE_WAIT": "0",
                 "OMP_SESSION_SQL_DSN_FILE": str(self.dsn)},
            capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"session {child} is running already on this machine {held}", result.stderr)
        self.assertFalse((self.root / "DOCKER").exists())
        result = subprocess.run(
            ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "prepare",
             "--session-dir", str(self.transcript.parent), f"--include={child}", "--", str(self.root)],
            env={"PATH": f"{pg}:/usr/bin:/bin", "HOME": str(self.root), "OMP_SESSION_LIVE_PROC": str(self.proc),
                 "AGENTBOX_RUN_BASE": str(self.root / "run"), "OMP_SESSION_SQL_DSN_FILE": str(self.dsn),
                 "OMP_SESSION_IMPORT_SCOPE": "1"},
            cwd=self.root, capture_output=True, text=True, timeout=60, check=False)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"session {child} is running already {held}", result.stderr)

    def test_a_lease_names_its_holders_host_pid_only_where_that_is_exact(self) -> None:
        """A caller takes the first field for the omp's pid on this host (agentbox's move hangs it
        up). A box's lease carries its omp's pid in the box: the host pid of the one omp of that
        container with that pid there. Anything else reads `lease`."""
        self.hostname(HOST)
        box_name = "agentbox-0123456789ab"
        self.omp(100, ["omp"])
        stubs = self.box(100, 12)
        shutil.rmtree(self.root / "box-proc")  # Nothing the box holds open shows the session.
        running = self.root / "RUNNING"
        running.touch()
        executable(stubs / "docker", f'echo "$*" >>"{self.root}/DOCKER"\n'
                   + f'[[ -e "{running}" && "$*" == "inspect -f {{{{.Id}}}} {box_name}" ]] || exit 1\necho {BOX}')
        pg = self.lease_db([(SID, box_name, 12, 2_000)])
        path = f"{stubs}:{pg}"
        result = self.live(SID, path)
        self.assertEqual((result.returncode, result.stdout),
                         (0, f"100\tit holds the SQL lease of {SID} (renewed 2.0 s ago)\n"), result.stderr)
        # An omp of another box that has pid 12 in that box is not this box's.
        self.omp(103, ["omp"])
        _ = (self.proc / "103/cgroup").write_text(
            f"0::/user.slice/user-1000.slice/user-1000-agentbox.slice/docker-{'b' * 64}.scope/init.scope\n")
        _ = (self.proc / "103/status").write_text("Name:\tomp\nNSpid:\t103\t12\n")
        result = self.live(SID, path)
        self.assertEqual((result.returncode, result.stdout),
                         (0, f"100\tit holds the SQL lease of {SID} (renewed 2.0 s ago)\n"), result.stderr)
        unmatched = (f"lease\tpid 12 in box {box_name} holds the SQL lease of {SID} (renewed 2.0 s ago); it matches"
                     + " no single omp of a box of that name that runs here\n")
        # Two omps of that container have pid 12 there, one in a namespace nested in the box.
        self.omp(101, ["omp"])
        _ = (self.proc / "101/cgroup").write_text((self.proc / "100/cgroup").read_text())
        _ = (self.proc / "101/status").write_text("Name:\tomp\nNSpid:\t101\t50\t12\n")
        result = self.live(SID, path)
        self.assertEqual((result.returncode, result.stdout), (0, unmatched), result.stderr)
        shutil.rmtree(self.proc / "101")
        # The one omp of that box with pid 12 there is omp's helper, which holds no session: the
        # move would hang it up as the session's omp.
        _ = (self.proc / "100/cmdline").write_bytes(b"omp\0__omp_worker_daemon_broker\0")
        result = self.live(SID, path)
        self.assertEqual((result.returncode, result.stdout), (0, unmatched), result.stderr)
        _ = (self.proc / "100/cmdline").write_bytes(b"omp\0")
        # No box of that name runs here.
        running.unlink()
        result = self.live(SID, path)
        self.assertEqual((result.returncode, result.stdout), (0, unmatched), result.stderr)
        # A Legion pod's lease, whose pid is an omp's here too; this machine's, of a pid that runs no
        # process, another program, or only omp's helper.
        pod = "agent-session-01a2a724-43fd-7b22-9c92-a5ae76e1f493"
        self.omp(102, ["omp", "__omp_worker_daemon_broker"])
        self.omp(4243, ["bash", "-c", "sleep 1"], comm="bash")
        nobody = " and no omp session runs as that pid now\n"
        for host, pid, line in (
                (pod, 100, f"lease\tpid 100 on {pod} holds the SQL lease of {SID} (renewed 0.5 s ago)\n"),
                (HOST, 4242, f"lease\tpid 4242 on this machine holds the SQL lease of {SID} (renewed 0.5 s ago),{nobody}"),
                (HOST, 4243, f"lease\tpid 4243 on this machine holds the SQL lease of {SID} (renewed 0.5 s ago),{nobody}"),
                (HOST, 102, f"lease\tpid 102 on this machine holds the SQL lease of {SID} (renewed 0.5 s ago),{nobody}"),
                (HOST, 100, f"100\tit holds the SQL lease of {SID} (renewed 0.5 s ago)\n")):
            with self.subTest(host=host, pid=pid):
                pg = self.lease_db([(SID, host, pid, 500)])
                result = self.live(SID, path)
                self.assertEqual((result.returncode, result.stdout), (0, line), result.stderr)

    def test_a_subagents_transcript_is_asked_under_its_parents_lease(self) -> None:
        """omp keys a lease by the outermost `<stamp>_<id>` part of a transcript's path
        (sessionLeaseRoot), and a subagent's transcript sits in its parent's directory."""
        self.hostname(HOST)
        self.prompt_omp(800)
        child = (self.transcript.parent / f"2026-11-02T09-18-52-000Z_{OTHER}"
                 / f"2026-11-02T09-20-00-000Z_{SID}.jsonl")
        pg = self.lease_db([(OTHER, HOST, 800, 1_000)])
        result = self.live(str(child), pg)
        self.assertEqual((result.returncode, result.stdout),
                         (0, f"800\tit holds the SQL lease of {OTHER} (renewed 1.0 s ago)\n"), result.stderr)
        self.assertIn(f"key={OTHER}", (self.root / "PSQL").read_text())
        # The subagent's own id holds no lease of its own.
        self.assertEqual(self.live(SID, pg).returncode, 1)

    def test_wait_follows_the_lease_of_an_omp_that_is_ending(self) -> None:
        """An omp that exits releases its lease, and one killed keeps it until it lapses (30 s):
        --wait returns 1 at the first ask after the lease goes, and says live after SECONDS while
        it stays."""
        self.hostname(HOST)
        pg = self.lease_db([(SID, HOST, 800, 1_000)])
        # Its omp was killed, and its lease has not lapsed yet.
        start = time.monotonic()
        result = self.ask("--wait", "3", SID, path=pg)
        # SECONDS counts whole seconds, so a wait of 3 can end after a little more than 2.
        self.assertGreaterEqual(time.monotonic() - start, 2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith(f"lease\tpid 800 on this machine holds the SQL lease of {SID}"),
                        result.stdout)
        # Released after the first ask.
        asked = self.root / "ASKED"
        _ = self.lease_db([(SID, HOST, 800, 1_000)], psql=(
            f'if [[ -e "{asked}" ]]; then echo E; exit 0; fi\ntouch "{asked}"\n'
            + f'printf "L\\t%s\\t{HOST}\\t800\\t{NOW - 1_000}\\t{NOW - 61_000}\\t{NOW}\\nE\\n" "{SID}"'))
        start = time.monotonic()
        result = self.ask("--wait", "30", SID, path=pg)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertLess(time.monotonic() - start, 15)
        self.assertTrue(asked.exists())

    def test_a_move_takes_a_pid_only_from_a_line_that_has_one(self) -> None:
        """agentbox's move takes the session's omp from omp-session-live's first field, and reads
        that pid's environment and hangs it up; a lease it cannot tie to a process here has
        `lease` there."""
        dotfiles = self.root / "move-dotfiles"
        lines = self.root / "LIVE-LINES"
        (dotfiles / "scripts").mkdir(parents=True)
        (dotfiles / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")  # agentbox sources it.
        code = self.root / "LIVE-EXIT"
        executable(dotfiles / "scripts/omp-session-live", f'cat "{lines}"\nexit "$(<"{code}")"')

        def taken(text: str, status: int = 0) -> str:
            _ = lines.write_text(text)
            _ = code.write_text(str(status))
            # `|| true`, as the move calls it: agentbox runs under errexit and pipefail.
            result = subprocess.run(["bash", "-c", f'source "{AGENTBOX}"\nmove_live_pid {SID} || true\necho ran'],
                                    env={"HOME": str(self.root), "PATH": "/usr/bin:/bin", "DOTFILES_DIR": str(dotfiles),
                                         "AGENTBOX_BOXES": str(self.root / "boxes")},
                                    capture_output=True, text=True, timeout=60, check=False)
            # The function ran to its end: an empty answer is not a failed source.
            self.assertEqual((result.returncode, result.stdout[-4:]), (0, "ran\n"), result.stderr)
            return result.stdout.removesuffix("ran\n")

        pod = f"lease\tpid 1 on agent-session-x holds the SQL lease of {SID} (renewed 1.0 s ago)\n"
        self.assertEqual(taken(pod), "")
        self.assertEqual(taken(pod + f"4242\tits command line names {SID}\n"), "4242\n")
        self.assertEqual(taken(f"4242\tit holds the SQL lease of {SID} (renewed 1.0 s ago)\n"), "4242\n")
        self.assertEqual(taken("", 3), "")  # no answer: a lease read that failed


if __name__ == "__main__":
    unittest.main()
