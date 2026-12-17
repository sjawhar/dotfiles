#!/usr/bin/env python3
"""devbox/agent-clean: the disk cleanup an agent runs by hand, which keeps whatever it cannot prove free.

Each step removes only what no process holds and what holds no work, and every check fails closed: a
scan of the processes that cannot read a live process whole, a container scan that fails or does not
finish, a Docker query that fails, a pid file that cannot be read, or a git or jj check that fails,
keeps what it was about and fails the run.

Technique: the real script, run with its roots pointed at a scratch tree and HOME there too. `docker`
is a stub driven by STUB_* variables that logs each call; its `exec` can run the script's in-container
scan for real against this machine's /proc, with a PATH the test chooses. A process that holds a path
is a real `sleep` or Python process; a process the scan cannot read, a zombie, a Go build or a Bazel
server is a directory of a scratch /proc (AGENT_CLEAN_PROC).
"""

from __future__ import annotations

import importlib.machinery
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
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
    "ps -q")
        fail ps
        # STUB_DOCKER_PS_HOOK runs at the STUB_DOCKER_PS_HOOK_AT-th `docker ps -q`: between two scans.
        n=$(($(cat "$STUB_LOG.ps" 2>/dev/null || echo 0) + 1)); echo "$n" >"$STUB_LOG.ps"
        [[ "$n" != "${STUB_DOCKER_PS_HOOK_AT:-0}" ]] || sh -c "$STUB_DOCKER_PS_HOOK"
        printf '%s\n' ${STUB_DOCKER_PS:-} ;;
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


SUDO = sudo_works()


def load_agent_clean() -> Any:
    """The script as a module, as this user."""
    loader = importlib.machinery.SourceFileLoader("agent_clean", str(SCRIPT))
    module: Any = types.ModuleType(loader.name)
    loader.exec_module(module)
    return module


