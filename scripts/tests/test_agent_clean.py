#!/usr/bin/env python3
"""devbox/agent-clean: the disk cleanup of a dev box, which keeps whatever it cannot prove free.

Each step removes only what no process holds and what holds no work, and every check fails closed: a
scan of the processes that cannot read a live process whole, a container scan that fails or does not
finish, a Docker query that fails or a pid file that cannot be read keeps what it was about and fails
the run; a git, jj or fetch call that fails keeps its folder as UNKNOWN.

The steps agent-clean.timer runs (session-tmp, scratch-mktemp, stale-tmp) read every process as root
and refuse to run otherwise, so their tests run the script through `sudo -n` (`env` passes the test's
settings through it), with the floors of the pass over /proc set to 1 for a small machine, and are
skipped where `sudo -n` does not work. Git there runs as this user, through runuser.

Technique: the real script, run with its roots pointed at a scratch tree and HOME there too. `docker`
is a stub driven by STUB_* variables that logs each call; its `exec` can run the script's in-container
scan for real against this machine's /proc, with a PATH the test chooses. A process that holds a path
is a real `sleep` or Python process; a process the scan cannot read, a zombie, a Go build or a Bazel
server is a directory of a scratch /proc (AGENT_CLEAN_PROC). Envoy is a local HTTP server.
"""

from __future__ import annotations

import contextlib
import http.server
import importlib.machinery
import io
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any, final, override
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "devbox" / "agent-clean"
IS_ROOT = os.getuid() == 0
ME = pwd.getpwuid(os.getuid()).pw_name
OLD = "2026-01-01T00:00:00.123456789Z"
NEW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

DOCKER_STUB = r"""#!/bin/bash
echo "$*" >>"$STUB_LOG"
fail() { [[ " ${STUB_DOCKER_FAIL:-} " == *" $1 "* ]] && { echo "stub docker: $1 failed" >&2; exit 1; }; return 0; }
case "$1 $2" in
    "ps -q") fail ps; printf '%s\n' ${STUB_DOCKER_PS:-} ;;
    "ps -aq") fail ps-a; printf '%s\n' ${STUB_DOCKER_PSA:-} ;;
    "inspect --format") fail mounts; echo "${STUB_DOCKER_MOUNTS:-[]}" ;;
    "exec -u")
        fail exec
        if [[ -n "${STUB_DOCKER_EXEC_REAL:-}" ]]; then exec env PATH="$STUB_DOCKER_EXEC_PATH" sh -c "$7"; fi
        printf '%b' "${STUB_DOCKER_EXEC_OUT:-AGENT-CLEAN-DONE\n}" ;;
    "image ls") fail image-ls; printf '%s\n' ${STUB_DOCKER_IMAGES:-} ;;
    "image inspect") fail image-inspect; echo "${STUB_DOCKER_IMAGES_JSON:-[]}" ;;
    "image rm") fail image-rm ;;
    "image prune" | "builder prune") ;;
    inspect*) fail containers; echo "${STUB_DOCKER_CONTAINERS_JSON:-[]}" ;;
esac
exit 0
"""


def sudo_works() -> bool:
    return shutil.which("sudo") is not None and subprocess.run(
        ["sudo", "-n", "true"], capture_output=True, check=False).returncode == 0


def userns_works() -> bool:
    """Can this user be root in a user namespace of its own (`unshare -r`)?"""
    return shutil.which("unshare") is not None and subprocess.run(
        ["unshare", "-r", "true"], capture_output=True, check=False).returncode == 0


SUDO = sudo_works()
NEEDS_SUDO = "needs `sudo -n` to run as root"


class Envoy:
    """A listener that records each POST and answers it with CODES[path], 200 by default."""

    def __init__(self, codes: dict[str, int] | None = None) -> None:
        self.codes: dict[str, int] = codes or {}
        self.posts: list[tuple[str, dict[str, str]]] = []
        envoy = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body: dict[str, str] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                envoy.posts.append((self.path, body))
                self.send_response(envoy.codes.get(self.path, 200))
                self.end_headers()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@final
