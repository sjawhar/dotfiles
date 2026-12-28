#!/usr/bin/env python3
"""No resume path starts a session whose omp is live (scripts/omp-session-live).

On 2026-11-03 a second tmux server's restore resumed 51 live sessions a second time (00:30Z),
and a pane restarter resumed one whose omp was alive because a child of it had died (00:37Z).
scripts/agent-session (every omp launch) now asks omp-session-live and refuses, exit 3.

A transcript path names one file, not every file of that session, and a path on a command line
counts for a bare id when its file name ends `_<id>.jsonl` wherever that file sits: a session
started with a `--session-dir` of any name was otherwise invisible (2026-11-04, 20:00Z).

Technique: a fixture /proc (OMP_SESSION_LIVE_PROC) with comm, cmdline, cwd and fd links; for
agent-session, a scratch DOTFILES_DIR as test_agent_session_spend.py builds it.
"""

from __future__ import annotations

import atexit
import functools
import os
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
SID = "01a19336-7537-7291-98db-3b4c6de1d7de"
OTHER = "01a19336-0000-7000-8000-000000000002"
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

    def ask(self, *args: str, path: Path | str | None = None, stdin: str | None = None,
            env: dict[str, str | None] | None = None, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        # The session database is the fixture's, never the one this session's own environment
        # names. None unsets.
        full = {**os.environ, "OMP_SESSION_LIVE_PROC": str(self.proc), "OMP_SESSION_SQL_DSN_FILE": str(self.dsn)}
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

    def hostname(self, name: str) -> None:
        """This machine's kernel hostname, as /proc/sys/kernel/hostname gives it."""
        (self.proc / "sys/kernel").mkdir(parents=True, exist_ok=True)
        _ = (self.proc / "sys/kernel/hostname").write_text(name + "\n", encoding="utf-8")

    def lease_db(self, rows: list[tuple[str, str, int, int]], psql: str | None = None,
                 dsn: str = "postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable") -> Path:
        """The session database at the psql boundary: the DSN file, and a directory to put first on
        the PATH whose stub psql answers the lease read with ROWS, each (session id, host, pid,
        how many ms before the database's clock NOW its heartbeat was). Like the server it keeps
        the rows whose id starts with the `key` variable; the script judges each heartbeat. Each
        call's arguments go to PSQL, one line a call, its PG* environment to PSQL-ENV and its
        lease read to PSQL-IN; any other read (omp-session-adopt's own) gets no rows. PSQL
        replaces the stub's answer to a lease read; leases.tsv holds the rows as it reads them."""
        _ = self.dsn.write_text(dsn + "\n")
        pg = self.root / "pg"
        pg.mkdir(exist_ok=True)
        _ = (self.root / "leases.tsv").write_text(
            "".join(f"{sid}\t{host}\t{pid}\t{NOW - age}\t{NOW}\n" for sid, host, pid, age in rows))
        answer = psql or (
            'key=""\n'
            'while (( $# )); do [[ "$1" == -v && "${2:-}" == key=* ]] && key="${2#key=}"; shift; done\n'
            'while IFS=$\'\\t\' read -r sid host pid beat now; do\n'
            '    [[ "$sid" == "$key"* ]] && printf "L\\t%s\\t%s\\t%s\\t%s\\t%s\\n" "$sid" "$host" "$pid" "$beat" "$now"\n'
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

    def test_adopt_refusal_includes_census_stderr(self) -> None:
        """A census that cannot read the session database's leases is no answer, and
        omp-session-adopt says why it refused."""
        self.omp(100, ["omp"])
        pg = self.lease_db([], psql='echo "psql: error: connection refused" >&2\nexit 2')
        result = subprocess.run(
            ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "prepare",
             "--session-dir", str(self.transcript.parent), "--dry-run"],
            env={"PATH": f"{pg}:/usr/bin:/bin", "HOME": str(self.root),
                 "OMP_SESSION_LIVE_PROC": str(self.proc), "OMP_SESSION_SQL_DSN_FILE": str(self.dsn)},
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot enumerate live sessions", result.stderr)
        self.assertIn("cannot read the SQL session leases", result.stderr)
        self.assertIn("connection refused", result.stderr)

    def test_list_names_all_live_ids_in_one_pass(self) -> None:
        self.omp(100, ["omp", "--continue", SID])
        self.omp(101, ["omp"], holds=self.other)
        self.omp(102, ["omp", "__omp_worker_daemon_broker", "01a19336-0000-7000-8000-000000000003"])
        self.omp(103, ["bash", "--resume", "01a19336-0000-7000-8000-000000000004"], comm="bash")
        result = self.live("--list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), [SID, OTHER])

    def test_adopt_counts_a_session_the_census_finds_live(self) -> None:
        self.omp(100, ["omp"], holds=self.transcript)
        result = self.live("--list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [SID])
        stubs = self.root / "stubs"
        stubs.mkdir()
        _ = self.dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        # adopt's own read is recorded; the census's lease read finds no lease.
        executable(stubs / "psql", 'q="$(cat)"\n'
                   + 'if [[ "$q" == *omp_session_leases* ]]; then echo E; else printf "%s" "$q" >"$HOME/sql-read"; fi')
        result = subprocess.run(
            ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "prepare",
             "--session-dir", str(self.transcript.parent), "--dry-run"],
            env={"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(self.root),
                 "OMP_SESSION_LIVE_PROC": str(self.proc), "OMP_SESSION_SQL_DSN_FILE": str(self.dsn)},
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
        .jsonl` was reported dead while it worked: 2 of the 103 ids that `ps` named on sami-devbox
        at 20:00Z, 01a1a682-6912 and -6922, and every resume path asks this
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

    def test_an_omp_resumed_by_id_whose_transcript_cannot_be_seen_may_run_any_file_of_it(self) -> None:
        """No transcript of it in sight: an omp just started has not opened one yet. Its command
        line is all there is."""
        self.omp(610, ["omp", "--resume", SID])
        self.assertIn(f"610\tits command line names {SID}", self.live(str(self.transcript)).stdout)
        self.assertIn(f"610\tits command line names {SID}", self.live(str(self.copy)).stdout)

    def test_resuming_a_live_session_is_refused_after_a_child_dies(self) -> None:
        """A child ending does not make the session's own live omp safe to resume."""
        self.omp(700, ["omp", "--resume", SID], holds=self.transcript)
        self.omp(701, ["bash", "-c", "sleep 1"], comm="bash")
        self.assert_refused(self.resume("--resume", SID), "(700: its command line names")
        shutil.rmtree(self.proc / "701")
        self.assert_refused(self.resume("--resume", SID, "."), "(700: its command line names")
        self.assert_refused(self.resume("--resume", str(self.transcript)), "is running already on this machine (700: ")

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
        row = f'L\\t{SID}\\t{HOST}\\t800\\t{NOW}\\t{NOW}\\n'
        good = "postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable"
        unpassable = "its connection string cannot be passed outside psql's command line"
        cases: dict[str, tuple[str | None, str, str]] = {
            "refused": (refused, "psql exited 2: psql: error: connection to server at", good),
            "silent": ("exit 0", "psql printed no end line", good),
            "cut short": (f'printf "{row}"', "psql printed no end line", good),
            "unreadable row": (f'printf "L\\tnot-an-id\\t{HOST}\\t800\\t{NOW}\\t{NOW}\\nE\\n"',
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
        third = "01a19336-0000-7000-8000-000000000003"
        fourth = "01a19336-9999-7000-8000-000000000004"
        now = "(extract(epoch FROM clock_timestamp()) * 1000)::bigint"
        # Far from the 30 s edges (the stub tests hold those), so a slow run reads the same.
        sql(server, "INSERT INTO public.omp_session_leases VALUES "
                    f"('{SID}', 'h1', '{HOST}', 800, 0, {now} - 100), "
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
        (sessionLeaseRoot). omp-session-adopt cut such a path to its own id before it asked, so a
        resume of it passed while its parent's omp ran. agent-session asks about the path itself."""
        self.hostname(HOST)
        self.prompt_omp(800)
        child = self.transcript.with_suffix("") / f"2026-11-02T09-20-00-000Z_{OTHER}.jsonl"
        child.parent.mkdir()
        _ = child.write_text("{}\n", encoding="utf-8")
        pg = self.lease_db([(SID, HOST, 800, 1_000)])
        held = f"(800: it holds the SQL lease of {SID} (renewed 1.0 s ago))"
        self.assert_refused(self.resume("--resume", str(child), env={"OMP_SESSION_SQL_DSN_FILE": str(self.dsn)}, path=pg),
                            f"session {child} is running already on this machine {held}")
        result = subprocess.run(
            ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "prepare",
             "--session-dir", str(self.transcript.parent), f"--include={child}", "--", str(self.root)],
            env={"PATH": f"{pg}:/usr/bin:/bin", "HOME": str(self.root), "OMP_SESSION_LIVE_PROC": str(self.proc),
                 "OMP_SESSION_SQL_DSN_FILE": str(self.dsn), "OMP_SESSION_IMPORT_SCOPE": "1"},
            cwd=self.root, capture_output=True, text=True, timeout=60, check=False)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"session {child} is running already {held}", result.stderr)

    def test_a_lease_names_its_holders_host_pid_only_where_that_is_exact(self) -> None:
        """A caller takes the first field for the omp's pid on this host: that is a lease from this
        machine whose pid /proc shows is an omp session. Anything else reads `lease`."""
        self.hostname(HOST)
        self.omp(100, ["omp"])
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
                result = self.live(SID, pg)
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
            + f'printf "L\\t%s\\t{HOST}\\t800\\t{NOW - 1_000}\\t{NOW}\\nE\\n" "{SID}"'))
        start = time.monotonic()
        result = self.ask("--wait", "30", SID, path=pg)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertLess(time.monotonic() - start, 15)
        self.assertTrue(asked.exists())


if __name__ == "__main__":
    unittest.main()