def userns_works() -> bool:
    """Can this user be root in a user namespace of its own (`unshare -r`)?"""
    return shutil.which("unshare") is not None and subprocess.run(
        ["unshare", "-r", "true"], capture_output=True, check=False).returncode == 0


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
            # A run as root leaves root-owned files; this runs before the cleanup above.
            self.addCleanup(subprocess.run, ["sudo", "-n", "rm", "-rf", "--", str(self.root)], check=False)
        self.home = self.root / "home"
        self.home.mkdir()
        stubs = self.root / "bin"
        stubs.mkdir()
        docker = stubs / "docker"
        _ = docker.write_text(DOCKER_STUB, encoding="utf-8")
        docker.chmod(0o755)
        self.log = self.root / "docker.log"
        self.env = {"PATH": f"{stubs}:{os.environ['PATH']}", "HOME": str(self.home), "USER": os.environ.get("USER", "u"),
                    "STUB_LOG": str(self.log), "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C",
                    "AGENT_CLEAN_GO_ROOTS": "", "AGENT_CLEAN_BAZEL_ROOTS": "", "AGENT_CLEAN_BUCK_ROOTS": "",
                    "AGENT_CLEAN_WORKTREE_ROOTS": "", "AGENT_CLEAN_TEMP_ROOTS": ""}

    def clean(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """The script with ARGS: as this user, or as root through `sudo -n` when it removes (--apply
        needs root), skipping the test where sudo does not work."""
        if "--apply" in args and not IS_ROOT:
            return self.as_root(*args, **extra)
        return subprocess.run([sys.executable, str(SCRIPT), *args], env={**self.env, **extra}, capture_output=True,
                              text=True, timeout=300, check=False)

    def as_root(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        if not SUDO:
            self.skipTest("needs `sudo -n`: --apply and a root scan need root")
        env = {**self.env, **extra}
        return subprocess.run(["sudo", "-n", "env", *(f"{k}={v}" for k, v in env.items()), sys.executable, str(SCRIPT),
                               *args], capture_output=True, text=True, timeout=600, check=False)

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def hold(self, path: Path, how: str) -> None:
        """A real process that holds PATH: as its working directory, or with a file in it open."""
        if how == "cwd":
            p = subprocess.Popen(["sleep", "120"], cwd=path)
        else:
            p = subprocess.Popen([sys.executable, "-c", "import sys, time; f = open(sys.argv[1]); time.sleep(120)", str(path)])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        target = str(path)
        for _ in range(100):
            fd_dir = Path(f"/proc/{p.pid}/fd")
            links = [os.readlink(fd_dir / f) for f in os.listdir(fd_dir)] if fd_dir.exists() else []
            if os.readlink(f"/proc/{p.pid}/cwd") == target or target in links:
                return
            time.sleep(0.05)
        self.fail(f"the holder never held {path}")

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

    # --- temp ----------------------------------------------------------------------------------

    def temp_root(self) -> Path:
        tmp = self.root / "tmp"
        tmp.mkdir()
        self.env["AGENT_CLEAN_TEMP_ROOTS"] = str(tmp)
        return tmp

    def test_temp_removes_an_old_entry_and_keeps_owned_fresh_and_held_ones(self) -> None:
        tmp = self.temp_root()
        for name in ("old", "owned", "held"):
            (tmp / name).mkdir()
            _ = (tmp / name / "f").write_text("x", encoding="utf-8")
        _ = (tmp / "owned" / "OWNER").write_text("01a00000-0000-0000-0000-000000000000\n", encoding="utf-8")
        self.hold(tmp / "held", "cwd")
        r = self.clean("--apply", "temp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((tmp / "old").exists(), r.stdout)
        self.assertTrue((tmp / "owned").exists(), r.stdout)
        self.assertTrue((tmp / "held").exists(), r.stdout)
        self.assertIn(f"keep {tmp}/owned: it has an OWNER file", r.stdout)
        self.assertIn(f"keep {tmp}/held: a process holds {tmp}/held", r.stdout)
        (tmp / "new").mkdir()
        r = self.clean("--apply", "temp")
        self.assertTrue((tmp / "new").exists(), r.stdout)
        self.assertIn(f"keep {tmp}/new: {tmp}/new changed in the last 48 h", r.stdout)

    def test_temp_keeps_an_entry_a_process_has_a_file_open_in(self) -> None:
        tmp = self.temp_root()
        (tmp / "open").mkdir()
        _ = (tmp / "open" / "f").write_text("x", encoding="utf-8")
        age = self.aged()
        self.hold(tmp / "open" / "f", "file")
        r = self.clean("--apply", "temp", **age)
        self.assertTrue((tmp / "open").exists(), r.stdout)
        self.assertIn(f"a process holds {tmp}/open/f", r.stdout)

    def test_temp_keeps_a_repository_with_work_in_it(self) -> None:
        # Sol's review of b21d8881: a fixture with an unpushed commit and an untracked file was deleted.
        tmp = self.temp_root()
        unpushed = self.pushed_clone(tmp / "unpushed" / "repo")
        _ = (unpushed / "b.txt").write_text("b\n", encoding="utf-8")
        _ = self.git("add", "b.txt", cwd=unpushed)
        _ = self.git("commit", "-qm", "b", cwd=unpushed)
        untracked = self.pushed_clone(tmp / "untracked")
        _ = (untracked / "new.txt").write_text("new\n", encoding="utf-8")
        stashed = self.pushed_clone(tmp / "stashed")
        _ = (stashed / "a.txt").write_text("changed\n", encoding="utf-8")
        _ = self.git("stash", "-q", cwd=stashed)
        branch = self.pushed_clone(tmp / "branch")
        _ = self.git("checkout", "-qb", "side", cwd=branch)
        _ = self.git("commit", "-q", "--allow-empty", "-m", "side", cwd=branch)
        _ = self.git("checkout", "-q", "main", cwd=branch)
        unborn = tmp / "unborn"
        unborn.mkdir()
        _ = self.git("init", "-q", cwd=unborn)
        clean = self.pushed_clone(tmp / "clean")
        r = self.clean("--apply", "temp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for kept, why in ((tmp / "unpushed", "HEAD has commits no remote branch has"),
                          (untracked, "it has uncommitted changes or untracked files"),
                          (stashed, "it has a stash"),
                          (branch, "a local branch has commits no remote branch has"),
                          (unborn, "failed in")):
            self.assertTrue(kept.exists(), r.stdout)
            self.assertRegex(r.stdout, f"keep {kept}: .*{why}")
        self.assertFalse(clean.exists(), r.stdout)

    @unittest.skipUnless(shutil.which("jj"), "needs jj")
    def test_temp_keeps_a_jj_workspace_with_a_change_no_remote_has(self) -> None:
        tmp = self.temp_root()
        work = tmp / "jj"
        work.mkdir()
        _ = subprocess.run(["jj", "git", "init", str(work)], env={**self.env, "JJ_USER": "t", "JJ_EMAIL": "t@example.com"},
                           capture_output=True, check=True)
        _ = (work / "a.txt").write_text("a\n", encoding="utf-8")
        r = self.clean("--apply", "temp", **self.aged())
        self.assertTrue(work.exists(), r.stdout)
        self.assertRegex(r.stdout, f"keep {work}: .*jj")

    def test_temp_removes_in_counted_batches(self) -> None:
        tmp = self.temp_root()
        for name in ("a", "b", "c"):
            (tmp / name).mkdir()
        r = self.clean("--apply", "temp", AGENT_CLEAN_BATCH="2", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("temp: 2 of 3 looked at, 2 removed", r.stdout)
        self.assertIn("temp: 3 of 3 looked at, 3 removed", r.stdout)
        self.assertIn(f"temp: 3 of 3 entries of {tmp} removed", r.stdout)
        self.assertEqual(list(tmp.iterdir()), [])

    def test_a_dry_run_removes_nothing(self) -> None:
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        r = self.clean("temp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"would remove {tmp}/old", r.stdout)
        self.assertTrue((tmp / "old").exists())

    # --- the process scans fail closed ---------------------------------------------------------

    def test_a_live_process_of_this_user_that_cannot_be_read_keeps_everything(self) -> None:
        # Sol's review of b21d8881: failed scan streams were accepted as a finished scan.
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        proc = self.fake_proc(4242, fd="broken")
        r = self.clean("temp", AGENT_CLEAN_PROC=str(proc), **self.aged())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue((tmp / "old").exists(), r.stdout)
        self.assertIn("process 4242, this user's, could not be read whole", r.stdout)
        self.assertIn("the scan of what processes hold is not complete", r.stdout)

    @unittest.skipIf(IS_ROOT, "root reads every directory")
    def test_a_dry_run_names_a_process_the_kernel_keeps_from_this_user(self) -> None:
        # A process of this user with capabilities it lacks, or one that is not dumpable: the kernel
        # refuses its /proc entries to this user. A dry run names it and holds its arguments; only a
        # root run, which reads it whole, may remove anything.
        tmp = self.temp_root()
        for name in ("named", "free"):
            (tmp / name).mkdir()
        proc = self.fake_proc(4242, comm="capped", cmdline=f"capped\0--dir={tmp}/named\0".encode(), fd="protected")
        r = self.clean("temp", AGENT_CLEAN_PROC=str(proc), **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("the kernel does not let this user read what these processes of its own hold, "
                      "beyond their arguments: 4242 (capped)", r.stdout)
        self.assertIn(f"keep {tmp}/named: a process holds {tmp}/named", r.stdout)
        self.assertIn(f"would remove {tmp}/free", r.stdout)

    def test_a_process_that_exited_while_it_was_read_is_not_a_failure(self) -> None:
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        proc = self.fake_proc(4242, state="Z", fd="broken")
        r = self.clean("temp", AGENT_CLEAN_PROC=str(proc), **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"would remove {tmp}/old", r.stdout)

    def test_a_kernel_thread_has_no_executable_and_that_is_no_failure(self) -> None:
        # Root sees kernel threads, whose exe link is absent (ENOENT) and whose environment cannot be
        # read (ESRCH, the runner's 118 of them at c12d1e81): one is skipped; another process's is a failure.
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        age = self.aged()
        for flags, code in ((0x00200040, 0), (0x00000040, 1)):
            with self.subTest(flags=hex(flags)):
                proc = self.fake_proc(4242)
                (proc / "4242" / "exe").unlink()
                _ = (proc / "4242" / "stat").write_text(f"4242 (kworker/0:1) S 2 0 0 0 -1 {flags} 0 0\n", encoding="utf-8")
                r = self.clean("temp", AGENT_CLEAN_PROC=str(proc), **age)
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                shutil.rmtree(proc)

    @unittest.skipUnless(userns_works(), "needs `unshare -r` to be root without sudo")
    def test_as_root_a_live_process_it_cannot_read_keeps_everything(self) -> None:
        # Root reads every /proc entry, so there a permission error is a failed read, not the
        # kernel's boundary. Root of a user namespace of its own is refused the processes of other
        # users outside it, as real root never is.
        if all(os.stat(f"/proc/{p}").st_uid == os.getuid() for p in os.listdir("/proc") if p.isdigit()):
            self.skipTest("every process here is this user's")
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        r = subprocess.run(["unshare", "-r", sys.executable, str(SCRIPT), "--apply", "temp"],
                           env={**self.env, **self.aged()}, capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue((tmp / "old").exists(), r.stdout)
        self.assertRegex(r.stdout, r"process \d+ could not be read whole: \[Errno 13\]")
        self.assertIn("the scan of what processes hold is not complete", r.stdout)

    @unittest.skipUnless(sudo_works(), "needs `sudo -n` to run as root")
    def test_as_root_every_process_is_read_and_a_kernel_thread_is_no_failure(self) -> None:
        src = self.root / "src"
        free, held = src / "a" / "buck-out", src / "b" / "buck-out"
        for out in (free, held):
            (out / "v2").mkdir(parents=True)
            _ = (out / "v2" / "db").write_text("x", encoding="utf-8")
        self.hold(held / "v2" / "db", "file")
        env = {**self.env, "AGENT_CLEAN_BUCK_ROOTS": str(src)}
        r = subprocess.run(["sudo", "-n", "env", *(f"{k}={v}" for k, v in env.items()), sys.executable, str(SCRIPT),
                            "--apply", "buck2"], capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("cannot tell what holds what", r.stdout)
        self.assertFalse(free.exists(), r.stdout)
        self.assertIn(f"keep {held}: a process holds {held}/v2/db", r.stdout)

    def test_a_container_scan_that_fails_or_does_not_finish_keeps_everything(self) -> None:
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        age = self.aged()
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
                r = self.clean("temp", **age, **extra)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertTrue((tmp / "old").exists(), r.stdout)
                self.assertIn(said, r.stdout)

    def test_the_container_scan_fails_on_a_missing_tool_and_on_a_process_it_cannot_read(self) -> None:
        # The real in-container scan, run here: without readlink it says so; as this user, every other
        # user's live process is one it cannot read.
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        age = self.aged()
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
                r = self.clean("temp", STUB_DOCKER_PS="c1", STUB_DOCKER_EXEC_REAL="1",
                               STUB_DOCKER_EXEC_PATH=path, **age)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertTrue((tmp / "old").exists(), r.stdout)
                self.assertIn(said, r.stdout)

    def test_what_a_box_uses_or_has_bound_in_is_kept(self) -> None:
        tmp = self.temp_root()
        names = ("used", "bound", "parent-bound", "run,1", "with space", "run-2026-12-16T10:00:00Z", "ssh-AbCdEf")
        for name in names:
            (tmp / name / "sub").mkdir(parents=True)
        age = self.aged()
        # A box process's working directory, open file and bound socket are whole paths: a comma, a
        # space or a colon in a name does not cut them.
        out = (f"C {tmp}/run,1/sub\\nF {tmp}/with space/sub/f\\nC {tmp}/run-2026-12-16T10:00:00Z\\nF {tmp}/used/sub/file\\n"
               f"U {tmp}/ssh-AbCdEf/agent.1\\nT TMPDIR=/elsewhere\\nAGENT-CLEAN-DONE\\n")
        r = self.clean("--apply", "temp", STUB_DOCKER_PS="c1",
                       STUB_DOCKER_MOUNTS=json.dumps([{"Source": str(tmp / "bound")}, {"Source": str(tmp)}]),
                       STUB_DOCKER_EXEC_OUT=out, **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in names[:2] + names[3:]:
            self.assertTrue((tmp / name).exists(), (name, r.stdout))
        # A box that has the whole root bound uses no entry of it by that alone.
        self.assertFalse((tmp / "parent-bound").exists(), r.stdout)
        r = self.clean("--apply", "temp", STUB_DOCKER_PS="c1", STUB_DOCKER_EXEC_OUT=f"{tmp}/used\\nAGENT-CLEAN-DONE\\n")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("the scan inside c1 is not complete: a line it cannot read", r.stdout)

    def test_a_live_unix_socket_keeps_its_directory(self) -> None:
        # A socket shows in a process's fds only as socket:[inode]; ssh-agent's ssh-XXXX/agent.N was removed.
        tmp = self.temp_root()
        d = tmp / "ssh-AbCdEf"
        d.mkdir()
        # The path comes on stdin, so neither the listener's arguments nor its environment name it.
        code = ("import socket, sys, time; s = socket.socket(socket.AF_UNIX); s.bind(sys.stdin.readline().strip());"
                " s.listen(); time.sleep(120)")
        p = subprocess.Popen([sys.executable, "-c", code], cwd="/", stdin=subprocess.PIPE, text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        assert p.stdin is not None
        _ = p.stdin.write(f"{d}/agent.1\n")
        p.stdin.flush()
        for _ in range(100):
            if (d / "agent.1").exists():
                break
            time.sleep(0.05)
        r = self.clean("temp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(d.exists(), r.stdout)
        self.assertIn(f"keep {d}: a process holds {d}/agent.1", r.stdout)

    def test_a_thread_keeps_what_it_holds_after_its_main_thread_exits(self) -> None:
        tmp = self.temp_root()
        d = tmp / "held-by-thread"
        d.mkdir()
        _ = (d / "f").write_text("x", encoding="utf-8")
        age = self.aged()
        code = ("import ctypes, os, sys, threading, time\n"
                "def work():\n    os.chdir(sys.argv[1]); f = open('f'); time.sleep(120)\n"
                "threading.Thread(target=work).start(); time.sleep(0.5)\n"
                "ctypes.CDLL(None).pthread_exit(None)\n")
        p = subprocess.Popen([sys.executable, "-c", code, str(d)], cwd="/")
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        state = ""
        for _ in range(100):
            state = Path(f"/proc/{p.pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
            if state == "Z":
                break
            time.sleep(0.05)
        self.assertEqual(state, "Z", "the main thread did not exit")
        r = self.clean("temp", **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(d.exists(), r.stdout)
        self.assertIn(f"keep {d}: a process holds {d}", r.stdout)

    @unittest.skipIf(IS_ROOT, "root reads every file")
    def test_a_process_whose_state_cannot_be_read_is_a_problem_not_a_traceback(self) -> None:
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        proc = self.fake_proc(4242)
        (proc / "4242" / "stat").chmod(0)
        self.addCleanup((proc / "4242" / "stat").chmod, 0o644)
        r = self.clean("temp", AGENT_CLEAN_PROC=str(proc), **self.aged())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("cannot read the state of process 4242", r.stdout)
        self.assertTrue((tmp / "old").exists(), r.stdout)

    def test_temp_checks_each_entry_again_just_before_its_removal(self) -> None:
        # Sol's review of 2461c423: an untracked file made in a clean, pushed repository between the
        # scans was deleted, since the batch rescan read only the processes.
        tmp = self.temp_root()
        (tmp / "a").mkdir()
        repo = self.pushed_clone(tmp / "b" / "repo")
        age = self.aged()
        # At the second scan (the one before the second batch), new work lands in b. The hook is a
        # script, so no process's arguments or environment name b.
        hook = self.root / "hook.sh"
        _ = hook.write_text(f"echo new >'{repo}/new.txt'\n", encoding="utf-8")
        r = self.clean("temp", AGENT_CLEAN_BATCH="1", STUB_DOCKER_PS_HOOK_AT="2", STUB_DOCKER_PS_HOOK=f"sh {hook}", **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"would remove {tmp}/a", r.stdout)
        self.assertNotIn(f"would remove {tmp}/b", r.stdout)
        self.assertRegex(r.stdout, f"keep {tmp}/b: ")
        self.assertEqual(self.calls().count("ps -q --no-trunc"), 2, self.calls())

    def test_a_thread_with_an_fd_table_of_its_own_keeps_what_it_has_open(self) -> None:
        # Sol's review of 2461c423: a worker thread that unshared its fd table held a file unseen. Sol's
        # re-review of 4b7b3815: the path was in the process's arguments, which held it alone, so the
        # test did not need the worker's fds. It now comes on stdin.
        tmp = self.temp_root()
        d = tmp / "held-by-a-thread"
        d.mkdir()
        _ = (d / "f").write_text("x", encoding="utf-8")
        age = self.aged()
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
        _ = p.stdin.write(f"{d / 'f'}\n")
        p.stdin.flush()
        said = p.stdout.readline().strip()
        if said == "no unshare":
            self.skipTest("this machine refuses unshare(CLONE_FILES)")
        self.assertEqual(said, "ok")
        self.assertNotIn(str(d), Path(f"/proc/{p.pid}/cmdline").read_text(encoding="utf-8", errors="replace"))
        self.assertNotIn(str(d), Path(f"/proc/{p.pid}/environ").read_text(encoding="utf-8", errors="replace"))
        r = self.clean("temp", **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {d}: a process holds {d}/f", r.stdout)
        # The control: with each thread taken to share its process's fd table, so no worker's table is
        # read, nothing holds the file.
        m = load_agent_clean()

        def held(shares: Any) -> bool:
            scan = m.Scan()
            with mock.patch.object(m, "shares_files", shares):
                m.scan_host(scan)
            scan.finish()
            return scan.user_of(str(d / "f")) is not None

        self.assertTrue(held(m.shares_files))
        self.assertFalse(held(lambda pid, tid: True))

    def test_a_path_in_arguments_or_environment_is_held_whole(self) -> None:
        # Sol's review of 2461c423: an argument naming `with space`, and an environment value naming
        # `active,session`, were cut at the space and the comma, and their folders deleted.
        tmp = self.temp_root()
        for name in ("with space", "active,session", "free"):
            (tmp / name).mkdir()
        age = self.aged()
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", str(tmp / "with space")], cwd="/",
                             env={**os.environ, "SESSION_DIRS": f"/elsewhere:{tmp}/active,session"})
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        for _ in range(100):
            if b"active,session" in Path(f"/proc/{p.pid}/environ").read_bytes():
                break
            time.sleep(0.05)
        r = self.clean("temp", **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {tmp}/with space: a process holds {tmp}/with space", r.stdout)
        self.assertIn(f"keep {tmp}/active,session: a process holds {tmp}/active,session", r.stdout)
        self.assertIn(f"would remove {tmp}/free", r.stdout)

    def test_a_box_path_counts_through_its_mount(self) -> None:
        # Sol's review of 2461c423: with the host's folder bound at /workspace, a box process in
        # /workspace/used did not keep the host's entry.
        tmp = self.temp_root()
        for name in ("used", "free"):
            (tmp / name).mkdir()
        r = self.clean("temp", STUB_DOCKER_PS="c1",
                       STUB_DOCKER_MOUNTS=json.dumps([{"Source": str(tmp), "Destination": "/workspace"},
                                                      {"Source": "/elsewhere", "Destination": "/workspace/free"}]),
                       STUB_DOCKER_EXEC_OUT="C /workspace/used\\nAGENT-CLEAN-DONE\\n", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {tmp}/used: a process holds {tmp}/used", r.stdout)
        self.assertIn(f"would remove {tmp}/free", r.stdout)

    def test_the_box_scan_is_incomplete_when_a_state_or_a_thread_cannot_be_read(self) -> None:
        # Sol's review of 2461c423: a box process whose stat could not be read was taken for gone. Sol's
        # re-review of 4b7b3815: a live thread whose working directory could not be read, or whose
        # state read as unreadable, was passed over, and no thread's root was read at all.
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        age = self.aged()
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
                r = self.as_root("temp", STUB_DOCKER_PS="c1", STUB_DOCKER_EXEC_REAL="1", STUB_DOCKER_EXEC_PATH=str(tools),
                                 **age)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertRegex(r.stdout, f"the scan inside c1 is not complete: AGENT-CLEAN-ERR {said}")
                self.assertTrue((tmp / "old").exists(), r.stdout)

    def test_a_thread_with_a_root_of_its_own_keeps_it(self) -> None:
        # Sol's re-review of 4b7b3815: a thread that unshared its filesystem attributes and chrooted
        # held its root unseen, on the host and in a box.
        tmp = self.temp_root()
        d = tmp / "chroot-of-a-thread"
        d.mkdir()
        age = self.aged()
        if not SUDO:
            self.skipTest("needs `sudo -n`: chroot needs root")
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
        _ = p.stdin.write(f"{d}\n")
        p.stdin.flush()
        said = p.stdout.readline().strip()
        if said == "no unshare":
            self.skipTest("this machine refuses unshare(CLONE_FS)")
        self.assertEqual(said, "ok")
        r = self.as_root("temp", **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {d}: a process holds {d}", r.stdout)
        # The scan a box runs, run here as root against this machine's /proc, names the thread's root.
        box = subprocess.run(["sudo", "-n", "sh", "-c", load_agent_clean().BOX_SCRIPT], capture_output=True, text=True,
                             timeout=300, check=False)
        self.assertIn(f"C {d}\n", box.stdout)

    def test_apply_needs_root(self) -> None:
        if IS_ROOT:
            self.skipTest("this run is root")
        tmp = self.temp_root()
        (tmp / "old").mkdir()
        r = subprocess.run([sys.executable, str(SCRIPT), "--apply", "temp"], env={**self.env, **self.aged()},
                           capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("run as root (sudo)", r.stderr)
        self.assertTrue((tmp / "old").exists())

    def test_temp_keeps_an_entry_whose_submodule_holds_work(self) -> None:
        # A submodule's .git file leads into the entry's own .git/modules, which goes with the entry.
        tmp = self.temp_root()
        sub_origin = self.pushed_clone(self.root / "subsrc")
        cases = {}
        for case in ("branch-and-stash", "deinitialized"):
            parent = self.pushed_clone(tmp / case / f"parent-{case}")
            _ = self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "sub", cwd=parent)
            _ = self.git("commit", "-qm", "sub", cwd=parent)
            _ = self.git("push", "-q", "origin", "HEAD:main", cwd=parent)
            sub = parent / "sub"
            _ = self.git("checkout", "-qb", "feature", cwd=sub)
            _ = self.git("commit", "-q", "--allow-empty", "-m", "feature work", cwd=sub)
            _ = self.git("checkout", "-q", "--detach", "origin/main", cwd=sub)
            cases[case] = parent
        _ = (cases["branch-and-stash"] / "sub" / "a.txt").write_text("stashed\n", encoding="utf-8")
        _ = self.git("stash", "-q", cwd=cases["branch-and-stash"] / "sub")
        # `git submodule deinit` takes the worktree and leaves the repository in .git/modules.
        _ = self.git("submodule", "--quiet", "deinit", "-f", "sub", cwd=cases["deinitialized"])
        r = self.clean("temp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for case, parent in cases.items():
            self.assertTrue(parent.exists(), (case, r.stdout))
        self.assertRegex(r.stdout, f"keep {tmp}/branch-and-stash: .*sub: a local branch has commits no remote branch has")
        self.assertRegex(r.stdout, f"keep {tmp}/deinitialized: .*modules/sub: a local branch has commits no remote branch has")

    @unittest.skipUnless(shutil.which("jj"), "needs jj")
    def test_temp_keeps_a_jj_workspace_with_a_file_too_large_to_snapshot(self) -> None:
        tmp = self.temp_root()
        work = tmp / "jj"
        work.mkdir()
        jj_env = {**self.env, "JJ_USER": "t", "JJ_EMAIL": "t@example.com", "JJ_CONFIG": str(self.root / "jj.toml")}
        _ = (self.root / "jj.toml").write_text("", encoding="utf-8")
        _ = subprocess.run(["jj", "git", "init", "--no-colocate", str(work)], env=jj_env, capture_output=True, check=True)
        _ = (work / "big.bin").write_bytes(os.urandom(2 * 1024 * 1024))
        r = self.clean("temp", **{**self.aged(), "JJ_CONFIG": jj_env["JJ_CONFIG"]})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(work.exists(), r.stdout)
        self.assertIn(f"keep {work}: {work}: jj has not recorded a file in it", r.stdout)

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
        src = self.root / "src"
        free, held = src / "a" / "buck-out", src / "b" / "buck-out"
        for out in (free, held):
            (out / "v2").mkdir(parents=True)
            _ = (out / "v2" / "db").write_text("x", encoding="utf-8")
        self.hold(held / "v2" / "db", "file")
        r = self.clean("--apply", "buck2", AGENT_CLEAN_BUCK_ROOTS=str(src))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(free.exists(), r.stdout)
        self.assertTrue(held.exists(), r.stdout)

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
            scan.add("/run/elsewhere/agent.1")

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
                        scan.add("/run/wrong-namespace/agent.1")
                        return
                    scan.add("/run/elsewhere/agent.1")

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
            scan.add("/run/thread-namespace/agent.1")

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
class WalkDeadline(unittest.TestCase):
    def test_a_walk_that_ends_past_its_limit_keeps_the_entry(self) -> None:
        # Sol's review of 2461c423: a last lstat that ended at 121 s gave no reason to keep the entry.
        m = load_agent_clean()
        with tempfile.TemporaryDirectory() as tmp:
            entry = Path(tmp) / "entry"
            entry.mkdir()
            _ = (entry / "last").write_text("x", encoding="utf-8")
            real_lstat = os.lstat

            def slow_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                found = real_lstat(path, *args, **kwargs)
                if str(path).endswith("last"):
                    time.sleep(1.2)
                return found

            with mock.patch.object(m.os, "lstat", slow_lstat):
                why, _, _ = m.walk_folder(str(entry), None, None, 1)
        self.assertEqual(why, "the walk of it did not finish in 1 s")


if __name__ == "__main__":
    _ = unittest.main()