class AgentClean(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    log: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        if SUDO:
            # A root run, or a test, may leave root-owned files; this runs before the cleanup above.
            self.addCleanup(subprocess.run, ["sudo", "-n", "rm", "-rf", "--", str(self.root)], check=False)
        self.home = self.root / "home"
        self.home.mkdir()
        stubs = self.root / "bin"
        stubs.mkdir()
        docker = stubs / "docker"
        _ = docker.write_text(DOCKER_STUB, encoding="utf-8")
        docker.chmod(0o755)
        self.log = self.root / "docker.log"
        self.env = {"PATH": f"{stubs}:{os.environ['PATH']}", "HOME": str(self.home), "USER": ME,
                    "STUB_LOG": str(self.log), "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C",
                    "AGENT_CLEAN_GO_ROOTS": "", "AGENT_CLEAN_BAZEL_ROOTS": "", "AGENT_CLEAN_BUCK_ROOTS": "",
                    "AGENT_CLEAN_WORKTREE_ROOTS": "", "AGENT_CLEAN_SESSION_ROOTS": "", "AGENT_CLEAN_SCRATCH_ROOTS": "",
                    "AGENT_CLEAN_STALE_ROOTS": "", "AGENT_CLEAN_DISKS": "",
                    # The run's lock in the test's tree, and a calm pressure file: no test waits on this box's memory.
                    "AGENT_CLEAN_LOCK": str(self.root / "run-lock" / "run.lock"),
                    "AGENT_CLEAN_PRESSURE_FILE": str(self.root / "pressure")}
        _ = (self.root / "pressure").write_text(CALM, encoding="utf-8")

    def clean(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """The script with ARGS: as this user, or as root through `sudo -n` when it removes (--apply
        needs root), skipping the test where sudo does not work."""
        if "--apply" in args and not IS_ROOT:
            return self.as_root(*args, **extra)
        return subprocess.run([sys.executable, str(SCRIPT), *args], env={**self.env, **extra}, capture_output=True,
                              text=True, timeout=300, check=False)

    def as_root(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """The script as root, with this user as the box user and floors a small machine passes."""
        if not SUDO:
            self.skipTest(NEEDS_SUDO)
        env = {**self.env, "AGENT_CLEAN_USER": ME, "AGENT_CLEAN_MIN_PROCESSES": "1", "AGENT_CLEAN_MIN_FDS": "1", **extra}
        return subprocess.run(["sudo", "-n", "env", *(f"{k}={v}" for k, v in env.items()), sys.executable, str(SCRIPT),
                               *args], capture_output=True, text=True, timeout=600, check=False)

    def root_file(self, path: Path) -> None:
        """A file root owns at PATH."""
        _ = subprocess.run(["sudo", "-n", "install", "-m", "644", "-o", "root", "-g", "root", "/dev/null", str(path)],
                           check=True)

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def started(self, args: list[str], ready: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
        """A process of ARGS, killed at the end of the test, once its /proc entry shows READY (a path
        its cwd, exe or an fd points at, or text in its environment)."""
        p = subprocess.Popen(args, cwd=cwd, env=env)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        pid = p.pid
        for _ in range(100):
            try:
                fd_dir = Path(f"/proc/{pid}/fd")
                links = [os.readlink(fd_dir / f) for f in os.listdir(fd_dir)]
                seen = [os.readlink(f"/proc/{pid}/cwd"), os.readlink(f"/proc/{pid}/exe"), *links]
                if ready in seen or ready.encode() in Path(f"/proc/{pid}/environ").read_bytes():
                    return
            except OSError:
                pass
            time.sleep(0.05)
        self.fail(f"the process never showed {ready}")

    def hold(self, path: Path, how: str) -> None:
        """A real process that holds PATH: as its working directory, or with a file in it open."""
        if how == "cwd":
            self.started(["sleep", "120"], str(path), cwd=path)
        else:
            self.started([sys.executable, "-c", "import sys, time; f = open(sys.argv[1]); time.sleep(120)", str(path)],
                         str(path))

    def fake_proc(self, pid: int, state: str = "S", comm: str = "x", cmdline: bytes = b"x\0",
                  fd: str = "dir") -> Path:
        """A process of this user, with one thread, in a scratch /proc that has an empty unix socket
        table. FD "protected" makes its fd directory one this user may not list, as the kernel makes it
        for a process this user may not inspect; "broken" makes it a file, a read that fails for any
        other reason."""
        proc = self.root / "proc"
        (proc / "net").mkdir(parents=True, exist_ok=True)
        _ = (proc / "net" / "unix").write_text("Num       RefCount Protocol Flags    Type St Inode Path\n", encoding="utf-8")
        d = proc / str(pid)
        d.mkdir(parents=True)
        if fd == "broken":
            _ = (d / "fd").write_text("", encoding="utf-8")
        else:
            (d / "fd").mkdir()
        _ = (d / "stat").write_text(f"{pid} ({comm}) {state} 1 1 1\n", encoding="utf-8")
        _ = (d / "comm").write_text(comm + "\n", encoding="utf-8")
        _ = (d / "cmdline").write_bytes(cmdline)
        _ = (d / "environ").write_bytes(b"")
        _ = (d / "maps").write_text("", encoding="utf-8")
        for name in ("cwd", "exe", "root"):
            (d / name).symlink_to("/")
        (d / "task" / str(pid)).mkdir(parents=True)
        (d / "task" / str(pid) / "cwd").symlink_to("/")
        if fd == "protected":
            (d / "fd").chmod(0)
            self.addCleanup((d / "fd").chmod, 0o755)
        return proc

    def aged(self) -> dict[str, str]:
        """An age short enough that what the test made is already old."""
        time.sleep(1.2)
        return {"AGENT_CLEAN_TEMP_AGE": "1"}

    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                               "-c", "init.defaultBranch=main", *args], cwd=cwd, env=self.env, capture_output=True,
                              text=True, check=True).stdout

    def pushed_clone(self, where: Path) -> Path:
        """A clone at WHERE whose one commit is on its remote."""
        origin = self.root / f"origin-{where.name}.git"
        _ = self.git("init", "-q", "--bare", str(origin), cwd=self.root)
        _ = self.git("clone", "-q", str(origin), str(where), cwd=self.root)
        _ = (where / "a.txt").write_text("a\n", encoding="utf-8")
        _ = self.git("add", "a.txt", cwd=where)
        _ = self.git("commit", "-qm", "a", cwd=where)
        _ = self.git("push", "-q", "origin", "HEAD:main", cwd=where)
        return where

    def unpushed(self, where: Path) -> Path:
        """A pushed clone at WHERE with one more commit, on no remote."""
        clone = self.pushed_clone(where)
        _ = self.git("commit", "-q", "--allow-empty", "-m", "local", cwd=clone)
        return clone

    def buck_outs(self, *names: str) -> dict[str, Path]:
        """A buck-out under SRC/NAME for each name, with a file in it; buck2's root is SRC."""
        src = self.root / "src"
        outs: dict[str, Path] = {}
        for name in names:
            out = src / name / "buck-out"
            (out / "v2").mkdir(parents=True)
            _ = (out / "v2" / "db").write_text("x", encoding="utf-8")
            outs[name] = out
        self.env["AGENT_CLEAN_BUCK_ROOTS"] = str(src)
        return outs

    def test_a_dry_run_removes_nothing(self) -> None:
        out = self.buck_outs("old")["old"]
        r = self.clean("buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"would remove {out}", r.stdout)
        self.assertTrue(out.exists())

    # --- the process scans fail closed ---------------------------------------------------------

    def test_a_live_process_of_this_user_that_cannot_be_read_keeps_everything(self) -> None:
        # Sol's review of b21d8881: failed scan streams were accepted as a finished scan.
        out = self.buck_outs("old")["old"]
        proc = self.fake_proc(4242, fd="broken")
        r = self.clean("buck2", AGENT_CLEAN_PROC=str(proc))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(out.exists(), r.stdout)
        self.assertIn("process 4242, this user's, could not be read whole", r.stdout)
        self.assertIn("the scan of what processes hold is not complete", r.stdout)

    @unittest.skipIf(IS_ROOT, "root reads every directory")
    def test_a_dry_run_names_a_process_the_kernel_keeps_from_this_user(self) -> None:
        # A process of this user with capabilities it lacks, or one that is not dumpable: the kernel
        # refuses its /proc entries to this user. A dry run names it and holds its arguments; only a
        # root run, which reads it whole, may remove anything.
        outs = self.buck_outs("named", "free")
        proc = self.fake_proc(4242, comm="capped", cmdline=f"capped\0--dir={outs['named']}\0".encode(), fd="protected")
        r = self.clean("buck2", AGENT_CLEAN_PROC=str(proc))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("the kernel does not let this user read what these processes of its own hold, "
                      "beyond their arguments: 4242 (capped)", r.stdout)
        self.assertIn(f"keep {outs['named']}: a process holds {outs['named']}", r.stdout)
        self.assertIn(f"would remove {outs['free']}", r.stdout)

    def test_a_process_that_exited_while_it_was_read_is_not_a_failure(self) -> None:
        out = self.buck_outs("old")["old"]
        proc = self.fake_proc(4242, state="Z", fd="broken")
        r = self.clean("buck2", AGENT_CLEAN_PROC=str(proc))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"would remove {out}", r.stdout)

    def test_a_kernel_thread_has_no_executable_and_that_is_no_failure(self) -> None:
        # Root sees kernel threads, whose exe link is absent (ENOENT) and whose environment cannot be
        # read (ESRCH, the runner's 118 of them at c12d1e81): one is skipped; another process's is a failure.
        _ = self.buck_outs("old")
        for flags, code in ((0x00200040, 0), (0x00000040, 1)):
            with self.subTest(flags=hex(flags)):
                proc = self.fake_proc(4242)
                (proc / "4242" / "exe").unlink()
                _ = (proc / "4242" / "stat").write_text(f"4242 (kworker/0:1) S 2 0 0 0 -1 {flags} 0 0\n", encoding="utf-8")
                r = self.clean("buck2", AGENT_CLEAN_PROC=str(proc))
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                shutil.rmtree(proc)

    @unittest.skipUnless(userns_works(), "needs `unshare -r` to be root without sudo")
    def test_as_root_a_live_process_it_cannot_read_keeps_everything(self) -> None:
        # Root reads every /proc entry, so there a permission error is a failed read, not the
        # kernel's boundary. Root of a user namespace of its own is refused the processes of other
        # users outside it, as real root never is.
        if all(os.stat(f"/proc/{p}").st_uid == os.getuid() for p in os.listdir("/proc") if p.isdigit()):
            self.skipTest("every process here is this user's")
        out = self.buck_outs("old")["old"]
        r = subprocess.run(["unshare", "-r", sys.executable, str(SCRIPT), "--apply", "buck2"],
                           env=self.env, capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(out.exists(), r.stdout)
        self.assertRegex(r.stdout, r"process \d+ could not be read whole: \[Errno 13\]")
        self.assertIn("the scan of what processes hold is not complete", r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_as_root_every_process_is_read_and_a_kernel_thread_is_no_failure(self) -> None:
        outs = self.buck_outs("free", "held")
        self.hold(outs["held"] / "v2" / "db", "file")
        r = self.as_root("--apply", "buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("cannot tell what holds what", r.stdout)
        self.assertFalse(outs["free"].exists(), r.stdout)
        self.assertIn(f"keep {outs['held']}: a process holds {outs['held']}/v2/db", r.stdout)

    def test_a_container_scan_that_fails_or_does_not_finish_keeps_everything(self) -> None:
        out = self.buck_outs("old")["old"]
        for case, extra, said in (
                ("docker ps fails", {"STUB_DOCKER_FAIL": "ps"}, "docker ps failed"),
                ("docker inspect fails", {"STUB_DOCKER_PS": "c1", "STUB_DOCKER_FAIL": "mounts"}, "docker inspect c1 failed"),
                ("docker exec fails", {"STUB_DOCKER_PS": "c1", "STUB_DOCKER_FAIL": "exec"}, "the scan inside c1 failed"),
                ("the scan does not finish", {"STUB_DOCKER_PS": "c1", "STUB_DOCKER_EXEC_OUT": "/x\\n"},
                 "the scan inside c1 is not complete: it did not finish"),
                ("a process there is unreadable", {"STUB_DOCKER_PS": "c1",
                                                   "STUB_DOCKER_EXEC_OUT": "AGENT-CLEAN-ERR process 7 could not be read\\nAGENT-CLEAN-DONE\\n"},
                 "process 7 could not be read")):
            with self.subTest(case=case):
                r = self.clean("buck2", **extra)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertTrue(out.exists(), r.stdout)
                self.assertIn(said, r.stdout)

    def test_the_container_scan_fails_on_a_missing_tool_and_on_a_process_it_cannot_read(self) -> None:
        # The real in-container scan, run here: without readlink it says so; as this user, every other
        # user's live process is one it cannot read.
        out = self.buck_outs("old")["old"]
        bare = self.root / "bare-bin"
        bare.mkdir()
        for tool in ("sh", "cat", "ls", "tr"):
            found = shutil.which(tool)
            assert found is not None
            (bare / tool).symlink_to(found)
        cases = [("no readlink", str(bare), "the container has no readlink")]
        if not IS_ROOT and any(os.stat(f"/proc/{p}").st_uid != os.getuid() for p in os.listdir("/proc") if p.isdigit()):
            cases.append(("another user's process", os.environ["PATH"], "could not be read"))
        for case, path, said in cases:
            with self.subTest(case=case):
                r = self.clean("buck2", STUB_DOCKER_PS="c1", STUB_DOCKER_EXEC_REAL="1",
                               STUB_DOCKER_EXEC_PATH=path)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertTrue(out.exists(), r.stdout)
                self.assertIn(said, r.stdout)

    def test_what_a_box_uses_or_has_bound_in_is_kept(self) -> None:
        names = ("used", "bound", "parent-bound", "run,1", "with space", "run-2026-12-16T10:00:00Z", "ssh-AbCdEf")
        outs = self.buck_outs(*names)
        src = outs["used"].parent.parent
        # A box process's working directory, open file and bound socket are whole paths: a comma, a
        # space or a colon in a name does not cut them.
        out = (f"C {outs['run,1']}\\nF {outs['with space']}/v2/db\\nC {outs['run-2026-12-16T10:00:00Z']}\\n"
               f"F {outs['used']}/v2/db\\nU {outs['ssh-AbCdEf']}/agent.1\\nT TMPDIR=/elsewhere\\nAGENT-CLEAN-DONE\\n")
        r = self.clean("--apply", "buck2", STUB_DOCKER_PS="c1",
                       STUB_DOCKER_MOUNTS=json.dumps([{"Source": str(outs["bound"])}, {"Source": str(src)}]),
                       STUB_DOCKER_EXEC_OUT=out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in names:
            if name != "parent-bound":
                self.assertTrue(outs[name].exists(), (name, r.stdout))
        # A box that has the whole root bound uses no entry of it by that alone.
        self.assertFalse(outs["parent-bound"].exists(), r.stdout)
        r = self.clean("--apply", "buck2", STUB_DOCKER_PS="c1", STUB_DOCKER_EXEC_OUT=f"{outs['used']}\\nAGENT-CLEAN-DONE\\n")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("the scan inside c1 is not complete: a line it cannot read", r.stdout)

    def test_a_live_unix_socket_keeps_its_directory(self) -> None:
        # A socket shows in a process's fds only as socket:[inode]; ssh-agent's ssh-XXXX/agent.N was removed.
        out = self.buck_outs("ssh-AbCdEf")["ssh-AbCdEf"]
        code = ("import socket, sys, time; s = socket.socket(socket.AF_UNIX); s.bind(sys.stdin.readline().strip());"
                " s.listen(); time.sleep(120)")
        p = subprocess.Popen([sys.executable, "-c", code], cwd="/", stdin=subprocess.PIPE, text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        assert p.stdin is not None
        _ = p.stdin.write(f"{out}/agent.1\n")
        p.stdin.flush()
        for _ in range(100):
            if (out / "agent.1").exists():
                break
            time.sleep(0.05)
        r = self.clean("buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {out}: a process holds {out}/agent.1", r.stdout)

    def test_a_thread_keeps_what_it_holds_after_its_main_thread_exits(self) -> None:
        out = self.buck_outs("held-by-thread")["held-by-thread"]
        code = ("import ctypes, os, sys, threading, time\n"
                "def work():\n    os.chdir(sys.argv[1]); f = open('v2/db'); time.sleep(120)\n"
                "threading.Thread(target=work).start(); time.sleep(0.5)\n"
                "ctypes.CDLL(None).pthread_exit(None)\n")
        p = subprocess.Popen([sys.executable, "-c", code, str(out)], cwd="/")
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        state = ""
        for _ in range(100):
            state = Path(f"/proc/{p.pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
            if state == "Z":
                break
            time.sleep(0.05)
        self.assertEqual(state, "Z", "the main thread did not exit")
        r = self.clean("buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {out}: a process holds {out}", r.stdout)

    @unittest.skipIf(IS_ROOT, "root reads every file")
    def test_a_process_whose_state_cannot_be_read_is_a_problem_not_a_traceback(self) -> None:
        out = self.buck_outs("old")["old"]
        proc = self.fake_proc(4242)
        (proc / "4242" / "stat").chmod(0)
        self.addCleanup((proc / "4242" / "stat").chmod, 0o644)
        r = self.clean("buck2", AGENT_CLEAN_PROC=str(proc))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("cannot read the state of process 4242", r.stdout)
        self.assertTrue(out.exists(), r.stdout)

    def test_a_path_in_arguments_or_environment_is_held_whole(self) -> None:
        # Sol's review of 2461c423: an argument naming `with space`, and an environment value naming
        # `active,session`, were cut at the space and the comma.
        outs = self.buck_outs("with space", "active,session", "free")
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", str(outs["with space"])], cwd="/",
                             env={**os.environ, "SESSION_DIRS": f"/elsewhere:{outs['active,session']}"})
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        for _ in range(100):
            if b"active,session" in Path(f"/proc/{p.pid}/environ").read_bytes():
                break
            time.sleep(0.05)
        r = self.clean("buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ("with space", "active,session"):
            self.assertIn(f"keep {outs[name]}: a process holds {outs[name]}", r.stdout)
        self.assertIn(f"would remove {outs['free']}", r.stdout)

    def test_a_box_path_counts_through_its_mount(self) -> None:
        # Sol's review of 2461c423: with the host's folder bound at /workspace, a box process in
        # /workspace/... did not keep the host's path.
        outs = self.buck_outs("used", "free")
        src = outs["used"].parent.parent
        r = self.clean("buck2", STUB_DOCKER_PS="c1",
                       STUB_DOCKER_MOUNTS=json.dumps([{"Source": str(src), "Destination": "/workspace"}]),
                       STUB_DOCKER_EXEC_OUT="C /workspace/used/buck-out\\nAGENT-CLEAN-DONE\\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {outs['used']}: a process holds {outs['used']}", r.stdout)
        self.assertIn(f"would remove {outs['free']}", r.stdout)

    def test_the_box_scan_is_incomplete_when_a_state_or_a_thread_cannot_be_read(self) -> None:
        # Sol's review of 2461c423: a box process whose stat could not be read was taken for gone. Sol's
        # re-review of 4b7b3815: a live thread whose working directory could not be read, or whose
        # state read as unreadable, was passed over, and no thread's root was read at all.
        out = self.buck_outs("old")["old"]
        cases = (("a process's state", "cat", "*/stat", r"the state of process \d+ could not be read"),
                 ("a thread's state", "cat", "*/task/*/stat", r"(the state of a thread of )?process \d+ could not be read"),
                 ("a thread's working directory", "readlink", "*/task/*/cwd", r"process \d+ could not be read"),
                 ("a thread's root", "readlink", "*/task/*/root", r"process \d+ could not be read"))
        for case, failing, pattern, said in cases:
            with self.subTest(case=case):
                tools = self.root / f"box-bin-{failing}-{len(pattern)}"
                tools.mkdir()
                for tool in ("sh", "cat", "ls", "readlink", "tr"):
                    found = shutil.which(tool)
                    assert found is not None
                    if tool != failing:
                        (tools / tool).symlink_to(found)
                    else:
                        _ = (tools / tool).write_text(f'#!/bin/sh\ncase "$1" in {pattern}) exit 1 ;; esac\nexec {found} "$@"\n',
                                                      encoding="utf-8")
                        (tools / tool).chmod(0o755)
                # As root, so every other read of the real /proc this scan runs against works.
                r = self.as_root("buck2", STUB_DOCKER_PS="c1", STUB_DOCKER_EXEC_REAL="1", STUB_DOCKER_EXEC_PATH=str(tools))
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertRegex(r.stdout, f"the scan inside c1 is not complete: AGENT-CLEAN-ERR {said}")
                self.assertTrue(out.exists(), r.stdout)

    def test_a_thread_with_a_root_of_its_own_keeps_it(self) -> None:
        # Sol's re-review of 4b7b3815: a thread that unshared its filesystem attributes and chrooted
        # held its root unseen, on the host and in a box.
        out = self.buck_outs("chroot-of-a-thread")["chroot-of-a-thread"]
        if not SUDO:
            self.skipTest(NEEDS_SUDO)
        # The path comes on stdin, so no argument or environment names it; the process ends when its
        # stdin closes.
        code = ("import ctypes, os, sys, threading\n"
                "path = sys.stdin.readline().strip()\n"
                "def work():\n"
                "    if ctypes.CDLL(None, use_errno=True).unshare(0x200) != 0:  # CLONE_FS\n"
                "        print('no unshare', flush=True); return\n"
                "    os.chroot(path); print('ok', flush=True); threading.Event().wait()\n"
                "threading.Thread(target=work, daemon=True).start()\n"
                "sys.stdin.read(); os._exit(0)\n")
        p = subprocess.Popen(["sudo", "-n", sys.executable, "-c", code], cwd="/", stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
        assert p.stdin is not None and p.stdout is not None
        self.addCleanup(p.wait)
        self.addCleanup(p.stdin.close)
        _ = p.stdin.write(f"{out}\n")
        p.stdin.flush()
        said = p.stdout.readline().strip()
        if said == "no unshare":
            self.skipTest("this machine refuses unshare(CLONE_FS)")
        self.assertEqual(said, "ok")
        r = self.as_root("buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {out}: a process holds {out}", r.stdout)
        # The scan a box runs, run here as root against this machine's /proc, names the thread's root.
        box = subprocess.run(["sudo", "-n", "sh", "-c", load_agent_clean().BOX_SCRIPT], capture_output=True, text=True,
                             timeout=300, check=False)
        self.assertIn(f"C {out}\n", box.stdout)

    def test_a_thread_with_an_fd_table_of_its_own_keeps_what_it_has_open(self) -> None:
        # Sol's review of 2461c423: a worker thread that unshared its fd table held a file unseen. Sol's
        # re-review of 4b7b3815: the path was in the process's arguments, which held it alone, so the
        # test did not need the worker's fds. It now comes on stdin.
        out = self.buck_outs("held-by-a-thread")["held-by-a-thread"]
        held = out / "v2" / "db"
        code = ("import ctypes, sys, threading, time\n"
                "path = sys.stdin.readline().strip()\n"
                "def work():\n"
                "    if ctypes.CDLL(None, use_errno=True).unshare(0x400) != 0:  # CLONE_FILES\n"
                "        print('no unshare', flush=True); return\n"
                "    f = open(path); print('ok', flush=True); time.sleep(120)\n"
                "threading.Thread(target=work).start(); time.sleep(120)\n")
        p = subprocess.Popen([sys.executable, "-c", code], cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        assert p.stdin is not None and p.stdout is not None
        _ = p.stdin.write(f"{held}\n")
        p.stdin.flush()
        said = p.stdout.readline().strip()
        if said == "no unshare":
            self.skipTest("this machine refuses unshare(CLONE_FILES)")
        self.assertEqual(said, "ok")
        self.assertNotIn(str(out), Path(f"/proc/{p.pid}/cmdline").read_text(encoding="utf-8", errors="replace"))
        self.assertNotIn(str(out), Path(f"/proc/{p.pid}/environ").read_text(encoding="utf-8", errors="replace"))
        r = self.clean("buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {out}: a process holds {held}", r.stdout)
        # The control: with each thread taken to share its process's fd table, so no worker's table is
        # read, nothing holds the file.
        m = load_agent_clean()

        def holds(shares: Any) -> bool:
            scan = m.Scan()
            with mock.patch.object(m, "shares_files", shares):
                m.scan_host(scan)
            scan.finish()
            return scan.user_of(str(held)) is not None

        self.assertTrue(holds(m.shares_files))
        self.assertFalse(holds(lambda pid, tid: True))

    def hold_lock_as_root(self) -> subprocess.Popen[str]:
        """A root process holding the run's lock, as a removing run would, until its stdin closes."""
        if not SUDO:
            self.skipTest(NEEDS_SUDO)
        code = ("import fcntl, os, sys; lock = sys.argv[1]; os.makedirs(os.path.dirname(lock), 0o755, exist_ok=True); "
                "fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644); fcntl.flock(fd, fcntl.LOCK_EX); "
                "print('held', flush=True); sys.stdin.read()")
        p = subprocess.Popen(["sudo", "-n", sys.executable, "-c", code, self.env["AGENT_CLEAN_LOCK"]],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert p.stdin is not None and p.stdout is not None
        self.addCleanup(p.wait)
        self.addCleanup(p.stdin.close)
        self.assertEqual(p.stdout.readline().strip(), "held")
        return p

    def test_a_second_removing_run_walks_nothing_while_one_holds_the_lock(self) -> None:
        # One removing run walks at a time: hand-run walks of these trees drove the box to full memory
        # pressure, so a second run must not add a walk of its own.
        out = self.buck_outs("old")["old"]
        holder = self.hold_lock_as_root()
        r = self.clean("--apply", "buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"another agent-clean run holds {self.env['AGENT_CLEAN_LOCK']}, so this one walks nothing", r.stdout)
        self.assertTrue(out.exists(), r.stdout)
        assert holder.stdin is not None
        holder.stdin.close()
        _ = holder.wait()
        r = self.clean("--apply", "buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(out.exists(), r.stdout)

    def test_a_dry_run_takes_no_lock(self) -> None:
        # Sol's check of 8d297b71: a user's dry run made /run/lock's lock file first, and then the
        # sticky-directory rule (fs.protected_regular) denied root's open of it. A dry run removes
        # nothing, so it takes no lock and makes no file.
        _ = self.buck_outs("old")
        r = self.clean("buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(Path(self.env["AGENT_CLEAN_LOCK"]).parent.exists())

    def test_the_lock_is_out_of_other_users_reach(self) -> None:
        # The lock's directory is root's, mode 0755: this user can make no file in it, so it cannot make
        # or hold the lock first. A directory of this user's in its place makes root's run refuse.
        out = self.buck_outs("old")["old"]
        lock = Path(self.env["AGENT_CLEAN_LOCK"])
        lock.parent.mkdir()
        r = self.clean("--apply", "buck2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"cannot take the run's lock {lock}", r.stderr)
        self.assertTrue(out.exists(), r.stdout)
        lock.parent.rmdir()
        r = self.clean("--apply", "buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        st = lock.parent.stat()
        self.assertEqual((st.st_uid, stat.S_IMODE(st.st_mode)), (0, 0o755))
        with self.assertRaises(PermissionError):
            _ = os.open(lock.parent / "mine.lock", os.O_RDWR | os.O_CREAT, 0o644)

    def test_apply_needs_root(self) -> None:
        if IS_ROOT:
            self.skipTest("this run is root")
        out = self.buck_outs("old")["old"]
        r = subprocess.run([sys.executable, str(SCRIPT), "--apply", "buck2"], env=self.env, capture_output=True,
                           text=True, timeout=300, check=False)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("run as root (sudo)", r.stderr)
        self.assertTrue(out.exists())

    # --- the steps that run as root ----------------------------------------------------------

    def test_the_root_steps_refuse_to_run_as_another_user(self) -> None:
        if IS_ROOT:
            self.skipTest("this run is root")
        stale = self.root / "stale"
        stale.mkdir()
        old = stale / "old"
        _ = old.write_text("x", encoding="utf-8")
        for step in ("session-tmp", "scratch-mktemp", "stale-tmp"):
            with self.subTest(step=step):
                r = self.clean(step, AGENT_CLEAN_STALE_ROOTS=str(stale), AGENT_CLEAN_TEMP_AGE="0")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"{step}: refused: it reads what every process holds, as root, and this run is not root",
                              r.stdout)
                self.assertTrue(old.exists())

    def session_root(self) -> Path:
        s = self.root / "session-tmp"
        s.mkdir()
        self.env["AGENT_CLEAN_SESSION_ROOTS"] = str(s)
        return s

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_session_tmp_keeps_work_and_removes_a_clean_pushed_checkout_unless_it_is_recent(self) -> None:
        # The owner proxy's controls of 2026-12-16.
        s = self.session_root()
        unpushed = self.unpushed(s / "unpushed" / "u")
        dirty = self.pushed_clone(s / "dirty" / "d")
        _ = (dirty / "a.txt").write_text("changed\n", encoding="utf-8")
        clean = self.pushed_clone(s / "clean" / "c")
        r = self.as_root("--apply", "session-tmp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, f"keep {s}/unpushed: {unpushed}: HEAD has commits no remote branch has after a fetch")
        self.assertRegex(r.stdout, f"keep {s}/dirty: {dirty}: it has uncommitted changes or untracked files")
        self.assertFalse(clean.parent.exists(), r.stdout)
        self.assertIn(f"removed {s}/clean", r.stdout)
        # Git ran as this user, the fetch too: nothing in a checkout's .git is root's.
        for repo in (unpushed, dirty):
            owners = {p.lstat().st_uid for p in (repo / ".git").rglob("*")}
            self.assertEqual(owners, {os.getuid()}, repo)
        # The same checkout, made again (its remote fresh too), is kept while the age check holds it.
        clean = self.pushed_clone(s / "clean" / "c2")
        r = self.as_root("--apply", "session-tmp")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(clean.exists(), r.stdout)
        self.assertIn(f"keep {s}/clean: {s}/clean changed in the last 48 h", r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_session_tmp_fetches_before_it_calls_a_checkout_unpushed(self) -> None:
        # Most of the 89 checkouts the owner proxy kept had remote-tracking branches behind the remote.
        s = self.session_root()
        work = self.unpushed(s / "stale" / "w")
        _ = self.git("push", "-q", "origin", "HEAD:main", cwd=work)
        _ = self.git("update-ref", "refs/remotes/origin/main", "HEAD~1", cwd=work)
        self.assertNotEqual(self.git("log", "--oneline", "--branches", "--not", "--remotes", cwd=work), "")
        r = self.as_root("--apply", "session-tmp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"fetched every remote of {work}", r.stdout)
        self.assertFalse(work.parent.exists(), r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_session_tmp_keeps_a_checkout_whose_fetch_fails(self) -> None:
        s = self.session_root()
        work = self.unpushed(s / "lost" / "w")
        _ = self.git("remote", "set-url", "origin", str(self.root / "gone.git"), cwd=work)
        r = self.as_root("--apply", "session-tmp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(work.exists(), r.stdout)
        self.assertIn(f"keep {s}/lost: `git fetch --all` failed in {work}", r.stdout)
        self.assertEqual({p.lstat().st_uid for p in (work / ".git").rglob("*")}, {os.getuid()})

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_session_tmp_removes_roots_leftovers_only_with_a_folder_that_passes_every_check(self) -> None:
        s = self.session_root()
        passing = s / "passing"
        passing.mkdir()
        _ = (passing / "f").write_text("x", encoding="utf-8")
        failing = self.unpushed(s / "failing" / "f")
        for folder in (passing, failing.parent):
            self.root_file(folder / "root-file")
        r = self.as_root("--apply", "session-tmp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(passing.exists(), r.stdout)
        self.assertTrue((failing.parent / "root-file").exists(), r.stdout)
        self.assertTrue(failing.exists(), r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_session_tmp_keeps_a_live_folder_and_what_holds_work(self) -> None:
        s = self.session_root()
        held, named, owned = s / "held", s / "named", s / "owned"
        for folder in (held, named, owned):
            folder.mkdir()
        _ = (owned / "OWNER").write_text("01a00000-0000-0000-0000-000000000000\n", encoding="utf-8")
        untracked = self.pushed_clone(s / "untracked")
        _ = (untracked / "new.txt").write_text("new\n", encoding="utf-8")
        stashed = self.pushed_clone(s / "stashed")
        _ = (stashed / "a.txt").write_text("changed\n", encoding="utf-8")
        _ = self.git("stash", "-q", cwd=stashed)
        branch = self.pushed_clone(s / "branch")
        _ = self.git("checkout", "-qb", "side", cwd=branch)
        _ = self.git("commit", "-q", "--allow-empty", "-m", "side", cwd=branch)
        _ = self.git("checkout", "-q", "main", cwd=branch)
        unborn = s / "unborn"
        unborn.mkdir()
        _ = self.git("init", "-q", cwd=unborn)
        bare = s / "bare"
        _ = self.git("init", "-q", "--bare", str(bare / "r.git"), cwd=self.root)
        foreign = s / "foreign"
        foreign.mkdir()
        _ = subprocess.run(["sudo", "-n", "install", "-m", "644", "-o", "nobody", "/dev/null", str(foreign / "f")], check=True)
        age = self.aged()
        self.hold(held, "cwd")
        self.started(["sleep", "120"], f"{named}/x", env={**os.environ, "SOME_DIR": f"{named}/x"})
        r = self.as_root("--apply", "session-tmp", **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for kept, why in ((held, f"a process holds {held}"),
                          (named, f"a process holds {named}/x"),
                          (owned, "it has an OWNER file"),
                          (untracked, "it has uncommitted changes or untracked files"),
                          (stashed, "it has a stash"),
                          (branch, "a local branch has commits no remote branch has"),
                          (unborn, "failed in"),
                          (bare, "is a bare git repository"),
                          (foreign, "is another user's")):
            self.assertTrue(kept.exists(), r.stdout)
            self.assertRegex(r.stdout, f"keep {kept}: .*{why}")

    @unittest.skipUnless(SUDO and shutil.which("jj") is not None, "needs `sudo -n` and jj")
    def test_session_tmp_keeps_a_jj_workspace_with_a_change_no_remote_has(self) -> None:
        s = self.session_root()
        work = s / "jj"
        work.mkdir()
        _ = subprocess.run(["jj", "git", "init", str(work)], env={**self.env, "JJ_USER": "t", "JJ_EMAIL": "t@example.com"},
                           capture_output=True, check=True)
        _ = (work / "a.txt").write_text("a\n", encoding="utf-8")
        r = self.as_root("--apply", "session-tmp", **self.aged())
        self.assertTrue(work.exists(), r.stdout)
        self.assertRegex(r.stdout, f"keep {work}: .*jj")

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_session_tmp_reads_the_live_set_again_every_n_folders(self) -> None:
        s = self.session_root()
        for name in "abcde":
            (s / name).mkdir()
        r = self.as_root("--apply", "session-tmp", AGENT_CLEAN_LIVE_EVERY="2", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("session-tmp: read "), 3, r.stdout)
        self.assertEqual(list(s.iterdir()), [])

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_scratch_mktemp_takes_only_old_mktemp_folders(self) -> None:
        scratch = self.root / "scratch"
        scratch.mkdir()
        self.env["AGENT_CLEAN_SCRATCH_ROOTS"] = str(scratch)
        made = scratch / "review18r3.wL54sS"
        named = scratch / "infra-6269-sweep"
        gocache = scratch / "gocache"
        for folder in (made, named, gocache):
            folder.mkdir()
            _ = (folder / "f").write_text("x", encoding="utf-8")
        unpushed = self.unpushed(scratch / "bet83-pass.zH9wJI")
        swap = scratch / "swapfile.Ab3dE9"
        _ = swap.write_text("not a directory\n", encoding="utf-8")
        r = self.as_root("--apply", "scratch-mktemp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(made.exists(), r.stdout)
        self.assertTrue(named.exists(), r.stdout)
        self.assertTrue(gocache.exists(), r.stdout)
        self.assertIn(f"keep {gocache}: never touched (the shared GOCACHE)", r.stdout)
        self.assertTrue(unpushed.exists(), r.stdout)
        self.assertRegex(r.stdout, f"keep {unpushed}: .*HEAD has commits no remote branch has after a fetch")
        self.assertTrue(swap.exists(), r.stdout)
        self.assertIn("2 directories named as mktemp names them; 1 named folders left alone", r.stdout)

    def stale_root(self) -> Path:
        stale = self.root / "stale"
        stale.mkdir()
        self.env["AGENT_CLEAN_STALE_ROOTS"] = str(stale)
        return stale

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_stale_tmp_removes_old_files_no_process_may_reach(self) -> None:
        t = self.stale_root()
        files = {name: t / name for name in (
            "loose", "cwd/sub/f", "open/sibling", "open/held", "open/sub/deeper", "tool/lib/data",
            "repo/untracked.txt", "owned/f", "plain/f")}
        for path in files.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text("x", encoding="utf-8")
        _ = (t / "owned" / "OWNER").write_text("x\n", encoding="utf-8")
        _ = self.git("init", "-q", cwd=t / "repo")
        tool = t / "tool" / "bin" / "sleep"
        tool.parent.mkdir(parents=True)
        sleep = shutil.which("sleep")
        assert sleep is not None
        _ = shutil.copy2(sleep, tool)
        self.root_file(t / "roots")
        age = self.aged()
        _ = (t / "recent").write_text("x", encoding="utf-8")
        self.hold(t / "cwd", "cwd")
        self.hold(files["open/held"], "file")
        self.started([str(tool), "120"], str(tool))
        r = self.as_root("--apply", "stale-tmp", **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for gone in ("loose", "open/sub/deeper", "plain/f"):
            self.assertFalse(files[gone].exists(), (gone, r.stdout))
        for kept in ("cwd/sub/f", "open/sibling", "open/held", "tool/lib/data", "repo/untracked.txt", "owned/f"):
            self.assertTrue(files[kept].exists(), (kept, r.stdout))
        self.assertTrue((t / "roots").exists(), r.stdout)
        self.assertTrue((t / "recent").exists(), r.stdout)
        self.assertTrue(tool.exists(), r.stdout)
        self.assertIn("stale-tmp: removed 3 files", r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_stale_tmp_deletes_in_counted_batches(self) -> None:
        t = self.stale_root()
        for i in range(5):
            _ = (t / f"f{i}").write_text("x" * 5000, encoding="utf-8")
        r = self.as_root("--apply", "stale-tmp", AGENT_CLEAN_FILE_BATCH="2", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("stale-tmp: batch 1: removed 2 files", r.stdout)
        self.assertIn("stale-tmp: batch 2: removed 2 files", r.stdout)
        self.assertNotIn("batch 3", r.stdout)
        self.assertIn("stale-tmp: removed 5 files, 0.0 GB, in 2 full batches of 2 and 1 more", r.stdout)
        self.assertEqual(list(t.iterdir()), [])

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_stale_tmp_stops_on_a_blind_or_stale_read_of_proc(self) -> None:
        t = self.stale_root()
        old = t / "old"
        _ = old.write_text("x", encoding="utf-8")
        age = self.aged()
        for case, extra, said in (("blind", {"AGENT_CLEAN_MIN_PROCESSES": str(10**9)}, "blind: under 1000000000 processes or 1 open files"),
                                  ("stale", {"AGENT_CLEAN_GUARD_SECONDS": "0"}, "stale: it took longer than 0 s")):
            with self.subTest(case=case):
                r = self.as_root("--apply", "stale-tmp", **age, **extra)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"stale-tmp: the read of /proc is {said}; removing nothing more", r.stdout)
                self.assertTrue(old.exists(), r.stdout)

    # --- the run's record and its notice ------------------------------------------------------

    def envoy(self, codes: dict[str, int] | None = None) -> Envoy:
        envoy = Envoy(codes)
        self.addCleanup(envoy.close)
        return envoy

    def test_a_failed_run_tells_the_box_health_lead_and_logs_one_line(self) -> None:
        if IS_ROOT:
            self.skipTest("this run is root")
        envoy = self.envoy()
        log = self.root / "state" / "log.jsonl"
        r = self.clean("stale-tmp", AGENT_CLEAN_NOTIFY="1", AGENT_CLEAN_ENVOY_URL=envoy.url,
                       AGENT_CLEAN_LOG=str(log), AGENT_CLEAN_DISKS=str(self.root), AGENT_CLEAN_FREE_GIB="0")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([path for path, _ in envoy.posts], ["/v1/messages/publish"])
        body = envoy.posts[0][1]
        self.assertEqual(body["topic"], "notifications.role.lead-box-health")
        self.assertRegex(body["message"], r"^AGENT-CLEAN FAILED on \S+: stale-tmp failed\. It removed 0")
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        line = json.loads(lines[0])
        self.assertFalse(line["ok"])
        self.assertEqual([(s["step"], s["ok"]) for s in line["steps"]], [("stale-tmp", False)])
        self.assertEqual([d["mount"] for d in line["disks"]], [str(self.root)])
        self.assertGreater(line["disks"][0]["free_before"], 0)
        self.assertEqual(line["told"], body["message"])

    def test_a_low_disk_after_a_run_is_told_and_room_to_spare_is_not(self) -> None:
        out = self.buck_outs("old")["old"]
        envoy = self.envoy({"/v1/messages/publish": 202})
        log = self.root / "log.jsonl"
        notify = {"AGENT_CLEAN_NOTIFY": "1", "AGENT_CLEAN_ENVOY_URL": envoy.url, "AGENT_CLEAN_LOG": str(log),
                  "AGENT_CLEAN_DISKS": str(self.root)}
        r = self.clean("buck2", AGENT_CLEAN_FREE_GIB=str(10**9), **notify)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"would remove {out}", r.stdout)
        # Nobody holds the role (202), so the SRE's session is told.
        self.assertEqual([path for path, _ in envoy.posts], ["/v1/messages/publish", "/v1/messages/send"])
        message = envoy.posts[1][1]["message"]
        self.assertEqual(envoy.posts[1][1]["target_session"], "01a18385-f8c8-74a9-b6ff-694fb5fe87a7")
        self.assertRegex(message, rf"^DISK UNDER 1000000000 GiB FREE AFTER AGENT-CLEAN on \S+: {self.root} \d+ GiB free")
        self.assertIn("It removed 1 (0.0 GB)", message)
        envoy.posts.clear()
        r = self.clean("buck2", AGENT_CLEAN_FREE_GIB="0", **notify)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(envoy.posts, [])
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 2)

    def test_a_notice_nobody_got_is_said_and_logged(self) -> None:
        envoy = self.envoy({"/v1/messages/publish": 500, "/v1/messages/send": 404})
        log = self.root / "log.jsonl"
        r = self.clean("buck2", AGENT_CLEAN_NOTIFY="1", AGENT_CLEAN_ENVOY_URL=envoy.url, AGENT_CLEAN_LOG=str(log),
                       AGENT_CLEAN_DISKS=str(self.root), AGENT_CLEAN_FREE_GIB=str(10**9))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"COULD NOT SEND over Envoy at {envoy.url}", r.stderr)
        self.assertTrue(json.loads(log.read_text(encoding="utf-8"))["told"].startswith("COULD NOT SEND: DISK UNDER"))

    def test_a_run_by_hand_tells_nobody_and_logs_nothing(self) -> None:
        envoy = self.envoy()
        r = self.clean("buck2", AGENT_CLEAN_ENVOY_URL=envoy.url, AGENT_CLEAN_DISKS=str(self.root),
                       AGENT_CLEAN_FREE_GIB=str(10**9))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(envoy.posts, [])

    # --- go-caches -----------------------------------------------------------------------------

    def go_cache(self, name: str) -> Path:
        scratch = self.root / "scratch"
        cache = scratch / name / "gocache"
        cache.mkdir(parents=True)
        _ = (cache / "trim.txt").write_text("1\n", encoding="utf-8")
        _ = (cache / "README").write_text("This directory holds cached build artifacts from the Go build system.\n",
                                          encoding="utf-8")
        (cache / "ab").mkdir()
        _ = (cache / "ab" / "entry-d").write_text("x", encoding="utf-8")
        self.env["AGENT_CLEAN_GO_ROOTS"] = str(scratch)
        return cache

    def test_go_caches_go_whole_unless_a_go_build_runs_or_a_file_is_open(self) -> None:
        free, held = self.go_cache("a"), self.go_cache("b")
        self.hold(held / "ab" / "entry-d", "file")
        r = self.clean("--apply", "go-caches")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(free.exists(), r.stdout)
        self.assertEqual(list(free.parent.iterdir()), [], "the renamed copy is gone too")
        self.assertTrue(held.exists(), r.stdout)
        self.assertIn(f"keep {held}: a process holds {held}/ab/entry-d", r.stdout)

    def test_go_caches_stay_while_a_go_build_runs_or_cannot_be_ruled_out(self) -> None:
        cache = self.go_cache("a")
        proc = self.fake_proc(4242, comm="go1.27.3")
        r = self.clean("--apply", "go-caches", AGENT_CLEAN_PROC=str(proc))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(cache.exists(), r.stdout)
        self.assertIn("a Go build runs (4242 go1.27.3)", r.stdout)
        if not IS_ROOT:
            (proc / "4242" / "comm").chmod(0)
            r = self.clean("go-caches", AGENT_CLEAN_PROC=str(proc))
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertTrue(cache.exists(), r.stdout)
            self.assertIn("cannot tell whether a Go build runs", r.stdout)

    # --- bazel ---------------------------------------------------------------------------------

    def bazel_base(self, name: str, pid: str | None) -> Path:
        root = self.root / "bazel"
        base = root / name
        (base / "server").mkdir(parents=True)
        (base / "execroot" / "ro").mkdir(parents=True)
        _ = (base / "execroot" / "ro" / "f").write_text("x", encoding="utf-8")
        (base / "execroot" / "ro").chmod(0o555)
        self.addCleanup(lambda: (base / "execroot" / "ro").exists() and (base / "execroot" / "ro").chmod(0o755))
        if pid is not None:
            _ = (base / "server" / "server.pid.txt").write_text(pid, encoding="utf-8")
        self.env["AGENT_CLEAN_BAZEL_ROOTS"] = str(root)
        return base

    def test_bazel_removes_an_output_base_whose_server_ended_and_keeps_the_rest(self) -> None:
        ended = self.bazel_base("ended", "4194303999")
        no_pid = self.bazel_base("never", None)
        running = self.bazel_base("running", str(os.getpid()))
        garbled = self.bazel_base("garbled", "not a pid")
        r = self.clean("--apply", "bazel")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(ended.exists(), r.stdout)
        self.assertFalse(no_pid.exists(), r.stdout)
        self.assertIn(f"keep {running}: its server, pid {os.getpid()}, runs", r.stdout)
        self.assertIn(f"keep {garbled}: its server.pid.txt holds no pid", r.stdout)

    @unittest.skipIf(IS_ROOT, "root reads every file")
    def test_bazel_keeps_an_output_base_whose_pid_file_cannot_be_read(self) -> None:
        base = self.bazel_base("hidden", "1")
        (base / "server" / "server.pid.txt").chmod(0)
        r = self.clean("bazel")
        self.assertTrue(base.exists(), r.stdout)
        self.assertIn(f"keep {base}: its server's pid cannot be read", r.stdout)

    def test_bazel_keeps_the_shared_caches_while_any_server_runs(self) -> None:
        self.bazel_base("ended", "4194303999")
        shared = self.root / "bazel" / "cache"
        (shared / "repos").mkdir(parents=True)
        proc = self.fake_proc(4242, cmdline=b"bazel(x)\0-jar\0/install/A-server.jar\0")
        r = self.clean("--apply", "bazel", AGENT_CLEAN_PROC=str(proc))
        self.assertTrue(shared.exists(), r.stdout)
        self.assertIn(f"keep {shared}: a Bazel server runs (4242 x)", r.stdout)
        r = self.clean("--apply", "bazel")
        self.assertFalse(shared.exists(), r.stdout)

    # --- buck2 ---------------------------------------------------------------------------------

    def test_buck2_removes_a_buck_out_nothing_holds(self) -> None:
        outs = self.buck_outs("a", "b")
        self.hold(outs["b"] / "v2" / "db", "file")
        r = self.clean("--apply", "buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(outs["a"].exists(), r.stdout)
        self.assertTrue(outs["b"].exists(), r.stdout)

    # --- worktrees -----------------------------------------------------------------------------

    def test_worktrees_go_only_when_clean_and_pushed(self) -> None:
        main = self.pushed_clone(self.root / "src" / "repo")
        trees = main / ".worktrees"
        for name in ("clean", "dirty", "detached"):
            _ = self.git("worktree", "add", "-q", "--detach", str(trees / name), cwd=main)
        _ = self.git("worktree", "add", "-q", "-b", "feature", str(trees / "branch"), cwd=main)
        _ = (trees / "dirty" / "new.txt").write_text("new\n", encoding="utf-8")
        # A detached HEAD's commit is on no branch, so `git worktree remove` would lose it.
        _ = self.git("commit", "-q", "--allow-empty", "-m", "detached", cwd=trees / "detached")
        # A branch's commit stays in the repository when its worktree goes, so it keeps none.
        _ = self.git("commit", "-q", "--allow-empty", "-m", "on feature", cwd=trees / "branch")
        feature = self.git("rev-parse", "feature", cwd=main).strip()
        # Another branch's local commit stays in the repository when a worktree goes, so it keeps none.
        _ = self.git("branch", "side", cwd=main)
        _ = self.git("commit", "-q", "--allow-empty", "-m", "main's own", cwd=main)
        r = self.clean("--apply", "worktrees", AGENT_CLEAN_WORKTREE_ROOTS=str(trees))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for gone in ("clean", "branch"):
            self.assertFalse((trees / gone).exists(), r.stdout)
            self.assertNotIn(str(trees / gone), self.git("worktree", "list", cwd=main))
        self.assertEqual(self.git("rev-parse", "feature", cwd=main).strip(), feature)
        self.assertRegex(r.stdout, f"keep {trees}/dirty: .*untracked files")
        self.assertTrue((trees / "detached").exists(), r.stdout)
        self.assertRegex(r.stdout, f"keep {trees}/detached: .*HEAD has commits on no branch and no remote branch")

    def test_worktrees_keep_what_removal_would_lose_and_what_git_refuses(self) -> None:
        main = self.pushed_clone(self.root / "src" / "repo")
        _ = (main / ".gitignore").write_text("scratch/\n", encoding="utf-8")
        _ = self.git("add", ".gitignore", cwd=main)
        _ = self.git("commit", "-qm", "ignore", cwd=main)
        _ = self.git("push", "-q", "origin", "HEAD:main", cwd=main)
        trees = main / ".worktrees"
        for name in ("nested", "moved", "reset", "locked"):
            _ = self.git("worktree", "add", "-q", "--detach", str(trees / name), cwd=main)
        # `git worktree remove` takes ignored files, and a clone with an unpushed commit sits in one.
        nested = self.pushed_clone(trees / "nested" / "scratch" / "other")
        _ = self.git("commit", "-q", "--allow-empty", "-m", "unpushed", cwd=nested)
        # A detached HEAD that moved on left a commit only its HEAD reflog holds.
        _ = self.git("commit", "-q", "--allow-empty", "-m", "left behind", cwd=trees / "moved")
        _ = self.git("checkout", "-q", "--detach", "origin/main", cwd=trees / "moved")
        # Sol's review of 2461c423: a `reset --hard` moves HEAD with no "checkout: moving from" entry.
        _ = self.git("commit", "-q", "--allow-empty", "-m", "reset away", cwd=trees / "reset")
        _ = self.git("reset", "-q", "--hard", "origin/main", cwd=trees / "reset")
        # Git refuses a locked worktree without --force: kept, not a failure.
        _ = self.git("worktree", "lock", str(trees / "locked"), cwd=main)
        r = self.clean("--apply", "worktrees", AGENT_CLEAN_WORKTREE_ROOTS=str(trees))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ("nested", "moved", "reset", "locked"):
            self.assertTrue((trees / name).exists(), (name, r.stdout))
        self.assertRegex(r.stdout, f"keep {trees}/nested: {nested}: HEAD has commits no remote branch has")
        self.assertRegex(r.stdout, f"keep {trees}/moved: .*its HEAD reflog names a commit that no branch, tag or remote branch has")
        self.assertRegex(r.stdout, f"keep {trees}/reset: .*its HEAD reflog names a commit that no branch, tag or remote branch has")
        self.assertRegex(r.stdout, f"keep {trees}/locked: git worktree remove refused it: .*locked")

    def test_worktrees_keep_ignored_files_that_are_not_build_outputs(self) -> None:
        # Sol's re-check of e463e780: a clean, pushed worktree with `private/` ignored lost an unpushed
        # `private/draft.md`, since `git status` shows no ignored file. A worktree whose only ignored
        # entries are build outputs still goes.
        main = self.pushed_clone(self.root / "src" / "repo")
        _ = (main / ".gitignore").write_text("private/\nnode_modules/\n.env\n", encoding="utf-8")
        _ = self.git("add", ".gitignore", cwd=main)
        _ = self.git("commit", "-qm", "ignore", cwd=main)
        _ = self.git("push", "-q", "origin", "HEAD:main", cwd=main)
        trees = main / ".worktrees"
        for name in ("notes", "env", "outputs"):
            _ = self.git("worktree", "add", "-q", "--detach", str(trees / name), cwd=main)
        (trees / "notes" / "private").mkdir()
        _ = (trees / "notes" / "private" / "draft.md").write_text("notes\n", encoding="utf-8")
        _ = (trees / "env" / ".env").write_text("TOKEN=x\n", encoding="utf-8")
        (trees / "outputs" / "node_modules" / "left-pad").mkdir(parents=True)
        _ = (trees / "outputs" / "node_modules" / "left-pad" / "index.js").write_text("x\n", encoding="utf-8")
        r = self.clean("worktrees", AGENT_CLEAN_WORKTREE_ROOTS=str(trees))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {trees}/notes: ignored files that are not build outputs: private", r.stdout)
        self.assertIn(f"keep {trees}/env: ignored files that are not build outputs: .env", r.stdout)
        self.assertIn(f"would remove {trees}/outputs", r.stdout)
        r = self.clean("--apply", "worktrees", AGENT_CLEAN_WORKTREE_ROOTS=str(trees))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((trees / "notes" / "private" / "draft.md").exists(), r.stdout)
        self.assertTrue((trees / "env" / ".env").exists(), r.stdout)
        self.assertFalse((trees / "outputs").exists(), r.stdout)

    # --- docker --------------------------------------------------------------------------------

    def images(self) -> dict[str, str]:
        rows: list[tuple[str, str, list[str], list[str]]] = [
            ("sha256:used", OLD, ["gcr.io/p/used:1"], ["gcr.io/p/used@sha256:1"]),
            ("sha256:keep", OLD, ["gcr.io/p/x:keep", "gcr.io/p/x:1"], ["gcr.io/p/x@sha256:2"]),
            ("sha256:young", NEW, ["gcr.io/p/young:1"], ["gcr.io/p/young@sha256:3"]),
            ("sha256:old", OLD, ["gcr.io/p/old:1", "gcr.io/p/old:2", "local/old:1"], ["gcr.io/p/old@sha256:4"]),
            # A local build: no registry host, or no digest from that repository. Nothing pulls it back.
            ("sha256:built", OLD, ["r/built:1", "localhost/built:1"], []),
            ("sha256:retagged", OLD, ["gcr.io/p/retagged:1"], ["gcr.io/p/other@sha256:5"]),
            ("sha256:bare", OLD, [], [])]
        images = [{"Id": i, "Created": c, "RepoTags": t, "RepoDigests": d} for i, c, t, d in rows]
        return {"STUB_DOCKER_PSA": "c1", "STUB_DOCKER_CONTAINERS_JSON": json.dumps([{"Image": "sha256:used"}]),
                "STUB_DOCKER_IMAGES": " ".join(row[0] for row in rows), "STUB_DOCKER_IMAGES_JSON": json.dumps(images)}

    def test_docker_removes_only_unused_old_unpinned_images_a_registry_can_give_back(self) -> None:
        r = self.clean("--apply", "docker", **self.images())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        removed = [c for c in self.calls() if c.startswith("image rm")]
        self.assertEqual(removed, ["image rm gcr.io/p/old:1 gcr.io/p/old:2 sha256:bare"])
        self.assertIn("builder prune --force --filter until=168h", self.calls())

    def test_docker_removes_no_image_when_a_query_fails(self) -> None:
        # Sol's review of d2443b21: a failed used-image query still reached `image rm`.
        for failing in ("ps-a", "containers", "image-ls", "image-inspect"):
            with self.subTest(failing=failing):
                self.log.unlink(missing_ok=True)
                r = self.clean("--apply", "docker", STUB_DOCKER_FAIL=failing, **self.images())
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("docker: remove no image", r.stdout)
                self.assertEqual([c for c in self.calls() if c.startswith("image rm")], [])

    def test_an_unknown_step_is_refused(self) -> None:
        r = self.clean("--apply", "everything")
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage: agent-clean", r.stderr)


CALM = "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"


def load_agent_clean() -> Any:
    """The script as a module, as this user; its settings are read when it loads."""
    loader = importlib.machinery.SourceFileLoader("agent_clean", str(SCRIPT))
    module = types.ModuleType(loader.name)
    module.__file__ = str(SCRIPT)
    loader.exec_module(module)
    return module


@final
class HostScan(unittest.TestCase):
    """The host scan, called in this process: its socket tables, with `sleep`s or a thread put in a
    network namespace of their own by a replaced net_namespace, and a thread it cannot read."""

    def run_scan(self, add: Any, kids: list[subprocess.Popen[bytes]], fake_for: Any) -> tuple[Any, str]:
        """The scan, with FAKE_FOR(pid, task directory) saying which thread of KIDS is in the fake
        namespace (a string naming its namespace instead, or None for the real one) and ADD reading the
        socket table of each such thread."""
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        for k in kids:
            self.addCleanup(k.wait)
            self.addCleanup(k.kill)
        pids = {str(k.pid): k for k in kids}
        real_ns, real_add = m.net_namespace, m.add_unix_sockets

        def kid_of(src: str) -> subprocess.Popen[bytes] | None:
            return pids.get(os.path.relpath(src, m.PROC).split(os.sep)[0])

        def ns(src: str) -> str:
            kid = kid_of(src)
            found = fake_for(kid, src) if kid else None
            return found or real_ns(src)

        def add_unix(scan: Any, table: str) -> None:
            src = os.path.dirname(os.path.dirname(table))
            kid = kid_of(src)
            if kid and fake_for(kid, src):
                add(scan, table, kid)
            else:
                real_add(scan, table)

        scan = m.Scan()
        with mock.patch.object(m, "net_namespace", ns), mock.patch.object(m, "add_unix_sockets", add_unix):
            m.scan_host(scan)
        scan.finish()
        return scan, FAKE_NS

    def sleeps(self) -> list[subprocess.Popen[bytes]]:
        return [subprocess.Popen(["sleep", "120"]) for _ in range(2)]

    def test_a_namespace_is_read_through_another_process_when_its_first_has_exited(self) -> None:
        # Sol's re-review of 4b7b3815: a namespace was dropped when the process chosen to read it exited,
        # though another live process was in it.
        read: list[str] = []

        def add(scan: Any, table: str, kid: subprocess.Popen[bytes]) -> None:
            read.append(table)
            if len(read) == 1:  # the first process read in the namespace exits as its table is read
                kid.kill()
                _ = kid.wait()
                raise FileNotFoundError(2, "No such file or directory", table)
            scan.add("/run/elsewhere/agent.1", "file")

        scan, fake = self.run_scan(add, self.sleeps(), lambda kid, src: FAKE_NS)
        self.assertEqual(len(read), 2, read)
        self.assertIsNotNone(scan.user_of("/run/elsewhere/agent.1"), scan.problems)
        self.assertEqual([p for p in scan.problems if fake in p], [])

    def test_a_namespace_table_a_live_process_cannot_give_fails_the_scan(self) -> None:
        def add(scan: Any, table: str, kid: subprocess.Popen[bytes]) -> None:
            raise PermissionError(13, "Permission denied", table)

        scan, fake = self.run_scan(add, self.sleeps(), lambda kid, src: FAKE_NS)
        self.assertEqual(len([p for p in scan.problems if fake in p]), 1, scan.problems)

    def test_a_reader_that_leaves_the_namespace_gives_way_to_the_next(self) -> None:
        # Sol's re-review of 586869e6: a reader that changed network namespace without exiting gave
        # the other namespace's table.
        for case in ("the next stays", "every one leaves"):
            with self.subTest(case=case):
                moved: set[int] = set()
                read: list[str] = []

                def add(scan: Any, table: str, kid: subprocess.Popen[bytes], case: str = case,
                        moved: set[int] = moved, read: list[str] = read) -> None:
                    read.append(table)
                    if len(read) == 1 or case == "every one leaves":
                        moved.add(kid.pid)  # it joins another namespace while its table is read
                        scan.add("/run/wrong-namespace/agent.1", "file")
                        return
                    scan.add("/run/elsewhere/agent.1", "file")

                def fake_for(kid: subprocess.Popen[bytes], src: str, moved: set[int] = moved) -> str:
                    return "net:[4026500001]" if kid.pid in moved else FAKE_NS

                scan, fake = self.run_scan(add, self.sleeps(), fake_for)
                self.assertEqual(len(read), 2, read)
                problems = [p for p in scan.problems if fake in p]
                if case == "the next stays":
                    self.assertIsNotNone(scan.user_of("/run/elsewhere/agent.1"), scan.problems)
                    self.assertEqual(problems, [])
                else:
                    self.assertEqual(len(problems), 1, scan.problems)
                    self.assertIn("left it", problems[0])

    def test_a_thread_in_a_namespace_of_its_own_has_its_table_read(self) -> None:
        # Sol's re-review of 586869e6: only the main thread's network namespace was read.
        code = ("import threading, time\n"
                "threading.Thread(target=time.sleep, args=(120,)).start(); print('ok', flush=True); time.sleep(120)\n")
        kid = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        assert kid.stdout is not None
        self.assertEqual(kid.stdout.readline().strip(), b"ok")
        worker = next(t for t in os.listdir(f"/proc/{kid.pid}/task") if t != str(kid.pid))
        read: list[str] = []

        def add(scan: Any, table: str, kid: subprocess.Popen[bytes]) -> None:
            read.append(table)
            scan.add("/run/thread-namespace/agent.1", "file")

        scan, _ = self.run_scan(add, [kid], lambda k, src: FAKE_NS if os.path.basename(src) == worker else None)
        self.assertEqual(len(read), 1, read)
        self.assertTrue(read[0].endswith(f"/task/{worker}/net/unix"), read)
        self.assertIsNotNone(scan.user_of("/run/thread-namespace/agent.1"), scan.problems)

    @unittest.skipIf(IS_ROOT, "root reads every file")
    def test_as_root_a_live_thread_whose_state_cannot_be_read_fails_the_scan(self) -> None:
        # Sol's re-review of 586869e6: exited() took a thread whose state could not be read for a live
        # one and read on, so the error was lost. The rule is root's, so ROOT is set here, and the
        # thread's stat is one this user may not read.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            (proc / "net").mkdir(parents=True)
            _ = (proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
            d = proc / "4242"
            task = d / "task" / "4243"
            task.mkdir(parents=True)
            (d / "fd").mkdir()
            _ = (d / "stat").write_text("4242 (x) S 1 1 1\n", encoding="utf-8")
            for name in ("cmdline", "environ", "maps"):
                _ = (d / name).write_text("", encoding="utf-8")
            for name in ("cwd", "exe", "root"):
                (d / name).symlink_to("/")
            for name in ("cwd", "root"):
                (task / name).symlink_to("/")
            (task / "fd").mkdir()  # the rest of the thread reads cleanly
            _ = (task / "stat").write_text("4243 (x) S 1 1 1\n", encoding="utf-8")
            (task / "stat").chmod(0)
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            scan = m.Scan()
            with mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
        self.assertEqual(len(scan.problems), 1, scan.problems)
        self.assertRegex(scan.problems[0], r"process 4242 could not be read whole: \[Errno 13\].*/task/4243/stat")


FAKE_NS = "net:[4026599999]"


@final
class InProcess(unittest.TestCase):
    """The folder rule, stale-tmp and the run's record, called in this process with the live read
    replaced by a scan of the test's own making, so they run without root. Git runs as this user."""

    root: Path = Path()
    m: Any = None
    guard: Any = None

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = mock.patch.dict(os.environ, {"AGENT_CLEAN_USER": ME, "AGENT_CLEAN_TEMP_AGE": "0", "GIT_CONFIG_NOSYSTEM": "1",
                                           "GIT_CONFIG_GLOBAL": "/dev/null", "AGENT_CLEAN_DISKS": "",
                                           "AGENT_CLEAN_LOCK": str(self.root / "agent-clean.lock"),
                                           "AGENT_CLEAN_PRESSURE_FILE": str(self.root / "pressure")})
        env.start()
        self.addCleanup(env.stop)
        self.pressure(0.0)
        self.m = load_agent_clean()
        self.assertFalse(self.m.ROOT, "these tests run as this user")
        self.guard = self.m.Scan()
        self.guard.finish()
        live = mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False: self.guard)
        live.start()
        self.addCleanup(live.stop)
        quiet = mock.patch.object(self.m, "disks")
        quiet.start()
        self.addCleanup(quiet.stop)

    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                               "-c", "init.defaultBranch=main", "-c", "protocol.file.allow=always", *args], cwd=cwd,
                              capture_output=True, text=True, check=True).stdout

    def pushed_clone(self, where: Path) -> Path:
        origin = self.root / f"origin-{where.name}.git"
        _ = self.git("init", "-q", "--bare", str(origin), cwd=self.root)
        _ = self.git("clone", "-q", str(origin), str(where), cwd=self.root)
        _ = (where / "a.txt").write_text("a\n", encoding="utf-8")
        _ = self.git("add", "a.txt", cwd=where)
        _ = self.git("commit", "-qm", "a", cwd=where)
        _ = self.git("push", "-q", "origin", "HEAD:main", cwd=where)
        return where

    def settle(self) -> None:
        """Wait until what the test made is older than the line of the check after the rename, a tenth
        of a second before the age line (the age is 0 here)."""
        time.sleep(0.2)

    def reads_host_after_rename(self, step: Any, quiet: bool = False) -> Any:
        """A live read: the test's own scan, except the read after a rename (the quiet one), which reads
        this machine's processes as this user."""
        if not quiet:
            return self.guard
        fresh = self.m.Scan()
        self.m.scan_host(fresh)
        fresh.finish()
        return fresh

    def folders(self, *entries: Path) -> Any:
        self.settle()
        step = self.m.Step("session-tmp", True)
        self.m.clean_folders(step, [str(e) for e in entries])
        return step

    def test_stale_tmp_never_follows_a_directory_swapped_for_a_symlink(self) -> None:
        # Sol's review of 2b28d28f: a queued directory replaced by a symlink led outside the root.
        stale, outside = self.root / "stale", self.root / "outside"
        (stale / "queued").mkdir(parents=True)
        outside.mkdir()
        target = outside / "important.txt"
        _ = target.write_text("held work outside the roots", encoding="utf-8")
        self.guard.add(str(outside), "tree")
        self.guard.finish()
        real_open = os.open
        swapped: list[bool] = []

        def swapping_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == "queued" and not swapped:
                (stale / "queued").rmdir()
                (stale / "queued").symlink_to(outside, target_is_directory=True)
                swapped.append(True)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(stale)}), \
                mock.patch.object(os, "open", swapping_open):
            step = self.m.Step("stale-tmp", True)
            self.m.step_stale_tmp(step)
        self.assertTrue(swapped, "the walk never opened the queued directory")
        self.assertTrue(target.exists())

    def test_a_submodule_with_work_keeps_its_folder(self) -> None:
        # Sol's review of 2b28d28f: a submodule's .git file was checked as a linked worktree.
        child = self.pushed_clone(self.root / "child")
        kept = []
        for case in ("checked-out", "deinitialized"):
            parent = self.pushed_clone(self.root / case / f"parent-{case}")
            _ = self.git("submodule", "add", "-q", str(child), "sub", cwd=parent)
            _ = self.git("commit", "-q", "--allow-empty", "-m", "unpushed submodule commit", cwd=parent / "sub")
            _ = self.git("add", ".", cwd=parent)
            _ = self.git("commit", "-qm", "the submodule's commit", cwd=parent)
            _ = self.git("push", "-q", "origin", "HEAD:main", cwd=parent)
            kept.append(parent.parent)
        _ = self.git("submodule", "--quiet", "deinit", "-f", "sub", cwd=kept[1] / "parent-deinitialized")
        step = self.folders(*kept)
        self.assertEqual(step.removed, 0)
        for folder in kept:
            self.assertTrue(folder.exists(), folder)
        self.assertEqual(step.kept["work"], 2)

    @unittest.skipUnless(shutil.which("jj"), "needs jj")
    def test_a_jj_file_too_large_to_snapshot_keeps_its_folder(self) -> None:
        work = self.root / "jj"
        work.mkdir()
        _ = (self.root / "jj.toml").write_text("", encoding="utf-8")
        jj_env = {**os.environ, "JJ_USER": "t", "JJ_EMAIL": "t@example.com", "JJ_CONFIG": str(self.root / "jj.toml")}
        _ = subprocess.run(["jj", "git", "init", "--no-colocate", str(work)], env=jj_env, capture_output=True, check=True)
        _ = (work / "big.bin").write_bytes(os.urandom(2 * 1024 * 1024))
        with mock.patch.dict(os.environ, {"JJ_CONFIG": jj_env["JJ_CONFIG"]}):
            step = self.folders(work)
        self.assertTrue(work.exists())
        self.assertEqual(step.kept["work"], 1)

    def test_a_folder_taken_up_after_the_live_read_is_put_back(self) -> None:
        # Sol's review of 2b28d28f: a process that started in a folder after the live read lost it.
        candidate = self.root / "candidate"
        candidate.mkdir()
        walk = self.m.walk_folder
        started: list[subprocess.Popen[bytes]] = []

        def walk_then_start(*args: Any) -> Any:
            found = walk(*args)
            if started:
                return found  # the walk of the renamed folder, before its rm
            started.append(subprocess.Popen(["sleep", "60"], cwd=candidate))
            for _ in range(100):
                if os.readlink(f"/proc/{started[0].pid}/cwd") == str(candidate):
                    break
                time.sleep(0.05)
            return found

        with mock.patch.object(self.m, "walk_folder", side_effect=walk_then_start), \
                mock.patch.object(self.m, "live_read", side_effect=self.reads_host_after_rename):
            step = self.folders(candidate)
        cwd = os.readlink(f"/proc/{started[0].pid}/cwd")
        for p in started:
            p.kill()
            _ = p.wait()
        self.assertTrue(candidate.exists())
        self.assertEqual(cwd, str(candidate))
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def test_session_tmp_takes_only_directories(self) -> None:
        session = self.root / "session-tmp"
        session.mkdir()
        swap = session / "important.swap"
        _ = swap.write_bytes(b"not a directory")
        (session / "old").mkdir()
        self.settle()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(session)}):
            step = self.m.Step("session-tmp", True)
            self.m.step_session_tmp(step)
        self.assertTrue(swap.exists())
        self.assertFalse((session / "old").exists())
        self.assertEqual((step.removed, step.kept["not-a-directory"]), (1, 1))

    def test_scratch_mktemp_takes_only_names_that_look_random(self) -> None:
        scratch = self.root / "scratch"
        # Sol's review of 7792a501: project.backup2026 and project.Backup matched, so the suffix now
        # needs a lowercase letter, a capital and a digit, in 6 to 10 characters.
        named = ("project.backup", "name.old", "foo.config", "backup.20261216", "infra-6269-sweep",
                 "project.backup2026", "project.Backup", "fork-peer.qybgNC", "x.aB3dEfGhIjK")
        made = ("review18r3.wL54sS", "bet83-pass.zH9wJI", "ci5r15.azZ292")
        for name in (*named, *made):
            (scratch / name).mkdir(parents=True)
        self.settle()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SCRATCH_ROOTS": str(scratch)}):
            step = self.m.Step("scratch-mktemp", True)
            self.m.step_scratch_mktemp(step)
        for name in named:
            self.assertTrue((scratch / name).exists(), name)
        for name in made:
            self.assertFalse((scratch / name).exists(), name)
        self.assertEqual(step.kept["named"], len(named))

    def test_stale_tmp_keeps_a_directory_moved_after_the_walk_opened_it(self) -> None:
        # Sol's review of 7792a501: a directory moved under a held working directory after fwalk
        # opened it was judged at its old path, and its file unlinked at the new one.
        stale = self.root / "stale"
        (stale / "work").mkdir(parents=True)
        (stale / "held").mkdir()
        target = stale / "work" / "old.txt"
        _ = target.write_text("x", encoding="utf-8")
        self.guard.add(str(stale / "held"), "tree")
        self.guard.finish()
        real_stat = os.stat
        moved: list[bool] = []

        def moving_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if path == "old.txt" and not moved:
                (stale / "work").rename(stale / "held" / "work")
                moved.append(True)
            return real_stat(path, *args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(stale)}), \
                mock.patch.object(os, "stat", moving_stat):
            step = self.m.Step("stale-tmp", True)
            self.m.step_stale_tmp(step)
        self.assertTrue(moved, "the walk never reached the file")
        self.assertTrue((stale / "held" / "work" / "old.txt").exists())
        self.assertEqual(step.not_entered["moved"], 1)

    def test_new_work_written_before_the_rm_keeps_the_folder(self) -> None:
        # Sol's review of 7792a501: a file written after the checks was deleted, since the check after
        # the rename read the processes only. Each file is written the moment the first checks end, as
        # Sol's probe did: in a clone the repository check after the rename finds it untracked; in a
        # plain folder only the age check can, and with an age of 0 a line drawn after that moment, or
        # one the kernel's file clock lags, let it through (Sol's probe of the fix's first version).
        real = self.m.repos_work
        for case in ("clone", "plain"):
            with self.subTest(case=case):
                folder = self.root / case
                inner = self.pushed_clone(folder / "clone") if case == "clone" else folder
                inner.mkdir(parents=True, exist_ok=True)
                new = inner / "new.txt"

                def check_then_write(entry: str, repos: Any, fetch: bool, new: Path = new) -> Any:
                    why = real(entry, repos, fetch)
                    if fetch:  # the first checks, not the one after the rename
                        _ = new.write_text("new\n", encoding="utf-8")
                    return why

                with mock.patch.object(self.m, "repos_work", side_effect=check_then_write):
                    step = self.folders(folder)
                self.assertTrue(new.exists())
                self.assertEqual((step.removed, sum(step.kept.values())), (0, 1))

    def test_a_commit_made_and_reset_after_the_checks_keeps_the_folder(self) -> None:
        # Sol's review of 1909adc8: the age check after the rename leaves out what is inside .git, so a
        # commit made and reset away after the first checks, which changes nothing outside .git, was
        # deleted: only HEAD's reflog held it, and the whole-repository check read no reflog. This is
        # the case only the repository check after the rename can catch.
        clone = self.pushed_clone(self.root / "meta" / "clone")
        folder = clone.parent
        real = self.m.repos_work
        made: list[str] = []

        def check_then_commit(entry: str, repos: Any, fetch: bool) -> Any:
            why = real(entry, repos, fetch)
            if fetch:  # the first checks, not the one after the rename
                _ = self.git("commit", "-q", "--allow-empty", "-m", "made after the checks", cwd=clone)
                made.append(self.git("rev-parse", "HEAD", cwd=clone).strip())
                _ = self.git("reset", "-q", "--hard", "origin/main", cwd=clone)
            return why

        with mock.patch.object(self.m, "repos_work", side_effect=check_then_commit):
            step = self.folders(folder)
        self.assertTrue(folder.exists())
        self.assertEqual((step.removed, step.kept["work"]), (0, 1))
        self.assertIn(made[0], self.git("reflog", "show", "--format=%H", "HEAD", cwd=clone))

    def test_a_process_that_starts_during_the_recheck_is_seen(self) -> None:
        # Sol's review of 1909adc8: the processes were read before the slower age and repository
        # recheck, so a process that started during it lost its working directory.
        candidate = self.root / "candidate"
        candidate.mkdir()
        walk = self.m.walk_folder
        started: list[subprocess.Popen[bytes]] = []

        def walk_and_start_in_the_second(path: str, *args: Any, **kwargs: Any) -> Any:
            found = walk(path, *args, **kwargs)
            if path != str(candidate) and not started:  # the walk of the renamed folder
                started.append(subprocess.Popen(["sleep", "60"], cwd=path))
                for _ in range(100):
                    if os.readlink(f"/proc/{started[0].pid}/cwd") == path:
                        break
                    time.sleep(0.05)
            return found

        with mock.patch.object(self.m, "walk_folder", side_effect=walk_and_start_in_the_second), \
                mock.patch.object(self.m, "live_read", side_effect=self.reads_host_after_rename):
            step = self.folders(candidate)
        for p in started:
            p.kill()
            _ = p.wait()
        self.assertTrue(candidate.exists())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def test_the_read_after_the_rename_scans_the_containers(self) -> None:
        # Sol's review of 1909adc8: the read after the rename skipped the containers' scans, and with
        # them a box process that holds the folder through its mount. The box's activity begins after
        # the first scan, which saw nothing.
        folder = self.root / "folder"
        folder.mkdir()
        loaded = load_agent_clean()

        def box_holds(scan: Any) -> None:
            scan.add(str(folder), "tree")  # as a box's process in its mount of the folder gives it

        def reads(step: Any, quiet: bool = False) -> Any:
            if not quiet:
                return self.guard
            # The host scan is stubbed as complete and empty: ROOT=True does not make this test root, so
            # a real one would fail on other users' processes (the CI runner's /proc/1/cwd).
            with mock.patch.object(loaded, "ROOT", True), mock.patch.object(loaded, "MIN_PROCESSES", 0), \
                    mock.patch.object(loaded, "MIN_FDS", 0), mock.patch.object(loaded, "scan_host", lambda scan: None), \
                    mock.patch.object(loaded, "scan_boxes", box_holds):
                return loaded.live_read(step, quiet=True)

        with mock.patch.object(self.m, "live_read", side_effect=reads):
            step = self.folders(folder)
        self.assertTrue(folder.exists())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def pressure(self, full: float) -> None:
        _ = (self.root / "pressure").write_text(f"some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
                                                f"full avg10={full:.2f} avg60=0.00 avg300=0.00 total=0\n", encoding="utf-8")

    def test_a_walk_waits_on_memory_pressure_then_goes_on(self) -> None:
        # Hand-run walks of these trees drove the box to full memory pressure 70.7: a walk now waits
        # while `full avg10` is over the line, and goes on once it is down.
        folder = self.root / "folder"
        folder.mkdir()
        self.pressure(70.7)
        slept: list[float] = []

        def sleep(seconds: float) -> None:
            slept.append(seconds)
            if seconds == self.m.PRESSURE_SLEEP:
                self.pressure(1.0)  # the pressure falls while the walk waits

        out = io.StringIO()
        self.settle()
        with mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m.time, "sleep", sleep), \
                contextlib.redirect_stdout(out):
            step = self.m.Step("session-tmp", True)
            self.m.clean_folders(step, [str(folder)])
        self.assertEqual(slept.count(self.m.PRESSURE_SLEEP), 1, slept)  # (other code sleeps a millisecond)
        self.assertFalse(folder.exists(), out.getvalue())
        self.assertEqual(step.removed, 1)
        self.assertIn("memory pressure: full avg10 70.7 is over 10; waiting", out.getvalue())
        self.assertIn("memory pressure is down again after 15 s; going on", out.getvalue())

    def test_pressure_past_the_cap_stops_the_step_and_keeps_the_rest(self) -> None:
        for case in ("folders", "stale-tmp"):
            with self.subTest(case=case):
                self.m = load_agent_clean()  # a fresh run: its pace and its waiting so far
                live = mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False: self.guard)
                live.start()
                self.addCleanup(live.stop)
                quiet = mock.patch.object(self.m, "disks")
                quiet.start()
                self.addCleanup(quiet.stop)
                self.pressure(1.0)
                base = self.root / case
                first, second = base / "a", base / "b"
                for d in (first, second):
                    d.mkdir(parents=True)
                    _ = (d / "f").write_text("x", encoding="utf-8")
                real_remove, real_unlink = self.m.remove, os.unlink

                def remove_then_press(*args: Any, **kwargs: Any) -> Any:
                    done = real_remove(*args, **kwargs)
                    self.pressure(70.7)  # the pressure rises after the first removal
                    return done

                def unlink_then_press(path: Any, *args: Any, **kwargs: Any) -> None:
                    real_unlink(path, *args, **kwargs)
                    self.pressure(70.7)

                out = io.StringIO()
                self.settle()
                with mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m, "PRESSURE_WAIT", 30), \
                        mock.patch.object(self.m.time, "sleep", lambda seconds: None), contextlib.redirect_stdout(out):
                    if case == "folders":
                        with mock.patch.object(self.m, "remove", side_effect=remove_then_press):
                            step = self.m.Step("session-tmp", True)
                            self.m.clean_folders(step, [str(first), str(second)])
                    else:
                        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(base)}), \
                                mock.patch.object(self.m.os, "unlink", side_effect=unlink_then_press):
                            step = self.m.Step("stale-tmp", True)
                            self.m.step_stale_tmp(step)
                said = out.getvalue()
                self.assertEqual(step.removed, 1, said)
                self.assertTrue(self.m.PACER.paused, said)
                self.assertIn("paused out on memory pressure: full avg10 70.7 is over 10 after 30 s of waiting", said)
                self.assertIn("paused out on memory pressure", said.splitlines()[-1])
                left = [d for d in (first, second) if (d / "f").exists()]
                self.assertEqual(len(left), 1, said)

    def test_the_read_after_the_rename_is_held_to_the_floors(self) -> None:
        # Sol's review of 7792a501: the read after the rename skipped the floors: one process and one
        # open file passed floors of 1,000 and 10,000.
        folder = self.root / "folder"
        folder.mkdir()
        loaded = load_agent_clean()

        def reads(step: Any, quiet: bool = False) -> Any:
            if not quiet:
                return self.guard
            # A complete, empty scan (host and containers stubbed), so the floor alone stops the step.
            with mock.patch.object(loaded, "ROOT", True), mock.patch.object(loaded, "MIN_PROCESSES", 10**9), \
                    mock.patch.object(loaded, "scan_host", lambda scan: None), \
                    mock.patch.object(loaded, "scan_boxes", lambda scan: None):
                return loaded.live_read(step, quiet=True)

        with mock.patch.object(self.m, "live_read", side_effect=reads):
            step = self.folders(folder)
        self.assertTrue(folder.exists())
        self.assertTrue(step.stopped)
        self.assertFalse(step.ok)
        self.assertEqual(step.removed, 0)

    def test_a_walk_that_ends_past_its_limit_keeps_the_folder(self) -> None:
        # Sol's review of 2461c423: a last lstat that ended at 121 s gave no reason to keep the entry.
        entry = self.root / "entry"
        entry.mkdir()
        _ = (entry / "last").write_text("x", encoding="utf-8")
        real_lstat = os.lstat

        def slow_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            found = real_lstat(path, *args, **kwargs)
            if str(path).endswith("last"):
                time.sleep(1.2)
            return found

        with mock.patch.object(self.m.os, "lstat", slow_lstat):
            why, _, _ = self.m.walk_folder(str(entry), None, None, 1)
        self.assertEqual(why, ("unknown", "the walk of it did not finish in 1 s"))

    def test_a_pressure_it_cannot_read_counts_as_over_the_line(self) -> None:
        # Sol's check of 8d297b71: a missing, unreadable, malformed or NaN pressure file read as clear.
        bad = {"missing": None, "malformed": "full avg10=x\n", "no full line": "some avg10=0.00\n",
               "not a number": "full avg10=nan avg60=0.00 avg300=0.00 total=0\n",
               # Sol's check of f86563fb: -1 and -inf read as low. Only a finite share from 0 to 100 counts.
               "negative": "full avg10=-1 avg60=0.00 avg300=0.00 total=0\n",
               "minus infinity": "full avg10=-inf avg60=0.00 avg300=0.00 total=0\n",
               "over 100": "full avg10=101 avg60=0.00 avg300=0.00 total=0\n"}
        for case, text in bad.items():
            with self.subTest(case=case):
                self.m = load_agent_clean()  # a fresh run: its pace and its waiting so far
                live = mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False: self.guard)
                live.start()
                self.addCleanup(live.stop)
                folder = self.root / f"bad-{len(text or '')}-{case.replace(' ', '-')}"
                folder.mkdir()
                pressure = self.root / "pressure"
                pressure.unlink()
                if text is not None:
                    _ = pressure.write_text(text, encoding="utf-8")
                slept: list[float] = []
                out = io.StringIO()
                self.settle()
                with mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m, "PRESSURE_WAIT", 30), \
                        mock.patch.object(self.m.time, "sleep", slept.append), mock.patch.object(self.m, "disks"), \
                        contextlib.redirect_stdout(out):
                    step = self.m.Step("session-tmp", True)
                    self.m.clean_folders(step, [str(folder)])
                said = out.getvalue()
                self.assertTrue(folder.exists(), said)
                self.assertEqual(step.removed, 0, said)
                self.assertEqual(slept.count(self.m.PRESSURE_SLEEP), 2, said)  # it waited, then stopped at the cap
                self.assertEqual(said.count("taking it as over 10"), 1, said)  # the read error is said once
                self.assertIn("paused out on memory pressure: full avg10 unreadable is over 10 after 30 s", said)
                self.pressure(0.0)

    def test_a_spent_wait_ends_the_run_and_tells(self) -> None:
        # Sol's check of 8d297b71: main cleared the pause between steps, so stale-tmp deleted on, two
        # entries after session-tmp's cap ran out, with full avg10 still at 70.7.
        log = self.root / "log.jsonl"
        ran: list[str] = []

        def walking(step: Any) -> None:
            ran.append(step.name)
            for _ in range(3):
                if not self.m.PACER.tick():
                    return

        self.pressure(70.7)
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_LOG": str(log), "AGENT_CLEAN_NOTIFY": "1"}), \
                mock.patch.dict(self.m.STEPS, {"session-tmp": walking, "stale-tmp": walking}), \
                mock.patch.object(self.m, "tell", return_value=True) as tell, mock.patch.object(self.m, "ROOT", True), \
                mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m, "PRESSURE_WAIT", 0):
            code = self.m.main(["session-tmp", "stale-tmp", "--apply"])
        self.assertEqual(code, 1)
        self.assertEqual(ran, ["session-tmp"])
        line = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual([(s["step"], s["paused"], s["error"]) for s in line["steps"]],
                         [("session-tmp", True, "paused out on memory pressure")])
        tell.assert_called_once()
        self.assertIn("session-tmp (paused out on memory pressure) failed", tell.call_args.args[0])

    def test_a_step_that_raises_still_logs_and_tells(self) -> None:
        # Sol's review of 2b28d28f: a run that raised wrote no log line and sent no notice.
        log = self.root / "log.jsonl"

        def crashing(step: Any) -> None:
            raise OSError("a live process's stat failed")

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_LOG": str(log), "AGENT_CLEAN_NOTIFY": "1"}), \
                mock.patch.dict(self.m.STEPS, {"session-tmp": crashing}), \
                mock.patch.object(self.m, "tell", return_value=True) as tell, \
                mock.patch.object(self.m, "ROOT", True):
            code = self.m.main(["session-tmp", "--apply"])
        self.assertEqual(code, 1)
        line = json.loads(log.read_text(encoding="utf-8"))
        self.assertFalse(line["ok"])
        self.assertEqual(line["steps"][0]["error"], "OSError: a live process's stat failed")
        tell.assert_called_once()
        self.assertIn("session-tmp (OSError: a live process's stat failed) failed", tell.call_args.args[0])


if __name__ == "__main__":
    _ = unittest.main()
