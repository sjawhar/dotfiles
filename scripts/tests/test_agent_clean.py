#!/usr/bin/env python3
"""devbox/agent-clean: the disk cleanup of a dev box, which keeps whatever it cannot prove free.

Each step removes only what no process holds and what holds no work, and every check fails closed: a
scan of the processes that cannot read a live process whole, a container scan that fails or does not
finish, a Docker query that fails or a pid file that cannot be read keeps what it was about and fails
the run; a git, jj or fetch call that fails keeps its folder as UNKNOWN.

The steps agent-clean.timer runs that remove folders and files (session-tmp, stale-folders,
stale-tmp) read every process as root and refuse to run otherwise, so their tests run the script
through `sudo -n` (`env` passes the test's settings through it), with the floors of the pass over
/proc set to 1 for a small machine, and are skipped where `sudo -n` does not work. Git there runs as
this user, through runuser. The timer's docker-volumes step reads no /proc, so its tests
(DockerVolumes) call it in this process with ROOT set, and run without sudo.

Technique: the real script, run with its roots pointed at a scratch tree and HOME there too. `docker`
is a stub driven by STUB_* variables that logs each call; its `exec` can run the script's in-container
scan for real against this machine's /proc, with a PATH the test chooses. A process that holds a path
is a real `sleep` or Python process; a process the scan cannot read, a zombie, a Go build or a Bazel
server is a directory of a scratch /proc (AGENT_CLEAN_PROC). A notice goes through this checkout's
scripts/fleet-alert to a stand-in gcloud (gcloud_stub) that records each call.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import glob
import importlib.machinery
import io
import json
import os
import pwd
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, final, override
from unittest import mock

from scripts.tests.envoy_cli_stub import ENVOY_CLI, Listener, envoy_cli_env
from scripts.tests.gcloud_stub import FLEET_ALERT, gcloud_env, published, refusals
from scripts.tests.gcloud_stub import calls as gcloud_calls

SCRIPT = Path(__file__).resolve().parents[2] / "devbox" / "agent-clean"
# Every root setting of the script (its ROOT_SETTINGS): a test sets each, empty unless it names its own,
# so no step it runs reaches a default root (/tmp, ~/.cache) of this machine.
ROOT_SETTINGS = ("AGENT_CLEAN_GO_ROOTS", "AGENT_CLEAN_BAZEL_ROOTS", "AGENT_CLEAN_BUCK_ROOTS", "AGENT_CLEAN_WORKTREE_ROOTS",
                 "AGENT_CLEAN_SESSION_ROOTS", "AGENT_CLEAN_FOLDER_ROOTS", "AGENT_CLEAN_STALE_ROOTS")
# A notice's key names the host as agent-clean does: its short name.
HOST = socket.gethostname().split(".")[0]
IS_ROOT = os.getuid() == 0
ME = pwd.getpwuid(os.getuid()).pw_name
OLD = "2026-01-01T00:00:00.123456789Z"
NEW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
# The lock shims/git puts on every worktree an agent session adds (AGENTC-431).
AGENT_LOCK = "agent session: locked on add (AGENTC-431)"

DOCKER_STUB = r"""#!/bin/bash
echo "$*" >>"$STUB_LOG"
fail() { [[ " ${STUB_DOCKER_FAIL:-} " == *" $1 "* ]] && { echo "stub docker: $1 failed" >&2; exit 1; }; return 0; }
case "$1 $2" in
    "ps -q") fail ps; printf '%s\n' ${STUB_DOCKER_PS:-} ;;
    "ps -aq") fail ps-a; printf '%s\n' ${STUB_DOCKER_PSA:-} ;;
    "image ls") fail image-ls; printf '%s\n' ${STUB_DOCKER_IMAGES:-} ;;
    "image inspect") fail image-inspect; echo "${STUB_DOCKER_IMAGES_JSON:-[]}" ;;
    "image rm") fail image-rm ;;
    "image prune" | "builder prune") ;;
    # The volumes no container uses: STUB_DOCKER_DANGLING, then STUB_DOCKER_DANGLING_AFTER, when set,
    # for every later list (the check right before each removal).
    "volume ls") fail volume-ls
        if [[ $(grep -c '^volume ls' "$STUB_LOG") -gt 1 && -n "${STUB_DOCKER_DANGLING_AFTER+set}" ]]; then
            printf '%s\n' ${STUB_DOCKER_DANGLING_AFTER}
        else
            printf '%s\n' ${STUB_DOCKER_DANGLING:-}
        fi ;;
    # STUB_DOCKER_INSPECT_GONE and STUB_DOCKER_RM_GONE: volumes removed since the list, which Docker
    # answers "no such volume" for, exit 1 (inspect still answers the rest).
    "volume inspect") fail volume-inspect; echo "${STUB_DOCKER_VOLUMES_JSON:-[]}"
        [[ -z "${STUB_DOCKER_INSPECT_GONE:-}" ]] || { printf 'Error: No such volume: %s\n' ${STUB_DOCKER_INSPECT_GONE} >&2; exit 1; } ;;
    "volume rm") fail volume-rm
        [[ " ${STUB_DOCKER_IN_USE:-} " == *" $3 "* ]] && { echo "Error response from daemon: remove $3: volume is in use - [c2]" >&2; exit 1; }
        [[ " ${STUB_DOCKER_RM_GONE:-} " == *" $3 "* ]] && { echo "Error response from daemon: get $3: no such volume" >&2; exit 1; }
        [[ " ${STUB_DOCKER_RM_FAIL:-} " == *" $3 "* ]] && { echo "Error response from daemon: remove $3: input/output error" >&2; exit 1; } ;;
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


@final
class AgentClean(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    log: Path = Path()
    env: dict[str, str] = {}
    gcloud: Path = Path()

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
                    **{name: "" for name in ROOT_SETTINGS}, "AGENT_CLEAN_DISKS": "",
                    # Isolate both the lock and recovery: --apply must not touch host staging leftovers.
                    "AGENT_CLEAN_LOCK": str(self.root / "run-lock" / "run.lock"),
                    "AGENT_CLEAN_STAGING": str(self.root / "staging"),
                    "AGENT_CLEAN_PRESSURE_FILE": str(self.root / "pressure")}
        _ = (self.root / "pressure").write_text(CALM, encoding="utf-8")
        # The stand-in gcloud a notice's fleet-alert publishes to, and its record of each call.
        self.gcloud = self.root / "gcloud"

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
        self.addCleanup(p.wait, CHILD_SECONDS)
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
        """A real process that holds PATH: as its working directory, or with a file in it open. It
        lives until the test's cleanup kills it."""
        if how == "cwd":
            self.started(["sleep", "infinity"], str(path), cwd=path)
        else:
            self.started([sys.executable, "-c", "import sys, threading; f = open(sys.argv[1]); threading.Event().wait()",
                          str(path)], str(path))

    def fake_proc(self, pid: int, state: str = "S", comm: str = "x", cmdline: bytes = b"x\0",
                  fd: str = "dir", *, name: str = "proc", cwd: Path = Path("/"), exe: Path = Path("/"),
                  files: tuple[Path, ...] = (), thread_root: Path | None = None) -> Path:
        """A process of this user, with one thread, in a scratch /proc (ROOT/NAME) that has an empty
        unix socket table; its working directory, executable and open FILES as named. FD "protected"
        makes its fd directory one this user may not list, as the kernel makes it for a process this
        user may not inspect; "broken" makes it a file, a read that fails for any other reason.
        THREAD_ROOT adds a second, live thread whose root is that path, as one that unshared its
        filesystem attributes and chrooted. A row reads this /proc, not the machine's, so what else
        runs on the machine cannot change its answer."""
        proc = self.root / name
        (proc / "net").mkdir(parents=True, exist_ok=True)
        _ = (proc / "net" / "unix").write_text("Num       RefCount Protocol Flags    Type St Inode Path\n", encoding="utf-8")
        d = proc / str(pid)
        # The main thread's own entry, as /proc has one: its state, working directory, root and fds.
        main = d / "task" / str(pid)
        main.mkdir(parents=True)
        for where in (d, main):
            if fd == "broken":
                _ = (where / "fd").write_text("", encoding="utf-8")
            else:
                (where / "fd").mkdir()
                for n, path in enumerate(files, start=3):
                    (where / "fd" / str(n)).symlink_to(path)
            _ = (where / "stat").write_text(f"{pid} ({comm}) {state} 1 1 1\n", encoding="utf-8")
            (where / "cwd").symlink_to(cwd)
            (where / "root").symlink_to("/")
            if fd == "protected":
                (where / "fd").chmod(0)
                self.addCleanup((where / "fd").chmod, 0o755)
        _ = (d / "comm").write_text(comm + "\n", encoding="utf-8")
        _ = (d / "cmdline").write_bytes(cmdline)
        _ = (d / "environ").write_bytes(b"")
        _ = (d / "maps").write_text("", encoding="utf-8")
        (d / "exe").symlink_to(exe)
        if thread_root is not None:
            task = d / "task" / str(pid + 1)
            (task / "fd").mkdir(parents=True)
            _ = (task / "stat").write_text(f"{pid + 1} ({comm}) S 1 1 1\n", encoding="utf-8")
            (task / "cwd").symlink_to("/")
            (task / "root").symlink_to(thread_root)
        return proc

    def workspace_process_scan(self, workspace: Path, how: str, *, follow_workspace: bool = True,
                               directory: str = "sub", filename: str = "open") -> Any:
        """Scan one synthetic process whose cwd, root or open file is inside WORKSPACE."""
        inside = workspace / directory
        inside.mkdir(exist_ok=True)
        file = inside / filename
        _ = file.write_text("x", encoding="utf-8")
        proc = self.fake_proc(4242, name=f"proc-{how}-{follow_workspace}", cwd=inside if how == "cwd" else Path("/"),
                              files=(file,) if how == "file" else (), thread_root=inside if how == "root" else None)
        with mock.patch.dict(os.environ, {**self.env, "AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_PROC_LINKS": ""}):
            m = load_agent_clean()
            scan = m.Scan()
            with mock.patch.object(m, "scan_loop_backing"), contextlib.ExitStack() as stack:
                if not follow_workspace:
                    _ = stack.enter_context(mock.patch.object(m.Scan, "add_workspace"))
                m.scan_host(scan)
            scan.finish()
        return scan

    def test_process_paths_hold_a_jj_workspace_store(self) -> None:
        store = self.root / "store" / ".jj" / "repo"
        store.mkdir(parents=True)
        workspace = self.root / "external"
        (workspace / ".jj").mkdir(parents=True)
        _ = (workspace / ".jj" / "repo").write_text(os.path.relpath(store, workspace / ".jj") + "\n", encoding="utf-8")
        for how in ("cwd", "root", "file"):
            with self.subTest(how=how):
                scan = self.workspace_process_scan(workspace, how)
                self.assertFalse(scan.problems, scan.problems)
                self.assertIsNotNone(scan.user_of(str(store)), how)

    def test_live_workspace_paths_named_deleted_still_hold_their_store(self) -> None:
        store = self.root / "store" / ".jj" / "repo"
        store.mkdir(parents=True)
        workspace = self.root / "external"
        (workspace / ".jj").mkdir(parents=True)
        _ = (workspace / ".jj" / "repo").write_text(os.path.relpath(store, workspace / ".jj") + "\n", encoding="utf-8")
        for how in ("cwd", "root", "file"):
            with self.subTest(how=how):
                directory = "working (deleted)" if how != "file" else "sub"
                filename = "open (deleted)" if how == "file" else "open"
                scan = self.workspace_process_scan(workspace, how, directory=directory, filename=filename)
                held_path = workspace / directory / filename if how == "file" else workspace / directory
                self.assertGreater(os.stat(held_path).st_nlink, 0)
                self.assertFalse(scan.problems, scan.problems)
                self.assertIsNotNone(scan.user_of(str(store)), how)

    def test_live_directory_named_deleted_is_held_by_its_inode(self) -> None:
        directory = self.root / "working (deleted)"
        directory.mkdir()
        scan = self.workspace_process_scan(directory, "cwd", directory=".")
        st = os.stat(directory)
        self.assertGreater(st.st_nlink, 0)
        self.assertFalse(scan.problems, scan.problems)
        self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_real_process_in_directory_named_deleted_holds_its_workspace_store(self) -> None:
        store = self.root / "store" / ".jj" / "repo"
        store.mkdir(parents=True)
        workspace = self.root / "external"
        (workspace / ".jj").mkdir(parents=True)
        _ = (workspace / ".jj" / "repo").write_text(os.path.relpath(store, workspace / ".jj") + "\n", encoding="utf-8")
        inside = workspace / "working (deleted)"
        inside.mkdir()
        process = subprocess.Popen(["sleep", "infinity"], cwd=inside)
        self.addCleanup(process.wait, CHILD_SECONDS)
        self.addCleanup(process.kill)
        link = f"/proc/{process.pid}/cwd"
        name = os.readlink(link)
        self.assertTrue(name.endswith(" (deleted)"), name)
        self.assertGreater(os.stat(link).st_nlink, 0)
        m = load_agent_clean()
        scan = m.Scan()
        scan.add_workspace(name, link, f"/proc/{process.pid}")
        scan.finish()
        self.assertFalse(scan.problems, scan.problems)
        self.assertIsNotNone(scan.user_of(str(store)))

    @unittest.skipUnless(shutil.which("jj"), "needs jj")
    def test_live_renamed_default_jj_workspace_holds_its_store(self) -> None:
        candidates = self.root / "candidates"
        candidates.mkdir()
        store = candidates / "store"
        workspace = self.root / "outside"
        env = {**self.env, "JJ_USER": "test", "JJ_EMAIL": "test@example.com"}
        for args in (["jj", "git", "init", "--colocate", str(store)],
                     ["jj", "-R", str(store), "workspace", "add", "--name", "other", str(workspace)],
                     ["jj", "-R", str(workspace), "workspace", "forget", "default"],
                     ["jj", "-R", str(workspace), "workspace", "rename", "default"]):
            _ = subprocess.run(args, env=env, capture_output=True, text=True, check=True, timeout=60)
        listing = subprocess.run(["jj", "--ignore-working-copy", "-R", str(store), "workspace", "list",
                                  "-T", 'name ++ " " ++ root ++ "\\n"'],
                                 env=env, capture_output=True, text=True, check=True, timeout=60)
        self.assertTrue(listing.stdout.startswith("default "), listing.stdout)
        self.assertTrue((workspace / ".jj" / "repo").is_file())
        control = self.workspace_process_scan(workspace, "cwd", follow_workspace=False)
        self.assertIsNone(control.user_of(str(store / ".jj" / "repo")))
        scan = self.workspace_process_scan(workspace, "cwd")
        self.assertFalse(scan.problems, scan.problems)
        self.assertIsNotNone(scan.user_of(str(store / ".jj" / "repo")))
        future = time.time() + 31 * 86400
        with mock.patch.dict(os.environ, {**self.env, "AGENT_CLEAN_FOLDER_ROOTS": str(candidates)}):
            m = load_agent_clean()
            with mock.patch.object(m, "live_read", return_value=scan), \
                    mock.patch.object(m, "folder_cutoff", return_value=future + 60), \
                    mock.patch.object(m.time, "time", return_value=future), contextlib.redirect_stdout(io.StringIO()):
                step = m.Step("stale-folders", True)
                m.step_stale_folders(step)
        self.assertTrue(store.exists())
        self.assertEqual(step.kept["held"], 1)

    def test_process_paths_hold_a_git_worktrees_common_dir(self) -> None:
        main = self.pushed_clone(self.root / "main")
        workspace = self.root / "external"
        _ = self.git("worktree", "add", "--detach", str(workspace), cwd=main)
        for how in ("cwd", "root", "file"):
            with self.subTest(how=how):
                scan = self.workspace_process_scan(workspace, how)
                self.assertFalse(scan.problems, scan.problems)
                self.assertIsNotNone(scan.user_of(str(main / ".git")), how)

    def test_process_path_holds_a_separate_git_dir_without_commondir(self) -> None:
        common, workspace = self.root / "common.git", self.root / "workspace"
        _ = self.git("init", "--separate-git-dir", str(common), str(workspace), cwd=self.root)
        scan = self.workspace_process_scan(workspace, "cwd")
        self.assertFalse(scan.problems, scan.problems)
        self.assertIsNotNone(scan.user_of(str(common)))

    def test_live_git_worktree_with_missing_commondir_makes_scan_incomplete(self) -> None:
        main = self.pushed_clone(self.root / "main")
        workspace = self.root / "external"
        _ = self.git("worktree", "add", "--detach", str(workspace), cwd=main)
        gitdir = Path((workspace / ".git").read_text(encoding="utf-8").removeprefix("gitdir: ").strip())
        (gitdir / "commondir").unlink()
        scan = self.workspace_process_scan(workspace, "cwd")
        self.assertTrue(any("commondir" in problem for problem in scan.problems), scan.problems)

    def test_process_workspace_lookup_stops_at_the_nearest_marker(self) -> None:
        outer_store, inner_store = self.root / "outer-store", self.root / "inner-store"
        outer_store.mkdir()
        inner_store.mkdir()
        outer, inner = self.root / "outer", self.root / "outer" / "inner"
        for workspace, store in ((outer, outer_store), (inner, inner_store)):
            (workspace / ".jj").mkdir(parents=True)
            _ = (workspace / ".jj" / "repo").write_text(os.path.relpath(store, workspace / ".jj") + "\n",
                                                       encoding="utf-8")
        scan = self.workspace_process_scan(inner, "cwd")
        self.assertFalse(scan.problems, scan.problems)
        self.assertIsNotNone(scan.user_of(str(inner_store)))
        self.assertIsNone(scan.user_of(str(outer_store)))

    def test_unreadable_workspace_pointer_makes_the_process_scan_incomplete(self) -> None:
        workspace = self.root / "workspace"
        (workspace / ".jj").mkdir(parents=True)
        _ = (workspace / ".jj" / "repo").write_text("", encoding="utf-8")
        scan = self.workspace_process_scan(workspace, "cwd")
        self.assertTrue(any("invalid workspace marker" in problem for problem in scan.problems), scan.problems)

    def aged(self) -> dict[str, str]:
        """What the test made so far counts as old, and what it makes after this call as recent, however
        long the run then takes to start: the cutoff is the moment of the call (AGENT_CLEAN_TEMP_BEFORE).
        A file's times come from the kernel's coarse clock, which lags by up to a tick, so the call
        returns only once that clock has passed the moment."""
        moment = time.time()
        time.sleep(0.05)
        return {"AGENT_CLEAN_TEMP_BEFORE": repr(moment)}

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
        self.assertIn("buck2: the read of /proc is not complete", r.stdout)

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
        # read (ESRCH, the runner's 118 of them at c12d1e81): one is skipped, and so is a process that
        # is exiting (PF_EXITING; /proc/341045/exe ENOENT on #502's first run); another's is a failure.
        _ = self.buck_outs("old")
        for flags, code in ((0x00200040, 0), (0x00000044, 0), (0x00000040, 1)):
            with self.subTest(flags=hex(flags)):
                proc = self.fake_proc(4242)
                self.addCleanup(shutil.rmtree, proc, ignore_errors=True)
                (proc / "4242" / "exe").unlink()
                for where in (proc / "4242", proc / "4242" / "task" / "4242"):  # the main thread's own stat too
                    _ = (where / "stat").write_text(f"4242 (kworker/0:1) S 2 0 0 0 -1 {flags} 0 0\n", encoding="utf-8")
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
        self.assertIn("buck2: the read of /proc is not complete", r.stdout)  # live_read stops the step

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_as_root_every_process_is_read_and_a_kernel_thread_is_no_failure(self) -> None:
        outs = self.buck_outs("free", "held")
        self.hold(outs["held"] / "v2" / "db", "file")
        r = self.as_root("--apply", "buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("cannot tell what holds what", r.stdout)
        self.assertFalse(outs["free"].exists(), r.stdout)
        self.assertIn(f"keep {outs['held']}: a process holds {outs['held']}/v2/db", r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_a_process_in_another_mount_namespace_holds_the_host_path_of_its_mount(self) -> None:
        # The docker exec scan is gone: as root the host reads every process, a box's too, and names its
        # paths as the host sees them. Here a process in a mount namespace of its own sits in `inside`,
        # where that namespace binds boxed's buck-out: boxed is kept, as the box's view alone would not.
        outs = self.buck_outs("boxed", "free")
        inside = self.root / "inside"
        inside.mkdir()
        # The process in the namespace names `inside` in its arguments, so the cleanup's pkill finds it.
        p = subprocess.Popen(["sudo", "-n", "unshare", "--mount", "--propagation", "private", "sh", "-c",
                              f"mount --bind '{outs['boxed']}' '{inside}' && cd '{inside}' && echo in && "
                              f"exec '{sys.executable}' -c 'import threading; threading.Event().wait()' '{inside}'"],
                             stdout=subprocess.PIPE, text=True)
        assert p.stdout is not None
        # Cleanups run last first: the pkill ends the child, then the wait, bounded, reaps sudo.
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(subprocess.run, ["sudo", "-n", "pkill", "-f", f"{inside}$"], check=False,
                        timeout=CHILD_SECONDS)
        if p.stdout.readline().strip() != "in":
            self.skipTest("cannot make a mount namespace here")
        r = self.as_root("buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {outs['boxed']}: a process holds {outs['boxed']}", r.stdout)
        self.assertIn(f"would remove {outs['free']}", r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_what_a_process_in_another_mount_namespace_names_through_its_binds_is_held(self) -> None:
        # The reader of 684737ad: what a walk reached was held by the name the kernel gives its handle,
        # but for a handle on a mount of another namespace the kernel builds that name from that
        # namespace's root (fs/d_path.c): a path through a bind only it has was held under its
        # spelling, and the host directory was not held. A thread of another view holds what it
        # reaches by device and inode now. Here a process in a mount namespace of its own, where
        # inside binds SRC, names inside/named/buck-out and ln, a link to inside/linked/buck-out by its
        # absolute path (right only in its namespace); free goes.
        outs = self.buck_outs("named", "linked", "free")
        inside = self.root / "inside"
        inside.mkdir()
        (self.root / "ln").symlink_to(f"{inside}/linked/buck-out")
        code = "import threading; print('in', flush=True); threading.Event().wait()"
        p = subprocess.Popen(["sudo", "-n", "unshare", "--mount", "--propagation", "private", "sh", "-c",
                              f"mount --bind '{self.root / 'src'}' '{inside}' && cd '{self.root}' && "
                              f"exec '{sys.executable}' -c \"{code}\" inside/named/buck-out ln"],
                             stdout=subprocess.PIPE, text=True)
        assert p.stdout is not None
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(subprocess.run, ["sudo", "-n", "pkill", "-f", "inside/named/buck-out"], check=False,
                        timeout=CHILD_SECONDS)
        if p.stdout.readline().strip() != "in":
            self.skipTest("cannot make a mount namespace here")
        r = self.as_root("buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {outs['named']}", r.stdout)
        self.assertIn(f"keep {outs['linked']}", r.stdout)
        self.assertIn(f"would remove {outs['free']}", r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_a_namespace_whose_only_thread_left_is_read_through_the_held_handle(self) -> None:
        # As root, for real: a process in a network namespace of its own binds a socket, the scan's
        # handle is taken while it is there, then it goes back to the host's namespace keeping the
        # socket, so no thread is in its namespace. A child of the scan joins it through the handle
        # and reads its table: the socket's path is held, and the read is complete.
        helper = self.root / "held_netns.py"
        _ = helper.write_text(HELD_NETNS, encoding="utf-8")
        sock = self.root / "agent.sock"
        r = subprocess.run(["sudo", "-n", sys.executable, str(helper), str(SCRIPT), str(sock)], capture_output=True,
                           text=True, timeout=120, check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        said = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(said, {"held": True, "left": True, "problems": [], "holds": True}, r.stderr)

    @unittest.skipIf(IS_ROOT, "this run is root")
    def test_without_root_a_running_container_stops_the_dry_run(self) -> None:
        # Review of 0adabee5: without root, a box's processes (Sysbox runs them as other uids) were read
        # for their arguments only, and what a box binds at the host's own path was not seen, yet the
        # read counted as complete: a dry run said "would remove" for a worktree a box process sat in.
        # Without root a running container, or a docker ps that fails, now stops the read.
        out = self.buck_outs("boxed")["boxed"]
        proc = str(self.fake_proc(4242))  # a scratch /proc: what else runs on the machine plays no part
        for case, extra, said in (("a container runs", {"STUB_DOCKER_PS": "c1"}, "a container runs (c1), and only root reads"),
                                  ("docker ps fails", {"STUB_DOCKER_FAIL": "ps"}, "cannot tell whether a container runs: docker ps failed")):
            with self.subTest(case=case):
                r = self.clean("buck2", AGENT_CLEAN_PROC=proc, **extra)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(said, r.stdout)
                self.assertIn("buck2: the read of /proc is not complete", r.stdout)
                self.assertNotIn("would remove", r.stdout)
        r = self.clean("buck2", AGENT_CLEAN_PROC=proc)  # no container runs
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"would remove {out}", r.stdout)

    def test_what_a_box_uses_or_has_bound_in_is_kept(self) -> None:
        # Main's test of the docker exec scan, for the host's read, on a scratch /proc. A process of a
        # box (another mount namespace, its root on a tmpfs) sits in `used`, bound in at /box/used; it
        # has a file open in `with space`, bound in at /box/spaced; `bound` is bound in with nobody in
        # it; and the whole of src is bound too. Those three are kept; parent-bound goes, since a box
        # that has the whole root bound uses no entry of it by that alone.
        names = ("used", "bound", "parent-bound", "with space")
        outs = self.buck_outs(*names)
        src = outs["used"].parent.parent
        proc = self.fake_proc(4242, cwd=Path("/box/used"), files=(Path("/box/spaced/v2/db"),))
        (proc / "self").mkdir()
        _ = (proc / "self" / "mountinfo").write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n", encoding="utf-8")
        binds = (("used", "/box/used"), ("with space", "/box/spaced"), ("bound", "/box/bound"))
        lines = ["10 9 0:99 / / rw - tmpfs tmpfs rw"]
        lines += [f"{11 + n} 10 8:1 {str(outs[name]).replace(' ', chr(92) + '040')} {point} rw - ext4 /dev/sda1 rw"
                  for n, (name, point) in enumerate(binds)]
        lines.append(f"20 10 8:1 {src} /box/src rw - ext4 /dev/sda1 rw")
        d = proc / "4242"
        (d / "ns").mkdir()
        (d / "ns" / "mnt").symlink_to("mnt:[9]")
        _ = (d / "mountinfo").write_text("\n".join(lines) + "\n", encoding="utf-8")
        r = self.clean("buck2", AGENT_CLEAN_PROC=str(proc))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ("used", "bound", "with space"):
            self.assertIn(f"keep {outs[name]}: a process holds {outs[name]}", r.stdout)
        self.assertIn(f"would remove {outs['parent-bound']}", r.stdout)

    def test_a_live_unix_socket_keeps_its_directory(self) -> None:
        # A socket shows in a process's fds only as socket:[inode]; ssh-agent's ssh-XXXX/agent.N was removed.
        out = self.buck_outs("ssh-AbCdEf")["ssh-AbCdEf"]
        code = ("import socket, sys, threading; s = socket.socket(socket.AF_UNIX); s.bind(sys.stdin.readline().strip());"
                " s.listen(); threading.Event().wait()")
        p = subprocess.Popen([sys.executable, "-c", code], cwd="/", stdin=subprocess.PIPE, text=True)
        self.addCleanup(p.wait, CHILD_SECONDS)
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
                "def work():\n    os.chdir(sys.argv[1]); f = open('v2/db'); threading.Event().wait()\n"
                "threading.Thread(target=work).start(); time.sleep(0.5)\n"
                "ctypes.CDLL(None).pthread_exit(None)\n")
        p = subprocess.Popen([sys.executable, "-c", code, str(out)], cwd="/")
        self.addCleanup(p.wait, CHILD_SECONDS)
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
        p = subprocess.Popen([sys.executable, "-c", "import threading; threading.Event().wait()", str(outs["with space"])],
                             cwd="/", env={**os.environ, "SESSION_DIRS": f"/elsewhere:{outs['active,session']}"})
        self.addCleanup(p.wait, CHILD_SECONDS)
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

    def test_a_thread_with_a_root_of_its_own_keeps_it(self) -> None:
        # Sol's re-review of 4b7b3815: a thread that unshared its filesystem attributes and chrooted
        # held its root unseen, on the host and in a box; a box's processes are now read by the host.
        # The process is one of a scratch /proc whose second thread's root is the path; nothing else
        # names it.
        out = self.buck_outs("chroot-of-a-thread")["chroot-of-a-thread"]
        proc = self.fake_proc(4242, thread_root=out)
        r = self.clean("buck2", AGENT_CLEAN_PROC=str(proc))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {out}: a process holds {out}", r.stdout)

    def test_a_thread_with_an_fd_table_of_its_own_keeps_what_it_has_open(self) -> None:
        # Sol's review of 2461c423: a worker thread that unshared its fd table held a file unseen. Sol's
        # re-review of 4b7b3815: the path was in the process's arguments, which held it alone, so the
        # test did not need the worker's fds. It now comes on stdin.
        out = self.buck_outs("held-by-a-thread")["held-by-a-thread"]
        held = out / "v2" / "db"
        code = ("import ctypes, sys, threading\n"
                "path = sys.stdin.readline().strip()\n"
                "def work():\n"
                "    if ctypes.CDLL(None, use_errno=True).unshare(0x400) != 0:  # CLONE_FILES\n"
                "        print('no unshare', flush=True); return\n"
                "    f = open(path); print('ok', flush=True); threading.Event().wait()\n"
                "threading.Thread(target=work).start(); threading.Event().wait()\n")
        p = subprocess.Popen([sys.executable, "-c", code], cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True)
        self.addCleanup(p.wait, CHILD_SECONDS)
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
        self.addCleanup(p.wait, CHILD_SECONDS)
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
        _ = holder.wait(CHILD_SECONDS)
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
        for step in ("session-tmp", "stale-folders", "stale-tmp"):
            with self.subTest(step=step):
                r = self.clean(step, AGENT_CLEAN_STALE_ROOTS=str(stale), AGENT_CLEAN_TEMP_AGE="0")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"{step}: refused: it reads what every process holds, as root, and this run is not root",
                              r.stdout)
                self.assertTrue(old.exists())

    def test_subprocess_fixture_isolates_recovery_from_other_staging_directories(self) -> None:
        m = load_agent_clean()
        mount = self.root / "other-mount"
        host_staging = mount / ".agent-clean-staging"
        host_staging.mkdir(parents=True, mode=0o700)
        q = m.quarantine_name(str(self.root / "former"), str(host_staging))
        assert q is not None
        leftover = Path(m.removing_name(q))
        leftover.mkdir()
        sentinel = leftover / "sentinel"
        _ = sentinel.write_text("do not touch", encoding="utf-8")
        table = self.root / "mountinfo"
        _ = table.write_text(f"3 1 0:1 / {mount} rw - ext4 /dev/a rw\n", encoding="utf-8")
        mounts = m.mountinfo(str(table))
        with mock.patch.dict(os.environ, self.env), mock.patch.object(m, "mountinfo", return_value=mounts):
            self.assertTrue(m.restore_leftovers())
            self.assertTrue(sentinel.exists())
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": ""}):
                self.assertTrue(m.restore_leftovers())
        self.assertFalse(sentinel.exists(), "control: recovery must find the same synthetic leftover without isolation")

    def session_root(self) -> Path:
        s = self.root / "session-tmp"
        s.mkdir()
        self.env["AGENT_CLEAN_SESSION_ROOTS"] = str(s)
        return s

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_session_tmp_removes_a_dead_folder_whole_whatever_it_holds(self) -> None:
        # Sami, 2026-12-17: no folder is kept for what it holds. A dead folder goes whole: unpushed
        # commits, uncommitted changes, an OWNER file, another user's and root's files included.
        s = self.session_root()
        unpushed = self.unpushed(s / "unpushed" / "u")
        dirty = self.pushed_clone(s / "dirty" / "d")
        _ = (dirty / "a.txt").write_text("changed\n", encoding="utf-8")
        owned = s / "owned"
        owned.mkdir()
        _ = (owned / "OWNER").write_text("01a00000-0000-0000-0000-000000000000\n", encoding="utf-8")
        foreign = s / "foreign"
        foreign.mkdir()
        _ = subprocess.run(["sudo", "-n", "install", "-m", "644", "-o", "nobody", "/dev/null", str(foreign / "f")], check=True)
        self.root_file(owned / "root-file")
        r = self.as_root("--apply", "session-tmp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for folder in (unpushed.parent, dirty.parent, owned, foreign):
            self.assertFalse(folder.exists(), r.stdout)
            self.assertIn(f"removed {folder}\n", r.stdout)
        self.assertEqual(list(s.iterdir()), [])

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_session_tmp_keeps_a_live_or_recent_folder(self) -> None:
        # Only liveness and the folder's own age keep it: a working directory or a path named in an
        # environment inside it, a mount in it, or a change to the folder itself in the age.
        s = self.session_root()
        held, named, dead = s / "held", s / "named", s / "dead"
        for folder in (held, named, dead):
            (folder / "sub").mkdir(parents=True)
        age = self.aged()
        self.hold(held / "sub", "cwd")
        self.started(["sleep", "infinity"], f"{named}/x", env={**os.environ, "SOME_DIR": f"{named}/x"})
        r = self.as_root("--apply", "session-tmp", **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, f"keep {held}: a process holds {held}/sub")
        self.assertRegex(r.stdout, f"keep {named}: a process holds {named}/x")
        self.assertTrue(held.exists() and named.exists(), r.stdout)
        self.assertFalse(dead.exists(), r.stdout)
        # A folder made again is kept while its own age holds it.
        fresh = s / "fresh"
        fresh.mkdir()
        r = self.as_root("--apply", "session-tmp")
        self.assertTrue(fresh.exists(), r.stdout)
        self.assertIn(f"keep {fresh}: it changed in the last 48 h", r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_a_bind_mount_inside_keeps_the_folder_and_its_source(self) -> None:
        # rm runs with --one-file-system, which skips another filesystem; a bind mount of the same
        # filesystem is caught first, by the mount table: a folder with anything mounted in it is kept.
        s = self.session_root()
        dead = s / "dead"
        (dead / "mnt").mkdir(parents=True)
        source = self.root / "source"
        source.mkdir()
        _ = (source / "keep-me").write_text("x", encoding="utf-8")
        age = self.aged()
        mounted = subprocess.run(["sudo", "-n", "mount", "--bind", str(source), str(dead / "mnt")], capture_output=True,
                                 text=True, check=False)
        if mounted.returncode != 0:
            self.skipTest(f"cannot bind-mount here: {mounted.stderr.strip()}")
        self.addCleanup(subprocess.run, ["sudo", "-n", "umount", str(dead / "mnt")], check=False)
        r = self.as_root("--apply", "session-tmp", **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {dead}: a filesystem is mounted", r.stdout)
        self.assertTrue((source / "keep-me").exists(), r.stdout)

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_stale_folders_removes_a_named_folder_and_unpushed_clone(self) -> None:
        scratch = self.root / "scratch"
        scratch.mkdir()
        self.env["AGENT_CLEAN_FOLDER_ROOTS"] = str(scratch)
        named = scratch / "infra-6269-sweep"
        named.mkdir()
        unpushed = self.unpushed(scratch / "local-clone")
        cache = scratch / "gocache"
        cache.mkdir()
        swap = scratch / "swapfile"
        _ = swap.write_text("not a directory\n", encoding="utf-8")
        r = self.as_root("--apply", "stale-folders", AGENT_CLEAN_FOLDER_DAYS="0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(named.exists(), r.stdout)
        self.assertFalse(unpushed.exists(), r.stdout)
        self.assertTrue(cache.exists() and swap.exists(), r.stdout)
        self.assertIn(f"keep {cache}: never touched (the shared GOCACHE)", r.stdout)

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
        # One process of a scratch /proc holds the rest: its working directory, an open file, and an
        # executable whose tool directory it may reach. The machine's own processes play no part.
        proc = self.fake_proc(4242, cwd=t / "cwd", exe=tool, files=(files["open/held"],))
        r = self.as_root("--apply", "stale-tmp", AGENT_CLEAN_PROC=str(proc), **age)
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
                                  # A read gets AGENT_CLEAN_GUARD_SECONDS in all: with 0 it is cut at once, not complete.
                                  ("stale", {"AGENT_CLEAN_GUARD_SECONDS": "0"}, "not complete (the read ran past AGENT_CLEAN_GUARD_SECONDS")):
            with self.subTest(case=case):
                r = self.as_root("--apply", "stale-tmp", **age, **extra)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"stale-tmp: the read of /proc is {said}", r.stdout)
                self.assertTrue(old.exists(), r.stdout)

    # --- the run's record and its notice ------------------------------------------------------

    def alert(self, **extra: str) -> dict[str, str]:
        """The settings of a run whose notice goes through this checkout's scripts/fleet-alert
        (AGENT_CLEAN_ALERT) to the stand-in gcloud in self.gcloud (gcloud_stub), which comes first on
        PATH before the stub docker; EXTRA sets the stand-in's STUB_GCLOUD_* exits."""
        settings = gcloud_env(self.gcloud)
        settings["PATH"] = f"{self.gcloud / 'bin'}:{self.env['PATH']}"
        return {"AGENT_CLEAN_ALERT": str(FLEET_ALERT), **settings, **extra}

    def test_two_failed_invocations_have_distinct_keys(self) -> None:
        if IS_ROOT:
            self.skipTest("this run is root")
        alert = self.alert()
        for invocation in ("11111111111111111111111111111111", "22222222222222222222222222222222"):
            run = self.clean("stale-tmp", AGENT_CLEAN_NOTIFY="1", AGENT_CLEAN_DISKS=str(self.root),
                             AGENT_CLEAN_FREE_GIB="0", INVOCATION_ID=invocation, **alert)
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        first, second = [p["notification"] for p in published(self.gcloud)]
        self.assertEqual(first["key"], f"agent-clean/{HOST}/failed/11111111111111111111111111111111")
        self.assertEqual(second["key"], f"agent-clean/{HOST}/failed/22222222222222222222222222222222")

    def test_failed_manual_runs_get_distinct_start_time_keys(self) -> None:
        if IS_ROOT:
            self.skipTest("this run is root")
        alert = self.alert()
        for _ in range(2):
            run = self.clean("stale-tmp", AGENT_CLEAN_NOTIFY="1", AGENT_CLEAN_DISKS=str(self.root),
                             AGENT_CLEAN_FREE_GIB="0", **alert)
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        first, second = [p["notification"]["key"] for p in published(self.gcloud)]
        self.assertRegex(first, rf"^agent-clean/{re.escape(HOST)}/failed/\d+\.\d+$")
        self.assertRegex(second, rf"^agent-clean/{re.escape(HOST)}/failed/\d+\.\d+$")
        self.assertNotEqual(first, second)

    def test_a_failed_run_posts_one_notice_and_logs_one_line(self) -> None:
        if IS_ROOT:
            self.skipTest("this run is root")
        log = self.root / "state" / "log.jsonl"
        r = self.clean("stale-tmp", AGENT_CLEAN_NOTIFY="1", AGENT_CLEAN_LOG=str(log), AGENT_CLEAN_DISKS=str(self.root),
                       AGENT_CLEAN_FREE_GIB="0", **self.alert())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        [post] = published(self.gcloud)
        notification = post["notification"]
        self.assertEqual(notification["program"], "agent-clean")
        self.assertRegex(notification["key"], rf"^agent-clean/{re.escape(HOST)}/failed/[0-9a-f.]+$")
        self.assertRegex(notification["summary"], r"^AGENT-CLEAN FAILED on \S+: stale-tmp failed\. It removed 0")
        self.assertIn(f"agent-clean: told #fleet-alerts: {notification['summary']}", r.stdout)
        self.assertNotIn("COULD NOT POST", r.stdout + r.stderr)
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        line = json.loads(lines[0])
        self.assertFalse(line["ok"])
        self.assertEqual([(s["step"], s["ok"]) for s in line["steps"]], [("stale-tmp", False)])
        self.assertEqual([d["mount"] for d in line["disks"]], [str(self.root)])
        self.assertGreater(line["disks"][0]["free_before"], 0)
        self.assertEqual(line["told"], notification["summary"])
        self.assertNotIn("not_taken", line)
        # The helper had the publisher's token; no token is said or logged.
        self.assertEqual(post["token"], "minted-token")
        self.assertNotIn("minted-token", r.stdout + r.stderr + lines[0])

    def test_a_low_disk_after_a_run_is_posted_and_room_to_spare_is_not(self) -> None:
        out = self.buck_outs("old")["old"]
        log = self.root / "log.jsonl"
        notify = {"AGENT_CLEAN_NOTIFY": "1", "AGENT_CLEAN_LOG": str(log), "AGENT_CLEAN_DISKS": str(self.root),
                  **self.alert()}
        r = self.clean("buck2", AGENT_CLEAN_FREE_GIB=str(10**9), **notify)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"would remove {out}", r.stdout)
        [post] = published(self.gcloud)
        notification = post["notification"]
        self.assertEqual((notification["program"], notification["key"]), ("agent-clean", f"agent-clean/{HOST}/disk-low"))
        self.assertRegex(notification["summary"],
                         rf"^DISK UNDER 1000000000 GiB FREE AFTER AGENT-CLEAN on \S+: {self.root} \d+ GiB free")
        self.assertIn("It removed 1 and kept", notification["summary"])
        self.assertIn(f"agent-clean: told #fleet-alerts: {notification['summary']}", r.stdout)
        r = self.clean("buck2", AGENT_CLEAN_FREE_GIB="0", **notify)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(published(self.gcloud)), 1)
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 2)

    def test_a_publish_that_fails_is_said_and_logged_and_the_run_goes_on(self) -> None:
        # What the run did is said (Sol's ask after #502's first run, whose report could not be sent):
        # fleet-alert's exit status, and its last line, which says why and counts the refusal.
        log = self.root / "log.jsonl"
        r = self.clean("buck2", AGENT_CLEAN_NOTIFY="1", AGENT_CLEAN_LOG=str(log), AGENT_CLEAN_DISKS=str(self.root),
                       AGENT_CLEAN_FREE_GIB=str(10**9), **self.alert(STUB_GCLOUD_PUBLISH_EXIT="1"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("agent-clean: COULD NOT POST to #fleet-alerts: fleet-alert exited 1: fleet-alert: NOT POSTED: "
                      "gcloud pubsub topics publish exited 1: ERROR: (gcloud.pubsub.topics.publish) PERMISSION_DENIED: "
                      f"the stand-in refused the publish (refusal 1 on this machine, counted in {self.gcloud}/refusals.log)"
                      ": DISK UNDER", r.stderr)
        self.assertNotIn("told #fleet-alerts", r.stdout)
        self.assertEqual(len(published(self.gcloud)), 1)  # the one publish gcloud refused
        self.assertEqual(len(refusals(self.gcloud)), 1)
        line = json.loads(log.read_text(encoding="utf-8"))
        self.assertTrue(line["told"].startswith("COULD NOT POST: DISK UNDER"), line["told"])
        self.assertNotIn("not_taken", line)

    def test_no_token_or_no_helper_is_said_and_the_run_goes_on(self) -> None:
        helper = self.root / "no-such-helper"
        for case, extra, said in (
                ("no token", self.alert(STUB_GCLOUD_MINT_EXIT="1", STUB_GCLOUD_ADC_EXIT="1"),
                 r"fleet-alert exited 1: fleet-alert: NOT POSTED: gcloud could not make an access token from the "
                 + r"Application Default Credentials \(refusal 1 on this machine"),
                ("no helper", {**self.alert(), "AGENT_CLEAN_ALERT": str(helper)},
                 rf"fleet-alert exited 127: timeout: failed to run command .{helper}.: No such file or directory")):
            with self.subTest(case=case):
                log = self.root / f"log-{case.replace(' ', '-')}.jsonl"
                r = self.clean("buck2", AGENT_CLEAN_NOTIFY="1", AGENT_CLEAN_LOG=str(log), AGENT_CLEAN_DISKS=str(self.root),
                               AGENT_CLEAN_FREE_GIB=str(10**9), **extra)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                self.assertRegex(r.stderr, rf"agent-clean: COULD NOT POST to #fleet-alerts: {said}[^\n]*: DISK UNDER")
                self.assertEqual(published(self.gcloud), [])
                self.assertTrue(json.loads(log.read_text(encoding="utf-8"))["told"].startswith("COULD NOT POST: DISK UNDER"))

    def test_a_helper_cut_off_after_its_time_still_logs_the_run(self) -> None:
        # Sol's review of 9822a89c: a notice that hung escaped main, and the run wrote no log line. Each
        # run of the helper is cut off at AGENT_CLEAN_ALERT_SECONDS, here while gcloud never answers.
        hang = self.root / "hang"
        hang.mkdir()
        gcloud = hang / "gcloud"
        _ = gcloud.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
        gcloud.chmod(0o755)
        alert = self.alert()
        alert["PATH"] = f"{hang}:{alert['PATH']}"
        log = self.root / "log.jsonl"
        started = time.monotonic()
        r = self.clean("buck2", AGENT_CLEAN_NOTIFY="1", AGENT_CLEAN_ALERT_SECONDS="4", AGENT_CLEAN_LOG=str(log),
                       AGENT_CLEAN_DISKS=str(self.root), AGENT_CLEAN_FREE_GIB=str(10**9), **alert)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("agent-clean: COULD NOT POST to #fleet-alerts: fleet-alert exited 124 (past 4 s): DISK UNDER",
                      r.stderr)
        self.assertTrue(json.loads(log.read_text(encoding="utf-8"))["told"].startswith("COULD NOT POST: DISK UNDER"))
        self.assertLess(time.monotonic() - started, 60, r.stderr)

    def test_no_notice_reaches_envoy_whatever_it_answers(self) -> None:
        # The control for the route of before: AGENT_CLEAN_ENVOY naming this checkout's Envoy CLI, which
        # reached a listener through ENVOY_URL, and an `envoy` on PATH that records its calls. Each is
        # first shown to see a call made to it. Then, whatever the listener answers, a run that speaks
        # posts once through fleet-alert, and neither of them gets anything.
        record = self.root / "envoy.calls"
        stubs = self.root / "envoy-bin"
        stubs.mkdir()
        envoy = stubs / "envoy"
        _ = envoy.write_text(f'#!/bin/sh\necho "$*" >>"{record}"\n', encoding="utf-8")
        envoy.chmod(0o755)
        _ = subprocess.run(["envoy", "probe"], env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"},
                           check=True, timeout=60)
        self.assertEqual(record.read_text(encoding="utf-8"), "probe\n")
        record.unlink()
        for code in (200, 202, 404, 500):
            with self.subTest(code=code):
                listener = Listener({"/v1/messages/publish": code, "/v1/messages/send": code})
                self.addCleanup(listener.close)
                credential = self.root / f"credential-{code}"
                credential.mkdir()
                route = {"AGENT_CLEAN_ENVOY": str(ENVOY_CLI), **envoy_cli_env(credential, listener.url)}
                probe = subprocess.run([str(ENVOY_CLI), "notify", "--message-file", "-", "notifications.role.probe"],
                                       input="probe", env={**os.environ, **route}, capture_output=True, text=True,
                                       timeout=60, check=False)
                self.assertEqual([path for path, _ in listener.posts], ["/v1/messages/publish"], probe.stderr)
                listener.posts.clear()
                self.gcloud = self.root / f"gcloud-{code}"
                alert = self.alert()
                alert["PATH"] = f"{stubs}:{alert['PATH']}"
                r = self.clean("buck2", AGENT_CLEAN_NOTIFY="1", AGENT_CLEAN_DISKS=str(self.root),
                               AGENT_CLEAN_FREE_GIB=str(10**9), **alert, **route)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(listener.posts, [], r.stdout + r.stderr)
                self.assertFalse(record.exists(), record.read_text(encoding="utf-8") if record.exists() else "")
                self.assertEqual([p["notification"]["key"] for p in published(self.gcloud)],
                                 [f"agent-clean/{HOST}/disk-low"], r.stdout + r.stderr)

    def test_a_run_by_hand_posts_nothing_and_logs_nothing(self) -> None:
        r = self.clean("buck2", AGENT_CLEAN_DISKS=str(self.root), AGENT_CLEAN_FREE_GIB=str(10**9), **self.alert())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(gcloud_calls(self.gcloud), [])

    # --- go-caches -----------------------------------------------------------------------------

    def go_cache(self, path: str) -> Path:
        """A Go build cache at PATH under the scratch root, which is the go-caches step's root."""
        scratch = self.root / "scratch"
        cache = scratch / path
        cache.mkdir(parents=True)
        _ = (cache / "trim.txt").write_text("1\n", encoding="utf-8")
        _ = (cache / "README").write_text("This directory holds cached build artifacts from the Go build system.\n",
                                          encoding="utf-8")
        (cache / "ab").mkdir()
        _ = (cache / "ab" / "entry-d").write_text("x", encoding="utf-8")
        self.env["AGENT_CLEAN_GO_ROOTS"] = str(scratch)
        return cache

    def test_go_caches_go_whole_unless_a_go_build_runs_or_a_file_is_open(self) -> None:
        free, held = self.go_cache("a/gocache"), self.go_cache("b/gocache")
        # A scratch /proc with one process, no Go build, which has a file of HELD open.
        proc = self.fake_proc(4242, comm="sleep", files=(held / "ab" / "entry-d",))
        r = self.clean("--apply", "go-caches", AGENT_CLEAN_PROC=str(proc))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(free.exists(), r.stdout)
        self.assertEqual(list(free.parent.iterdir()), [], "it went whole, in place")
        self.assertTrue(held.exists(), r.stdout)
        self.assertIn(f"keep {held}: a process holds {held}/ab/entry-d", r.stdout)

    def test_go_caches_stay_while_a_go_build_runs_or_cannot_be_ruled_out(self) -> None:
        cache = self.go_cache("a/gocache")
        # One open file, so a root read of this scratch /proc passes the floors of 1 that as_root sets.
        proc = self.fake_proc(4242, comm="go1.27.3", files=(Path("/dev/null"),))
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

    def test_a_run_stopped_by_sigterm_names_who_sent_it(self) -> None:
        # A stopped step's line names the sender (sigwaitinfo).
        self.go_cache("a/gocache")
        _ = (self.root / "pressure").write_text(CALM.replace("full avg10=0.00", "full avg10=99.00"), encoding="utf-8")
        proc = self.fake_proc(4242, comm="sleep", files=(Path("/dev/null"),))
        p = subprocess.Popen([sys.executable, str(SCRIPT), "go-caches"], env={**self.env, "AGENT_CLEAN_PROC": str(proc)},
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(p.kill)
        assert p.stdout is not None
        said: list[str] = []
        for line in p.stdout:  # it waits on the memory pressure, in take()
            said.append(line)
            if "waiting" in line:
                break
        p.send_signal(signal.SIGTERM)
        out = "".join(said) + p.communicate(timeout=120)[0]
        self.assertEqual(p.returncode, 1, out)
        self.assertIn(f"go-caches: stopped by Terminated: SIGTERM from pid {os.getpid()} (", out)
        self.assertIn(f"), uid {os.getuid()}", out)

    def test_go_caches_never_remove_the_shared_gocache(self) -> None:
        # <scratch>/gocache is the GOCACHE .bashrc, scripts/agent-session and installers/go-env.sh give
        # every session. A cache of the same name deeper down, a worktree's own, is not it, and goes.
        shared, other = self.go_cache("gocache"), self.go_cache("wt/gocache")
        # No Go build runs, and nothing holds either cache; one open file, so a root read of this
        # scratch /proc passes the floors of 1 that as_root sets.
        proc = self.fake_proc(4242, comm="sleep", files=(Path("/dev/null"),))
        r = self.clean("--apply", "go-caches", AGENT_CLEAN_PROC=str(proc))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((shared / "ab" / "entry-d").exists(), r.stdout)
        self.assertIn(f"keep {shared}: never touched (the shared GOCACHE): every session builds in it, and removing "
                      + "it takes minutes and fails every build that starts meanwhile", r.stdout)
        self.assertFalse(other.exists(), r.stdout)
        self.assertIn(f"removed {other}", r.stdout)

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
        # One open file, so a root read of this scratch /proc passes the floors of 1 that as_root sets.
        proc = self.fake_proc(4242, cmdline=b"bazel(x)\0-jar\0/install/A-server.jar\0", files=(Path("/dev/null"),))
        r = self.clean("--apply", "bazel", AGENT_CLEAN_PROC=str(proc))
        self.assertTrue(shared.exists(), r.stdout)
        self.assertIn(f"keep {shared}: a Bazel server runs (4242 x)", r.stdout)
        # The same scratch /proc with the server gone: its one process is no Bazel server.
        _ = (proc / "4242" / "cmdline").write_bytes(b"sleep\x00120\x00")
        r = self.clean("--apply", "bazel", AGENT_CLEAN_PROC=str(proc))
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

    def test_worktrees_go_whole_unless_held_and_git_forgets_them(self) -> None:
        # A worktree goes whole, whatever it holds: a change, an untracked or ignored file, a commit on
        # no branch. One a process works in stays. The repository forgets the ones that went.
        main = self.pushed_clone(self.root / "src" / "repo")
        trees = main / ".worktrees"
        for name in ("clean", "dirty", "detached", "held"):
            _ = self.git("worktree", "add", "-q", "--detach", str(trees / name), cwd=main)
        _ = self.git("worktree", "add", "-q", "-b", "feature", str(trees / "branch"), cwd=main)
        _ = (trees / "dirty" / "new.txt").write_text("new\n", encoding="utf-8")
        _ = self.git("commit", "-q", "--allow-empty", "-m", "detached", cwd=trees / "detached")
        self.hold(trees / "held", "cwd")
        r = self.clean("worktrees", AGENT_CLEAN_WORKTREE_ROOTS=str(trees))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ("branch", "clean", "detached", "dirty"):
            self.assertIn(f"would remove {trees}/{name}", r.stdout)
        self.assertIn(f"keep {trees}/held: a process holds {trees}/held", r.stdout)
        r = self.clean("--apply", "worktrees", AGENT_CLEAN_WORKTREE_ROOTS=str(trees))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        listed = self.git("worktree", "list", cwd=main)
        for name in ("branch", "clean", "detached", "dirty"):
            self.assertFalse((trees / name).exists(), r.stdout)
            self.assertNotIn(str(trees / name), listed)
        self.assertTrue((trees / "held").exists(), r.stdout)
        # The branch its worktree had can be checked out again.
        _ = self.git("worktree", "add", "-q", str(self.root / "again"), "feature", cwd=main)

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

    def test_a_relative_root_is_refused(self) -> None:
        # Sol's review of f3b13f75: a relative root reached rm as given, against the working directory.
        _ = self.buck_outs("old")
        r = subprocess.run([sys.executable, str(SCRIPT), "buck2"], env={**self.env, "AGENT_CLEAN_BUCK_ROOTS": "src"},
                           cwd=self.root, capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("AGENT_CLEAN_BUCK_ROOTS: src is not an absolute path", r.stdout + r.stderr)
        self.assertNotIn("would remove", r.stdout)

    def test_an_unknown_step_is_refused(self) -> None:
        r = self.clean("--apply", "everything")
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage: agent-clean", r.stderr)


CALM = "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
# A Python child's code that says it is ready and then waits until the test's cleanup kills it: a
# scan of this machine's processes can take minutes on a loaded box, longer than any fixed sleep.
WAITS = "import threading; print('in', flush=True); threading.Event().wait()"
# How long a test waits for a child it has ended to be reaped: a wait that outlasts it fails the test
# (TimeoutExpired) instead of hanging the run, as one on a child still alive would.
CHILD_SECONDS = 60
# Run as root by test_a_namespace_whose_only_thread_left_is_read_through_the_held_handle, with the
# script and a socket path: a child in a network namespace of its own (unshare --net) binds the socket;
# the scan's handle on that namespace is taken; the child goes back to the host's namespace, keeping
# the socket; then the namespace's table is read as the scan reads it. It prints what came of it.
HELD_NETNS = r'''
import importlib.machinery, json, os, subprocess, sys, types
script, sock = sys.argv[1], sys.argv[2]
loader = importlib.machinery.SourceFileLoader("agent_clean", script)
m = types.ModuleType(loader.name)
m.__file__ = script
loader.exec_module(m)
CHILD = """
import ctypes, os, socket, sys
s = socket.socket(socket.AF_UNIX)
s.bind(sys.argv[1])
s.listen()
host = os.open("/proc/1/ns/net", os.O_RDONLY)
print("in", flush=True)
sys.stdin.readline()
if ctypes.CDLL(None, use_errno=True).setns(host, 0x40000000) != 0:
    sys.exit("setns back to the host's namespace failed")
print("left", flush=True)
sys.stdin.readline()
"""
child = subprocess.Popen(["unshare", "--net", sys.executable, "-c", CHILD, sock], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True)
try:
    assert child.stdout.readline().strip() == "in", "the child did not start in a namespace of its own"
    task = os.path.join(m.PROC, str(child.pid), "task", str(child.pid))
    namespace = m.net_namespace(task)
    start = m.start_time(task)
    scan = m.Scan()
    m.hold_netns(scan, task, namespace)
    held = namespace in scan.netns_handles
    child.stdin.write("leave\n")
    child.stdin.flush()
    assert child.stdout.readline().strip() == "left", "the child did not go back to the host's namespace"
    left = m.net_namespace(task) != namespace
    try:
        m.namespace_tables(scan, {namespace: [(task, start)]})
    finally:
        scan.release_netns()
    scan.finish()
    print(json.dumps({"held": held, "left": left, "problems": scan.problems, "holds": scan.user_of(sock) is not None}))
finally:
    child.kill()
    child.wait(60)
'''


def bind_alias(path: Path) -> tuple[Path, str] | None:
    """Another spelling of the directory PATH through another mount of its filesystem (a bind: on a
    pod, /work/.tmp/X is /tmp/X), and PATH's directory in that filesystem; None when this machine
    has none."""
    real = os.path.realpath(path)
    st = os.stat(real)
    dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    mounts: list[tuple[str, str]] = []
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:
        for line in f:
            fields = line.split()
            if len(fields) > 4 and fields[2] == dev:
                mounts.append((fields[4], fields[3]))  # point, root
    holding = [(p, r) for p, r in mounts if real == p or real.startswith(p.rstrip("/") + "/")]
    if not holding:
        return None
    point, root = max(holding, key=lambda m: len(m[0]))
    inside = os.path.normpath(os.path.join(root, os.path.relpath(real, point)))
    for p, r in mounts:
        if (p, r) == (point, root) or not (inside == r or inside.startswith(r.rstrip("/") + "/")):
            continue
        alias = os.path.normpath(os.path.join(p, os.path.relpath(inside, r)))
        try:
            if alias != real and os.stat(alias).st_ino == st.st_ino:
                return Path(alias), inside
        except OSError:
            continue
    return None


def alias_for(test: unittest.TestCase, path: Path) -> tuple[Path, str]:
    """Another spelling of the directory PATH through a bind of it (bind_alias): this machine's own
    when it mounts the filesystem twice (a pod's /work and /tmp), else one made with sudo at a sibling
    of PATH, undone at the test's end; the test is skipped with neither."""
    found = bind_alias(path)
    if found is not None:
        return found
    if not SUDO:
        test.skipTest("needs a second mount of the test's filesystem, or `sudo -n` to make one")
    point = path.parent / f"{path.name}-bind"
    point.mkdir()
    _ = subprocess.run(["sudo", "-n", "mount", "--bind", str(path), str(point)], check=True)
    test.addCleanup(subprocess.run, ["sudo", "-n", "umount", "-l", str(point)], check=False)
    found = bind_alias(path)
    assert found is not None, "the bind made is not in the mount table"
    return found


def load_agent_clean() -> Any:
    """The script as a module, as this user; its settings are read when it loads."""
    loader = importlib.machinery.SourceFileLoader("agent_clean", str(SCRIPT))
    module = types.ModuleType(loader.name)
    module.__file__ = str(SCRIPT)
    loader.exec_module(module)
    return module


def walk_held(m: Any, path: Path, scan: Any) -> Any:
    """Why the directory PATH stays for an object SCAN holds by its inode, by the one walk a staged
    directory gets (TreeWalk), walked whole."""
    return m.TreeWalk(str(path), str(path)).go(scan.inodes, float("inf"))


def read_here(m: Any) -> Any:
    """A read of /proc in this process, as the child scan_processes starts reads it, so that a test's
    patches of the module's reading apply."""
    scan = m.Scan()
    m.scan_host(scan)
    return m.report_read(scan)


# A busy process: THREADS threads opening and closing files in DIR as fast as they can (a build server,
# a database), and HOLD, a file it keeps open throughout. It says "in" once it runs.
CHURN = r"""
import os, sys, threading, time
d, threads, hold = sys.argv[1], int(sys.argv[2]), os.open(sys.argv[3], os.O_RDONLY)
def churn(t):
    while True:
        fds = [os.open(os.path.join(d, f"f{t}-{i}"), os.O_RDONLY | os.O_CREAT, 0o600) for i in range(8)]
        for fd in fds:
            os.close(fd)
for t in range(threads):
    threading.Thread(target=churn, args=(t,), daemon=True).start()
print("in", flush=True)
threading.Event().wait()
"""

# The cases of test_a_process_that_changes_while_it_is_read_is_read_again_whole that remap like git.
GIT = ("keeps changing", "moves in its last read", "never settles")


@final
class AlertCommand(unittest.TestCase):
    """How a notice runs the box user's scripts/fleet-alert, called in this process with ROOT set as a
    case needs: as root, as the box user through runuser in a clean environment of that user's, never
    as root; the message on its stdin, never in an argv."""

    m: Any = None
    home: str = ""
    without: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.m = load_agent_clean()
        self.home = pwd.getpwnam(ME).pw_dir
        # No AGENT_CLEAN_ALERT: the helper is the box user's own.
        self.without = {k: v for k, v in os.environ.items() if k != "AGENT_CLEAN_ALERT"}

    def test_as_root_the_helper_runs_as_the_box_user_in_a_clean_environment(self) -> None:
        args = ["--program", "agent-clean", "--key", "agent-clean/box/failed", "--message-file", "-"]
        helper = f"{self.home}/.dotfiles/scripts/fleet-alert"
        with mock.patch.dict(os.environ, self.without, clear=True), mock.patch.object(self.m, "USER", ME):
            with mock.patch.object(self.m, "ROOT", True):
                as_root = self.m.alert_command(args)
            with mock.patch.object(self.m, "ROOT", False):
                as_user = self.m.alert_command(args)
        # Its PATH holds /usr/bin, where gcloud is.
        self.assertEqual(as_root, ["runuser", "-u", ME, "--", "timeout", str(self.m.ALERT_SECONDS), "env", "-i",
                                   f"HOME={self.home}", f"USER={ME}", f"LOGNAME={ME}",
                                   f"PATH={self.home}/.local/bin:{self.home}/.mise/shims:/usr/local/bin:/usr/bin:/bin",
                                   "LANG=C.UTF-8", helper, *args])
        # The control: not root, the same helper runs as this user, in this process's environment.
        self.assertEqual(as_user, ["timeout", str(self.m.ALERT_SECONDS), helper, *args])

    def test_as_root_a_box_user_that_is_root_runs_no_helper(self) -> None:
        with mock.patch.object(self.m, "ROOT", True), mock.patch.object(self.m, "USER", "root"):
            said = self.m.alert_command(["--program", "agent-clean"])
        self.assertEqual(said, "the box user root is root, and fleet-alert never runs as root")

    def test_as_root_a_notice_goes_through_runuser_with_the_message_on_stdin(self) -> None:
        message = "AGENT-CLEAN FAILED on box: stale-tmp failed. Read its output and `journalctl -u agent-clean`."
        key = "agent-clean/box/failed"
        # The helper's answer to a notice Pub/Sub took (exit 0), and to one it could not post (exit 1,
        # and its NOT POSTED line). Either way the one call is the helper, with the message on its stdin.
        refused = ("fleet-alert: NOT POSTED: gcloud pubsub topics publish exited 1: ERROR: PERMISSION_DENIED "
                   "(refusal 1 on this machine, counted in /home/box/.local/state/fleet-alert/refusals.log)\n")
        for code, stderr, said in ((0, "", message), (1, refused, f"COULD NOT POST: {message}")):
            with self.subTest(code=code):
                calls: list[tuple[list[str], str | None]] = []

                def ran(args: list[str], cwd: str | None = None, timeout: int = 600, stdin: str | None = None,
                        code: int = code, stderr: str = stderr) -> subprocess.CompletedProcess[str]:
                    calls.append((args, stdin))
                    return subprocess.CompletedProcess(args, code, "", stderr)

                err = io.StringIO()
                with mock.patch.dict(os.environ, self.without, clear=True), mock.patch.object(self.m, "ROOT", True), \
                        mock.patch.object(self.m, "USER", ME), mock.patch.object(self.m, "run", ran), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    told = self.m.tell(message, key)
                self.assertEqual(told, said)
                if code:
                    self.assertEqual(err.getvalue(), "agent-clean: COULD NOT POST to #fleet-alerts: fleet-alert exited 1: "
                                                     f"{refused.strip()}: {message}\n")
                helper = f"{self.home}/.dotfiles/scripts/fleet-alert"
                self.assertEqual([args[args.index(helper) + 1:] for args, _ in calls],
                                 [["--program", "agent-clean", "--key", key, "--message-file", "-"]])
                for args, stdin in calls:
                    self.assertEqual(args[:4], ["runuser", "-u", ME, "--"])
                    self.assertEqual(stdin, message)
                    self.assertFalse([a for a in args if message in a], args)


DAY = 86400


@final
class DockerVolumes(unittest.TestCase):
    """docker-volumes, called in this process with the script loaded as a module and ROOT set, so it
    runs without sudo. `docker` is the stub; each volume's mountpoint is a scratch directory whose
    entries' mtimes the test sets, and AGENT_CLEAN_VOLUME_NOW puts the run's clock 30 days after the
    test's start. Every entry's ctime, the moment the test made it, is then 30 days old, so a volume's
    age is its newest mtime's, up to 30 days."""

    m: Any = None
    root: Path = Path()
    log: Path = Path()
    now: float = 0.0
    volumes: list[dict[str, object]] = []

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        stubs = self.root / "bin"
        stubs.mkdir()
        docker = stubs / "docker"
        _ = docker.write_text(DOCKER_STUB, encoding="utf-8")
        docker.chmod(0o755)
        self.log = self.root / "docker.log"
        _ = (self.root / "pressure").write_text(CALM, encoding="utf-8")
        self.now = time.time() + 30 * DAY
        env = mock.patch.dict(os.environ, {"PATH": f"{stubs}:{os.environ['PATH']}", "STUB_LOG": str(self.log),
                                           "AGENT_CLEAN_PRESSURE_FILE": str(self.root / "pressure"),
                                           "AGENT_CLEAN_VOLUME_NOW": str(self.now)})
        _ = env.start()
        self.addCleanup(env.stop)
        self.m = load_agent_clean()
        as_root = mock.patch.object(self.m, "ROOT", True)
        _ = as_root.start()
        self.addCleanup(as_root.stop)
        self.volumes = []

    def volume(self, name: str, idle_days: float, anonymous: bool = True) -> Path:
        """A local volume NAME holding a Postgres data directory, whose newest entry, a file two levels
        down, last changed IDLE_DAYS days before the run's clock, and every other entry 10 days before
        that; its mountpoint."""
        data = self.root / "volumes" / name / "_data"
        (data / "base" / "1").mkdir(parents=True)
        _ = (data / "PG_VERSION").write_text("17\n", encoding="utf-8")
        _ = (data / "base" / "1" / "1259").write_bytes(b"\1" * 65536)
        old = self.now - (idle_days + 10) * DAY
        for path in (data / "PG_VERSION", data / "base" / "1", data / "base", data):
            os.utime(path, (old, old), follow_symlinks=False)
        newest = self.now - idle_days * DAY
        os.utime(data / "base" / "1" / "1259", (newest, newest))
        self.volumes.append({"Name": name, "Driver": "local", "Mountpoint": str(data), "Scope": "local", "Options": None,
                             "Labels": {"com.docker.volume.anonymous": ""} if anonymous else None,
                             "CreatedAt": "2026-11-01T00:00:00Z"})
        return data

    def run_step(self, apply: bool, **stub: str) -> tuple[Any, str]:
        """The step over the volumes made so far, which no container uses at first; the step and what
        it said."""
        env = {"STUB_DOCKER_DANGLING": " ".join(str(v["Name"]) for v in self.volumes),
               "STUB_DOCKER_VOLUMES_JSON": json.dumps(self.volumes), **stub}
        step = self.m.Step("docker-volumes", apply)
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.m.step_docker_volumes(step)
        return step, out.getvalue()

    def calls(self, prefix: str) -> list[str]:
        calls = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [c for c in calls if c.startswith(prefix)]

    def test_an_anonymous_volume_no_container_uses_unchanged_for_3_days_is_removed(self) -> None:
        _ = self.volume("idle3", 3)
        step, said = self.run_step(True)
        self.assertEqual(self.calls("volume rm"), ["volume rm idle3"])  # one at a time, never -f
        self.assertTrue(step.ok, said)
        self.assertEqual(step.removed, 1)
        self.assertGreaterEqual(step.bytes, 65536)
        self.assertRegex(said, r"removed volume idle3: \d+\.\d GB, unchanged for 3\.0 days")

    def test_a_volume_walk_the_time_budget_runs_out_in_keeps_the_volume(self) -> None:
        # The run's time budget (AGENT_CLEAN_BUDGET_SECONDS) runs out as idle3b's files are read: that
        # walk stops, the volume stays, and the run exits 0.
        for name in ("idle3a", "idle3b"):
            _ = self.volume(name, 3)
        real_walk = self.m.volume_walk

        def walk(top: str, now: float, days: int) -> Any:
            if "idle3b" in top:
                time.sleep(3)  # the 2 s budget runs out before idle3b's files are read
            return real_walk(top, now, days)

        env = {"STUB_DOCKER_DANGLING": " ".join(str(v["Name"]) for v in self.volumes),
               "STUB_DOCKER_VOLUMES_JSON": json.dumps(self.volumes), "AGENT_CLEAN_STAGING": str(self.root / "staging"),
               "AGENT_CLEAN_DISKS": "", **{name: "" for name in ROOT_SETTINGS}}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "LOCK", str(self.root / "lock" / "run.lock")), \
                mock.patch.object(self.m, "disks"), mock.patch.object(self.m, "volume_walk", side_effect=walk), \
                mock.patch.object(self.m, "BUDGET_SECONDS", 2, create=True), contextlib.redirect_stdout(out):
            code = self.m.main(["docker-volumes", "--apply"])
        said = out.getvalue()
        self.assertEqual(code, 0, said)
        self.assertEqual(self.calls("volume rm"), ["volume rm idle3a"], said)
        self.assertIn("keep volume idle3b: the run's time budget is spent; left for the next run", said)

    def test_no_docker_image_query_starts_after_the_budget(self) -> None:
        # Sol's check of 212fcbe0: the docker step's image queries (old_images) went on after the budget.
        real_run = self.m.run
        started: list[list[str]] = []

        def run(args: list[str], *rest: Any, **kwargs: Any) -> Any:
            started.append(args)
            if args[:3] == ["docker", "ps", "-aq"]:
                time.sleep(3)  # the list of containers uses up the 2 s budget
            return real_run(args, *rest, **kwargs)

        env = {"STUB_DOCKER_PSA": "c1", "STUB_DOCKER_IMAGES": "sha256:aa", "AGENT_CLEAN_STAGING": str(self.root / "staging"),
               "AGENT_CLEAN_DISKS": "", **{name: "" for name in ROOT_SETTINGS}}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "LOCK", str(self.root / "lock" / "run.lock")), \
                mock.patch.object(self.m, "disks"), mock.patch.object(self.m, "run", side_effect=run), \
                mock.patch.object(self.m, "BUDGET_SECONDS", 2, create=True), contextlib.redirect_stdout(out):
            code = self.m.main(["docker", "--apply"])
        after = [a[:3] for a in started[[a[:3] for a in started].index(["docker", "ps", "-aq"]) + 1:]]
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual([a for a in after if a[:2] in (["docker", "inspect"], ["docker", "image"])], [], out.getvalue())

    def test_no_volume_inspect_starts_after_the_budget_runs_out_in_the_first_list(self) -> None:
        # Sol's check of 30fbefe6: the first `docker volume inspect` started whatever the budget, so a
        # slow first dangling list could be followed by a new call of up to 10 minutes.
        _ = self.volume("idle3", 3)
        real_dangling = self.m.dangling_volumes

        def dangling() -> Any:
            time.sleep(3)  # the first list uses up the 2 s budget
            return real_dangling()

        env = {"STUB_DOCKER_DANGLING": "idle3", "STUB_DOCKER_VOLUMES_JSON": json.dumps(self.volumes),
               "AGENT_CLEAN_STAGING": str(self.root / "staging"), "AGENT_CLEAN_DISKS": "", **{name: "" for name in ROOT_SETTINGS}}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "LOCK", str(self.root / "lock" / "run.lock")), \
                mock.patch.object(self.m, "disks"), mock.patch.object(self.m, "dangling_volumes", side_effect=dangling), \
                mock.patch.object(self.m, "BUDGET_SECONDS", 2, create=True), contextlib.redirect_stdout(out):
            code = self.m.main(["docker-volumes", "--apply"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(self.calls("volume inspect"), [], out.getvalue())

    def test_no_volume_rm_starts_after_the_budget_runs_out_in_its_last_check(self) -> None:
        # Sol's check of eabccd45: the check right before a volume's rm (the dangling list, asked
        # again) could use up the budget, and a new `docker volume rm` still started.
        _ = self.volume("idle3", 3)
        real_dangling = self.m.dangling_volumes
        asked: list[int] = []

        def dangling() -> Any:
            asked.append(1)
            if len(asked) == 2:
                time.sleep(3)  # the check right before the rm uses up the 2 s budget
            return real_dangling()

        env = {"STUB_DOCKER_DANGLING": "idle3", "STUB_DOCKER_VOLUMES_JSON": json.dumps(self.volumes),
               "AGENT_CLEAN_STAGING": str(self.root / "staging"), "AGENT_CLEAN_DISKS": "", **{name: "" for name in ROOT_SETTINGS}}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "LOCK", str(self.root / "lock" / "run.lock")), \
                mock.patch.object(self.m, "disks"), mock.patch.object(self.m, "dangling_volumes", side_effect=dangling), \
                mock.patch.object(self.m, "BUDGET_SECONDS", 2, create=True), contextlib.redirect_stdout(out):
            code = self.m.main(["docker-volumes", "--apply"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(self.calls("volume rm"), [], out.getvalue())

    def test_an_anonymous_volume_whose_newest_file_changed_1_day_ago_is_kept(self) -> None:
        # The file two levels down decides: every other entry is 11 days old.
        _ = self.volume("idle1", 1)
        step, said = self.run_step(True)
        self.assertEqual(self.calls("volume rm"), [])
        self.assertEqual(dict(step.kept), {"recent": 1})
        self.assertIn("/base/1/1259 changed 1.0 days ago, under 2 days", said)
        self.assertTrue(step.ok, said)

    def test_a_named_volume_no_container_uses_unchanged_for_30_days_is_kept(self) -> None:
        _ = self.volume("prodshape-data", 30, anonymous=False)
        step, said = self.run_step(True)
        self.assertEqual(self.calls("volume rm"), [])
        self.assertEqual(dict(step.kept), {"named": 1})
        self.assertIn("keep volume prodshape-data: a named volume, which this step never removes", said)
        self.assertTrue(step.ok, said)

    def test_a_volume_a_container_uses_by_the_check_right_before_its_removal_is_kept(self) -> None:
        # Both were in the first list of volumes no container uses; by the check right before its
        # removal, a container uses `taken`.
        _ = self.volume("taken", 3)
        _ = self.volume("unused", 3)
        step, said = self.run_step(True, STUB_DOCKER_DANGLING_AFTER="unused")
        self.assertEqual(self.calls("volume rm"), ["volume rm unused"])
        self.assertEqual(dict(step.kept), {"used": 1})
        self.assertIn("keep volume taken: a container uses it now, or it is gone", said)
        self.assertEqual(len(self.calls("volume ls")), 3)  # the first list, then once before each removal
        self.assertTrue(step.ok, said)

    def test_a_volume_docker_refuses_as_in_use_is_kept_without_failing_the_step(self) -> None:
        _ = self.volume("raced", 3)
        step, said = self.run_step(True, STUB_DOCKER_IN_USE="raced")
        self.assertEqual(self.calls("volume rm"), ["volume rm raced"])
        self.assertEqual(dict(step.kept), {"used": 1})
        self.assertIn("docker volume rm refused it: Error response from daemon: remove raced: volume is in use", said)
        self.assertTrue(step.ok, said)

    def test_a_dry_run_removes_nothing_and_says_what_it_would_with_its_size(self) -> None:
        data = self.volume("idle3", 3)
        _ = self.volume("idle1", 1)
        step, said = self.run_step(False)
        self.assertEqual(self.calls("volume rm"), [])
        self.assertTrue(data.is_dir())
        self.assertRegex(said, r"would remove volume idle3: \d+\.\d GB, unchanged for 3\.0 days")
        self.assertIn("docker-volumes: would remove 1 of 2 anonymous volumes no container uses", said)
        self.assertTrue(step.ok, said)

    def test_a_failed_removal_is_counted_and_the_rest_go_on(self) -> None:
        _ = self.volume("a-fails", 3)
        _ = self.volume("b-goes", 3)
        step, said = self.run_step(True, STUB_DOCKER_RM_FAIL="a-fails")
        self.assertEqual(self.calls("volume rm"), ["volume rm a-fails", "volume rm b-goes"])
        self.assertEqual((step.removed, dict(step.kept)), (1, {"failed": 1}))
        self.assertIn("keep volume a-fails: docker volume rm failed: Error response from daemon: remove a-fails: "
                      "input/output error", said)
        self.assertFalse(step.ok)

    def test_a_volume_whose_mountpoint_is_missing_or_unreadable_is_kept_and_the_run_exits_0(self) -> None:
        # One odd volume must not fail every run, and tell the box-health lead, every 6 hours. The run
        # goes through run_steps, which gives main's exit code; the volume after them still goes.
        shutil.rmtree(self.volume("a-missing", 3))
        odd = {"a-missing": "cannot read its mountpoint"}
        if not IS_ROOT:  # root reads a directory of mode 0 all the same
            unreadable = self.volume("b-unreadable", 3)
            unreadable.chmod(0)
            self.addCleanup(unreadable.chmod, 0o755)
            odd["b-unreadable"] = "cannot read"
        _ = self.volume("c-goes", 3)
        env = {"STUB_DOCKER_DANGLING": " ".join(str(v["Name"]) for v in self.volumes),
               "STUB_DOCKER_VOLUMES_JSON": json.dumps(self.volumes), "AGENT_CLEAN_LOG": "", "AGENT_CLEAN_NOTIFY": "0"}
        steps: list[Any] = []
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            code = self.m.run_steps(["docker-volumes"], True, steps, True, time.time(), {})
        said = out.getvalue()
        self.assertEqual(code, 0, said)
        self.assertTrue(steps[0].ok, said)
        self.assertEqual(self.calls("volume rm"), ["volume rm c-goes"])
        self.assertEqual(dict(steps[0].kept), {"unreadable": len(odd)})
        for name, why in odd.items():
            self.assertIn(f"keep volume {name}: {why}", said)

    def test_a_bind_mount_in_a_volume_on_its_own_filesystem_keeps_it(self) -> None:
        # The owner proxy's review of 54100f6d: a bind mount of the same filesystem shares the device,
        # so the walk cannot see it, and Docker's local driver would remove the volume's directory down
        # into it. The mount table, read right before the rm, keeps it. A real mount needs root: the
        # script reads a mount table that has one under the volume's _data.
        data = self.volume("bound", 3)
        _ = self.volume("free", 3)
        mountinfo = self.root / "mountinfo"
        _ = mountinfo.write_text(Path("/proc/self/mountinfo").read_text(encoding="utf-8")
                                 + f"999 1 0:99 /elsewhere {data}/base rw,relatime - ext4 /dev/fake rw\n", encoding="utf-8")
        real_open = open

        def opened(file: Any, *args: Any, **kwargs: Any) -> Any:
            return real_open(mountinfo if file == "/proc/self/mountinfo" else file, *args, **kwargs)

        with mock.patch.object(self.m, "open", opened, create=True):
            step, said = self.run_step(True)
        self.assertEqual(self.calls("volume rm"), ["volume rm free"])
        self.assertEqual(dict(step.kept), {"mount": 1})
        self.assertIn(f"keep volume bound: a filesystem is mounted at {data}/base", said)
        self.assertTrue(step.ok, said)

    def test_a_mount_table_that_cannot_be_read_keeps_the_volume_and_fails_the_step(self) -> None:
        # Whether anything is mounted in the volume's directory is then not known: it stays, as unknown.
        _ = self.volume("idle3", 3)
        real_open = open

        def opened(file: Any, *args: Any, **kwargs: Any) -> Any:
            if file == "/proc/self/mountinfo":
                raise PermissionError(errno.EACCES, "Permission denied", file)
            return real_open(file, *args, **kwargs)

        with mock.patch.object(self.m, "open", opened, create=True):
            step, said = self.run_step(True)
        self.assertEqual(self.calls("volume rm"), [])
        self.assertEqual(dict(step.kept), {"unknown": 1})
        self.assertIn("keep volume idle3: the mount table cannot be read", said)
        self.assertFalse(step.ok)

    def test_an_entry_on_another_filesystem_keeps_the_volume(self) -> None:
        # A real mount needs root: the walk is shown `base` on another device, as a mount there shows it.
        data = self.volume("mounted", 3)
        _ = self.volume("free", 3)
        moved = str(data / "base")
        real_scandir = os.scandir

        class Entry:
            def __init__(self, entry: os.DirEntry[str]) -> None:
                self.entry: os.DirEntry[str] = entry
                self.path: str = entry.path

            def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
                st = self.entry.stat(follow_symlinks=follow_symlinks)
                if self.path != moved:
                    return st
                fields = list(st[:10])
                fields[2] = st.st_dev + 1
                return os.stat_result(fields)

        @contextlib.contextmanager
        def scandir(path: str) -> Iterator[list[Entry]]:
            with real_scandir(path) as entries:
                yield [Entry(e) for e in entries]

        with mock.patch.object(self.m.os, "scandir", scandir):
            step, said = self.run_step(True)
        self.assertEqual(self.calls("volume rm"), ["volume rm free"])
        self.assertEqual(dict(step.kept), {"mount": 1})
        self.assertIn(f"keep volume mounted: a filesystem is mounted at {moved}", said)

    def test_a_volume_whose_files_have_old_mtimes_but_new_ctimes_is_kept(self) -> None:
        # Files copied into a new volume can keep old mtimes; their ctime is when they came. Here the
        # run's clock is a minute after the real time, so every entry's ctime is about a minute old and
        # every mtime 3 days or more.
        self.now = time.time() + 60
        _ = self.volume("copied", 3)
        step, said = self.run_step(True, AGENT_CLEAN_VOLUME_NOW=str(self.now))
        self.assertEqual(self.calls("volume rm"), [])
        self.assertEqual(dict(step.kept), {"recent": 1})
        self.assertRegex(said, r"keep volume copied: \S+ changed 0\.0 days ago, under 2 days")

    def test_a_volume_of_another_driver_or_with_driver_options_is_kept(self) -> None:
        _ = self.volume("plugin", 3)
        _ = self.volume("tmpfs", 3)
        _ = self.volume("plain", 3)
        self.volumes[0]["Driver"] = "nfs-plugin"
        self.volumes[1]["Options"] = {"type": "tmpfs", "device": "tmpfs"}
        step, said = self.run_step(True)
        self.assertEqual(self.calls("volume rm"), ["volume rm plain"])
        self.assertEqual(dict(step.kept), {"driver": 2})
        self.assertIn("keep volume plugin: driver nfs-plugin: its data is not in a mountpoint of its own", said)
        self.assertIn("keep volume tmpfs: driver local with options: its data is not in a mountpoint of its own", said)

    def test_the_walk_does_not_follow_a_symlink_out_of_the_volume(self) -> None:
        # The volume holds a symlink to a directory outside it that changed at the run's clock. Read by
        # lstat, the link's own old times count, and the volume goes; followed, the outside directory's
        # times would keep it.
        outside = self.root / "outside"
        outside.mkdir()
        _ = (outside / "fresh").write_text("x", encoding="utf-8")
        for path in (outside / "fresh", outside):
            os.utime(path, (self.now, self.now))
        data = self.volume("linked", 3)
        (data / "base" / "link").symlink_to(outside)
        old = self.now - 13 * DAY
        for path in (data / "base" / "link", data / "base"):
            os.utime(path, (old, old), follow_symlinks=False)
        step, said = self.run_step(True)
        self.assertEqual(self.calls("volume rm"), ["volume rm linked"])
        self.assertTrue(step.ok, said)

    def test_a_volume_the_first_list_did_not_name_is_not_judged(self) -> None:
        # docker volume inspect is asked about the volumes no container uses; another volume in its
        # answer is left alone, even when a later list names it.
        _ = self.volume("unused", 3)
        _ = self.volume("not-listed", 3)
        step, said = self.run_step(True, STUB_DOCKER_DANGLING="unused", STUB_DOCKER_DANGLING_AFTER="unused not-listed")
        self.assertEqual(self.calls("volume rm"), ["volume rm unused"])
        self.assertEqual(dict(step.kept), {})
        self.assertNotIn("not-listed", said)
        self.assertIn("docker-volumes: removed 1 of 1 anonymous volumes", said)

    def test_a_volume_removed_since_it_was_listed_counts_as_gone(self) -> None:
        # Between the list and the inspect, Docker answers the rest and "no such volume" for it, exit 1;
        # between the check and the rm, its rm says the same. Neither fails the step.
        _ = self.volume("a-gone-before-inspect", 3)
        _ = self.volume("b-gone-before-rm", 3)
        _ = self.volume("c-goes", 3)
        step, said = self.run_step(True, STUB_DOCKER_VOLUMES_JSON=json.dumps(self.volumes[1:]),
                                   STUB_DOCKER_INSPECT_GONE="a-gone-before-inspect", STUB_DOCKER_RM_GONE="b-gone-before-rm")
        self.assertEqual(self.calls("volume rm"), ["volume rm b-gone-before-rm", "volume rm c-goes"])
        self.assertEqual((step.removed, dict(step.kept)), (1, {"gone": 2}))
        self.assertIn("keep volume a-gone-before-inspect: removed since it was listed", said)
        self.assertIn("keep volume b-gone-before-rm: removed since it was listed", said)
        self.assertTrue(step.ok, said)

    def test_a_bad_age_or_clock_setting_fails_the_step_before_any_removal(self) -> None:
        _ = self.volume("idle3", 3)
        for case, days, clock in (("0 days", 0, str(self.now)), ("nan", 2, "nan"), ("inf", 2, "inf"),
                                  ("-inf", 2, "-inf"), ("not a number", 2, "soon")):
            with self.subTest(case=case):
                self.log.unlink(missing_ok=True)
                with mock.patch.object(self.m, "VOLUME_DAYS", days):
                    step, said = self.run_step(True, AGENT_CLEAN_VOLUME_NOW=clock)
                self.assertIn("docker-volumes: refused: AGENT_CLEAN_VOLUME_DAYS must be 1 or more", said)
                self.assertEqual(self.calls("volume"), [])
                self.assertFalse(step.ok)

    def test_no_volume_goes_when_a_docker_query_fails(self) -> None:
        _ = self.volume("idle3", 3)
        for failing in ("volume-ls", "volume-inspect"):
            with self.subTest(failing=failing):
                self.log.unlink(missing_ok=True)
                step, said = self.run_step(True, STUB_DOCKER_FAIL=failing)
                self.assertIn("docker-volumes: remove no volume", said)
                self.assertEqual(self.calls("volume rm"), [])
                self.assertFalse(step.ok)

    def test_without_root_it_refuses_and_reads_nothing(self) -> None:
        _ = self.volume("idle3", 3)
        with mock.patch.object(self.m, "ROOT", False):
            step, said = self.run_step(False)
        self.assertIn("docker-volumes: refused", said)
        self.assertEqual(self.calls("volume"), [])
        self.assertFalse(step.ok)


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
            self.addCleanup(k.wait, CHILD_SECONDS)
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
        # They live until the test's cleanup kills them: a scan as this user takes minutes on a busy box.
        return [subprocess.Popen(["sleep", "infinity"]) for _ in range(2)]

    def test_a_namespace_is_read_through_another_process_when_its_first_has_exited(self) -> None:
        # Sol's re-review of 4b7b3815: a namespace was dropped when the process chosen to read it exited,
        # though another live process was in it.
        read: list[str] = []

        def add(scan: Any, table: str, kid: subprocess.Popen[bytes]) -> None:
            read.append(table)
            if len(read) == 1:  # the first process read in the namespace exits as its table is read
                kid.kill()
                _ = kid.wait(CHILD_SECONDS)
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

    def scan_with_a_reader_gone(self, how: str) -> tuple[Any, list[str], list[subprocess.Popen[bytes]]]:
        """The scan, with a `sleep` in a network namespace of its own (FAKE_NS) that is no reader of
        that namespace's socket table by the time it is read, right after the host's table, in one of
        these ways (HOW):

        - "exited": killed and reaped, its id then showing another namespace, as a later process's
          would;
        - "reused": still running, but its id showing another namespace and another start time, as a
          later thread with that id would (it must be alive then);
        - "joined": killed and reaped while a later `sleep` (a joiner), started after the scan listed
          /proc, is in FAKE_NS, as a child that inherited a bound socket or a joiner by nsenter is,
          with /run/residual/agent.sock in its table;
        - "unlisted": as "joined", but /proc cannot be listed again;
        - "window": as "joined", but the first joiner exits as its table is read, and starts another
          joiner as it goes, as a child forked after the pass over every thread would be;
        - "churn": as "window", but every joiner does.

        The scan, whether the first `sleep` was alive at the host's table, and the joiners. No table
        may be read through the first `sleep`."""
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        kid = subprocess.Popen(["sleep", "infinity"])
        self.addCleanup(kid.wait, CHILD_SECONDS)
        self.addCleanup(kid.kill)
        joiners: list[subprocess.Popen[bytes]] = []
        alive: list[str] = []
        real_ns, real_add, real_stat, real_listdir = m.net_namespace, m.add_unix_sockets, m.stat_fields, os.listdir

        def of(proc: subprocess.Popen[bytes], src: str) -> bool:
            return os.path.relpath(src, m.PROC).split(os.sep)[0] == str(proc.pid)

        def join() -> None:
            joiners.append(subprocess.Popen(["sleep", "infinity"]))
            self.addCleanup(joiners[-1].wait, CHILD_SECONDS)
            self.addCleanup(joiners[-1].kill)

        def ns(src: str) -> str:
            if of(kid, src):
                return "net:[4026500002]" if alive else FAKE_NS
            if any(of(j, src) for j in joiners):
                return FAKE_NS
            return real_ns(src)

        def add(scan: Any, table: str) -> None:
            src = os.path.dirname(os.path.dirname(table))
            joiner = next((j for j in joiners if of(j, src)), None)
            if table == os.path.join(m.PROC, "net", "unix"):  # the host's, read right before the namespaces'
                alive.append("alive" if kid.poll() is None else "gone")
                if how != "reused":
                    kid.kill()
                    _ = kid.wait(CHILD_SECONDS)
                if how not in ("exited", "reused"):
                    join()
            elif of(kid, src):
                raise AssertionError(f"a table read through a thread that is gone or left: {table}")
            elif joiner is not None:
                if how == "churn" or (how == "window" and joiner is joiners[0]):
                    joiner.kill()
                    _ = joiner.wait(CHILD_SECONDS)
                    join()
                    raise FileNotFoundError(2, "No such file or directory", table)
                scan.add("/run/residual/agent.sock", "file")
                return
            real_add(scan, table)

        def stat(pid_dir: str) -> list[str] | None:
            fields: list[str] | None = real_stat(pid_dir)
            if how == "reused" and alive and fields is not None and of(kid, pid_dir):
                fields = [*fields[:19], str(int(fields[19]) + 1), *fields[20:]]
            return fields

        def listdir(path: Any = ".") -> list[str]:
            if how == "unlisted" and alive and path == m.PROC:
                raise PermissionError(13, "Permission denied", path)
            return real_listdir(path)

        scan = m.Scan()
        with mock.patch.object(m, "net_namespace", ns), mock.patch.object(m, "add_unix_sockets", add), \
                mock.patch.object(m, "stat_fields", stat), mock.patch.object(m.os, "listdir", listdir):
            m.scan_host(scan)
        scan.finish()
        return scan, alive, joiners

    def test_a_reader_gone_before_its_namespace_is_read_holds_nothing(self) -> None:
        # The first removing run on sami-devbox (2026-12-19, at 736fb007): stale-tmp stopped on "the
        # read of /proc is not complete (cannot read the unix sockets of net:[4026577591]:
        # /proc/578114/task/578114 left it)". The scan takes minutes; a thread recorded early is gone
        # by the time its namespace's table is read, and its id can name a later thread elsewhere. A
        # gone thread holds nothing and no table is read through it; with no thread in the namespace
        # now, nobody is left to hold a socket there, and the read is complete. (A namespace a live
        # thread left, with none in it now, still stops the scan:
        # test_a_namespace_every_member_left_and_no_thread_is_in_stops_the_scan.)
        for how in ("exited", "reused"):
            with self.subTest(how=how):
                scan, alive, _ = self.scan_with_a_reader_gone(how)
                self.assertEqual(alive, ["alive"])  # the scan did not outlive it
                self.assertEqual([p for p in scan.problems if FAKE_NS in p], [], scan.problems)

    def test_a_thread_that_came_into_a_namespace_after_the_listing_has_its_sockets_held(self) -> None:
        # The owner proxy's review of 44edea53: when every thread seen in a namespace was gone, its
        # table was passed over, and a later thread in it (here a `sleep` started after the scan listed
        # /proc) had its bound socket unheld. A pass over every thread finds it. (A namespace every
        # thread seen in left: test_a_namespace_every_member_left_is_read_through_a_thread_in_it_now.)
        scan, _, _ = self.scan_with_a_reader_gone("joined")
        self.assertIsNotNone(scan.user_of("/run/residual/agent.sock"), scan.problems)
        self.assertEqual([p for p in scan.problems if FAKE_NS in p], [], scan.problems)

    def test_a_thread_forked_after_a_pass_whose_finds_are_gone_has_its_sockets_held(self) -> None:
        # The owner proxy's review of 98b10038 (its residual_window.py): the threads the pass over every
        # thread found were gone before the table was read, and the namespace was passed over though a
        # child forked after that pass held an inherited bound socket in it (a window of about 9 s at
        # load 1400). Another pass follows, up to NAMESPACE_PASSES in all.
        scan, _, joiners = self.scan_with_a_reader_gone("window")
        self.assertEqual(len(joiners), 2)
        self.assertIsNotNone(scan.user_of("/run/residual/agent.sock"), scan.problems)
        self.assertEqual([p for p in scan.problems if FAKE_NS in p], [], scan.problems)

    def test_a_namespace_whose_threads_keep_going_before_its_read_makes_the_scan_incomplete(self) -> None:
        scan, _, joiners = self.scan_with_a_reader_gone("churn")
        self.assertEqual(len(joiners), 4)  # one before each of the 3 passes, and the one the last one started
        problems = [p for p in scan.problems if FAKE_NS in p]
        self.assertEqual(len(problems), 1, scan.problems)
        self.assertIn("before its table could be read, in 3 passes over every thread", problems[0])
        self.assertIsNone(scan.user_of("/run/residual/agent.sock"))

    def test_a_look_for_a_later_thread_that_cannot_finish_makes_the_scan_incomplete(self) -> None:
        scan, _, _ = self.scan_with_a_reader_gone("unlisted")
        problems = [p for p in scan.problems if FAKE_NS in p]
        self.assertEqual(len(problems), 1, scan.problems)
        self.assertIn("the look for a thread now in it is not complete: cannot list /proc", problems[0])
        self.assertIsNone(scan.user_of("/run/residual/agent.sock"))

    def test_a_thread_state_that_cannot_be_read_in_the_look_for_a_thread_is_said_as_such(self) -> None:
        # The owner proxy's review of 98b10038: a failed read of a thread's state was said as a failed
        # read of its network namespace.
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        me = os.path.join(m.PROC, str(os.getpid()), "task", str(os.getpid()))
        real_ns = m.net_namespace

        def ns(src: str) -> str:
            return FAKE_NS if src == me else real_ns(src)

        def leaving(task: str) -> bool:
            raise OSError(errno.EIO, "Input/output error", task)

        with mock.patch.object(m, "net_namespace", ns), mock.patch.object(m, "leaving", leaving):
            _, why = m.threads_in({FAKE_NS})
        self.assertEqual(why, f"cannot read the state of {me}: [Errno 5] Input/output error: '{me}'")

    def test_an_id_reused_between_the_namespace_and_start_time_reads_fails_closed(self) -> None:
        # The owner proxy's review of 44edea53: the thread's start time was read before its namespace.
        # An id reused between the two reads then recorded the later thread's namespace with the
        # earlier thread's start time, and the earlier thread's namespace not at all. Read after the
        # namespace, the start time is the later thread's: in the earlier namespace it is a live
        # thread that left, and the scan is incomplete.
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        kid = subprocess.Popen(["sleep", "infinity"])
        self.addCleanup(kid.wait, CHILD_SECONDS)
        self.addCleanup(kid.kill)
        task = os.path.join(m.PROC, str(kid.pid), "task", str(kid.pid))
        reused: list[bool] = []  # the id names the later thread from the first read of the two on
        real_ns, real_start, real_add = m.net_namespace, m.start_time, m.add_unix_sockets

        def ns(src: str) -> str:
            if src != task:
                return real_ns(src)
            later = bool(reused)
            reused.append(True)
            return "net:[4026500003]" if later else FAKE_NS

        def start(src: str) -> str:
            if src != task:
                return real_start(src)
            later = bool(reused)
            reused.append(True)
            return str(int(real_start(src)) + (1 if later else 0))

        def add(scan: Any, table: str) -> None:
            if not table.startswith(task + "/"):
                real_add(scan, table)

        scan = m.Scan()
        with mock.patch.object(m, "net_namespace", ns), mock.patch.object(m, "start_time", start), \
                mock.patch.object(m, "add_unix_sockets", add):
            m.scan_host(scan)
        scan.finish()
        problems = [p for p in scan.problems if FAKE_NS in p]
        self.assertEqual(len(problems), 1, scan.problems)
        self.assertIn("left it", problems[0])

    def eagain_lookups(self, m: Any, answers: list[int]) -> tuple[int, list[float], list[str]]:
        """openat2 on a RESOLVE_BENEATH lookup (walk_from's, a caller other than stat_in_root), once for
        each of ANSWERS, the number of times the kernel answers it EAGAIN before it passes, on a clock
        of the test's own: each openat2(2) call takes 1 ms, and a pause takes as long as it asks. The
        number of calls, the pauses, and the result of each lookup: "fd", or the error it raised."""
        real_call = m.openat2_call
        clock = [1000.0]
        calls: list[str] = []
        paused: list[float] = []
        results: list[str] = []

        def sleep(seconds: float) -> None:
            paused.append(seconds)
            clock[0] += seconds

        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp).resolve()
            _ = (here / "f").write_text("x", encoding="utf-8")
            dirfd = os.open(here, os.O_PATH | os.O_DIRECTORY)
            try:
                for fails in answers:
                    left = [fails]

                    def call(dirfd: int, path: str, resolve: int, left: list[int] = left) -> int:
                        calls.append(path)
                        clock[0] += 0.001
                        if left[0] > 0:
                            left[0] -= 1
                            raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN), path)
                        return int(real_call(dirfd, path, resolve))

                    with mock.patch.object(m, "openat2_call", call), mock.patch.object(m.time, "sleep", sleep), \
                            mock.patch.object(m.time, "monotonic", lambda: clock[0]):
                        try:
                            os.close(m.openat2(dirfd, "f", m.RESOLVE_BENEATH | m.RESOLVE_NO_SYMLINKS))
                            results.append("fd")
                        except OSError as e:
                            results.append(str(e))
            finally:
                os.close(dirfd)
        return len(calls), paused, results

    def test_a_lookup_that_answers_eagain_is_tried_again_at_once_then_every_10_ms_for_2_s(self) -> None:
        # openat2(2) answers EAGAIN under RESOLVE_IN_ROOT or RESOLVE_BENEATH when a rename or mount races
        # a `..` in the lookup, and says the caller may try again. Measured in a live Bazel
        # linux-sandbox on sami-devbox, EAGAIN comes in bursts: the worst of 2,000 lookups tried back to
        # back needed 94 tries in a row, over 11.07 ms. The tries are in openat2 itself, so every caller
        # has them: at once for the first 200, then every 10 ms, until 2 s from the first EAGAIN.
        m = load_agent_clean()
        m.EAGAIN.reset()
        calls, paused, results = self.eagain_lookups(m, [94])
        self.assertEqual((calls, paused, results), (95, [], ["fd"]))  # no pause at all
        m.EAGAIN.reset()
        calls, paused, results = self.eagain_lookups(m, [1_000_000])
        # 200 tries over 199 ms, then 164 more 11 ms apart: past 2 s at the 364th.
        self.assertEqual((calls, len(paused), set(paused)), (364, 164, {0.01}))
        self.assertEqual(results, ["[Errno 11] Resource temporarily unavailable (364 tries over 2003.0 ms): 'f'"])

    def test_a_read_of_proc_spends_its_own_cap_on_eagain_then_retries_no_more(self) -> None:
        # Each read of /proc spends OPENAT2_EAGAIN_SCAN_SECONDS on EAGAIN in all (60; 0.5 here); past
        # that a lookup that meets EAGAIN fails at once, and the read is not complete. scan_host starts
        # each read with the whole budget.
        m = load_agent_clean()
        m.EAGAIN.reset()
        with mock.patch.object(m, "OPENAT2_EAGAIN_SCAN_SECONDS", 0.5):
            calls, paused, results = self.eagain_lookups(m, [1_000_000, 1_000_000, 0, 3])
        spent = "; this read of /proc has spent its 0.5 s on EAGAIN): 'f'"
        self.assertEqual(results, [f"[Errno 11] Resource temporarily unavailable (228 tries over 507.0 ms{spent}",
                                   f"[Errno 11] Resource temporarily unavailable (1 try over 0.0 ms{spent}",
                                   "fd",  # a lookup that passes at once still does
                                   f"[Errno 11] Resource temporarily unavailable (1 try over 0.0 ms{spent}"])
        self.assertEqual((calls, len(paused)), (228 + 1 + 1 + 1, 28))
        with tempfile.TemporaryDirectory() as tmp:  # an empty /proc: scan_host has nothing to read
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": tmp}):
                scratch = load_agent_clean()
            scratch.EAGAIN.spent = 60.0
            with contextlib.redirect_stdout(io.StringIO()):
                scratch.scan_host(scratch.Scan())
            self.assertEqual(scratch.EAGAIN.spent, 0.0)

    def leaving_readers(self, joins: bool) -> tuple[Any, str, list[str]]:
        """Two `sleep`s in the fake namespace each leave it as its table is read (as dockerd's threads go
        back from a container's namespace). A third, outside it during the scan, joins it then when
        JOINS. The scan, its fake namespace, and the tables read."""
        kids = [subprocess.Popen(["sleep", "infinity"]) for _ in range(3)]  # run_scan's cleanup kills them
        members, late = {kids[0].pid, kids[1].pid}, kids[2].pid
        moved: set[int] = set()
        read: list[str] = []

        def add(scan: Any, table: str, kid: subprocess.Popen[bytes]) -> None:
            read.append(table)
            if kid.pid in members:
                moved.add(kid.pid)  # back to its own namespace while its table is read
                scan.add("/run/wrong-namespace/agent.1", "file")
                return
            scan.add("/run/elsewhere/agent.1", "file")

        def fake_for(kid: subprocess.Popen[bytes], src: str) -> str | None:
            if kid.pid in moved:
                return "net:[4026500001]"
            if kid.pid == late:
                return FAKE_NS if joins and moved == members else None
            return FAKE_NS

        scan, fake = self.run_scan(add, kids, fake_for)
        return scan, fake, read

    def test_a_namespace_every_member_left_is_read_through_a_thread_in_it_now(self) -> None:
        # When the threads first seen in a namespace leave it, look for a thread in it now.
        scan, fake, read = self.leaving_readers(joins=True)
        self.assertEqual(len(read), 3, read)
        self.assertEqual([p for p in scan.problems if fake in p], [])
        self.assertIsNotNone(scan.user_of("/run/elsewhere/agent.1"), scan.problems)

    def test_a_namespace_every_member_left_and_no_thread_is_in_stops_the_scan(self) -> None:
        # A namespace kept alive only by a socket's handle or a bound nsfs can hold a bound path no
        # thread shows: with no thread in it, the scan is not complete, as before.
        scan, fake, read = self.leaving_readers(joins=False)
        self.assertEqual(len(read), 2, read)
        problems = [p for p in scan.problems if fake in p]
        self.assertEqual(len(problems), 1, scan.problems)
        self.assertIn("left it, and no thread is in it now", problems[0])

    def test_a_namespace_no_thread_is_in_is_read_through_the_handle_the_scan_holds(self) -> None:
        # A namespace whose original threads have left can still hold a socket.
        # As root the scan holds a handle on each namespace from the first thread it sees in it, and
        # when no thread is in it a child joins it through that handle and reads its table
        # (netns_table). That needs root, so the join and read are stood in for here; the sudo test
        # test_a_namespace_whose_only_thread_left_is_read_through_the_held_handle does them for real.
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        me = os.path.join(m.PROC, str(os.getpid()), "task", str(os.getpid()))
        gone = os.path.join(m.PROC, "999999999", "task", "999999999")
        members = {"gone": [(gone, "1")], "left": [(me, m.start_time(me))]}
        table = (b"Num       RefCount Protocol Flags    Type St Inode Path\n"
                 b"0000000000000000: 00000002 00000000 00010000 0001 01 4242 /run/held/agent.sock\n")
        real_ns = m.net_namespace

        def ns(src: str) -> str:  # this thread was seen in FAKE_NS and has left it
            return "net:[4026500009]" if src == me else real_ns(src)

        def joined(fd: int, seconds: float) -> bytes:
            self.assertEqual(fd, 99)
            self.assertLessEqual(seconds, 60)  # within the read's time left
            return table

        def refused(fd: int, seconds: float) -> bytes:
            raise OSError(errno.EIO, "the child that reads it exited 1: setns: Operation not permitted")

        cases = (  # (who, as root, a handle, the read through it, problem expected, the path held)
            ("gone", True, True, joined, "", True), ("left", True, True, joined, "", True),
            ("gone", True, True, refused, "the handle the scan holds on it gave no table: the child that reads it "
                                          "exited 1: setns", False),
            ("left", True, True, refused, "the handle the scan holds on it gave no table", False),
            ("gone", False, True, joined, "", False), ("left", False, True, joined, "left it, and no thread is in it now", False),
            ("gone", True, False, joined, "", False), ("left", True, False, joined, "left it, and no thread is in it now", False))
        for who, root, handle, read, problem, holds in cases:
            with self.subTest(who=who, root=root, handle=handle, read=read.__name__):
                scan = m.Scan()
                if handle:
                    scan.netns_handles[FAKE_NS] = 99  # a stand-in: nothing here closes it
                with mock.patch.object(m, "ROOT", root), mock.patch.object(m, "net_namespace", ns), \
                        mock.patch.object(m, "threads_in", lambda namespaces, ends: ({}, "")), \
                        mock.patch.object(m, "netns_table", read):
                    m.namespace_tables(scan, {FAKE_NS: members[who]})
                scan.netns_handles.clear()
                scan.finish()
                problems = [p for p in scan.problems if FAKE_NS in p]
                if problem:
                    self.assertEqual(len(problems), 1, scan.problems)
                    self.assertIn(problem, problems[0])
                else:
                    self.assertEqual(problems, [])
                self.assertEqual(scan.user_of("/run/held/agent.sock") is not None, holds, scan.problems)

    def test_the_scan_holds_one_handle_on_a_namespace_it_sees_and_closes_it(self) -> None:
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        me = os.path.join(m.PROC, str(os.getpid()), "task", str(os.getpid()))
        namespace = m.net_namespace(me)
        scan = m.Scan()
        m.hold_netns(scan, me, "net:[1]")  # the thread is not in that namespace: no handle is kept
        self.assertEqual(scan.netns_handles, {})
        m.hold_netns(scan, me, namespace)
        fd = scan.netns_handles[namespace]
        self.assertEqual(os.readlink(f"/proc/self/fd/{fd}"), namespace)
        scan.release_netns()
        self.assertEqual(scan.netns_handles, {})
        with self.assertRaises(OSError):
            _ = os.fstat(fd)

    @unittest.skipIf(IS_ROOT, "root may join a namespace")
    def test_a_read_through_a_handle_without_root_says_why_it_failed(self) -> None:
        # The child that joins a namespace runs for real here: setns needs root, and says so.
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        fd = os.open(f"/proc/{os.getpid()}/ns/net", os.O_RDONLY | os.O_CLOEXEC)
        self.addCleanup(os.close, fd)
        with self.assertRaises(OSError) as raised:
            _ = m.netns_table(fd)
        self.assertIn("the child that reads it exited 1: setns: Operation not permitted", str(raised.exception))

    def test_a_thread_in_a_namespace_of_its_own_has_its_table_read(self) -> None:
        # Sol's re-review of 586869e6: only the main thread's network namespace was read.
        code = ("import threading\n"
                "threading.Thread(target=threading.Event().wait).start(); print('ok', flush=True); threading.Event().wait()\n")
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

    def test_a_container_path_is_translated_through_its_mount_namespace(self) -> None:
        # The host reads a container's processes itself: a path such a process names, as its mount
        # namespace sees it, is at the host path its mount's device and directory give.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "self").mkdir()
            (proc / "4242").mkdir()
            (proc / "4242" / "root").symlink_to("/")
            _ = (proc / "self" / "mountinfo").write_text(
                "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
                "2 1 259:3 / /mnt/scratch rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            _ = (proc / "4242" / "mountinfo").write_text(
                "10 9 0:77 / / rw - overlay overlay rw,lowerdir=/var/lib/docker/overlay2/l/A:/var/lib/docker/overlay2/l/B,"
                "upperdir=/var/lib/docker/overlay2/x/diff,workdir=/var/lib/docker/overlay2/x/work\n"
                "11 10 259:3 /sami /workspace rw - ext4 /dev/nvme0n3 rw\n"
                "12 10 8:1 /home/sami/src /home/sami/src rw - ext4 /dev/sda1 rw\n"
                "13 10 0:88 / /tmp rw - tmpfs tmpfs rw\n"
                "14 11 259:3 /sami/with\\040space /workspace/spaced rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            spaces = m.MountSpaces()
            key = ("mnt:[1]", 0, 0)
            _ = spaces.table(key, str(proc / "4242"))
            for seen, hosts in (("/workspace/session-tmp/x", ["/mnt/scratch/sami/session-tmp/x"]), ("/workspace", ["/mnt/scratch/sami"]),
                                ("/home/sami/src/repo", ["/home/sami/src/repo"]), ("/workspace/spaced/f", ["/mnt/scratch/sami/with space/f"]),
                                ("/tmp/x", []), ("/usr/bin/sh", [])):
                with self.subTest(seen=seen):
                    self.assertEqual(spaces.to_host(key, seen), hosts)
            # The overlay at its root, which no host mount shows, reaches the directories it is made of.
            self.assertEqual(spaces.reach(key), ["/home/sami/src", "/mnt/scratch/sami", "/mnt/scratch/sami/with space",
                                                 "/var/lib/docker/overlay2/l/A", "/var/lib/docker/overlay2/l/B",
                                                 "/var/lib/docker/overlay2/x/diff", "/var/lib/docker/overlay2/x/work"])

    def test_a_namespace_with_no_mount_data_blocks_everything(self) -> None:
        # Sol's review of 9822a89c: a namespace whose mount data was empty gave an empty reach, which
        # blocked nothing though a live process in it could not be read.
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        kid = subprocess.Popen(["sleep", "infinity"])
        self.addCleanup(kid.wait, CHILD_SECONDS)
        self.addCleanup(kid.kill)
        real_readlink, real_mountinfo = os.readlink, m.mountinfo

        def readlink(path: Any, *args: Any, **kwargs: Any) -> str:
            if str(path) == f"/proc/{kid.pid}/ns/mnt":
                return "mnt:[4026599998]"
            if str(path) == f"/proc/{kid.pid}/cwd":
                raise PermissionError(13, "Permission denied", str(path))
            return real_readlink(path, *args, **kwargs)

        scan = m.Scan()
        with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m, "ROOT", True), \
                mock.patch.object(m, "mountinfo", side_effect=lambda path: [] if path == f"/proc/{kid.pid}/mountinfo" else real_mountinfo(path)):
            m.scan_host(scan)
        self.assertEqual([p for p, _ in scan.scoped if str(kid.pid) in p], [])
        self.assertEqual(len([p for p in scan.problems if f"process {kid.pid} " in p]), 1, scan.problems)

    def test_a_leader_that_exits_while_it_is_read_is_read_again_through_its_threads(self) -> None:
        # Sol's review of 9822a89c: when a leader exited while its process was read, the process was
        # taken for gone though a worker thread still ran and had a file open.
        with tempfile.TemporaryDirectory() as tmp:
            held = Path(tmp) / "held"
            held.mkdir()
            _ = (held / "f").write_text("x", encoding="utf-8")
            m = load_agent_clean()
            if not m.REAL_PROC:
                self.skipTest("needs the real /proc")
            code = ("import ctypes, sys, threading, time\n"
                    "path = sys.stdin.readline().strip()\n"
                    "def work():\n    f = open(path); threading.Event().wait()\n"
                    "threading.Thread(target=work).start(); time.sleep(0.5)\n"
                    "ctypes.CDLL(None).pthread_exit(None)\n")
            kid = subprocess.Popen([sys.executable, "-c", code], cwd="/", stdin=subprocess.PIPE, text=True)
            self.addCleanup(kid.wait, CHILD_SECONDS)
            self.addCleanup(kid.kill)
            assert kid.stdin is not None
            _ = kid.stdin.write(f"{held / 'f'}\n")
            kid.stdin.flush()
            for _ in range(100):
                if Path(f"/proc/{kid.pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] == "Z":
                    break
                time.sleep(0.05)
            d = f"/proc/{kid.pid}"
            real_live_dir = m.live_dir
            calls: list[str] = []

            def stale_then_real(pid_dir: str) -> Any:
                if pid_dir == d and not calls:
                    calls.append(pid_dir)
                    return d  # the leader was alive when its state was read
                return real_live_dir(pid_dir)

            scan = m.Scan()
            with mock.patch.object(m, "live_dir", side_effect=stale_then_real):
                m.scan_host(scan)
            scan.finish()
            self.assertTrue(calls)
            self.assertIsNotNone(scan.user_of(str(held)), scan.problems)

    def test_an_overlay_whose_directories_are_not_named_has_an_unknown_reach(self) -> None:
        # Sol's review of 9822a89c: an overlay no host mount shows gave an empty reach. Its lowerdir,
        # upperdir and workdir are its reach; with none named, the reach is unknown.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "self").mkdir()
            _ = (proc / "self" / "mountinfo").write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            for case, options, reach in (
                    ("named", "rw,lowerdir=/d/l1:/d/l2,upperdir=/d/u,workdir=/d/w", ["/d/l1", "/d/l2", "/d/u", "/d/w"]),
                    # Review of 0adabee5: the new mount API's keys name one layer each, and were dropped.
                    ("named one by one", "rw,lowerdir+=/d/l1,lowerdir+=/d/l:2,datadir+=/d/data,upperdir=/d/u,workdir=/d/w",
                     ["/d/data", "/d/l1", "/d/l:2", "/d/u", "/d/w"]),
                    ("not named", "rw", None)):
                with self.subTest(case=case):
                    (proc / case).mkdir()
                    (proc / case / "root").symlink_to("/")
                    _ = (proc / case / "mountinfo").write_text(f"10 9 0:77 / / rw - overlay overlay {options}\n", encoding="utf-8")
                    spaces = m.MountSpaces()
                    key = ("mnt:[1]", 0, 0)
                    _ = spaces.table(key, str(proc / case))
                    self.assertEqual(spaces.reach(key), reach)

    def test_a_worker_in_a_mount_namespace_of_its_own_is_translated_through_it(self) -> None:
        # Sol's review of 9822a89c: a worker thread's mount namespace was never read, so its working
        # directory in a private bind of /workspace had no host path.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "self").mkdir()
            _ = (proc / "self" / "mountinfo").write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
                                                         "2 1 259:3 / /mnt/scratch rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            (proc / "net").mkdir()
            _ = (proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
            d = proc / "4242"
            for task, ns, mounts, cwd in (("4242", "mnt:[1]", "10 9 8:1 / / rw - ext4 /dev/sda1 rw\n", "/"),
                                          ("4243", "mnt:[2]", "10 9 8:1 / / rw - ext4 /dev/sda1 rw\n"
                                                              "11 10 259:3 /sami /workspace rw - ext4 /dev/nvme0n3 rw\n", "/workspace/held")):
                t = d / "task" / task
                (t / "ns").mkdir(parents=True)
                (t / "fd").mkdir()
                (t / "ns" / "mnt").symlink_to(ns)
                (t / "root").symlink_to("/")
                (t / "cwd").symlink_to(cwd)
                _ = (t / "stat").write_text(f"{task} (x) S 1 1 1\n", encoding="utf-8")
                _ = (t / "mountinfo").write_text(mounts, encoding="utf-8")
            (d / "ns").mkdir()
            (d / "ns" / "mnt").symlink_to("mnt:[1]")
            (d / "fd").mkdir()
            for name, target in (("cwd", "/"), ("exe", "/usr/bin/python3"), ("root", "/")):
                (d / name).symlink_to(target)
            _ = (d / "stat").write_text("4242 (x) S 1 1 1\n", encoding="utf-8")
            _ = (d / "mountinfo").write_text("10 9 8:1 / / rw - ext4 /dev/sda1 rw\n", encoding="utf-8")
            for name in ("cmdline", "environ", "maps"):
                _ = (d / name).write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertIn("/mnt/scratch/sami/held", scan.held)

    def fake_view_process(self, proc: Path, leader_mounts: str, worker_mounts: str, worker_cwd: str) -> None:
        """Process 4242 in a scratch /proc, its leader in view mnt:[1] and its worker 4243 in mnt:[2]."""
        (proc / "self").mkdir(exist_ok=True)
        _ = (proc / "self" / "mountinfo").write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
                                                     "2 1 259:3 / /mnt/scratch rw - ext4 /dev/nvme0n3 rw\n"
                                                     "3 1 8:9 / /srv rw - ext4 /dev/sdb1 rw\n", encoding="utf-8")
        (proc / "net").mkdir(exist_ok=True)
        _ = (proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
        d = proc / "4242"
        for task, ns, mounts, cwd in (("4242", "mnt:[1]", leader_mounts, "/"), ("4243", "mnt:[2]", worker_mounts, worker_cwd)):
            t = d / "task" / task
            (t / "ns").mkdir(parents=True)
            (t / "fd").mkdir()
            (t / "ns" / "mnt").symlink_to(ns)
            (t / "root").symlink_to("/")
            (t / "cwd").symlink_to(cwd)
            _ = (t / "stat").write_text(f"{task} (x) S 1 1 1\n", encoding="utf-8")
            _ = (t / "mountinfo").write_text(mounts, encoding="utf-8")
        (d / "ns").mkdir()
        (d / "ns" / "mnt").symlink_to("mnt:[1]")
        (d / "fd").mkdir()
        for name, target in (("cwd", "/"), ("exe", "/usr/bin/python3"), ("root", "/")):
            (d / name).symlink_to(target)
        _ = (d / "stat").write_text("4242 (x) S 1 1 1\n", encoding="utf-8")
        _ = (d / "mountinfo").write_text(leader_mounts, encoding="utf-8")
        for name in ("cmdline", "environ", "maps"):
            _ = (d / name).write_text("", encoding="utf-8")

    def test_an_unreadable_worker_blocks_what_its_own_view_reaches(self) -> None:
        # Sol's review of 4dac9226: a worker whose working directory gave EACCES was scoped by its
        # leader's view, so a directory only the worker's own namespace reaches was removed.
        overlay = "10 9 0:77 / / rw - overlay overlay rw,lowerdir=/d/l,upperdir=/d/u,workdir=/d/w\n"
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            self.fake_view_process(proc, overlay, overlay + "11 10 259:3 /sami /workspace rw - ext4 /dev/nvme0n3 rw\n",
                                   "/workspace/x")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            real_readlink = os.readlink

            def readlink(path: Any, *args: Any, **kwargs: Any) -> str:
                if str(path) == str(proc / "4242" / "task" / "4243" / "cwd"):
                    raise PermissionError(13, "Permission denied", str(path))
                return real_readlink(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.blocker("/mnt/scratch/sami/x"), scan.scoped)

    @unittest.skipIf(IS_ROOT, "root reads every file")
    def test_a_worker_whose_state_cannot_be_read_blocks_what_its_own_view_reaches(self) -> None:
        # Sol's check of dcbce2de: a worker's state was read outside the thread's wrapper, so its EACCES
        # was scoped by the leader's view, and a directory only the worker's namespace reaches was removed.
        overlay = "10 9 0:77 / / rw - overlay overlay rw,lowerdir=/d/l,upperdir=/d/u,workdir=/d/w\n"
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            self.fake_view_process(proc, overlay, overlay + "11 10 259:3 /sami /workspace rw - ext4 /dev/nvme0n3 rw\n",
                                   "/workspace/x")
            stat = proc / "4242" / "task" / "4243" / "stat"
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            scan = m.Scan()
            stat.chmod(0)
            try:
                with mock.patch.object(m, "ROOT", True):
                    m.scan_host(scan)
            finally:
                stat.chmod(0o644)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.blocker("/mnt/scratch/sami/x"), scan.scoped)

    def test_a_mount_another_namespace_also_shows_is_kept_as_a_mount(self) -> None:
        # CI at 9822a89c: a bind mount made in the test's own namespace reached other mount namespaces
        # (services receive the host's mounts), the host read held it as one of their mounts, and the
        # folder was kept as "a process holds .../dead/mnt", not as the mount it is. /proc is a mount
        # point in every namespace this runs in.
        m = load_agent_clean()
        scan = m.Scan()
        scan.add("/proc")
        scan.finish()
        step = m.Step("session-tmp", True)
        self.assertEqual(step.guarded("/proc", scan), ("mount", "a filesystem is mounted at /proc"))

    def test_a_directory_inside_an_overlay_directory_is_held(self) -> None:
        # Sol's check of dcbce2de: the backing directories were held as trees, but a directory inside
        # one (a lower directory at /candidate, the candidate /candidate/live) was not held. Only an
        # overlay's directories hold what is inside them; an ordinary working directory above does not.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            proc.mkdir()
            lower, upper, work, other = (Path(tmp) / name for name in ("candidate", "upper", "work", "other"))
            for d in (lower / "live", upper, work, other / "live"):
                d.mkdir(parents=True)
            overlay = f"10 9 0:77 / / rw - overlay overlay rw,lowerdir={lower},upperdir={upper},workdir={work}\n"
            self.fake_view_process(proc, overlay, overlay, "/")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.add(str(other), "tree")  # an ordinary working directory above other/live
            scan.finish()
            step = m.Step("session-tmp", True)
            self.assertEqual(step.guarded(str(lower / "live"), scan), ("held", f"a process holds {lower}"))
            self.assertIsNone(step.guarded(str(other / "live"), scan))

    def test_a_process_on_an_overlay_holds_its_backing_directories(self) -> None:
        # Sol's review of 4dac9226: a readable process whose root is an overlay did not hold the
        # overlay's lower, upper and work directories, so they could be removed.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            backing = [Path(tmp) / name for name in ("lower", "upper", "work")]
            for d in backing:
                d.mkdir()
            overlay = (f"10 9 0:77 / / rw - overlay overlay rw,lowerdir={backing[0]},upperdir={backing[1]},"
                       f"workdir={backing[2]}\n")
            proc.mkdir()
            self.fake_view_process(proc, overlay, overlay, "/")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            for d in backing:
                self.assertIsNotNone(scan.user_of(str(d)), d)

    def test_an_overlay_directory_is_held_at_its_host_path_too(self) -> None:
        # Review of 0adabee5: an overlay's directories were held only as its options name them, in the
        # view of whoever mounted it, never at the host path the view's mounts give them.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            proc.mkdir()
            mounts = ("10 9 0:77 / / rw - overlay overlay rw,lowerdir=/workspace/ovl/lower,upperdir=/workspace/ovl/upper,"
                      "workdir=/workspace/ovl/work\n11 10 259:3 /sami /workspace rw - ext4 /dev/nvme0n3 rw\n")
            self.fake_view_process(proc, mounts, mounts, "/")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            for name in ("lower", "upper", "work"):
                self.assertIsNotNone(scan.user_of(f"/mnt/scratch/sami/ovl/{name}"), name)
                self.assertIsNotNone(scan.backing_over(f"/mnt/scratch/sami/ovl/{name}/x"), name)

    def test_a_box_mount_holds_the_directory_it_is_mounted_on(self) -> None:
        # Sol's check of 481a642b: a mount point was translated through the filesystem mounted on it, so
        # with a tmpfs at /workspace/dead/mnt the host's .../dead, which it covers, was not held.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            proc.mkdir()
            mounts = ("10 9 0:99 / / rw - tmpfs tmpfs rw\n11 10 259:3 /sami /workspace rw - ext4 /dev/nvme0n3 rw\n"
                      "12 11 0:88 / /workspace/dead/mnt rw - tmpfs tmpfs rw\n")
            self.fake_view_process(proc, mounts, mounts, "/")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            step = m.Step("session-tmp", True)
            self.assertEqual(step.guarded("/mnt/scratch/sami/dead", scan),
                             ("held", "a process holds /mnt/scratch/sami/dead/mnt"))
            self.assertIsNone(step.guarded("/mnt/scratch/sami/other", scan))

    # Mount stacks Sol built, each as a box's mountinfo after its two root rows; the worker's working
    # directory; and the host path that must be held. They are on /srv's filesystem (8:9), which no
    # step cleans, so the walk's answer is used as it is.
    STACKS = {
        # ab0fe8b4: a tmpfs stacked on a bind at the same point hid the bind, which went unheld.
        "a bind under a tmpfs stacked on its point": (
            "12 11 8:9 /sami/dead /workspace/stack\n13 12 0:88 / /workspace/stack tmpfs\n", "/workspace/stack/f", "/srv/sami/dead"),
        # 23a3dd62: a child on the top bind (new) made the bind under it (old) the top.
        "a child on the top mount": (
            "12 11 8:9 /sami/old /workspace/stack\n13 12 8:9 /sami/new /workspace/stack\n"
            "14 13 0:88 / /workspace/stack/extra tmpfs\n", "/workspace/stack/live", "/srv/sami/new/live"),
        # 23a3dd62: a child of the covered bind, hidden with it, stayed in the lookup.
        "a child hidden under the covered mount": (
            "12 11 8:9 /sami/old /workspace/stack\n13 12 8:9 /sami/new /workspace/stack\n"
            "14 12 0:88 / /workspace/stack/extra tmpfs\n", "/workspace/stack/extra/live", "/srv/sami/new/extra/live"),
        # fb2ad0b2: the lookup stopped at the hidden child's point instead of the visible top below it.
        "a mount on the top under a hidden child's point": (
            "12 11 8:9 /sami/old /workspace/stack\n14 12 0:88 / /workspace/stack/extra tmpfs\n"
            "13 12 8:9 /sami/new /workspace/stack\n15 13 8:9 /sami/other /workspace/stack/extra/newmount\n",
            "/workspace/stack/extra/newmount/live", "/srv/sami/other/live"),
        # fb2ad0b2: two stacks at one point, one on the covered bind and one on the top, in each order.
        "two stacks at one point, the visible one first": (
            "12 11 8:9 /sami/old /workspace/stack\n13 12 8:9 /sami/new /workspace/stack\n"
            "15 13 8:9 /sami/other /workspace/stack/extra\n14 12 0:88 / /workspace/stack/extra tmpfs\n",
            "/workspace/stack/extra/live", "/srv/sami/other/live"),
        "two stacks at one point, the hidden one first": (
            "12 11 8:9 /sami/old /workspace/stack\n13 12 8:9 /sami/new /workspace/stack\n"
            "14 12 0:88 / /workspace/stack/extra tmpfs\n15 13 8:9 /sami/other /workspace/stack/extra\n",
            "/workspace/stack/extra/live", "/srv/sami/other/live"),
        "no child": (
            "12 11 8:9 /sami/old /workspace/stack\n13 12 8:9 /sami/new /workspace/stack\n",
            "/workspace/stack/live", "/srv/sami/new/live"),
    }

    @staticmethod
    def stack_mounts(rows: str, dev: str = "8:9") -> str:
        """ROWS ("ID PARENT DEV ROOT POINT [tmpfs]") as mountinfo lines after a box's root and its
        /workspace bind, the bind and every row's 8:9 on DEV."""
        lines = ["10 9 0:99 / / rw - tmpfs tmpfs rw", f"11 10 {dev} /sami /workspace rw - ext4 /dev/x rw"]
        for row in rows.splitlines():
            mount, parent, device, root, point, *tmpfs = row.split()
            lines.append(f"{mount} {parent} {dev if device == '8:9' else device} {root} {point} rw - "
                         + ("tmpfs tmpfs rw" if tmpfs else "ext4 /dev/x rw"))
        return "\n".join(lines) + "\n"

    def test_a_path_is_on_the_mount_the_kernel_walk_reaches(self) -> None:
        # Sol's checks of ab0fe8b4, 23a3dd62 and fb2ad0b2: each round of a resolver that grouped mounts
        # by their point found another stack it got wrong. The walk now follows the mount tree by mount
        # ID, as the kernel does (proc_pid_mountinfo(5), field (2)).
        with tempfile.TemporaryDirectory() as tmp:
            for case, (rows, cwd, held) in self.STACKS.items():
                with self.subTest(case=case):
                    proc = Path(tmp) / case
                    proc.mkdir()
                    mounts = self.stack_mounts(rows)
                    self.fake_view_process(proc, mounts, mounts, cwd)
                    with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                        m = load_agent_clean()
                    scan = m.Scan()
                    m.scan_host(scan)
                    scan.finish()
                    self.assertEqual((scan.problems, scan.scoped), ([], []))
                    step = m.Step("session-tmp", True)
                    self.assertEqual(step.guarded(held, scan), ("held", f"a process holds {held}"))
                    self.assertIsNone(step.guarded("/srv/sami/unrelated", scan))

    def test_a_hidden_mount_on_a_cleaned_filesystem_keeps_everything(self) -> None:
        # Option (b) of Sol's check of fb2ad0b2: the resolver stays, but where a box hides a mount of a
        # filesystem a step cleans (here /mnt/scratch's, 259:3), a path a process holds there may be on
        # the hidden mount: the read is not complete, and the steps remove nothing.
        with tempfile.TemporaryDirectory() as tmp:
            for case, (rows, cwd, _) in self.STACKS.items():
                with self.subTest(case=case):
                    proc = Path(tmp) / case
                    proc.mkdir()
                    mounts = self.stack_mounts(rows, dev="259:3")
                    self.fake_view_process(proc, mounts, mounts, cwd)
                    with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                        m = load_agent_clean()
                    scan = m.Scan()
                    m.scan_host(scan)
                    scan.finish()
                    self.assertTrue(scan.problems)
                    self.assertIn("hide a mount on a filesystem this cleans, at /workspace/stack", scan.problems[0])

    def test_a_service_with_a_private_tmp_doubts_only_what_it_holds_under_a_hidden_mount(self) -> None:
        # CI at dcbda4b3: a root run's own bind mount under /tmp propagated into services whose /tmp is
        # a private bind mounted over it, so in their views the bind was hidden, and every run there
        # stopped. Such a view doubts only a path its process holds under the hidden mount's point.
        # A namespace made before the bind with private propagation lacks it, and doubts nothing.
        bind = "/tmp/x/session-tmp/dead/mnt"
        private_tmp = ("20 19 8:1 / / rw - ext4 /dev/sda1 rw\n"
                       "21 20 8:1 /tmp/systemd-private-abc/tmp /tmp rw - ext4 /dev/sda1 rw\n")
        with tempfile.TemporaryDirectory() as tmp:
            for case, mounts, cwd, doubted in (
                    ("a private tmp over the bind, holding a private file", private_tmp + f"22 20 8:1 /src {bind} rw - ext4 /dev/sda1 rw\n",
                     "/tmp/own-file", False),
                    ("a private tmp over the bind, holding a path under it", private_tmp + f"22 20 8:1 /src {bind} rw - ext4 /dev/sda1 rw\n",
                     f"{bind}/f", True),
                    ("a namespace that lacks the bind", private_tmp, "/tmp/own-file", False)):
                with self.subTest(case=case):
                    proc = Path(tmp) / case
                    proc.mkdir()
                    self.fake_view_process(proc, mounts, mounts, cwd)
                    with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                        m = load_agent_clean()
                    scan = m.Scan()
                    m.scan_host(scan)
                    scan.finish()
                    if doubted:
                        self.assertTrue(scan.problems)
                        self.assertIn(f"holds {bind}/f, where its mounts hide a mount on a filesystem this cleans, at {bind}",
                                      scan.problems[0])
                    else:
                        self.assertEqual((scan.problems, scan.scoped), ([], []))

    def test_a_root_a_glob_finds_on_another_filesystem_counts_as_cleaned(self) -> None:
        # Sol's check of f36c6d97: the cleaned filesystems came from each root glob cut at its first
        # wildcard, so with AGENT_CLEAN_WORKTREE_ROOTS=<tmp>/projects/*/.worktrees and projects/app a
        # mount of 8:9, the root's filesystem was not counted, and a box hiding a mount of it raised no
        # doubt. Now the roots are expanded and resolved as roots() does, and every host mount below a
        # glob's fixed part counts too: a root may appear there between the read and the rm.
        # Sol's check of 79c25414: with app*/.later, the fixed part was cut inside a component
        # (projects/app), so a mount at projects/apple was not below it.
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "projects" / "app"
            (app / ".worktrees").mkdir(parents=True)
            for case, root, mounted in (("the root exists", f"{tmp}/projects/*/.worktrees", app),
                                        ("it does not exist yet", f"{tmp}/projects/*/.later", app),
                                        ("a wildcard inside a part", f"{tmp}/projects/app*/.later", app.parent / "apple")):
                with self.subTest(case=case):
                    proc = Path(tmp) / f"proc-{case}"
                    proc.mkdir()
                    mounts = self.stack_mounts(self.STACKS["no child"][0])
                    self.fake_view_process(proc, mounts, mounts, "/workspace/stack/live")
                    with (proc / "self" / "mountinfo").open("a", encoding="utf-8") as f:
                        _ = f.write(f"4 1 8:9 /app {mounted} rw - ext4 /dev/sdb1 rw\n")
                    with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_WORKTREE_ROOTS": root}):
                        m = load_agent_clean()
                        self.assertIn("8:9", m.MountSpaces().cleaned)
                        scan = m.Scan()
                        m.scan_host(scan)
                    scan.finish()
                    self.assertTrue(scan.problems)
                    self.assertIn("hide a mount on a filesystem this cleans, at /workspace/stack", scan.problems[0])

    def test_a_root_under_a_host_mount_stack_counts_every_mount_of_it(self) -> None:
        # Sol's check of 79c25414: with the host's own stack at <tmp>/projects/app (8:1, then 8:9 on
        # top) and the static root <tmp>/projects/app/.worktrees, the longest mount point at or above
        # the root was a tie, and the first, the buried 8:1, was taken: 8:9, the one seen there, was
        # not counted. The host's mounts are now walked as a view's are, and every tied mount counts.
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "projects" / "app"
            (app / ".worktrees").mkdir(parents=True)
            proc = Path(tmp) / "proc"
            proc.mkdir()
            mounts = self.stack_mounts(self.STACKS["no child"][0])
            self.fake_view_process(proc, mounts, mounts, "/workspace/stack/live")
            with (proc / "self" / "mountinfo").open("a", encoding="utf-8") as f:
                _ = f.write(f"4 1 8:1 /projects/app {app} rw - ext4 /dev/sda1 rw\n5 4 8:9 /app {app} rw - ext4 /dev/sdb1 rw\n")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_WORKTREE_ROOTS": f"{app}/.worktrees"}):
                m = load_agent_clean()
                self.assertLessEqual({"8:1", "8:9"}, m.MountSpaces().cleaned)
                scan = m.Scan()
                m.scan_host(scan)
            scan.finish()
            self.assertTrue(scan.problems)
            self.assertIn("hide a mount on a filesystem this cleans, at /workspace/stack", scan.problems[0])

    @staticmethod
    def real_mount_proc(where: Path, cwd: Path, fd: Path, mnt_id: str) -> Path:
        """A scratch /proc at WHERE whose own mountinfo is this machine's (so the steps' roots and their
        filesystems are the real ones), holding process 4242 of this mount namespace: its working
        directory CWD and its fd 3, open on FD, whose fdinfo names MNT_ID."""
        (where / "self").mkdir(parents=True)
        _ = shutil.copyfile("/proc/self/mountinfo", where / "self" / "mountinfo")
        (where / "net").mkdir()
        _ = (where / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
        d = where / "4242"
        for at in (d, d / "task" / "4242"):
            (at / "fd").mkdir(parents=True)
            (at / "fdinfo").mkdir()
            (at / "fd" / "3").symlink_to(fd)
            _ = (at / "fdinfo" / "3").write_text(f"pos:\t0\nflags:\t02\nmnt_id:\t{mnt_id}\n", encoding="utf-8")
            _ = (at / "stat").write_text("4242 (x) S 1 1 1\n", encoding="utf-8")
            (at / "cwd").symlink_to(cwd)
            (at / "root").symlink_to("/")
        (d / "exe").symlink_to(sys.executable)
        for name in ("cmdline", "environ", "maps"):
            _ = (d / name).write_text("", encoding="utf-8")
        return where

    @staticmethod
    def real_mount_id(path: Path) -> str:
        fd = os.open(path, os.O_PATH)
        try:
            return next(line.split()[1] for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
                        if line.startswith("mnt_id:"))
        finally:
            os.close(fd)

    def test_what_a_process_holds_is_checked_by_its_device_and_inode(self) -> None:
        # Sol's check of f28b218a: a lazily detached mount names its files from its own root, so an fd
        # on it read '/open' and a working directory '/sub' while the files were host/dead/open and
        # host/dead/sub; nothing held them, and dead went. Each kernel path is now checked: on a mount
        # the process's mountinfo shows (fdinfo's mnt_id, proc_pid_fdinfo(5)), and, through its magic
        # link, the very inode at the host path it was taken to.
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            (dead / "sub").mkdir(parents=True)
            _ = (dead / "open").write_text("x", encoding="utf-8")
            other = Path(tmp) / "other"
            _ = other.write_text("y", encoding="utf-8")
            ok = self.real_mount_id(dead)
            spare = Path(tmp) / "spare"  # another candidate on the same filesystem, which nothing holds
            (spare / "x").mkdir(parents=True)
            for case, fd_mnt, names, problem, blocked in (
                    ("the names are the files", ok, {}, None, False),
                    ("a detached fd", "999", {"fd/3": "/open"}, None, True),
                    ("a detached working directory", ok, {"cwd": "/sub"}, None, True),
                    ("a name of another file", ok, {"fd/3": str(other)}, None, True)):
                with self.subTest(case=case):
                    proc = self.real_mount_proc(Path(tmp) / f"proc-{len(names)}-{fd_mnt}-{case[:6]}", dead / "sub",
                                                dead / "open", fd_mnt)
                    with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp, "AGENT_CLEAN_PROC_LINKS": "1"}):
                        m = load_agent_clean()
                    real_readlink = os.readlink

                    def readlink(path: Any, *args: Any, names: dict[str, str] = names, proc: Path = proc, **kwargs: Any) -> str:
                        for tail, name in names.items():
                            if str(path) in (str(proc / "4242" / tail), str(proc / "4242" / "task" / "4242" / tail)):
                                return name
                        return real_readlink(path, *args, **kwargs)

                    scan = m.Scan()
                    with mock.patch.object(m.os, "readlink", side_effect=readlink):
                        m.scan_host(scan)
                    scan.finish()
                    if problem:
                        self.assertTrue(any(problem in p for p in scan.problems), scan.problems)
                    else:
                        self.assertEqual(scan.problems, [])
                    self.assertEqual(scan.scoped, [])
                    if blocked:  # the object is held by its inode: dead stays, spare on the same filesystem goes
                        self.assertTrue(scan.inodes, "nothing was held by its inode")
                        self.assertEqual(walk_held(m, dead, scan)[0], "held")
                        self.assertIsNone(walk_held(m, spare, scan))
                    elif not problem:  # held by name, and by the inode each lookup of a name reached (its path), only
                        self.assertEqual([why for why in scan.inodes.values() if " " in why], [])
                        self.assertIsNotNone(scan.user_of(str(dead)))

    def test_a_working_directory_on_a_mount_its_view_does_not_show_is_held_by_its_inode(self) -> None:
        # Sol's check of f28b218a: a working directory or root on a mount absent from the thread's
        # mountinfo (a lazily detached one) is not where its name says. It is held by its inode, as
        # an fd there is: the directory that holds it stays, and the read goes on.
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            (dead / "sub").mkdir(parents=True)
            _ = (dead / "open").write_text("x", encoding="utf-8")
            proc = self.real_mount_proc(Path(tmp) / "proc", dead / "sub", dead / "open", self.real_mount_id(dead))
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp, "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            real_mount_id = m.mount_id
            scan = m.Scan()
            with mock.patch.object(m, "mount_id", side_effect=lambda link, info=None: "999" if link.endswith("/cwd") else real_mount_id(link, info)):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertTrue(any("/cwd (" in why and "is on mount 999" in why for why in scan.inodes.values()), scan.inodes)
            self.assertEqual(walk_held(m, dead, scan)[0], "held")

    def test_a_path_that_vanishes_while_it_is_checked_is_skipped_only_when_that_is_confirmed(self) -> None:
        # Sol's check of 5d349a7b: a stat, or an O_PATH open, of a live thread's working directory that
        # gave ENOENT was skipped as gone, so the directory was lost. It is skipped only when its
        # thread is leaving, or, for an fd, when its table, listed again, no longer has its number; one
        # listed again is looked at again, and one gone at every look leaves the process unsettled: what
        # any read of it showed is held by its inode, and the scan goes on (the owner's decision at 27ad3192).
        exiting = "4242 (x) R 1 1 1 0 -1 4\n"
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            (dead / "sub").mkdir(parents=True)
            _ = (dead / "open").write_text("x", encoding="utf-8")
            mnt = self.real_mount_id(dead)
            for n, (case, failing, link, then, stops) in enumerate((
                    ("a live thread's working directory: stat", "stat", "task/4242/cwd", None, True),
                    ("a live thread's working directory: O_PATH", "mount_id", "task/4242/cwd", None, True),
                    ("a leaving thread's working directory: stat", "stat", "task/4242/cwd", "leave", False),
                    ("a leaving thread's working directory: O_PATH", "mount_id", "task/4242/cwd", "leave", False),
                    ("an fd closed after the table was listed", "stat", "fd/3", "close", False),
                    ("an fd still listed, gone at every look", "stat", "fd/3", None, "unsettled"),
                    ("an fd still listed, gone at every look: O_PATH", "mount_id", "fd/3", None, "unsettled"))):
                with self.subTest(case=case):
                    proc = self.real_mount_proc(Path(tmp) / f"proc-{n}", dead / "sub", dead / "open", mnt)
                    with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp, "AGENT_CLEAN_PROC_LINKS": "1"}):
                        m = load_agent_clean()
                    target = str(proc / "4242" / link)
                    real_stat, real_mount_id = os.stat, m.mount_id

                    def vanish(path: str, then: str | None = then, proc: Path = proc) -> None:
                        if then == "leave":
                            _ = (proc / "4242" / "task" / "4242" / "stat").write_text(exiting, encoding="utf-8")
                        elif then == "close":
                            (proc / "4242" / "fd" / "3").unlink()
                        raise FileNotFoundError(2, "No such file or directory", path)

                    def stat(path: Any, *args: Any, target: str = target, failing: str = failing, **kwargs: Any) -> Any:
                        if failing == "stat" and str(path) == target:
                            vanish(str(path))
                        return real_stat(path, *args, **kwargs)

                    def mount_id(link: str, info: str | None = None, target: str = target, failing: str = failing) -> Any:
                        if failing == "mount_id" and link == target:
                            vanish(link)
                        return real_mount_id(link, info)

                    scan = m.Scan()
                    with mock.patch.object(m.os, "stat", side_effect=stat), mock.patch.object(m, "mount_id", side_effect=mount_id):
                        m.scan_host(scan)
                    scan.finish()
                    if stops == "unsettled":  # churn of that number: the process fails closed for itself only
                        self.assertEqual(scan.problems, [])
                        self.assertTrue(any(u.startswith("4242 (") for u in scan.unsettled), scan.unsettled)
                    elif stops:
                        self.assertTrue(any(p.startswith(f"{target} ") and "vanished while its thread lives" in p for p in scan.problems),
                                        scan.problems)
                    else:
                        self.assertEqual(scan.problems, [])

    def test_an_fd_gone_at_its_look_is_skipped_only_once_its_table_no_longer_lists_it(self) -> None:
        # sami-devbox at 18:07Z on #504, and in the dry run of 55585ab7: a Postgres in Docker closes fd
        # 15 and opens another file at that number all the time, and the read stopped after three
        # looks. a05083af skipped any fd gone at its look; Sol's check of it: a handle moved onto that
        # number (dup2) is then lost. Now the process is read again whole, and in the read that settles
        # it the table is listed again: an fd no longer listed is skipped; one listed again is looked at
        # again, as what it is now, up to FD_LOOKS times; past that the process is unsettled (held by what
        # any read of it showed), and on any other error the read stops.
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            (dead / "sub").mkdir(parents=True)
            _ = (dead / "open").write_text("x", encoding="utf-8")
            _ = (dead / "reopened").write_text("y", encoding="utf-8")
            mnt = self.real_mount_id(dead)
            enoent = FileNotFoundError(2, "No such file or directory")
            for n, (case, error, gone_looks, then, stops) in enumerate((
                    ("closed, and gone from its table", enoent, 1, "close", False),
                    ("closed, and the number taken by a new open", enoent, 1, "reopen", False),
                    ("gone at every look, its number listed again each time", enoent, 99, "reopen", "unsettled"),
                    ("an error other than its absence", OSError(errno.EIO, "Input/output error"), 1, None, True))):
                with self.subTest(case=case):
                    proc = self.real_mount_proc(Path(tmp) / f"proc-{n}", dead / "sub", dead / "open", mnt)
                    with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                                      "AGENT_CLEAN_PROC_LINKS": "1"}):
                        m = load_agent_clean()
                    fd = proc / "4242" / "fd" / "3"
                    real_stat = os.stat
                    failed: list[str] = []

                    def stat(path: Any, *args: Any, fd: Path = fd, error: OSError = error, gone_looks: int = gone_looks,
                             then: str | None = then, **kwargs: Any) -> Any:
                        if str(path) == str(fd) and len(failed) < gone_looks:
                            failed.append(str(path))
                            if then:
                                fd.unlink()  # closed
                                if then == "reopen":
                                    fd.symlink_to(dead / "reopened")  # and the number taken by another file
                            raise type(error)(error.errno, error.strerror, str(path))
                        return real_stat(path, *args, **kwargs)

                    scan = m.Scan()
                    # As root, as a removing run reads: without root an error on a link stops nothing.
                    with mock.patch.object(m.os, "stat", side_effect=stat), mock.patch.object(m, "ROOT", True):
                        m.scan_host(scan)
                    scan.finish()
                    # Gone at every look: READS reads of the whole process, then FD_LOOKS looks in the read that settles
                    # it, then CHECKS checks of the table after that read.
                    self.assertEqual(len(failed), 1 if gone_looks == 1 else m.READS + m.FD_LOOKS + m.CHECKS)
                    if stops == "unsettled":  # its number churns: the process fails closed for itself only
                        self.assertEqual(scan.problems, [])
                        self.assertTrue(any(u.startswith("4242 (") and f"each of {m.FD_LOOKS} looks" in u for u in scan.unsettled),
                                        scan.unsettled)
                        self.assertIsNotNone(scan.user_of(str(dead / "sub")))  # the rest of the process is read
                    elif stops:
                        self.assertTrue(any(f"{fd}" in p and "Input/output error" in p for p in scan.problems), scan.problems)
                    else:
                        self.assertEqual(scan.problems, [])
                        self.assertIsNotNone(scan.user_of(str(dead / "sub")))  # the rest of the process is read
                        if then == "reopen":
                            self.assertIsNotNone(scan.user_of(str(dead / "reopened")))  # looked at again, as what it is now

    def test_a_handle_moved_onto_an_fd_gone_at_its_look_is_held(self) -> None:
        # Sol's check of a05083af: fd 3 names an unrelated file and fd 4 a file inside the candidate.
        # At fd 3's look it is closed (ENOENT); before that is handled the process does dup2(4, 3) and
        # close(4). a05083af skipped fd 3, then found fd 4 gone, reported no problem, and the candidate
        # went though fd 3 held its file. fd 3, listed again, is looked at again now.
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            (dead / "sub").mkdir(parents=True)
            _ = (dead / "inside").write_text("x", encoding="utf-8")
            other = Path(tmp) / "unrelated"
            _ = other.write_text("y", encoding="utf-8")
            mnt = self.real_mount_id(dead)
            proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), other, mnt)
            fds = proc / "4242" / "fd"
            (fds / "4").symlink_to(dead / "inside")
            _ = shutil.copyfile(proc / "4242" / "fdinfo" / "3", proc / "4242" / "fdinfo" / "4")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            real_readlink = os.readlink
            moved: list[bool] = []

            def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(fds / "3") and not moved:
                    moved.append(True)
                    (fds / "3").unlink()  # closed at its look; then dup2(4, 3), close(4)
                    (fds / "3").symlink_to(dead / "inside")
                    (fds / "4").unlink()
                    raise FileNotFoundError(2, "No such file or directory", str(path))
                return real_readlink(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertTrue(moved)
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.user_of(str(dead / "inside")))

    def test_a_handle_moved_to_a_new_higher_fd_is_held(self) -> None:
        # The reader of a05083af: between the listing and the readlink a process does dup2(50, 60) and
        # close(50); 60 was not in the listing, so ed010c9f, listing the table again for 50 alone,
        # skipped 50 and never read 60. An fd gone at its look now reads the whole process again.
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            (dead / "sub").mkdir(parents=True)
            _ = (dead / "inside").write_text("x", encoding="utf-8")
            other = Path(tmp) / "unrelated"
            _ = other.write_text("y", encoding="utf-8")
            mnt = self.real_mount_id(dead)
            proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), other, mnt)
            fds, infos = proc / "4242" / "fd", proc / "4242" / "fdinfo"
            (fds / "50").symlink_to(dead / "inside")
            _ = shutil.copyfile(infos / "3", infos / "50")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            real_readlink = os.readlink
            moved: list[bool] = []

            def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(fds / "50") and not moved:
                    moved.append(True)
                    (fds / "60").symlink_to(dead / "inside")  # dup2(50, 60)
                    _ = shutil.copyfile(infos / "50", infos / "60")
                    (fds / "50").unlink()  # close(50)
                    (infos / "50").unlink()
                    raise FileNotFoundError(2, "No such file or directory", str(path))
                return real_readlink(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertTrue(moved)
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.user_of(str(dead / "inside")))

    def test_a_handle_moved_to_a_new_fd_in_the_settling_read_is_held(self) -> None:
        # Sol's check of 514da67a: three reads stop at an unrelated fd 3, gone at its look, before fd 50
        # is reached; in the read that settles the process, it moves fd 50, which holds a file in the
        # candidate, to fd 60, which the listing did not have, and closes 50. 50's absence was taken as
        # safe and 60 never read. The table is listed again now, and each number new to it read.
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            (dead / "sub").mkdir(parents=True)
            _ = (dead / "inside").write_text("x", encoding="utf-8")
            other = Path(tmp) / "unrelated"
            _ = other.write_text("y", encoding="utf-8")
            mnt = self.real_mount_id(dead)
            proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), other, mnt)
            fds, infos = proc / "4242" / "fd", proc / "4242" / "fdinfo"
            (fds / "50").symlink_to(dead / "inside")
            _ = shutil.copyfile(infos / "3", infos / "50")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            real_readlink, real_listdir = os.readlink, os.listdir
            looks: dict[str, int] = {"3": 0, "50": 0}

            def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
                name = os.path.basename(str(path))
                if os.path.dirname(str(path)) == str(fds) and name in looks:
                    looks[name] += 1
                    if name == "3" and looks["3"] <= m.READS:
                        raise FileNotFoundError(2, "No such file or directory", str(path))  # each earlier read stops here
                    if name == "50" and looks["50"] == 1:  # the read that settles it: dup2(50, 60), close(50)
                        (fds / "60").symlink_to(dead / "inside")
                        _ = shutil.copyfile(infos / "50", infos / "60")
                        (fds / "50").unlink()
                        (infos / "50").unlink()
                        raise FileNotFoundError(2, "No such file or directory", str(path))
                return real_readlink(path, *args, **kwargs)

            def listdir(path: Any = ".") -> Any:  # the table in number order: 3 comes before 50
                found = real_listdir(path)
                return sorted(found, key=int) if str(path) == str(fds) else found

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m.os, "listdir", side_effect=listdir), \
                    mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(looks, {"3": m.READS + 1, "50": 1})
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.user_of(str(dead / "inside")))

    def settling_fd_proc(self, tmp: str) -> tuple[Any, Path, Path, Path]:
        """A scratch /proc with process 4242 holding fd 3, open on an unrelated file, and fd 50, open on
        a file in the candidate dead; and agent-clean reading it: the module, the fd table, the fdinfo
        directory and dead."""
        dead = Path(tmp) / "dead"
        (dead / "sub").mkdir(parents=True)
        _ = (dead / "inside").write_text("x", encoding="utf-8")
        other = Path(tmp) / "unrelated"
        _ = other.write_text("y", encoding="utf-8")
        proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), other, self.real_mount_id(dead))
        fds, infos = proc / "4242" / "fd", proc / "4242" / "fdinfo"
        (fds / "50").symlink_to(dead / "inside")
        _ = shutil.copyfile(infos / "3", infos / "50")
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                          "AGENT_CLEAN_PROC_LINKS": "1"}):
            m = load_agent_clean()
        return m, fds, infos, dead

    def test_a_handle_moved_onto_an_fd_already_read_is_held(self) -> None:
        # Sol's check of 27ad3192: three reads stop at fd 3, gone at its look; in the read that settles
        # the process, after fd 3 was read, it moves fd 50, open on a file in the candidate, onto fd 3
        # (dup2), straight or through fd 60, and closes 50. The relisting read only numbers it had not
        # seen, and the candidate went with no scan problem. Now the table is checked again after the
        # read, each number's object by device and inode: fd 3 is open on another object, and is read.
        for case in ("50 -> 3", "50 -> 60 -> 3"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                m, fds, infos, dead = self.settling_fd_proc(tmp)
                real_readlink, real_listdir = os.readlink, os.listdir
                looks: dict[str, int] = {"3": 0, "50": 0}
                moving: list[str] = []

                def readlink(path: Any, *args: Any, m: Any = m, fds: Path = fds, infos: Path = infos, dead: Path = dead,
                             looks: dict[str, int] = looks, moving: list[str] = moving, case: str = case, **kwargs: Any) -> Any:
                    name = os.path.basename(str(path))
                    if os.path.dirname(str(path)) == str(fds) and name in looks:
                        looks[name] += 1
                        if name == "3" and looks["3"] <= m.READS:
                            raise FileNotFoundError(2, "No such file or directory", str(path))  # each earlier read stops here
                        if name == "50" and looks["50"] == 1:  # the read that settles it, fd 3 read already
                            target = fds / ("3" if case == "50 -> 3" else "60")
                            target.unlink(missing_ok=True)
                            target.symlink_to(dead / "inside")  # dup2(50, 3), or dup2(50, 60)
                            (fds / "50").unlink()  # close(50)
                            moving.append(case)
                            raise FileNotFoundError(2, "No such file or directory", str(path))
                    return real_readlink(path, *args, **kwargs)

                def listdir(path: Any = ".", fds: Path = fds, moving: list[str] = moving) -> Any:
                    if str(path) == str(fds) and (fds / "60").is_symlink() and moving:  # then dup2(60, 3), close(60)
                        (fds / "3").unlink()
                        (fds / "3").symlink_to(os.readlink(fds / "60"))
                        (fds / "60").unlink()
                    found = real_listdir(path)
                    return sorted(found, key=int) if str(path) == str(fds) else found  # 3 before 50

                scan = m.Scan()
                with mock.patch.object(m.os, "readlink", side_effect=readlink), \
                        mock.patch.object(m.os, "listdir", side_effect=listdir), mock.patch.object(m, "ROOT", True):
                    m.scan_host(scan)
                scan.finish()
                self.assertTrue(moving)
                self.assertEqual(scan.problems, [])
                self.assertIsNotNone(scan.user_of(str(dead / "inside")))

    def test_a_mapping_moved_onto_a_range_already_read_is_held(self) -> None:
        # Sol's check of 27ad3192: after the range 1000-2000 was read, the process maps a file in the
        # candidate over it (MAP_FIXED, from a range the read never listed), and nothing vanished, so
        # nothing read the maps again: the candidate went. The maps are read again after the read
        # now, range by range: 1000-2000 is another file, and the process is read again.
        with tempfile.TemporaryDirectory() as tmp:
            m, _, _, dead = self.settling_fd_proc(tmp)
            d = Path(tmp) / "proc" / "4242"
            other, second = Path(tmp) / "unrelated", Path(tmp) / "second"
            _ = second.write_text("z", encoding="utf-8")
            (d / "map_files").mkdir()
            (d / "map_files" / "1000-2000").symlink_to(other)
            (d / "map_files" / "5000-6000").symlink_to(second)
            (d / "fd" / "50").unlink()  # the file in dead is mapped only, and only after the listing
            maps = d / "maps"
            _ = maps.write_text(f"00001000-00002000 r--p 00000000 00:00 1 {other}\n"
                                f"00005000-00006000 r--p 00000000 00:00 3 {second}\n", encoding="utf-8")
            real_stat = os.stat
            moved: list[bool] = []

            def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(d / "map_files" / "5000-6000") and not moved:  # 1000-2000 read already
                    moved.append(True)
                    (d / "map_files" / "1000-2000").unlink()
                    (d / "map_files" / "1000-2000").symlink_to(dead / "inside")  # mapped over it
                    _ = maps.write_text(f"00001000-00002000 r--p 00000000 00:00 2 {dead / 'inside'}\n"
                                        f"00005000-00006000 r--p 00000000 00:00 3 {second}\n", encoding="utf-8")
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "stat", side_effect=stat), mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertTrue(moved)
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.user_of(str(dead / "inside")))

    def test_a_handle_moved_onto_an_fd_closed_at_its_look_is_held(self) -> None:
        # The reviewer of 5014367d: three reads stop at fd 3; in the read that settles the process fd 3
        # is closed at its look (its number no longer listed), then fd 50, the only handle on a file in
        # the candidate, is moved onto the free number 3 (dup2, or a dup taking the lowest free number)
        # and closed. A number read as nothing was never compared at the check, and the candidate went.
        # Such a number is read again now whenever the table lists it.
        with tempfile.TemporaryDirectory() as tmp:
            m, fds, _, dead = self.settling_fd_proc(tmp)
            real_readlink, real_listdir = os.readlink, os.listdir
            looks: dict[str, int] = {}
            done: list[str] = []

            def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
                p = Path(str(path))
                if p.parent == fds:
                    looks[p.name] = looks.get(p.name, 0) + 1
                    if p.name == "3" and looks["3"] <= m.READS:
                        raise FileNotFoundError(2, "No such file or directory", str(path))  # each earlier read stops here
                    if p.name == "3" and "3" not in done:  # the read that settles it: fd 3 closed at its look
                        (fds / "3").unlink()
                        done.append("3")
                        raise FileNotFoundError(2, "No such file or directory", str(path))
                    if p.name == "50" and "50" not in done:
                        (fds / "3").symlink_to(dead / "inside")  # dup2(50, 3)
                        (fds / "50").unlink()  # close(50)
                        done.append("50")
                        raise FileNotFoundError(2, "No such file or directory", str(path))
                return real_readlink(path, *args, **kwargs)

            def listdir(path: Any = ".") -> Any:  # the table in number order: 3 comes before 50
                found = real_listdir(path)
                return sorted(found, key=int) if str(path) == str(fds) else found

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m.os, "listdir", side_effect=listdir), \
                    mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(done, ["3", "50"])
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.user_of(str(dead / "inside")))

    def test_a_handle_swapped_out_and_back_around_its_look_is_held(self) -> None:
        # The reviewer of 5014367d: fd 50, the only handle on a file in the candidate, is swapped to
        # another file and back (save = dup(50); dup2(other, 50); ...; dup2(save, 50)), as a shell does
        # around a builtin's redirection: the swap between read_fd's stat of fd 50 and its name, the swap
        # back before the table is checked again. The name held the other file, and the check saw the
        # candidate's file at both stats. The name is judged against the object of read_fd's stat now:
        # it names another file, so that object is held by its inode.
        with tempfile.TemporaryDirectory() as tmp:
            m, fds, _, dead = self.settling_fd_proc(tmp)
            other = Path(tmp) / "unrelated"
            (fds / "3").unlink()  # fd 50 alone
            real_stat, real_listdir = os.stat, os.listdir
            state = {"stats": 0, "swapped": 0}

            def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
                found = real_stat(path, *args, **kwargs)
                if str(path) == str(fds / "50"):
                    state["stats"] += 1
                    if state["stats"] == 1:  # read_fd's stat, before the name: then the swap
                        (fds / "50").unlink()
                        (fds / "50").symlink_to(other)
                        state["swapped"] = 1
                return found

            def listdir(path: Any = ".") -> Any:
                if str(path) == str(fds) and state["swapped"] == 1:  # the check after the read: swapped back by then
                    (fds / "50").unlink()
                    (fds / "50").symlink_to(dead / "inside")
                    state["swapped"] = 2
                return real_listdir(path)

            scan = m.Scan()
            with mock.patch.object(m.os, "stat", side_effect=stat), mock.patch.object(m.os, "listdir", side_effect=listdir), \
                    mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(state["swapped"], 2)
            self.assertEqual(scan.problems, [])
            inside = real_stat(dead / "inside")
            self.assertIn((inside.st_dev, inside.st_ino), scan.inodes)

    def test_a_mapping_moved_before_its_first_look_is_read_through_its_new_range(self) -> None:
        # Sol's check of 20cd3026: three reads stop at fd 3; in the read that settles the process, a
        # mapping it holds throughout, of a file in the candidate, moves to another range before its
        # first look, keeping its device, inode and path, and its path names another file on the host.
        # The mapping counted as read before its link was, so its new range was taken by name alone,
        # and the candidate went. Only a mapping read through its link stands for its later ranges now.
        with tempfile.TemporaryDirectory() as tmp:
            m, fds, _, dead = self.settling_fd_proc(tmp)
            d = Path(tmp) / "proc" / "4242"
            (fds / "50").unlink()  # the file in dead is mapped only
            other = Path(tmp) / "unrelated"  # the host file the mapping's path names
            (d / "map_files").mkdir()
            (d / "map_files" / "1000-2000").symlink_to(dead / "inside")
            maps = d / "maps"
            _ = maps.write_text(f"00001000-00002000 r--p 00000000 00:00 7 {other}\n", encoding="utf-8")
            real_readlink, real_stat = os.readlink, os.stat
            looks: dict[str, int] = {}
            moved: list[bool] = []

            def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
                p = Path(str(path))
                if p.parent == fds:
                    looks[p.name] = looks.get(p.name, 0) + 1
                    if p.name == "3" and looks["3"] <= m.READS:
                        raise FileNotFoundError(2, "No such file or directory", str(path))  # each earlier read stops here
                return real_readlink(path, *args, **kwargs)

            def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(d / "map_files" / "1000-2000") and not moved:  # moved before its first look
                    moved.append(True)
                    (d / "map_files" / "1000-2000").unlink()
                    (d / "map_files" / "5000-6000").symlink_to(dead / "inside")
                    _ = maps.write_text(f"00005000-00006000 r--p 00000000 00:00 7 {other}\n", encoding="utf-8")
                    raise FileNotFoundError(2, "No such file or directory", str(path))
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m.os, "stat", side_effect=stat), \
                    mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertTrue(moved)
            self.assertEqual(scan.problems, [])
            inside = real_stat(dead / "inside")
            self.assertIn((inside.st_dev, inside.st_ino), scan.inodes)

    def test_a_table_that_never_settles_holds_what_any_read_of_it_showed(self) -> None:
        # A process whose fd table is not the same at any check after the read (a new fd at each) is read
        # again whole READS times; once CHECKS checks in all its reads have found it changed, the read
        # that settles it checks no more (the owner's decision at 5014367d: each check stats every fd).
        # It fails closed for itself only (the owner's decision at 27ad3192): what any read of it showed
        # is held by its inode, it is named as unsettled, and the read is complete.
        for case, per_look in (("a new fd at each look", 1), ("400 new fds at each look", 400)):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                m, fds, infos, dead = self.settling_fd_proc(tmp)
                real_listdir = os.listdir
                opened = [100]

                lates: list[Path] = []

                def listdir(path: Any = ".", fds: Path = fds, infos: Path = infos, dead: Path = dead, per_look: int = per_look,
                            opened: list[int] = opened, lates: list[Path] = lates) -> Any:
                    if str(path) == str(fds):  # new fds since the last look, each time, on a file new each time
                        late = dead / f"late-{len(lates)}"
                        _ = late.write_text("x", encoding="utf-8")
                        lates.append(late)
                        for _ in range(per_look):
                            opened[0] += 1
                            (fds / str(opened[0])).symlink_to(late)
                            _ = shutil.copyfile(infos / "3", infos / str(opened[0]))
                    return real_listdir(path)

                with mock.patch.object(m.os, "listdir", side_effect=listdir), mock.patch.object(m, "ROOT", True), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    scan = m.Scan()  # read here, not in a child, so the patched listdir applies (scan_processes)
                    m.scan_host(scan)
                    scan = m.report_read(scan)
                self.assertEqual(scan.problems, [])
                self.assertTrue(any(u.startswith("4242 (") and f"found changed at {m.CHECKS} checks" in u for u in scan.unsettled),
                                scan.unsettled)
                # Sol's check of 20cd3026: the union has bounded reads but no byte cap; each scan says its size
                self.assertIn(f"held by their inode from what processes showed while they changed: {scan.union} objects, "
                              "from 1 that kept changing (1 never settled)", out.getvalue())
                self.assertGreater(scan.union, 0)
                # fd 50, seen in a read; and the files only the last check saw (the reviewer of 5014367d:
                # what the table's checks stat'ed was not held, nor the numbers left when the bound was hit)
                for held in (dead / "inside", lates[-1]):
                    st = os.stat(held)
                    self.assertIn((st.st_dev, st.st_ino), scan.inodes, held)

    def test_a_handle_moved_past_the_distinct_number_bound_is_held(self) -> None:
        # The second reviewer of 5014367d: three reads stop at fd 3; in the read that settles the
        # process, at fd 50's look it opens 1,100 files and moves fd 50, the only handle on a file in
        # the candidate, to fd 2000 (dup2(50, 2000), close(50)). The check passed the bound on distinct
        # numbers and returned before reading the new ones: unsettled, the file not held. The new
        # numbers are read before the bound is applied now.
        with tempfile.TemporaryDirectory() as tmp:
            m, fds, infos, dead = self.settling_fd_proc(tmp)
            real_readlink, real_listdir = os.readlink, os.listdir
            looks: dict[str, int] = {}
            moved: list[bool] = []

            def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
                p = Path(str(path))
                if p.parent == fds:
                    looks[p.name] = looks.get(p.name, 0) + 1
                    if p.name == "3" and looks["3"] <= m.READS:
                        raise FileNotFoundError(2, "No such file or directory", str(path))  # each earlier read stops here
                    if p.name == "50" and not moved:
                        for n in range(51, 1151):  # 1,100 files opened
                            (fds / str(n)).symlink_to(Path(tmp) / "unrelated")
                            _ = shutil.copyfile(infos / "3", infos / str(n))
                        (fds / "2000").symlink_to(dead / "inside")  # dup2(50, 2000)
                        _ = shutil.copyfile(infos / "3", infos / "2000")
                        (fds / "50").unlink()  # close(50)
                        moved.append(True)
                        raise FileNotFoundError(2, "No such file or directory", str(path))
                return real_readlink(path, *args, **kwargs)

            def listdir(path: Any = ".") -> Any:  # the table in number order: 3 comes before 50
                found = real_listdir(path)
                return sorted(found, key=int) if str(path) == str(fds) else found

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m.os, "listdir", side_effect=listdir), \
                    mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertTrue(moved)
            self.assertEqual(scan.problems, [])
            self.assertTrue(any(u.startswith("4242 (") and "distinct fds" in u for u in scan.unsettled), scan.unsettled)
            self.assertIsNotNone(scan.user_of(str(dead / "inside")))

    def test_a_link_whose_name_is_longer_than_the_kernel_gives_is_held_by_its_inode(self) -> None:
        # A link whose path is over PATH_MAX is held by the device and inode a stat through it reaches.
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        with tempfile.TemporaryDirectory() as tmp:
            part = "d" * 200
            fd = os.open(tmp, os.O_DIRECTORY)
            try:
                for _ in range(25):  # 25 levels of 201 bytes: over PATH_MAX
                    os.mkdir(part, dir_fd=fd)
                    down = os.open(part, os.O_DIRECTORY, dir_fd=fd)
                    os.close(fd)
                    fd = down
                deep = os.fstat(fd)
            finally:
                os.close(fd)
            code = ("import os, sys, threading\nfd = os.open(sys.argv[1], os.O_DIRECTORY)\nfor _ in range(25):\n"
                    "    down = os.open(sys.argv[2], os.O_DIRECTORY, dir_fd=fd)\n    os.close(fd)\n    fd = down\n"
                    "print('in', flush=True)\nthreading.Event().wait()")
            p = subprocess.Popen([sys.executable, "-c", code, tmp, part], stdout=subprocess.PIPE, text=True)
            self.addCleanup(p.wait, CHILD_SECONDS)
            self.addCleanup(p.kill)
            assert p.stdout is not None
            self.assertEqual(p.stdout.readline().strip(), "in")
            links = [f"/proc/{p.pid}/fd/{n}" for n in os.listdir(f"/proc/{p.pid}/fd")]
            self.assertTrue(any(os.stat(link).st_ino == deep.st_ino for link in links))
            with self.assertRaises(OSError):
                _ = [os.readlink(link) for link in links]  # one of them is longer than the kernel gives
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual([q for q in scan.problems if str(p.pid) in q], [])
            self.assertIn((deep.st_dev, deep.st_ino), scan.inodes)

    def test_a_map_that_vanishes_counts_while_any_thread_of_the_process_lives(self) -> None:
        # Sol's check of 5ca1a66a: a map's link is the process's (map_files), so its vanishing was
        # skipped when the leader was leaving, though a worker that still runs maps the file. A map is
        # gone only when the whole process is, or when its maps, read again, no longer list it; one gone
        # at every look while they list it leaves the process unsettled (the owner's decision at 27ad3192).
        for unmapped in (False, True):
            with self.subTest(unmapped=unmapped):
                self.vanishing_map(unmapped)

    def vanishing_map(self, unmapped: bool) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            dead.mkdir()
            live = dead / "live"
            _ = live.write_text("x", encoding="utf-8")
            proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), live, self.real_mount_id(dead))
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):  # the leader is a zombie
                _ = (at / "stat").write_text("4242 (x) Z 1 1 1 0 -1 0\n", encoding="utf-8")
            worker = d / "task" / "4243"
            (worker / "fd").mkdir(parents=True)
            (worker / "fdinfo").mkdir()
            _ = (worker / "stat").write_text("4243 (x) S 1 1 1 0 -1 0\n", encoding="utf-8")
            for name, target in (("cwd", Path(tmp)), ("root", Path("/")), ("exe", Path(sys.executable))):
                (worker / name).symlink_to(target)
            _ = (worker / "maps").write_text(f"00001000-00002000 r--p 00000000 00:00 0 {live}\n", encoding="utf-8")
            for name in ("cmdline", "environ"):
                _ = (worker / name).write_text("", encoding="utf-8")
            (d / "map_files").mkdir()
            (d / "map_files" / "1000-2000").symlink_to(live)
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            target, real_stat = str(d / "map_files" / "1000-2000"), os.stat

            def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == target:
                    if unmapped:  # the worker unmapped it (or exec'd) after its maps were read
                        _ = (worker / "maps").write_text("", encoding="utf-8")
                    raise FileNotFoundError(2, "No such file or directory", target)
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "stat", side_effect=stat):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            if not unmapped:  # gone at each look while its maps list it: the process is unsettled, its file held by name
                self.assertTrue(any(u.startswith("4242 (") and f"{target} ({live})" in u and f"each of {m.FD_LOOKS} looks" in u
                                    for u in scan.unsettled), scan.unsettled)
                self.assertIsNotNone(scan.user_of(str(live)))

    def test_a_process_that_changes_while_it_is_read_is_read_again_whole(self) -> None:
        # Sol's check of ca9067a1: when a map's range was gone on its check, the read only asked whether
        # it was unmapped, and never read what replaced it: the same file mapped again at another
        # range under a name that is not its own, or a new image after an exec. Now such a process is
        # read again whole (executable, every thread's working directory and root, fds, maps, each
        # checked afresh). One that keeps changing past the third read (git remapping its pack windows)
        # does not stop the read: what it was seen to hold, in every read, is held by its inode, and in
        # the read that settles it a map gone at its look and no longer listed has the ranges new to
        # the maps read in its place.
        for case in ("remapped", "exec", "keeps changing", "moves in its last read", "never settles"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                dead = Path(tmp) / "dead"
                dead.mkdir()
                live, new_image, old_image = dead / "live", dead / "new-image", Path(tmp) / "old-image"
                pack = Path(tmp) / "pack"  # outside dead: a pack that keeps moving
                for f in (live, new_image, old_image, pack):
                    _ = f.write_text("x", encoding="utf-8")
                proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), Path(tmp) / "old-image", self.real_mount_id(dead))
                d = proc / "4242"
                for at in (d, d / "task" / "4242"):  # the leader is a zombie: the worker is read
                    _ = (at / "stat").write_text("4242 (x) Z 1 1 1 0 -1 0\n", encoding="utf-8")
                worker = d / "task" / "4243"
                (worker / "fd").mkdir(parents=True)
                (worker / "fdinfo").mkdir()
                _ = (worker / "stat").write_text("4243 (x) S 1 1 1 0 -1 0\n", encoding="utf-8")
                for name, target in (("cwd", Path(tmp)), ("root", Path("/")), ("exe", old_image)):
                    (worker / name).symlink_to(target)
                for name in ("cmdline", "environ"):
                    _ = (worker / name).write_text("", encoding="utf-8")
                (d / "map_files").mkdir()
                named = "/open" if case == "remapped" else str(old_image)
                # A process that keeps changing (git) also maps a pack that stays put, read in every read.
                stable = f"000f0000-000f1000 r--p 00000000 00:00 0 {pack}\n" if case in GIT else ""
                _ = (worker / "maps").write_text(stable + f"00001000-00002000 r--p 00000000 00:00 0 {named}\n", encoding="utf-8")
                (d / "map_files" / "1000-2000").symlink_to(live if case == "remapped" else old_image)
                (d / "map_files" / "f0000-f1000").symlink_to(pack)
                with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                                  "AGENT_CLEAN_PROC_LINKS": "1"}):
                    m = load_agent_clean()
                real_stat, moves = os.stat, [0]

                def stat(path: Any, *args: Any, case: str = case, worker: Path = worker, d: Path = d, live: Path = live,
                         new_image: Path = new_image, moves: list[int] = moves, pack: Path = pack, **kwargs: Any) -> Any:
                    p = Path(str(path))
                    if p.parent == d / "map_files" and p.name != "f0000-f1000" and (
                            moves[0] == 0 or (case == "keeps changing" and moves[0] < 3) or case == "never settles"
                            or (case == "moves in its last read" and moves[0] < 4)):
                        moves[0] += 1  # the range goes; what replaces it is mapped elsewhere
                        start = 0x1000 * (2 * moves[0] + 1)
                        ranged = f"{start:x}-{start + 0x1000:x}"
                        if case == "exec":
                            (worker / "exe").unlink()
                            (worker / "exe").symlink_to(new_image)
                        target, named = (live, "/open") if case != "exec" else (new_image, str(new_image))
                        if case in GIT:  # git: its third window is the new image
                            window = pack.with_name(f"window-{moves[0]}")  # another window of it, outside dead
                            _ = window.write_text("x", encoding="utf-8")
                            target, named = (new_image, str(new_image)) if moves[0] == 3 else (window, str(window))
                        stable = f"000f0000-000f1000 r--p 0 00:00 0 {pack}\n" if case in GIT else ""
                        _ = (worker / "maps").write_text(stable + f"{start:08x}-{start + 0x1000:08x} r--p 0 00:00 0 {named}\n",
                                                         encoding="utf-8")
                        (d / "map_files" / ranged).symlink_to(target)
                        raise FileNotFoundError(2, "No such file or directory", str(path))
                    return real_stat(path, *args, **kwargs)

                scan = m.Scan()
                with mock.patch.object(m.os, "stat", side_effect=stat):
                    m.scan_host(scan)
                scan.finish()
                if case == "remapped":  # read again: the new range's name is not its file, held by its inode
                    self.assertEqual(moves[0], 1)
                    self.assertEqual(walk_held(m, dead, scan)[0], "held")
                elif case == "exec":  # read again: the new image is held
                    self.assertEqual(scan.problems, [])
                    self.assertIsNotNone(scan.user_of(str(new_image)))
                elif case == "keeps changing":  # git remapping its pack windows: no stop; what it mapped in
                    # every read, the last too (the new image, in dead: Sol's check of 89025bc8), is held by inode
                    self.assertEqual(scan.problems, [])
                    self.assertTrue(any(c.startswith("4242 (") for c in scan.changing), scan.changing)
                    self.assertEqual(walk_held(m, dead, scan)[0], "held")
                elif case == "moves in its last read":  # the box dry run of a05083af: git's .git object, unmapped
                    # at its look in the read that settles it, stopped stale-tmp; and Sol's check of 514da67a:
                    # its absence alone says nothing. The maps are read again, and the range new to them read.
                    self.assertEqual(scan.problems, [])
                    window = os.stat(Path(tmp) / "window-4")
                    self.assertIn((window.st_dev, window.st_ino), scan.inodes)
                else:  # moved at every look, a new range each time: the maps are found changed at CHECKS checks,
                    # and the process is unsettled; what any read showed is held by its inode
                    self.assertEqual(scan.problems, [])
                    self.assertTrue(any(u.startswith("4242 (") and f"found changed at {m.CHECKS} checks" in u for u in scan.unsettled),
                                    scan.unsettled)
                    self.assertEqual(walk_held(m, dead, scan)[0], "held")

    def test_a_sandbox_view_holds_by_inode_only_the_candidate_it_is_in(self) -> None:
        # The first run of #504 on sami-devbox: Bazel's linux-sandbox processes, each in a mount
        # namespace of its own that hides a bind of the filesystem a step cleans, stopped every step on
        # that filesystem. A path such a process holds under the hidden mount is held by its inode now:
        # only the candidate holding it stays.
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            for d in (a / "sub", b / "x"):
                d.mkdir(parents=True)
            _ = (a / "sub" / "f").write_text("x", encoding="utf-8")
            st = os.stat(tmp)
            dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
            proc = self.real_mount_proc(Path(tmp) / "proc", a / "sub", a / "sub" / "f", "0")
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "mnt").symlink_to("mnt:[7]")
            _ = (d / "mountinfo").write_text(
                "10 9 0:99 / / rw - tmpfs tmpfs rw\n"
                f"11 10 {dev} / /workspace rw - ext4 /dev/x rw\n12 11 {dev} /a /workspace/stack rw - ext4 /dev/x rw\n"
                "13 12 0:88 / /workspace/stack rw - tmpfs tmpfs rw\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            real_readlink = os.readlink

            def readlink(path: Any, *args: Any, **kwargs: Any) -> str:
                if str(path).endswith("/cwd") and str(proc) in str(path):
                    return "/workspace/stack/sub"  # under the mount its view hides
                if str(path).endswith("/fd/3") and str(proc) in str(path):
                    return "/workspace/stack/sub/f"
                return real_readlink(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertEqual(walk_held(m, a, scan)[0], "held")
            self.assertIsNone(walk_held(m, b, scan))

    def test_a_folder_a_view_names_is_kept_whatever_bind_spells_it(self) -> None:
        # Sol's check of 7e1df33f, and its reader's real bind (fx4 with the view's /workspace on a
        # filesystem mounted twice): the translation held only the first alias, and the folder,
        # spelled through the second, went. Every confirmed alias is held now, and the parent and
        # name. The second mount: this machine's own (a pod's /work and /tmp), or a bind made with sudo
        # (CI), made before the scratch /proc copies this machine's mount table.
        with tempfile.TemporaryDirectory() as top:
            tmp = os.path.join(top, "t")
            os.mkdir(tmp)
            alias, _ = alias_for(self, Path(tmp))
            try:
                self.view_names_through(tmp, alias)
            finally:
                if alias == Path(f"{tmp}-bind"):  # one made here: undone before the directory goes
                    _ = subprocess.run(["sudo", "-n", "umount", "-l", str(alias)], check=False)

    def view_names_through(self, tmp: str, alias: Path) -> None:
        """fx4 for test_a_folder_a_view_names_is_kept_whatever_bind_spells_it: the folder staged and
        judged spelled through ALIAS, another mount of TMP."""
        view = Path(tmp) / "viewroot"
        active = view / "workspace" / "sessions" / "active"
        (active / "work").mkdir(parents=True)
        (view / "workspace" / "deep").mkdir()
        inside = bind_alias(view / "workspace")
        assert inside is not None
        m = self.scratch_view_module(tmp, view / "workspace" / "deep", b"tool\0../sessions/active\0", workspace=inside[1])
        empty = m.Scan()
        empty.finish()
        reads = [empty]

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if reads:
                return reads.pop()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            return scan

        spelled = alias / "viewroot" / "workspace" / "sessions"  # the folder through the other mount
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": str(alias / ".staging")}), \
                mock.patch.object(m, "live_read", side_effect=read), contextlib.redirect_stdout(io.StringIO()) as out:
            step = m.Step("session-tmp", True)
            _ = step.take(str(spelled / "active"), str(spelled))
            step.flush()
        self.assertTrue((active / "work").is_dir(), out.getvalue())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1), out.getvalue())

    def test_a_folder_a_view_starts_naming_after_the_first_read_is_kept_when_staged(self) -> None:
        # The reader of eaefca75 (fx4): the read that decides a staged folder walks after the move, so
        # the walk stops at the parent with the folder's name left over; held by the parent's inode,
        # nothing kept the folder, and it went. A process of another mount namespace that starts
        # naming it after take()'s read now keeps it by the parent and the name; one of this
        # namespace, chrooted, by the name, as before.
        cases = {
            "another namespace, a relative argument": (False, b"tool\0../sessions/active\0", b"", "workspace/sessions"),
            "this namespace, chrooted, a relative argument": (True, b"tool\0../sessions/active\0", b"", "workspace/sessions"),
            "another namespace, LOOKUP= with a tail not there yet": (
                False, b"tool\0", b"LOOKUP=/workspace/reference/../active/not-created\0", "sessions"),
        }
        for case, (same, args, environ, parent) in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                view = Path(tmp) / "viewroot"
                sessions = view / parent
                active = sessions / "active"
                (active / "work").mkdir(parents=True)
                (view / "workspace" / "deep").mkdir(parents=True)
                (view / "sessions" / "x").mkdir(parents=True)
                (view / "workspace" / "reference").symlink_to("/sessions/x")  # absolute: right only inside the view
                m = self.scratch_view_module(tmp, view / "workspace" / "deep", args, same, environ)
                empty = m.Scan()
                empty.finish()
                reads = [empty]

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False, m: Any = m, reads: list[Any] = reads) -> Any:
                    if reads:
                        return reads.pop()  # the first read: before the process names the folder
                    scan = m.Scan()
                    m.scan_host(scan)
                    scan.finish()
                    return scan

                with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": str(Path(tmp) / ".staging")}), \
                        mock.patch.object(m, "live_read", side_effect=read), contextlib.redirect_stdout(io.StringIO()) as out:
                    step = m.Step("session-tmp", True)
                    _ = step.take(str(active), str(sessions))
                    step.flush()
                self.assertTrue((active / "work").is_dir(), out.getvalue())
                self.assertEqual((step.removed, step.kept["held"]), (0, 1), out.getvalue())

    def test_a_relative_argument_in_another_namespace_is_looked_up_from_its_working_directory(self) -> None:
        # A process in another mount namespace (its root the scratch viewroot), its working directory
        # /workspace/deep in its view, names ../sessions/active: that is spelled from its root as
        # /workspace/deep/../sessions/active and looked up there, so what it reaches is held by its
        # inode. (The /sessions/active inside the argument names nothing in the view.)
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            active = view / "workspace" / "sessions" / "active"
            active.mkdir(parents=True)
            (view / "workspace" / "deep").mkdir()
            st = os.stat(tmp)
            dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
            proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), Path("/dev/null"), "0")
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "mnt").symlink_to("mnt:[7]")
                (at / "root").unlink()
                (at / "root").symlink_to(view)
                (at / "cwd").unlink()
                (at / "cwd").symlink_to(view / "workspace" / "deep")  # named from the namespace's root, its own root under it
            _ = (d / "cmdline").write_bytes(b"tool\0../sessions/active\0")
            _ = (d / "mountinfo").write_text(f"10 9 0:99 / / rw - tmpfs tmpfs rw\n11 10 {dev} / /workspace rw - ext4 /dev/x rw\n",
                                             encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            held = os.stat(active)
            self.assertIn((held.st_dev, held.st_ino), scan.inodes)

    def test_a_process_in_another_root_holds_its_jj_workspace_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            store = view / "workspace" / "store" / ".jj" / "repo"
            store.mkdir(parents=True)
            workspace = view / "workspace" / "active"
            (workspace / ".jj").mkdir(parents=True)
            _ = (workspace / ".jj" / "repo").write_text("/workspace/store/.jj/repo\n", encoding="utf-8")
            cwd = workspace / "sub"
            cwd.mkdir()
            st = os.stat(tmp)
            dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
            proc = self.real_mount_proc(Path(tmp) / "proc", cwd, Path("/dev/null"), "0")
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "mnt").symlink_to("mnt:[7]")
                (at / "root").unlink()
                (at / "root").symlink_to(view)
                (at / "cwd").unlink()
                (at / "cwd").symlink_to(cwd)
            _ = (d / "mountinfo").write_text(f"10 9 0:99 / / rw - tmpfs tmpfs rw\n11 10 {dev} / /workspace rw - ext4 /dev/x rw\n",
                                             encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            with mock.patch.object(m, "scan_loop_backing"):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            held = os.stat(store)
            self.assertIn((held.st_dev, held.st_ino), scan.inodes)

    def test_absolute_workspace_marker_symlinks_use_the_process_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            workspace = view / "workspace" / "active"
            cwd = workspace / "sub"
            cwd.mkdir(parents=True)
            jj_store = view / "workspace" / "jj-store" / ".jj" / "repo"
            jj_store.mkdir(parents=True)
            git_store = view / "workspace" / "git-store" / ".git"
            gitdir = git_store / "worktrees" / "active"
            gitdir.mkdir(parents=True)
            _ = (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
            jj_name = f"marker-jj-{Path(tmp).name}"
            git_name = f"marker-git-{Path(tmp).name}"
            jj_marker = view / jj_name
            jj_marker.mkdir()
            _ = (jj_marker / "repo").write_text("/workspace/jj-store/.jj/repo\n", encoding="utf-8")
            _ = (view / git_name).write_text("gitdir: /workspace/git-store/.git/worktrees/active\n", encoding="utf-8")
            (workspace / ".jj").symlink_to(f"/{jj_name}")
            (workspace / ".git").symlink_to(f"/{git_name}")
            self.assertFalse(Path(f"/{jj_name}").exists())
            self.assertFalse(Path(f"/{git_name}").exists())
            st = os.stat(tmp)
            dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
            proc = self.real_mount_proc(Path(tmp) / "proc", cwd, Path("/dev/null"), "0")
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "mnt").symlink_to("mnt:[7]")
                (at / "root").unlink()
                (at / "root").symlink_to(view)
                (at / "cwd").unlink()
                (at / "cwd").symlink_to(cwd)
            _ = (d / "mountinfo").write_text(f"10 9 0:99 / / rw - tmpfs tmpfs rw\n11 10 {dev} / /workspace rw - ext4 /dev/x rw\n",
                                             encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            with mock.patch.object(m, "scan_loop_backing"):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            for store in (jj_store, git_store):
                held = os.stat(store)
                self.assertIn((held.st_dev, held.st_ino), scan.inodes)

    def test_unresolved_workspace_marker_holds_the_reached_inode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            marker = f"marker-{Path(tmp).name}"
            reached = view / marker
            reached.mkdir(parents=True)
            workspace = view / "workspace" / "active"
            cwd = workspace / "sub"
            cwd.mkdir(parents=True)
            (workspace / ".jj").symlink_to(f"/{marker}/missing")
            self.assertFalse(Path(f"/{marker}").exists())
            proc = self.real_mount_proc(Path(tmp) / "proc", cwd, Path("/dev/null"), "0")
            thread = proc / "4242"
            (thread / "root").unlink()
            (thread / "root").symlink_to(view)
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            scan = m.Scan()
            scan.add_workspace(str(cwd), str(thread / "cwd"), str(thread), foreign=True)
            st = os.stat(reached)
            self.assertEqual(scan.problems, [])
            self.assertIn((st.st_dev, st.st_ino), scan.inodes)
            self.assertIn((st.st_dev, st.st_ino, "missing"), scan.entries)

    def test_deleted_open_file_with_removed_parent_does_not_fail_workspace_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "deleted"
            directory.mkdir()
            file = directory / "open"
            _ = file.write_text("x", encoding="utf-8")
            fd = os.open(file, os.O_RDONLY)
            try:
                file.unlink()
                directory.rmdir()
                link = f"/proc/self/fd/{fd}"
                deleted = os.readlink(link)
                self.assertTrue(deleted.endswith(" (deleted)"), deleted)
                m = load_agent_clean()
                for name, foreign in ((deleted, False), (str(file), False), ("/foreign-name", True)):
                    with self.subTest(name=name):
                        scan = m.Scan()
                        scan.add_workspace(name, link, "/proc/self", foreign=foreign)
                        self.assertEqual(scan.problems, [])
            finally:
                os.close(fd)

    def test_zero_link_directory_still_named_is_not_treated_as_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            inside = workspace / "working (deleted)"
            inside.mkdir(parents=True)
            store = Path(tmp) / "store"
            store.mkdir()
            (workspace / ".jj").mkdir()
            _ = (workspace / ".jj" / "repo").write_text(str(store) + "\n", encoding="utf-8")
            fd = os.open(inside, os.O_PATH | os.O_DIRECTORY)
            real_fstat = os.fstat
            actual = real_fstat(fd)

            def no_links(handle: int) -> os.stat_result:
                st = real_fstat(handle)
                if os.path.samestat(st, actual):
                    fields = list(st)
                    fields[3] = 0
                    return os.stat_result(fields)
                return st

            try:
                m = load_agent_clean()
                scan = m.Scan()
                with mock.patch.object(m.os, "fstat", side_effect=no_links):
                    scan.add_workspace(str(inside), f"/proc/self/fd/{fd}", "/proc/self")
                scan.finish()
                self.assertFalse(scan.problems, scan.problems)
                self.assertIsNotNone(scan.user_of(str(store)))
            finally:
                os.close(fd)

    def test_zero_link_named_directory_is_resolved_in_its_process_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "view"
            workspace = view / "workspace" / "active"
            inside = workspace / "working (deleted)"
            inside.mkdir(parents=True)
            store = view / "workspace" / "store"
            store.mkdir()
            (workspace / ".jj").mkdir()
            _ = (workspace / ".jj" / "repo").write_text("/workspace/store\n", encoding="utf-8")
            proc = self.real_mount_proc(Path(tmp) / "proc", inside, Path("/dev/null"), "0")
            thread = proc / "4242"
            (thread / "root").unlink()
            (thread / "root").symlink_to(view)
            actual = os.stat(inside)
            real_fstat = os.fstat

            def no_links(handle: int) -> os.stat_result:
                st = real_fstat(handle)
                if os.path.samestat(st, actual):
                    fields = list(st)
                    fields[3] = 0
                    return os.stat_result(fields)
                return st

            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            scan = m.Scan()
            with mock.patch.object(m.os, "fstat", side_effect=no_links):
                scan.add_workspace(str(inside), str(thread / "cwd"), str(thread), foreign=True,
                                   where="/workspace/active/working")
            self.assertFalse(scan.problems, scan.problems)
            self.assertIn((os.stat(store).st_dev, os.stat(store).st_ino), scan.inodes)

    def test_unlinked_directory_handle_does_not_hold_its_former_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            inside = workspace / "gone"
            inside.mkdir(parents=True)
            store = Path(tmp) / "store"
            store.mkdir()
            (workspace / ".jj").mkdir()
            _ = (workspace / ".jj" / "repo").write_text(str(store) + "\n", encoding="utf-8")
            fd = os.open(inside, os.O_PATH | os.O_DIRECTORY)
            try:
                inside.rmdir()
                self.assertEqual(os.fstat(fd).st_nlink, 0)
                link = f"/proc/self/fd/{fd}"
                m = load_agent_clean()
                scan = m.Scan()
                scan.add_workspace(os.readlink(link), link, "/proc/self")
                scan.finish()
                self.assertFalse(scan.problems, scan.problems)
                self.assertIsNone(scan.user_of(str(store)))
            finally:
                os.close(fd)

    def test_a_text_path_in_another_namespace_is_looked_up_as_its_kernel_would(self) -> None:
        # Sol's check of 26d56ef4, in another mount namespace: /workspace/reference/../active, taken
        # to the host as text (normalized), named another place than the process's kernel reaches,
        # /sessions/active in its view. That is looked up through its root now and held by its inode.
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            active = view / "sessions" / "active"
            active.mkdir(parents=True)
            (view / "workspace").mkdir()
            (view / "workspace" / "reference").symlink_to("/sessions/active")  # absolute: right only inside the view
            st = os.stat(tmp)
            dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
            proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), Path("/dev/null"), "0")
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "mnt").symlink_to("mnt:[7]")
                (at / "root").unlink()
                (at / "root").symlink_to(view)
            _ = (d / "cmdline").write_bytes(b"tool\0/workspace/reference/../active\0")
            _ = (d / "mountinfo").write_text(f"10 9 0:99 / / rw - tmpfs tmpfs rw\n11 10 {dev} / /workspace rw - ext4 /dev/x rw\n",
                                             encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            held = os.stat(active)
            self.assertIn((held.st_dev, held.st_ino), scan.inodes)
            self.assertEqual(walk_held(m, active, scan)[0], "held")

    def test_a_text_path_not_there_yet_holds_its_nearest_ancestor(self) -> None:
        # Sol's check of 89025bc8, as Main settled it: a text path under a hidden mount that gives
        # ENOENT through a live thread's root (/proc/<tid>/root/...) names a path not there yet, a
        # Bazel output not written yet, which can appear only under its nearest ancestor that is. That
        # directory is held by its inode: the candidate holding it stays, another goes. (Before, the
        # ENOENT asked whether the path's own parent was leaving, which a missing one always is.)
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"  # the thread's root, holding both candidates: its /workspace/stack is a
            a, b = view / "a", view / "b"
            for d in (a / "sub", b / "x"):
                d.mkdir(parents=True)
            st = os.stat(tmp)
            dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
            (view / "workspace").mkdir(parents=True)
            (view / "workspace" / "stack").symlink_to(os.path.relpath(a, view / "workspace"))
            proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), Path("/dev/null"), "0")
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "mnt").symlink_to("mnt:[7]")
                (at / "root").unlink()
                (at / "root").symlink_to(view)
            _ = (d / "cmdline").write_bytes(b"tool\0/workspace/stack/sub/not-written-yet/out.o\0")
            _ = (d / "mountinfo").write_text(
                "10 9 0:99 / / rw - tmpfs tmpfs rw\n"
                f"11 10 {dev} / /workspace rw - ext4 /dev/x rw\n12 11 {dev} /a /workspace/stack rw - ext4 /dev/x rw\n"
                "13 12 0:88 / /workspace/stack rw - tmpfs tmpfs rw\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertTrue(any("not there yet" in why for why in scan.inodes.values()), scan.inodes)
            self.assertEqual(walk_held(m, a, scan)[0], "held")
            self.assertIsNone(walk_held(m, b, scan))

    def test_a_text_path_resolves_its_absolute_symlinks_in_its_own_root(self) -> None:
        # Sol's check of 8de8a5f4: a text path stat'ed as /proc/<tid>/root/... resolves an absolute
        # symlink on the way against this process's root, not the thread's. Now it is opened with
        # openat2(RESOLVE_IN_ROOT) from the thread's root: a link to /only-in-view, which is there only
        # in its view (and leads into candidate b), holds b.
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"  # the thread's root, holding both candidates
            a, b = view / "a", view / "b"
            (a / "sub").mkdir(parents=True)
            (b / "x").mkdir(parents=True)
            _ = (b / "x" / "payload").write_text("x", encoding="utf-8")
            st = os.stat(tmp)
            dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
            (view / "workspace").mkdir(parents=True)
            (view / "workspace" / "stack").symlink_to(os.path.relpath(a, view / "workspace"))
            (view / "only-in-view").symlink_to(os.path.relpath(b / "x" / "payload", view))
            (a / "sub" / "ln").symlink_to("/only-in-view")  # absolute: right only inside the view
            proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), Path("/dev/null"), "0")
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "mnt").symlink_to("mnt:[7]")
                (at / "root").unlink()
                (at / "root").symlink_to(view)
            _ = (d / "cmdline").write_bytes(b"tool\0/workspace/stack/sub/ln\0")
            _ = (d / "mountinfo").write_text(
                "10 9 0:99 / / rw - tmpfs tmpfs rw\n"
                f"11 10 {dev} / /workspace rw - ext4 /dev/x rw\n12 11 {dev} /a /workspace/stack rw - ext4 /dev/x rw\n"
                "13 12 0:88 / /workspace/stack rw - tmpfs tmpfs rw\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertEqual(walk_held(m, b, scan)[0], "held")

    def test_a_working_directory_read_as_deleted_still_resolves_its_arguments(self) -> None:
        # Sol's check of 0a9754f8: a relative argument was skipped when the working directory read
        # "(deleted)", though its handle still reaches its parent through `..`. It is resolved through
        # the handle now. (Stood in for: a directory whose name ends " (deleted)".)
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            active = view / "workspace" / "sessions" / "active"
            active.mkdir(parents=True)
            gone = view / "workspace" / "gone (deleted)"
            gone.mkdir()
            scan = self.scratch_view_process(tmp, gone, b"tool\0../sessions/active\0")
            self.assertEqual(scan.problems, [])
            held = os.stat(active)
            self.assertIn((held.st_dev, held.st_ino), scan.inodes)

    def test_an_environment_path_not_there_yet_holds_its_existing_part_in_its_view(self) -> None:
        # Sol's check of 525c6431: LOOKUP=/workspace/reference/../active/not-created in another
        # namespace, where the view's absolute symlink makes the existing part sessions/active and the
        # host text translation differs; the lookup returned on ENOENT. Environment paths are walked
        # from the thread's root as arguments are now, a missing tail held under what is there.
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            active = view / "sessions" / "active"
            active.mkdir(parents=True)
            (view / "sessions" / "x").mkdir()
            (view / "workspace").mkdir()
            (view / "workspace" / "reference").symlink_to("/sessions/x")  # absolute: right only inside the view
            scan = self.scratch_view_process(tmp, view / "workspace", b"tool\0",
                                             environ=b"LOOKUP=/workspace/reference/../active/not-created\0")
            self.assertEqual(scan.problems, [])
            held = os.stat(active)
            self.assertIn((held.st_dev, held.st_ino, "not-created"), scan.entries)

    def scratch_view_process(self, tmp: str, cwd: Path, args: bytes, same_namespace: bool = False, environ: bytes = b"") -> Any:
        """A scan of a scratch /proc holding process 4242, its root the scratch viewroot under TMP, its
        working directory CWD, its arguments ARGS and environment ENVIRON; in another mount namespace,
        or with SAME_NAMESPACE this one, chrooted."""
        m = self.scratch_view_module(tmp, cwd, args, same_namespace, environ)
        scan = m.Scan()
        m.scan_host(scan)
        scan.finish()
        return scan

    def test_a_chrooted_process_of_this_namespace_resolves_its_arguments_in_its_root(self) -> None:
        # Sol's check of 0a9754f8: a process in this mount namespace with a root of its own was
        # resolved against the cleaner's root. Its link to /sessions/active, right only inside its
        # root, reaches the active it holds now.
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            active = view / "sessions" / "active"
            active.mkdir(parents=True)
            (view / "workspace").mkdir()
            (view / "workspace" / "link").symlink_to("/sessions/active")  # absolute: right only inside its root
            scan = self.scratch_view_process(tmp, view / "workspace", b"tool\0link\0", same_namespace=True)
            self.assertIsNotNone(scan.user_of(str(active)), scan.problems)  # by name: its handles are named from this namespace's root

    def test_a_chrooted_process_is_translated_from_under_its_root(self) -> None:
        # Review of 0adabee5: the host reads a chrooted process's working directory from its
        # namespace's root (<jail>/scratch/...), while its mountinfo is from the chroot (/scratch) and
        # leaves out the mounts outside it: the path had no host path, and its directory was removed.
        # A path outside the root has no known host path: the read is not complete.
        with tempfile.TemporaryDirectory() as tmp:
            jail = Path(tmp) / "jail"
            jail.mkdir()
            for case, cwd in (("inside", f"{jail}/scratch/session-tmp/abc"), ("outside", "/elsewhere/x")):
                with self.subTest(case=case):
                    proc = Path(tmp) / case
                    (proc / "self").mkdir(parents=True)
                    _ = (proc / "self" / "mountinfo").write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
                                                                 "2 1 259:3 / /mnt/scratch rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
                    (proc / "net").mkdir()
                    _ = (proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
                    d = proc / "4242"
                    for where in (d, d / "task" / "4242"):
                        (where / "ns").mkdir(parents=True)
                        (where / "ns" / "mnt").symlink_to("mnt:[1]")
                        (where / "fd").mkdir()
                        (where / "root").symlink_to(jail)
                        (where / "cwd").symlink_to(cwd)
                        _ = (where / "stat").write_text("4242 (x) S 1 1 1\n", encoding="utf-8")
                        _ = (where / "mountinfo").write_text("11 10 259:3 /sami /scratch rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
                    (d / "exe").symlink_to(f"{jail}/usr/bin/sh")
                    for name in ("cmdline", "environ", "maps"):
                        _ = (d / name).write_text("", encoding="utf-8")
                    with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                        m = load_agent_clean()
                    scan = m.Scan()
                    m.scan_host(scan)
                    scan.finish()
                    if case == "inside":
                        self.assertEqual(scan.problems, [])
                        self.assertIsNotNone(scan.user_of("/mnt/scratch/sami/session-tmp/abc"))
                    else:
                        self.assertTrue(scan.problems)  # read through the process, and through its thread
                        for problem in scan.problems:
                            self.assertIn(f"holds /elsewhere/x, outside its root {jail}", problem)

    def scratch_view_module(self, tmp: str, cwd: Path, args: bytes, same_namespace: bool = False, environ: bytes = b"",
                            workspace: str = "/") -> Any:
        """agent-clean, reading a scratch /proc holding process 4242 of another view: its root the scratch
        viewroot under TMP, in another mount namespace unless SAME_NAMESPACE (chrooted), its working
        directory CWD, its arguments ARGS and environment ENVIRON; staging under TMP. The view's
        /workspace is WORKSPACE of the test filesystem."""
        view = Path(tmp) / "viewroot"
        st = os.stat(tmp)
        dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
        proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), Path("/dev/null"), "0")
        d = proc / "4242"
        for at in (d, d / "task" / "4242"):
            if not same_namespace:
                (at / "ns").mkdir()
                (at / "ns" / "mnt").symlink_to("mnt:[7]")
            (at / "root").unlink()
            (at / "root").symlink_to(view)
            (at / "cwd").unlink()
            (at / "cwd").symlink_to(cwd)
        _ = (d / "cmdline").write_bytes(args)
        _ = (d / "environ").write_bytes(environ)
        _ = (d / "mountinfo").write_text(f"10 9 0:99 / / rw - tmpfs tmpfs rw\n11 10 {dev} {workspace} /workspace rw - ext4 /dev/x rw\n",
                                         encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp, "AGENT_CLEAN_PROC_LINKS": "1"}):
            return load_agent_clean()

    def test_an_unreadable_chrooted_process_blocks_everything(self) -> None:
        # Sol's check of 481a642b: an unreadable chrooted process was scoped by its chroot's mountinfo,
        # which leaves out what is outside the jail, so an fd it opened before the chroot was missed and
        # a directory outside the reach went. Its reach is not known: it blocks everything.
        with tempfile.TemporaryDirectory() as tmp:
            jail = Path(tmp) / "jail"
            jail.mkdir()
            proc = Path(tmp) / "proc"
            (proc / "self").mkdir(parents=True)
            _ = (proc / "self" / "mountinfo").write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
                                                         "2 1 259:3 / /mnt/scratch rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            (proc / "net").mkdir()
            _ = (proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
            d = proc / "4242"
            for where in (d, d / "task" / "4242"):
                (where / "ns").mkdir(parents=True)
                (where / "ns" / "mnt").symlink_to("mnt:[1]")
                (where / "fd").mkdir()
                (where / "root").symlink_to(jail)
                (where / "cwd").symlink_to(f"{jail}/safe")
                _ = (where / "stat").write_text("4242 (x) S 1 1 1\n", encoding="utf-8")
                _ = (where / "mountinfo").write_text("11 10 259:3 /sami/safe /safe rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            (jail / "safe").mkdir()
            (d / "exe").symlink_to(sys.executable)
            for name in ("cmdline", "environ", "maps"):
                _ = (d / name).write_text("", encoding="utf-8")
            # Its links are stat'ed (a process in another root is held by what they reach).
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            real_listdir = os.listdir

            def refused(path: Any = ".") -> Any:
                if str(path) == str(d / "fd"):
                    raise PermissionError(13, "Permission denied", str(path))
                return real_listdir(path)

            scan = m.Scan()
            with mock.patch.object(m, "ROOT", True), mock.patch.object(m.os, "listdir", side_effect=refused):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.scoped, [])
            self.assertEqual(len(scan.problems), 1, scan.problems)
            self.assertIn("process 4242", scan.problems[0])

    def test_a_process_in_another_root_is_held_by_what_its_links_reach(self) -> None:
        # sami-devbox, the dry run of a05083af: "the process at /proc/413697 holds .../chrome, outside
        # its root /proc/2351899/fdinfo: where that is on the host is not known" (375 such lines:
        # Chrome's sandbox chroots into an empty /proc/self/fdinfo), and 132 each for a container's
        # libraries. A second range of a mapped file has no link of its own, so its name was translated,
        # and outside the root it cannot be: it adds nothing now (its first range's link holds the
        # file, by device and inode). The reader of 514da67a: a pseudo map ([heap]) has no map_files
        # entry, and 43693be7 looked for one. Its arguments and environment are read, as any process's.
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            (view / "workspace" / "deep").mkdir(parents=True)
            chrome = Path(tmp) / "chrome"  # outside its root
            _ = chrome.write_text("x", encoding="utf-8")
            named = Path(tmp) / "named"
            named.mkdir()
            m = self.scratch_view_module(tmp, view / "workspace" / "deep", f"tool\0{named}\0".encode(),
                                         environ=f"OUT={named}\0".encode())
            d = Path(tmp) / "proc" / "4242"
            (d / "map_files").mkdir()
            (d / "map_files" / "1000-2000").symlink_to(chrome)
            _ = (d / "maps").write_text(f"00001000-00002000 r-xp 00000000 00:00 0 {chrome}\n"
                                        f"00003000-00004000 r--p 00002000 00:00 0 {chrome}\n"
                                        "00005000-00006000 rw-p 00000000 00:00 0 [heap]\n", encoding="utf-8")
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            st = os.stat(chrome)
            self.assertIn((st.st_dev, st.st_ino), scan.inodes)
            st = os.stat(named)  # named in its arguments and environment: walked, and held
            self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_an_open_file_of_a_process_in_another_root_keeps_its_old_siblings(self) -> None:
        # The reader of 514da67a: 43693be7 held a process in another root or pid namespace by inode
        # only, so an old sibling of a file it holds open, which stale-tmp keeps (the process may open
        # it again by name), went. Its names are taken to the host again wherever they can be placed.
        with tempfile.TemporaryDirectory() as tmp:
            mount = Path(tmp)
            while not os.path.ismount(mount):
                mount = mount.parent
            rel = os.path.relpath(tmp, mount)  # the view's /workspace is the test filesystem's root
            view = Path(tmp) / "viewroot"
            (view / "workspace" / "deep").mkdir(parents=True)
            spelled = view / "workspace" / rel / "stale" / "open"  # its fd, as its namespace names it
            spelled.parent.mkdir(parents=True)
            _ = spelled.write_text("x", encoding="utf-8")
            (Path(tmp) / "stale").mkdir()
            m = self.scratch_view_module(tmp, view / "workspace" / "deep", b"tool\0")
            fd = Path(tmp) / "proc" / "4242" / "fd" / "3"
            fd.unlink()
            fd.symlink_to(spelled)
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertTrue(scan.files_held_in(str(Path(tmp) / "stale"), tmp), scan.files)

    @unittest.skipIf(IS_ROOT, "this runs as this user")
    def test_a_users_dry_run_passes_over_a_link_it_may_not_stat(self) -> None:
        # The reader of 514da67a: as a user, a stat of a map_files link can give EPERM, and with a name
        # outside the process's root that made a user's dry run incomplete. Without root, a link this
        # user may not stat is passed over, as any path it may not see is.
        with tempfile.TemporaryDirectory() as tmp:
            view = Path(tmp) / "viewroot"
            (view / "workspace" / "deep").mkdir(parents=True)
            chrome = Path(tmp) / "chrome"  # outside its root
            _ = chrome.write_text("x", encoding="utf-8")
            m = self.scratch_view_module(tmp, view / "workspace" / "deep", b"tool\0")
            d = Path(tmp) / "proc" / "4242"
            (d / "map_files").mkdir()
            link = d / "map_files" / "1000-2000"
            link.symlink_to(chrome)
            _ = (d / "maps").write_text(f"00001000-00002000 r-xp 00000000 00:00 0 {chrome}\n", encoding="utf-8")
            real_stat = os.stat

            def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(link):
                    raise PermissionError(1, "Operation not permitted", str(path))
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "stat", side_effect=stat):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])

    def test_dev_stderr_through_the_hosts_procfs_in_another_namespace_names_nothing_more(self) -> None:
        # The reader of 27ad3192: a process in another mount and pid namespace that still has the
        # host's procfs (unshare --mount --pid --fork without --mount-proc), its root the host's /,
        # names /dev/stderr. Its lookup in its root reaches the magic link /proc/self/fd/2, which
        # openat2 with RESOLVE_IN_ROOT refuses (EXDEV), and the scan was incomplete. EXDEV is taken as
        # ENOSYS is now: the host text is held already, and the read goes on.
        if not os.path.islink("/dev/stderr"):
            self.skipTest("this machine's /dev/stderr is not a link")
        with tempfile.TemporaryDirectory() as tmp:
            proc = self.real_mount_proc(Path(tmp) / "proc", Path(tmp), Path("/dev/null"), "0")
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "mnt").symlink_to("mnt:[7]")
                (at / "ns" / "pid").symlink_to("pid:[4026532999]")
            # The host's root mount alone, its root /: a copy of every host mount, read with ROOT
            # patched on as this user, gave thousands of permission errors on a busy box.
            with open("/proc/self/mountinfo", encoding="utf-8") as f:
                root_line = next(line for line in f if line.split()[4] == "/")
            _ = (d / "mountinfo").write_text(root_line, encoding="utf-8")
            _ = (d / "cmdline").write_bytes(b"tool\0--log\0/dev/stderr\0")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            with mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.user_of("/dev/stderr"))

    def test_a_host_spelling_longer_than_the_kernel_takes_is_held_and_the_read_goes_on(self) -> None:
        # The review of 4d354378: a process in another mount namespace held a text under PATH_MAX
        # (4,031 bytes) whose host spelling (spaces.to_host) was 4,100 bytes. Scan.add looked the host
        # spelling up whole, the lookup gave ENAMETOOLONG, and the read was incomplete. Such a name is
        # held as named now; one just under PATH_MAX (the control, 4,085 bytes) is looked up as before.
        m = load_agent_clean()
        with tempfile.TemporaryDirectory() as tmp:
            def spelled(length: int) -> str:
                base = os.path.join(tmp, "box")
                path = base + "".join("/" + "p" * 200 for _ in range((length - len(base) - 2) // 201))
                return path + "/" + "q" * (length - len(path.encode()) - 1)

            long, control = spelled(4100), spelled(4085)
            self.assertEqual((len(long.encode()), len(control.encode())), (4100, 4085))
            scan = m.Scan()
            scan.add(long, "named")
            scan.add(control, "named")
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertIn(long, scan.held)
            self.assertIsNotNone(scan.user_of(control))

    def test_a_process_in_another_pid_namespace_names_its_own_fds_in_dev_stderr(self) -> None:
        # The dry run of a05083af: "/dev/stderr, which /proc/76228 names, cannot be resolved as it
        # would: [Errno 18] cannot place /proc/76228 in the procfs its /proc/self is on", a process in
        # another pid namespace. A path such a process's walk cannot place names nothing now
        # (/dev/stderr is its own fd 2, which its fd links hold). And a [heap] map, which has no
        # map_files entry, adds nothing (the reader of 514da67a).
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            (dead / "sub").mkdir(parents=True)
            _ = (dead / "open").write_text("x", encoding="utf-8")
            proc = self.real_mount_proc(Path(tmp) / "proc", dead / "sub", dead / "open", self.real_mount_id(dead))
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "pid").symlink_to("pid:[4026532999]")
            _ = (d / "cmdline").write_bytes(b"tool\0--log\0/dev/stderr\0")
            _ = (d / "maps").write_text("00005000-00006000 rw-p 00000000 00:00 0 [heap]\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            for held in (dead / "open", dead / "sub"):
                st = os.stat(held)
                self.assertIn((st.st_dev, st.st_ino), scan.inodes, held)

    def test_a_namespace_reaches_a_host_mount_of_part_of_its_bind(self) -> None:
        # Sol's review of 9822a89c: a host path that shows only part of a namespace's bind was left out
        # of its reach.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            for d in ("self", "4242/ns"):
                (proc / d).mkdir(parents=True)
            (proc / "4242" / "ns" / "mnt").symlink_to("mnt:[1]")
            (proc / "4242" / "root").symlink_to("/")
            _ = (proc / "self" / "mountinfo").write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
                                                         "2 1 259:3 /sami/session-tmp /mnt/st rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            _ = (proc / "4242" / "mountinfo").write_text("11 10 259:3 /sami /workspace rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            spaces = m.MountSpaces()
            key = spaces.key(str(proc / "4242"))
            _ = spaces.table(key, str(proc / "4242"))
            self.assertEqual(spaces.reach(key), ["/mnt/st"])
            self.assertEqual(spaces.to_host(key, "/workspace/session-tmp/x"), ["/mnt/st/x"])

    def test_two_roots_in_one_namespace_are_two_views(self) -> None:
        # Sol's review of 9822a89c: the table was kept by mount namespace alone, so a chrooted process
        # in the same namespace had its paths translated by the other process's view.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "self").mkdir()
            _ = (proc / "self" / "mountinfo").write_text("2 1 259:3 / /mnt/scratch rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            for pid, root, line in (("100", "/", "11 10 259:3 /sami /workspace rw - ext4 x rw\n"),
                                    ("200", str(proc / "self"), "12 10 259:3 /sami/jail / rw - ext4 x rw\n")):
                (proc / pid / "ns").mkdir(parents=True)
                (proc / pid / "ns" / "mnt").symlink_to("mnt:[7]")
                (proc / pid / "root").symlink_to(root)
                _ = (proc / pid / "mountinfo").write_text(line, encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            spaces = m.MountSpaces()
            views = []
            for pid in ("100", "200"):
                key = spaces.key(str(proc / pid))
                _ = spaces.table(key, str(proc / pid))
                views.append(key)
            self.assertNotEqual(views[0], views[1])
            # The kernel names a path of each from its namespace's root; to_host takes it as the view's
            # own mountinfo does, from under the view's root (review of 0adabee5).
            self.assertEqual(spaces.in_root(views[0], "/workspace/x"), "/workspace/x")
            self.assertEqual(spaces.in_root(views[1], f"{proc / 'self'}/x"), "/x")
            self.assertIsNone(spaces.in_root(views[1], "/x"))
            self.assertEqual(spaces.to_host(views[0], "/workspace/x"), ["/mnt/scratch/sami/x"])
            self.assertEqual(spaces.to_host(views[1], "/x"), ["/mnt/scratch/sami/jail/x"])

    def test_a_container_process_that_cannot_be_read_blocks_only_what_its_mounts_reach(self) -> None:
        # #502's first run: 1,293 unreadable PID 1s inside containers stopped every pass. Read from the
        # host, a process in another mount namespace that still cannot be read blocks only what that
        # namespace's mounts reach; a directory outside it goes on.
        with tempfile.TemporaryDirectory() as tmp:
            boxed, free = Path(tmp) / "boxed", Path(tmp) / "free"
            for d in (boxed, free):
                (d / "x").mkdir(parents=True)
            m = load_agent_clean()
            if not m.REAL_PROC:
                self.skipTest("needs the real /proc")
            # The host mount that holds the tree, and boxed as that device's directory: the box's bind of it.
            host = {mount.point: mount for mount in m.mountinfo("/proc/self/mountinfo")}
            point = max((pt for pt in host if str(boxed) == pt or str(boxed).startswith(pt.rstrip("/") + "/")), key=len)
            dev, root = host[point].dev, host[point].root
            within = root.rstrip("/") + str(boxed)[len(point.rstrip("/")):]
            kid = subprocess.Popen(["sleep", "infinity"])
            self.addCleanup(kid.wait, CHILD_SECONDS)
            self.addCleanup(kid.kill)
            real_readlink, real_mountinfo = os.readlink, m.mountinfo

            def readlink(path: Any, *args: Any, **kwargs: Any) -> str:
                if str(path) == f"/proc/{kid.pid}/ns/mnt":
                    return "mnt:[4026599999]"
                if str(path) == f"/proc/{kid.pid}/cwd":
                    raise PermissionError(13, "Permission denied", str(path))
                return real_readlink(path, *args, **kwargs)

            def mounts(path: str) -> Any:
                return [m.Mount("11", "10", "/workspace", dev, within, [])] if path == f"/proc/{kid.pid}/mountinfo" else real_mountinfo(path)

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m, "mountinfo", side_effect=mounts), \
                    mock.patch.object(m, "ROOT", True):
                m.scan_host(scan)
            scan.finish()
            ours = [(problem, reach) for problem, reach in scan.scoped if f"process {kid.pid}" in problem]
            self.assertEqual([problem for problem, _ in ours],
                             [f"process {kid.pid} could not be read whole: [Errno 13] Permission denied: '/proc/{kid.pid}/cwd'"])
            self.assertIn(os.path.realpath(boxed), [os.path.realpath(r) for r in ours[0][1]])
            self.assertEqual([p for p in scan.problems if str(kid.pid) in p], [])
            self.assertIsNotNone(scan.blocker(str(boxed / "x")))
            self.assertIsNone(scan.blocker(str(free / "x")))

    def test_a_process_that_exits_while_it_is_read_holds_nothing(self) -> None:
        # #502's first run: "process 341045 could not be read whole: /proc/341045/exe ENOENT", a process
        # that exited during the scan, stopped the pass. One that is gone by the time its error is
        # looked at (ENOENT, ESRCH) is skipped; the same error from one still running is a failure.
        m = load_agent_clean()
        if not m.REAL_PROC:
            self.skipTest("needs the real /proc")
        for error in (FileNotFoundError(2, "No such file or directory"), ProcessLookupError(3, "No such process")):
            for exits in (True, False):
                with self.subTest(error=type(error).__name__, exits=exits):
                    kid = subprocess.Popen(["sleep", "infinity"])
                    self.addCleanup(kid.wait, CHILD_SECONDS)
                    self.addCleanup(kid.kill)
                    real_readlink = os.readlink
                    hit: list[str] = []

                    def vanishing(path: Any, *args: Any, kid: subprocess.Popen[bytes] = kid, error: OSError = error,
                                  exits: bool = exits, hit: list[str] = hit, **kwargs: Any) -> str:
                        if str(path) == f"/proc/{kid.pid}/exe":
                            hit.append(str(path))
                            if exits:
                                kid.kill()
                                _ = kid.wait(CHILD_SECONDS)
                            raise error
                        return real_readlink(path, *args, **kwargs)

                    scan = m.Scan()
                    with mock.patch.object(m.os, "readlink", side_effect=vanishing):
                        m.scan_host(scan)
                    self.assertTrue(hit, "the process was never read, so the case shows nothing")
                    self.assertEqual(len([p for p in scan.problems if f"process {kid.pid}," in p]), 0 if exits else 1,
                                     scan.problems)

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
        self.assertRegex(scan.problems[0], r"process 4242 could not be read whole: (thread 4243: )?\[Errno 13\].*/task/4243/stat")

    def test_a_process_that_leaves_while_it_is_read(self) -> None:
        # On a busy machine a process, or the thread it is read through, often exits while it is
        # read: the kernel sets PF_EXITING and releases its memory, files and working directory
        # while its state still says it runs, so exe, cwd and environ give ENOENT or ESRCH. Such a
        # read made the whole scan incomplete. Now a process whose reading thread leaves is read
        # again through its next live thread, a process every thread of which leaves is skipped,
        # and any other error on a live one still makes the scan incomplete.
        exiting = 0x00000004
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            (proc / "net").mkdir(parents=True)
            _ = (proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
            d = proc / "4242"

            def task(where: Path, tid: str, state: str = "S", flags: int = 0) -> None:
                """A task whose working directory, executable and root are a directory of its own."""
                held = Path(tmp) / "held" / tid
                held.mkdir(parents=True, exist_ok=True)
                (where / "fd").mkdir(parents=True, exist_ok=True)
                _ = (where / "stat").write_text(f"{tid} (x) {state} 1 1 1 0 -1 {flags}\n", encoding="utf-8")
                for name in ("cmdline", "environ", "maps"):
                    _ = (where / name).write_text("", encoding="utf-8")
                for name in ("cwd", "exe", "root"):
                    (where / name).symlink_to(held)

            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc)}):
                m = load_agent_clean()
            real_readlink = os.readlink
            read_through: list[str] = []

            def leave(case: str, p: str) -> None:
                """What happens to process 4242 as the exe of the task at P is read, in CASE."""
                where = Path(p).parent
                if case == "its reading thread exits":
                    shutil.rmtree(where)
                elif case == "its reading thread begins to exit":
                    _ = (where / "stat").write_text(f"{where.name} (x) R 1 1 1 0 -1 {exiting}\n", encoding="utf-8")
                elif case == "it exits whole":
                    shutil.rmtree(d)
                elif case == "it begins to exit whole":
                    for stat in d.rglob("stat"):
                        tid = stat.parent.name
                        _ = stat.write_text(f"{tid} (x) R 1 1 1 0 -1 {exiting}\n", encoding="utf-8")
                else:  # "a live thread cannot be read"
                    raise OSError(5, "Input/output error", p)
                raise FileNotFoundError(2, "No such file or directory", p)

            cases = {
                # case: (the leader's state and flags, the threads, whether it is held, problems)
                "its reading thread exits": (("Z", 0), ("4243", "4244"), True, 0),
                "its reading thread begins to exit": (("Z", 0), ("4243", "4244"), True, 0),
                "it exits whole": (("S", 0), ("4242",), False, 0),
                "it begins to exit whole": (("S", 0), ("4242",), False, 0),
                "a live thread cannot be read": (("S", 0), ("4242",), False, 1),
            }
            for case, ((state, flags), tids, held, problems) in cases.items():
                for root in (False, True):
                    with self.subTest(case=case, root=root):
                        shutil.rmtree(d, ignore_errors=True)
                        task(d, "4242", state, flags)
                        for tid in tids:
                            task(d / "task" / tid, tid)
                        read_through.clear()

                        def readlink(path: Any, *args: Any, case: str = case, **kwargs: Any) -> Any:
                            p = str(path)
                            if not read_through and p.endswith("/exe") and str(d) in p:
                                read_through.append(Path(p).parent.name)
                                leave(case, p)
                            return real_readlink(path, *args, **kwargs)

                        scan = m.Scan()
                        with mock.patch.object(m, "ROOT", root), mock.patch.object(m.os, "readlink", readlink):
                            m.scan_host(scan)
                        scan.finish()
                        self.assertEqual(len(read_through), 1, "4242 was never read, so the case shows nothing")
                        self.assertEqual(len(scan.problems), problems, scan.problems)
                        if problems:
                            self.assertIn("process 4242", scan.problems[0])
                            self.assertIn("could not be read whole: [Errno 5]", scan.problems[0])
                        if held:
                            survivor = next(t for t in tids if t != read_through[0])
                            self.assertIsNotNone(scan.user_of(str(Path(tmp) / "held" / survivor)),
                                                 "the process was not read through its live thread")


FAKE_NS = "net:[4026599999]"


@final
class InProcess(unittest.TestCase):
    """The dead-directory steps, stale-tmp and the run's record, called in this process with the live read
    replaced by a scan of the test's own making, so they run without root. Git runs as this user."""

    root: Path = Path()
    staging: Path = Path()
    m: Any = None
    guard: Any = None

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        # Every root setting is empty unless a test names its own (ROOT_SETTINGS): live_read is a scan
        # of the test's own making here, so a step that reached a default root would remove what this
        # machine's processes hold. A run of these tests against an older script did that to /tmp.
        env = mock.patch.dict(os.environ, {"AGENT_CLEAN_USER": ME, "AGENT_CLEAN_TEMP_AGE": "0",
                                           "AGENT_CLEAN_JJ_KEEP_DAYS": "0", "GIT_CONFIG_NOSYSTEM": "1",
                                           "GIT_CONFIG_GLOBAL": "/dev/null", "AGENT_CLEAN_DISKS": "",
                                           "AGENT_CLEAN_LOCK": str(self.root / "agent-clean.lock"),
                                           "AGENT_CLEAN_PRESSURE_FILE": str(self.root / "pressure"),
                                           **{name: "" for name in ROOT_SETTINGS}})
        env.start()
        self.addCleanup(env.stop)
        self.pressure(0.0)
        self.m = load_agent_clean()
        self.assertFalse(self.m.ROOT, "these tests run as this user")
        self.guard = self.m.Scan()
        self.guard.finish()
        live = mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.guard)
        live.start()
        self.addCleanup(live.stop)
        quiet = mock.patch.object(self.m, "disks")
        quiet.start()
        self.addCleanup(quiet.stop)
        # The staging directory: this user's, mode 0700, on the candidates' filesystem, as root's is
        # at each mount point on a box.
        self.staging = self.root / ".staging"
        staged = mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": str(self.staging)})
        staged.start()
        self.addCleanup(staged.stop)

    def staged(self) -> list[Path]:
        """What is left in the staging directory."""
        return sorted(self.staging.iterdir()) if self.staging.exists() else []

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

    def reads_host_before_rm(self, step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
        """A live read: the test's own scan, except the read right before an rm (the quiet one), which
        reads this machine's processes as this user."""
        if not quiet:
            return self.guard
        fresh = self.m.Scan()
        self.m.scan_host(fresh)
        fresh.finish()
        return fresh

    def folders(self, *entries: Path) -> Any:
        step = self.m.Step("session-tmp", True)
        self.m.clean_folders(step, [(str(e.parent), str(e)) for e in entries])
        return step

    def test_an_object_held_by_its_inode_keeps_the_candidate_it_is_in(self) -> None:
        # The final guard walks each candidate on its own filesystem before its rm: one holding an
        # object a process holds by its inode stays, and the others go.
        held, free = self.root / "held", self.root / "free"
        for d in (held / "deep", free / "deep"):
            d.mkdir(parents=True)
        f = held / "deep" / "pack"
        _ = f.write_text("x", encoding="utf-8")
        st = os.stat(f)
        self.guard.inodes[(st.st_dev, st.st_ino)] = "a test's object"
        step = self.folders(held, free)
        self.assertTrue(held.exists())
        self.assertFalse(free.exists())
        self.assertEqual((step.removed, step.kept["held"]), (1, 1))

    def test_a_dry_run_walks_each_candidate_in_place_once(self) -> None:
        # A dry run stages nothing, so take() walks a candidate where it is, once, as a removing run
        # walks it once staged: one holding an object a process holds by its inode is not "would
        # remove". The script before did the same (its one walk before staging); this keeps it so.
        held, free = self.root / "held", self.root / "free"
        for d in (held / "deep", free / "deep"):
            d.mkdir(parents=True)
        f = held / "deep" / "pack"
        _ = f.write_text("x", encoding="utf-8")
        st = os.stat(f)
        self.guard.inodes[(st.st_dev, st.st_ino)] = "a test's object"
        out = io.StringIO()
        with self.listings() as counts, contextlib.redirect_stdout(out):
            step = self.m.Step("session-tmp", False)
            self.m.clean_folders(step, [(str(self.root), str(held)), (str(self.root), str(free))])
        self.assertTrue(held.exists() and free.exists())
        self.assertEqual((step.removed, step.kept["held"]), (1, 1), out.getvalue())
        self.assertIn(f"would remove {free}", out.getvalue())
        self.assertNotIn(f"would remove {held}", out.getvalue())
        directories = [str(held), str(held / "deep"), str(free), str(free / "deep")]
        self.assertEqual({d: counts[d] for d in directories}, dict.fromkeys(directories, 1))

    def test_stale_tmp_keeps_what_a_directory_held_by_inode_after_a_fresh_read_holds(self) -> None:
        # Sol's check of 89025bc8: stale-tmp worked out the directories held by inode before its read
        # was refreshed after a wait on memory pressure, so a directory the fresh read held stayed
        # while its file was unlinked.
        base = self.root / "stale"
        active = base / "active"
        active.mkdir(parents=True)
        f = active / "f"
        _ = f.write_text("x", encoding="utf-8")
        st = os.stat(active)
        later = self.m.Scan()
        later.inodes[(st.st_dev, st.st_ino)] = "a directory a process took up during the wait"
        later.finish()
        reads: list[Any] = [self.guard, later]
        self.pressure(70.7)

        def sleep(seconds: float) -> None:
            if seconds == self.m.PRESSURE_SLEEP:
                self.pressure(1.0)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(base), "AGENT_CLEAN_TEMP_BEFORE": str(time.time() + 3600)}), \
                mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: reads.pop(0) if reads else later), \
                mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m.time, "sleep", sleep), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.m.Step("stale-tmp", True)
            self.m.step_stale_tmp(step)
        self.assertEqual(reads, [], "the read was not refreshed after the wait")
        self.assertTrue(f.exists())
        self.assertEqual(step.removed, 0)

    # Sol's check of 34d5b189: two more checks took an error for "not so".

    def test_a_root_that_cannot_be_read_is_no_root(self) -> None:
        # roots/* holds a symlink to an outside directory: an EIO on the symlink's lstat made
        # os.path.islink() say False, and the outside directory became a root whose entries went.
        # An error reading a root now fails the step.
        (self.root / "roots").mkdir()
        outside = self.root / "outside"
        (outside / "victim").mkdir(parents=True)
        link = self.root / "roots" / "link"
        link.symlink_to(outside)
        real_lstat = os.lstat

        def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path) == str(link):
                raise OSError(errno.EIO, "Input/output error", os.fsdecode(path))
            return real_lstat(path, *args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(self.root / "roots" / "*")}), \
                mock.patch("os.lstat", side_effect=lstat), contextlib.redirect_stdout(io.StringIO()):
            step = self.m.Step("session-tmp", True)
            with self.assertRaises(OSError):
                self.m.step_session_tmp(step)
        self.assertTrue((outside / "victim").is_dir())

    def test_stale_tmp_keeps_a_directory_whose_inode_cannot_be_read(self) -> None:
        # The scan holds the directory by its inode, and an EIO on the walk's fstat of it was passed
        # over, so its file went. It keeps its files and what is under it now.
        base = self.root / "stale"
        held = base / "held"
        held.mkdir(parents=True)
        f = held / "f"
        _ = f.write_text("x", encoding="utf-8")
        st = os.stat(held)
        guard = self.m.Scan()
        guard.inodes[(st.st_dev, st.st_ino)] = "a directory a process holds"
        guard.finish()
        real_fstat = os.fstat

        def fstat(fd: int, *args: Any, **kwargs: Any) -> Any:
            try:
                where = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                where = ""
            if where == str(held):
                raise OSError(errno.EIO, "Input/output error")
            return real_fstat(fd, *args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(base), "AGENT_CLEAN_TEMP_BEFORE": str(time.time() + 3600)}), \
                mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: guard), \
                mock.patch("os.fstat", side_effect=fstat), contextlib.redirect_stdout(io.StringIO()):
            step = self.m.Step("stale-tmp", True)
            self.m.step_stale_tmp(step)
        self.assertTrue(f.exists())
        self.assertEqual(step.removed, 0)

    def test_stale_tmp_keeps_what_is_under_a_directory_whose_inode_cannot_be_read_again(self) -> None:
        # After a fresh read, held_dirs() passed over an ancestor whose lstat failed, so a file
        # under a directory the fresh read held by its inode went.
        base = self.root / "stale"
        active = base / "active"
        active.mkdir(parents=True)
        f = active / "f"
        _ = f.write_text("x", encoding="utf-8")
        st = os.stat(active)
        later = self.m.Scan()
        later.inodes[(st.st_dev, st.st_ino)] = "a directory a process took up during the wait"
        later.finish()
        reads: list[Any] = [self.guard, later]
        self.pressure(70.7)
        real_lstat = os.lstat

        def sleep(seconds: float) -> None:
            if seconds == self.m.PRESSURE_SLEEP:
                self.pressure(1.0)

        def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path) == str(active):
                raise OSError(errno.EIO, "Input/output error", os.fsdecode(path))
            return real_lstat(path, *args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(base), "AGENT_CLEAN_TEMP_BEFORE": str(time.time() + 3600)}), \
                mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: reads.pop(0) if reads else later), \
                mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m.time, "sleep", sleep), \
                mock.patch("os.lstat", side_effect=lstat), contextlib.redirect_stdout(io.StringIO()):
            step = self.m.Step("stale-tmp", True)
            self.m.step_stale_tmp(step)
        self.assertEqual(reads, [], "the read was not refreshed after the wait")
        self.assertTrue(f.exists())
        self.assertEqual(step.removed, 0)

    def test_a_named_symlink_that_cannot_be_resolved_holds_its_target_by_inode(self) -> None:
        # Sol's check of f62d3481: a live process names reference -> sessions/active in its
        # arguments; with EIO when realpath() looked at reference, both reads held only the literal
        # alias, with no problem, and the target went. A resolution error now holds the object by
        # its inode (the kernel's lookup reaches it), or, when that lookup fails too, makes the scan
        # incomplete. The resolution is the name the kernel gives the handle its lookup opened (a
        # readlink of /proc/self/fd/N), and the lookup an open of the path: here they fail.
        sessions = self.root / "sessions"
        active = sessions / "active"
        (active / "work").mkdir(parents=True)
        reference = self.root / "reference"
        reference.symlink_to(active)
        real_readlink = os.readlink

        def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path).startswith("/proc/self/fd/"):
                raise OSError(errno.EIO, "Input/output error", os.fsdecode(path))
            return real_readlink(path, *args, **kwargs)

        with mock.patch("os.readlink", side_effect=readlink):
            scan = self.m.Scan()
            scan.add(str(reference), "named")
            scan.finish()
        self.assertEqual(scan.problems, [])
        self.assertEqual(len(scan.inodes), 1, scan.inodes)
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: scan), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(active)
        self.assertTrue((active / "work").is_dir())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))
        # Neither the resolution nor the lookup can reach it: the scan is incomplete.
        real_open = os.open

        def open_(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path) == str(reference):
                raise OSError(errno.EIO, "Input/output error", os.fsdecode(path))
            return real_open(path, *args, **kwargs)

        with mock.patch("os.readlink", side_effect=readlink), mock.patch("os.open", side_effect=open_):
            scan = self.m.Scan()
            scan.add(str(reference), "named")
        self.assertTrue(any(str(reference) in p and "cannot be read" in p for p in scan.problems), scan.problems)

    def keeps_what_a_named_path_reaches(self, named: Path, target: Path, *patches: Any) -> None:
        """A scan that holds NAMED, built under PATCHES, keeps TARGET (a session-tmp candidate) in
        session-tmp, with no scan problem."""
        with contextlib.ExitStack() as stack:
            for patch in patches:
                _ = stack.enter_context(patch)
            scan = self.m.Scan()
            scan.add(str(named), "named")
            scan.finish()
        self.assertEqual(scan.problems, [])
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: scan), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(target)
        self.assertTrue((target / "work").is_dir())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def test_a_named_symlink_is_resolved_once_and_checked(self) -> None:
        # Sol's check of 8645b5a3: the checked resolution succeeded, then a second, unchecked one
        # swallowed an EIO on lstat(reference) and held the literal alias only. One checked
        # resolution is used now.
        active = self.root / "sessions" / "active"
        (active / "work").mkdir(parents=True)
        reference = self.root / "reference"
        reference.symlink_to(active)
        real_lstat = os.lstat
        calls = [0]

        def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path) == str(reference):
                calls[0] += 1
                if calls[0] % 2 == 0:  # every second look at it fails
                    raise OSError(errno.EIO, "Input/output error", os.fsdecode(path))
            return real_lstat(path, *args, **kwargs)

        self.keeps_what_a_named_path_reaches(reference, active, mock.patch("os.lstat", side_effect=lstat))

    def test_a_path_the_kernel_reaches_is_held_though_python_cannot_resolve_it(self) -> None:
        # Sol's check of 8645b5a3: three short symlinks lead through a tree deeper than PATH_MAX and
        # back to sessions/active; the kernel's stat reaches it, Python's realpath raises
        # ENAMETOOLONG, and the target went. The object the kernel reaches is held by its inode now.
        active = self.root / "sessions" / "active"
        (active / "work").mkdir(parents=True)
        part = "d" * 200
        fd = os.open(self.root, os.O_DIRECTORY)
        try:
            for level in range(30):
                os.mkdir(part, dir_fd=fd)
                down = os.open(part, os.O_DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = down
                if level == 14:
                    os.symlink("/".join([part] * 15), "s2", dir_fd=fd)  # on to the 30th level
            os.symlink("/".join([".."] * 30) + "/sessions/active", "s3", dir_fd=fd)  # back up, to active
        finally:
            os.close(fd)
        os.symlink("/".join([part] * 15), self.root / "s1")
        named = self.root / "s1" / "s2" / "s3"
        self.assertEqual(os.stat(named).st_ino, os.stat(active).st_ino)
        with self.assertRaises(OSError):
            _ = os.path.realpath(named, strict=True)
        self.keeps_what_a_named_path_reaches(named, active)

    def test_a_named_path_is_looked_up_as_spelled(self) -> None:
        # Sol's check of 26d56ef4: reference -> sessions/active, and a live process names
        # reference/../active. The kernel reaches sessions/active; normpath gave <temp>/active, which
        # was looked up instead, and the target went. The spelling is looked up as it is now.
        active = self.root / "sessions" / "active"
        (active / "work").mkdir(parents=True)
        (self.root / "reference").symlink_to(active)
        named = Path(f"{self.root}/reference/../active")
        self.assertEqual(os.stat(named).st_ino, os.stat(active).st_ino)
        self.assertFalse((self.root / "active").exists())
        self.keeps_what_a_named_path_reaches(named, active)

    def test_a_relative_argument_that_leaves_the_working_directory_holds_what_it_names(self) -> None:
        # A live process whose working directory is a sibling of the candidate names ../sibling in its
        # arguments: a relative path was not held, and only its working directory was. It is
        # resolved from its working directory now, through the magic link, as its kernel would.
        here, sibling = self.root / "here", self.root / "sibling"
        here.mkdir()
        (sibling / "work").mkdir(parents=True)
        p = subprocess.Popen([sys.executable, "-c", WAITS, "../sibling"],
                             cwd=here, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        assert p.stdout is not None
        self.assertEqual(p.stdout.readline().strip(), "in")
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.host_scan()), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(sibling)
        self.assertTrue((sibling / "work").is_dir())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def live_process(self, args: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
        """A live Python process running ARGS (its code first) in CWD, with ENV added to its
        environment, once it says it is ready."""
        p = subprocess.Popen([sys.executable, "-c", *args], cwd=cwd, stdout=subprocess.PIPE, text=True,
                             env={**os.environ, **(env or {})})
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        assert p.stdout is not None
        said = p.stdout.readline().strip()
        if said == "no unshare":
            self.skipTest("this machine refuses unshare(CLONE_FS)")
        self.assertEqual(said, "in")

    def scanned_keeps(self, target: Path) -> None:
        """session-tmp, against reads of this machine's processes, keeps TARGET, held."""
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.host_scan()), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(target)
        self.assertTrue((target / "work").is_dir())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def test_a_thread_that_unshares_its_fs_after_it_was_asked_is_walked_from_where_it_is(self) -> None:
        # The reader of 684737ad: a thread kcmp said shared the main thread's fs was skipped; one that
        # then unshared CLONE_FS and moved was walked only from the old working directory. Each skipped
        # thread is asked again after the walks, and one that no longer shares is walked too.
        probe = subprocess.run([sys.executable, "-c", "import ctypes, threading\nr = []\n"
                                "t = threading.Thread(target=lambda: r.append(ctypes.CDLL(None).unshare(0x200)))\n"
                                "t.start(); t.join(); print(r[0])"], capture_output=True, text=True, check=False)
        if probe.stdout.strip() != "0":
            self.skipTest("this machine refuses unshare(CLONE_FS)")
        elsewhere, sessions = self.root / "elsewhere" / "x", self.root / "sessions"
        elsewhere.mkdir(parents=True)
        (sessions / "w").mkdir(parents=True)
        active = sessions / "active"
        (active / "work").mkdir(parents=True)
        code = ("import ctypes, os, sys, threading\n"
                "libc = ctypes.CDLL(None, use_errno=True)\n"
                "go = threading.Event()\n"
                "def work():\n"
                "    print(threading.get_native_id(), flush=True)\n"
                "    go.wait()\n"
                "    libc.unshare(0x200)\n"  # CLONE_FS, once asked
                "    os.chdir(sys.argv[2])\n"
                "    print('moved', flush=True)\n"
                "    threading.Event().wait()\n"
                "threading.Thread(target=work, daemon=True).start()\n"
                "sys.stdin.readline(); go.set(); threading.Event().wait()\n")
        p = subprocess.Popen([sys.executable, "-c", code, "../active", str(sessions / "w")], cwd=elsewhere,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        assert p.stdin is not None and p.stdout is not None
        worker = p.stdout.readline().strip()
        real_shares = self.m.shares_fs
        moved: list[bool] = []

        def shares(pid: str, tid: str) -> bool:
            answer = real_shares(pid, tid)
            if tid == worker and not moved:  # asked, and said to share: now it unshares and moves
                assert p.stdin is not None and p.stdout is not None
                _ = p.stdin.write("go\n")
                p.stdin.flush()
                self.assertEqual(p.stdout.readline().strip(), "moved")
                moved.append(True)
            return answer

        with mock.patch.object(self.m, "shares_fs", side_effect=shares):
            self.scanned_keeps(active)
        self.assertTrue(moved)

    def test_a_folder_named_through_another_bind_of_it_is_kept(self) -> None:
        # The reader of 7e1df33f: in this namespace a walk's target was held by its name only, so a
        # process naming the folder through another bind of the same directory (the box's /home is a
        # bind of /mnt/nvme/home) held another spelling, and the folder went, even with the process
        # there at the first read. It is held by device and inode now, and, once staged, by its
        # parent and name. The second spelling: this machine's own bind (a pod's /work and /tmp), or
        # one made with sudo (CI).
        (self.root / "real").mkdir()
        alias, _ = alias_for(self, self.root / "real")
        active = self.root / "real" / "sessions" / "active"
        (active / "work").mkdir(parents=True)
        self.live_process([WAITS, str(alias / "sessions" / "active")], self.root)
        self.scanned_keeps(active)

    def test_a_worktree_an_earlier_run_left_staged_keeps_its_record_at_any_staging_mode(self) -> None:
        # The reader of 7e1df33f (fx6): a .agent-clean-staging of the run's user at mode 0755 (root ran
        # chmod on it to look) was skipped as never staged into, so worktree b left staged there was
        # missed, a's removal pruned it, and b was forgotten. Records go by name now (INFRA-9309): a's
        # goes, and b's, which this run did not remove, stays wherever b is staged.
        main, trees = self.worktrees("a", "b")
        y = self.root / "y"
        staging = y / ".agent-clean-staging"
        staging.mkdir(parents=True, mode=0o700)
        b = staging / f"1.abc.{base64.urlsafe_b64encode(str(trees / 'b').encode()).decode().rstrip('=')}"
        os.rename(trees / "b", b)  # left staged by an earlier run
        os.chmod(staging, 0o755)
        table = self.root / "mountinfo"
        dev = os.stat(self.root).st_dev
        _ = table.write_text(f"1 0 {os.major(dev)}:{os.minor(dev)} / {self.root} rw - ext4 /dev/x rw\n"
                             f"2 1 {os.major(dev)}:{os.minor(dev)} / {y} rw - ext4 /dev/y rw\n", encoding="utf-8")
        mounts = self.m.mountinfo(str(table))
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": "", "AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "mountinfo", return_value=mounts), contextlib.redirect_stdout(out):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertFalse((trees / "a").exists(), out.getvalue())
        self.assertEqual(self.records(main), ["b"], out.getvalue())
        self.assertTrue(b.is_dir(), out.getvalue())

    def test_procfs_self_in_an_argument_is_the_naming_process(self) -> None:
        # Sol's check of 2b91fbc8: a live process in <tmp>/here names
        # ../../../../proc/self/cwd/../active, which its kernel resolves to <tmp>/active; the walk read
        # proc/self as the cleaner and missed it. procfs's self is the named process's now, and its
        # cwd link is followed as the kernel follows it.
        here, active = self.root / "here", self.root / "active"
        here.mkdir()
        (active / "work").mkdir(parents=True)
        up = "/".join([".."] * len(here.parts[1:]))
        self.live_process([WAITS, f"{up}/proc/self/cwd/../active"], here)
        self.scanned_keeps(active)

    def test_a_walk_through_procfs_self_is_never_shared(self) -> None:
        # Sol's check of ecb87a5d: two live processes, in a/here and b/here, name
        # /proc/self/cwd/../active; each reaches its own active, but the walk of the same absolute text
        # was shared, and b's active went. A walk through procfs's self or a process's link is the
        # thread's own now.
        actives = []
        for name in ("a", "b"):
            (self.root / name / "here").mkdir(parents=True)
            active = self.root / name / "active"
            (active / "work").mkdir(parents=True)
            actives.append(active)
            self.live_process([WAITS, "/proc/self/cwd/../active"],
                              self.root / name / "here")
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.host_scan()), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(*actives)
        self.assertTrue(all((a / "work").is_dir() for a in actives))
        self.assertEqual((step.removed, step.kept["held"]), (0, 2))

    def test_no_walk_stands_for_another_processs(self) -> None:
        # Sol's check of 1f9fd878: two live processes with the same working directory name reference;
        # the first walked reference -> a/active, the link was retargeted to b/active before the
        # second was read, and the shared walk stood for the second's: b/active went while both
        # holders lived. No walk is shared now.
        here = self.root / "here"
        here.mkdir()
        actives = [self.root / "a" / "active", self.root / "b" / "active"]
        for active in actives:
            (active / "work").mkdir(parents=True)
        reference = here / "reference"
        reference.symlink_to(actives[0])
        for _ in range(2):
            self.live_process([WAITS, "reference"], here)
        retargeted: list[bool] = []
        real_walk = self.m.walk_from

        def walk(*args: Any, **kwargs: Any) -> Any:
            done = real_walk(*args, **kwargs)
            if args[2] == "reference" and not retargeted:  # after the first walk of it, before the second
                reference.unlink()
                reference.symlink_to(actives[1])
                retargeted.append(True)
            return done

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            reference.unlink()
            reference.symlink_to(actives[0])
            retargeted.clear()
            return self.host_scan()

        with mock.patch.object(self.m, "walk_from", side_effect=walk), mock.patch.object(self.m, "live_read", side_effect=read), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(*actives)
        self.assertTrue(all((a / "work").is_dir() for a in actives))
        self.assertEqual((step.removed, step.kept["held"]), (0, 2))

    def test_no_resolution_stands_for_another_processs(self) -> None:
        # Sol's check of 6475b51a: two live processes with the same LOOKUP=<tmp>/here/reference in
        # their environment; resolved to a/active for the first, the link was retargeted to b/active
        # before the second, and the scan skipped the second resolution of the same spelling. Every
        # occurrence is resolved now.
        here = self.root / "here"
        here.mkdir()
        actives = [self.root / "a" / "active", self.root / "b" / "active"]
        for active in actives:
            (active / "work").mkdir(parents=True)
        reference = here / "reference"
        reference.symlink_to(actives[0])
        for _ in range(2):
            self.live_process([WAITS], self.root,
                              {"LOOKUP": str(reference)})
        retargeted: list[bool] = []
        real_names_of = self.m.Scan.names_of

        def names_of(scan: Any, path: str) -> Any:
            names = real_names_of(scan, path)
            if path == str(reference) and not retargeted:  # after the first resolution, before the second
                reference.unlink()
                reference.symlink_to(actives[1])
                retargeted.append(True)
            return names

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            reference.unlink()
            reference.symlink_to(actives[0])
            retargeted.clear()
            return self.host_scan()

        with mock.patch.object(self.m.Scan, "names_of", names_of), mock.patch.object(self.m, "live_read", side_effect=read), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(*actives)
        self.assertTrue(all((a / "work").is_dir() for a in actives))
        self.assertEqual((step.removed, step.kept["held"]), (0, 2))

    def test_procfs_self_is_placed_by_its_nspid_as_well_as_its_start_time(self) -> None:
        # Sol's check of ecb87a5d: the target is NSpid 1001 42; an inner procfs shows it as 42, and an
        # unrelated 1001 with the same start time; the start time alone picked 1001. The candidate's
        # own NSpid there must also be the rest of the target's.
        def entry(at: Path, nspid: str) -> None:
            at.mkdir(parents=True)
            _ = (at / "status").write_text(f"Name:\tx\nNSpid:\t{nspid}\n", encoding="utf-8")
            _ = (at / "stat").write_text("7 (x) S " + " ".join(["0"] * 18) + " 500 0 0\n", encoding="utf-8")

        host, inner = self.root / "host" / "77", self.root / "inner"
        entry(host, "1001\t42")
        entry(inner / "1001", "1001")  # unrelated, the same number and start time
        entry(inner / "42", "42")  # the target
        fd = os.open(inner, os.O_PATH | os.O_DIRECTORY)
        try:
            self.assertEqual(self.m.proc_numbers(fd, str(host)), ("42", "42"))
        finally:
            os.close(fd)

    def test_a_thread_that_moves_while_it_is_read_never_stands_for_another(self) -> None:
        # Sol's check of 2b91fbc8: two processes name ../active from a/here; one moves to b/here between
        # the stat that keyed the shared walk and the walk itself, so what it reached from b/here was
        # shared under a/here, and the other's walk was skipped. The handles are opened first now, the
        # key is theirs, and the walk is from them.
        a, b = self.root / "a", self.root / "b"
        (a / "here").mkdir(parents=True)
        (b / "here").mkdir(parents=True)
        active = a / "active"
        (active / "work").mkdir(parents=True)
        code = ("import os, sys\nprint('in', flush=True)\n"
                "for line in sys.stdin:\n    os.chdir(line.strip())\n    print('moved', flush=True)\n")
        mover = subprocess.Popen([sys.executable, "-c", code, "../active"], cwd=a / "here", stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(mover.wait, CHILD_SECONDS)
        self.addCleanup(mover.kill)
        assert mover.stdin is not None and mover.stdout is not None
        self.assertEqual(mover.stdout.readline().strip(), "in")
        self.live_process([WAITS, "../active"], a / "here")

        def move(to: Path) -> None:
            assert mover.stdin is not None and mover.stdout is not None
            _ = mover.stdin.write(f"{to}\n")
            mover.stdin.flush()
            self.assertEqual(mover.stdout.readline().strip(), "moved")

        moved: list[bool] = []
        real_walk = self.m.walk_from

        def walk(*args: Any) -> Any:
            if not moved and any(f"/{mover.pid}" in str(x) for x in args):  # between its key and its walk
                move(b / "here")
                moved.append(True)
            return real_walk(*args)

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            move(a / "here")
            moved.clear()
            return self.host_scan()

        with mock.patch.object(self.m, "walk_from", side_effect=walk), mock.patch.object(self.m, "live_read", side_effect=read), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(active)
        self.assertTrue((active / "work").is_dir())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def test_a_relative_operand_that_looks_like_a_flag_is_held(self) -> None:
        # Sol's check of 0a9754f8: -ref/../active after `--` was passed over as a flag. Every piece
        # is resolved now.
        here, inner, active = self.root / "here", self.root / "inner", self.root / "active"
        here.mkdir()
        inner.mkdir()
        (active / "work").mkdir(parents=True)
        (here / "-ref").symlink_to(inner)
        self.live_process([WAITS, "--", "-ref/../active"], here)
        self.scanned_keeps(active)

    def test_a_relative_argument_is_resolved_from_every_live_threads_working_directory(self) -> None:
        # Sol's check of 0a9754f8: only one thread's working directory was used, and a worker that
        # unshared its fs (CLONE_FS) and moved names ../active from there. Each live thread's is now.
        elsewhere, sessions = self.root / "elsewhere" / "x", self.root / "sessions"
        elsewhere.mkdir(parents=True)
        (sessions / "w").mkdir(parents=True)
        active = sessions / "active"
        (active / "work").mkdir(parents=True)
        code = ("import ctypes, os, sys, threading\n"
                "libc = ctypes.CDLL(None, use_errno=True)\n"
                "def work():\n"
                "    if libc.unshare(0x200) != 0:\n"  # CLONE_FS
                "        print('no unshare', flush=True)\n"
                "        return\n"
                "    os.chdir(sys.argv[2])\n"
                "    print('in', flush=True)\n"
                "    threading.Event().wait()\n"
                "threading.Thread(target=work, daemon=True).start()\n"
                "threading.Event().wait()\n")
        self.live_process([code, "../active", str(sessions / "w")], elsewhere)
        self.scanned_keeps(active)

    def held_open(self, path: Path) -> subprocess.Popen[str]:
        """A process that holds PATH open, whatever it is renamed to."""
        p = subprocess.Popen([sys.executable, "-c", "import sys, threading; f = open(sys.argv[1]); print('in', flush=True); "
                              "threading.Event().wait()",
                              str(path)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        assert p.stdout is not None
        self.assertEqual(p.stdout.readline().strip(), "in")
        return p

    def test_what_a_read_before_the_quarantine_held_by_inode_stays_held(self) -> None:
        # Sol's check of 8de8a5f4: a process reached the payload through an alias the quarantine
        # rename broke, so the read after it no longer held the payload's inode, and it went. A
        # candidate already known held is not quarantined, and a batch's later reads only add to what
        # its earlier ones held.
        candidate = self.root / "candidate"
        (candidate / "deep").mkdir(parents=True)
        payload = candidate / "deep" / "payload"
        _ = payload.write_text("x", encoding="utf-8")
        st = os.stat(payload)
        before = self.m.Scan()
        before.inodes[(st.st_dev, st.st_ino)] = "reached through an alias"
        before.finish()
        after = self.m.Scan()  # the alias broken: the payload is not held any more
        after.finish()
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: after if quiet else before):
            step = self.folders(candidate)
        self.assertTrue(payload.exists())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))
        self.assertEqual(self.staged(), [])

    def test_a_read_slower_than_the_guard_age_stops_the_step_and_fails_it(self) -> None:
        # Sol's check of 8de8a5f4: reads begun after the rename but taking 1.1 s against a guard age of
        # 1 s, and an escape that let a second such read through, ended in an rm while a process had
        # just started in the quarantined tree. A candidate goes only after a read still within the
        # guard age when its rm starts. And the first dry run on sami-devbox (e9cfa31b) took 311-334 s
        # a read: a read slower than the guard age could pass no candidate, and the step read again
        # READS times for each, kept it, and passed. Such a read now stops the step, which fails, said;
        # the candidate is kept, and renamed back.
        candidate = self.root / "candidate"
        (candidate / "sub").mkdir(parents=True)
        reads: list[bool] = []

        def slow(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.host_scan()
            if not quiet:
                return scan  # the first read: begun just now
            reads.append(quiet)
            scan.taken = time.monotonic()  # begun now, and done 1.1 s later
            time.sleep(1.1)
            return scan

        with mock.patch.object(self.m, "live_read", side_effect=slow), mock.patch.object(self.m, "RECHECK_SECONDS", 1), \
                mock.patch.object(self.m, "RECHECK_SET", True), contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.folders(candidate)
        self.assertEqual(len(reads), 1, out.getvalue())
        self.assertTrue((candidate / "sub").exists())
        self.assertEqual((step.removed, step.kept["unknown"], step.ok, step.stopped), (0, 1, False, True), out.getvalue())
        self.assertIn("longer than the final guard's age of 1 s, so no candidate could pass the guard", out.getvalue())
        self.assertEqual(self.staged(), [])

    def test_a_candidate_no_read_stays_in_time_for_fails_the_step(self) -> None:
        # Each read is in time when it is handed over (1.5 s old against a guard age of 3 s), and the
        # guard's check of the staged name against it takes 1.8 s more, so no read is within the guard
        # age when the rm would start. Past READS reads the candidate is kept and renamed back, as
        # before, and now the step fails, said. The reviewer of 5014367d saw this test make 4 reads on a
        # loaded machine: the first read was a real scan of this machine, and take() found it already
        # too old. The reads are empty scans now, and the margins seconds wide, so load does not change
        # the count. Each directory of the candidate is listed once: a read after its walk checks the
        # inodes the walk kept (the script before listed it once before staging, once after, and once
        # for each read).
        candidate = self.root / "candidate"
        (candidate / "sub").mkdir(parents=True)
        reads: list[Any] = []
        real_guarded = self.m.Step.guarded

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.m.Scan()
            other = self.root / f"elsewhere-{len(reads)}-{quiet}"  # a new object each read
            _ = other.write_text("x", encoding="utf-8")
            st = os.stat(other)
            scan.inodes[(st.st_dev, st.st_ino)] = "an object elsewhere on the filesystem"
            scan.finish()
            if quiet:
                reads.append(scan)
                scan.taken = time.monotonic() - 1.5
            return scan

        def slow_guarded(step: Any, path: str, scan: Any) -> Any:
            if any(scan is r for r in reads) and self.staging in Path(path).parents:  # each read after the quarantine
                time.sleep(1.8)
            return real_guarded(step, path, scan)

        with mock.patch.object(self.m, "live_read", side_effect=read), \
                mock.patch.object(self.m.Step, "guarded", autospec=True, side_effect=slow_guarded), \
                mock.patch.object(self.m, "RECHECK_SECONDS", 3), mock.patch.object(self.m, "RECHECK_SET", True), \
                self.listings() as counts, contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.folders(candidate)
        self.assertEqual(len(reads), self.m.READS, out.getvalue())
        self.assertTrue((candidate / "sub").exists())
        self.assertEqual((step.removed, step.kept["unknown"], step.ok), (0, 1, False), out.getvalue())
        self.assertIn(f"no read of /proc stayed within the guard age (3 s) until its rm, in {self.m.READS} reads", out.getvalue())
        self.assertEqual((counts[str(candidate)], counts[str(candidate / "sub")]), (1, 1), counts)
        self.assertEqual(self.staged(), [])

    def test_what_a_named_path_reaches_is_held_by_its_inode_whatever_the_kernel_names_it(self) -> None:
        # Sol's check of 55585ab7: names_of() trusted any absolute name the kernel gave the handle its
        # lookup opened, and kept no inode. A handle reached through another process's /proc/<pid>/root,
        # or an fd link, is named from that process's mount namespace: an absolute name that places it
        # nowhere on the host, or on another object. Modeled: a live unix socket in sessions/active,
        # named through reference -> sessions/active/sock, whose handle the kernel names /run/sock, as
        # its namespace would. The candidate went. What the lookup opened is held by its device and
        # inode now, whatever it is named.
        active = self.root / "sessions" / "active"
        (active / "work").mkdir(parents=True)
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(active / "sock"))
        listener.listen()
        reference = self.root / "reference"
        reference.symlink_to(active / "sock")
        real_readlink = os.readlink

        def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path).startswith("/proc/self/fd/"):
                return "/run/sock"  # the name in the namespace the handle was reached through
            return real_readlink(path, *args, **kwargs)

        with mock.patch("os.readlink", side_effect=readlink):
            scan = self.m.Scan()
            scan.add(str(reference), "named")
            scan.finish()
        self.assertEqual(scan.problems, [])
        st = os.stat(active / "sock")
        self.assertIn((st.st_dev, st.st_ino), scan.inodes)
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: scan), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.folders(active)
        self.assertTrue((active / "work").is_dir(), out.getvalue())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1), out.getvalue())

    def test_a_step_stopped_in_take_removes_nothing_it_staged_before(self) -> None:
        # Sol's check of 55585ab7: a was staged; a read too slow for the guard stopped the step at b;
        # flush() then got a read in time and removed a. A step that has stopped removes nothing more:
        # every staged candidate is kept, and renamed back. The reads are empty scans, so a loaded
        # machine's slow scan of its processes (1.6-2.0 s on a loaded runner, against a guard age of
        # 1 s) cannot make a's own read too old already (the reviewer of 5c2f8774); the ages are seconds
        # apart from the 3 s guard age.
        a, b = self.root / "a", self.root / "b"
        for d in (a, b):
            (d / "sub").mkdir(parents=True)
        quiet_reads: list[bool] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.m.Scan()
            scan.finish()
            if quiet:
                quiet_reads.append(quiet)
                if len(quiet_reads) == 1:
                    scan.taken = time.monotonic() - 6  # b's read: 6 s old as it is handed over
            return scan

        with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "RECHECK_SECONDS", 3), \
                mock.patch.object(self.m, "RECHECK_SET", True), contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.m.Step("session-tmp", True)
            self.assertTrue(step.first_read())
            self.assertTrue(step.take(str(a), str(self.root)))
            step.scan.taken = time.monotonic() - 10  # older than the guard age: b's take reads again
            self.assertFalse(step.take(str(b), str(self.root)))
            step.flush()
        self.assertTrue((a / "sub").is_dir(), out.getvalue())
        self.assertTrue((b / "sub").is_dir(), out.getvalue())
        self.assertEqual((step.removed, step.kept["unknown"], step.stopped, step.ok), (0, 2, True, False), out.getvalue())
        self.assertEqual(self.staged(), [])

    def test_a_step_stopped_by_a_read_that_fails_its_checks_removes_nothing_it_staged_before(self) -> None:
        # The reader of 55585ab7, after Sol's check: a stop of the other kind, a read before b's rm that
        # fails its checks (a process not read whole), with a was staged before; flush() then got a
        # complete read and removed a. Any stop stops the step: every staged candidate goes back.
        a, b = self.root / "a", self.root / "b"
        for d in (a, b):
            (d / "sub").mkdir(parents=True)
        loaded = load_agent_clean()
        quiet_reads: list[bool] = []

        def processes() -> Any:
            scan = loaded.Scan()
            if len(quiet_reads) == 1:  # b's read
                scan.problems.append("process 4242 could not be read whole")
            scan.finish()
            return scan

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if quiet:
                quiet_reads.append(quiet)
            with mock.patch.object(loaded, "ROOT", True), mock.patch.object(loaded, "box_uid", return_value=os.getuid() or 1000), \
                    mock.patch.object(loaded, "MIN_PROCESSES", 0), mock.patch.object(loaded, "MIN_FDS", 0), \
                    mock.patch.object(loaded, "scan_processes", side_effect=processes):
                return loaded.live_read(step, quiet=quiet)

        with mock.patch.object(self.m, "live_read", side_effect=read), contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.m.Step("session-tmp", True)
            self.assertTrue(step.first_read())
            self.assertTrue(step.take(str(a), str(self.root)))
            step.scan.taken = time.monotonic() - 3600  # older than the guard age: b's take reads again
            self.assertFalse(step.take(str(b), str(self.root)))
            step.flush()
        self.assertIn("the read of /proc is not complete (process 4242 could not be read whole)", out.getvalue())
        self.assertTrue((a / "sub").is_dir(), out.getvalue())
        self.assertTrue((b / "sub").is_dir(), out.getvalue())
        self.assertEqual((step.removed, step.kept["unknown"], step.stopped, step.ok), (0, 2, True, False), out.getvalue())
        self.assertEqual(self.staged(), [])

    def test_a_walked_piece_reaching_a_directory_named_over_path_max_is_held_by_its_inode(self) -> None:
        # The reader of a05083af: a piece walked part by part (a0dedd30) that reaches an existing
        # directory deeper than PATH_MAX made readlink(/proc/self/fd/N) fail with ENAMETOOLONG, and the
        # read was incomplete: OUT=<that directory>, or relative pieces walked from a working directory
        # there. What the walk reaches is held by its device and inode now, and only the name skipped.
        active, free = self.root / "sessions" / "active", self.root / "sessions" / "free"
        (free / "work").mkdir(parents=True)
        part = "d" * 200
        fd = os.open(self.root / "sessions", os.O_DIRECTORY)
        try:
            for name in ["active", *[part] * 25]:
                os.mkdir(name, dir_fd=fd)
                down = os.open(name, os.O_DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = down
            deep = os.fstat(fd)
        finally:
            os.close(fd)
        out_path = str(active) + f"/{part}" * 25
        self.assertGreater(len(out_path.encode()), 4096)  # PATH_MAX
        code = ("import os, sys, threading\nfd = os.open(sys.argv[1], os.O_DIRECTORY)\nfor _ in range(25):\n"
                "    down = os.open(sys.argv[2], os.O_DIRECTORY, dir_fd=fd)\n    os.close(fd)\n    fd = down\n"
                "os.fchdir(fd)\nprint('in', flush=True)\nthreading.Event().wait()")
        p = subprocess.Popen([sys.executable, "-c", code, str(active), part, "relative-piece"], stdout=subprocess.PIPE,
                             text=True, env={**os.environ, "OUT": out_path})
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        assert p.stdout is not None
        self.assertEqual(p.stdout.readline().strip(), "in")
        scan = self.host_scan()
        self.assertEqual(scan.problems, [])
        self.assertIn((deep.st_dev, deep.st_ino), scan.inodes)
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.host_scan()), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.folders(active, free)
        self.assertTrue(active.is_dir(), out.getvalue())
        self.assertFalse(free.exists(), out.getvalue())
        self.assertEqual(step.removed, 1, out.getvalue())

    def test_an_environment_path_longer_than_the_kernel_takes_whole_is_still_walked(self) -> None:
        # The reader of 55585ab7: a piece of PATH_MAX bytes or more was left out entirely, so a live
        # process with OUT=<a 4,279-byte path under the candidate>, and nothing else naming it, did not
        # keep it. The kernel refuses such a text in one call, but a tool that walks a path a directory
        # at a time (mkdir -p, rm -r, find) still uses it: it is walked part by part now, and left out
        # only of a lookup of it whole.
        active, free = self.root / "sessions" / "active", self.root / "sessions" / "free"
        for d in (active, free):
            (d / "work").mkdir(parents=True)
        out_path = str(active / "work") + "".join(f"/{'p' * 200}" for _ in range(21))
        self.assertGreater(len(out_path.encode()), 4096)  # PATH_MAX
        self.live_process([WAITS], self.root, {"OUT": out_path})
        self.assertEqual(self.host_scan().problems, [])
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.host_scan()), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.folders(active, free)
        self.assertTrue((active / "work").is_dir(), out.getvalue())
        self.assertFalse(free.exists(), out.getvalue())
        self.assertEqual((step.removed, step.kept["held"], step.ok), (1, 1, True), out.getvalue())

    def test_a_path_value_longer_than_the_kernel_takes_still_holds_each_of_its_entries(self) -> None:
        # The first dry run on sami-devbox (e9cfa31b): a PATH whose first entry is a deep scratch
        # directory, many times over, is longer than PATH_MAX as a whole. The whole value, a piece of
        # its own since a name may hold a colon, failed its lookup with ENAMETOOLONG, and every read of
        # /proc was incomplete (10,776 such lines), so the run removed nothing. A piece the kernel
        # refuses by its length alone names nothing now, and each entry is still held.
        deep = self.root.joinpath("session-tmp", "3970395-VlhFat6e", "9134r12.RE2PB9", "tmp", "m-fork.DPvQSv",
                                  "tmp.9oTPsXT8O1", "forking-python")
        deep.mkdir(parents=True)
        active, free = self.root / "sessions" / "active", self.root / "sessions" / "free"
        for d in (active, free):
            (d / "work").mkdir(parents=True)
        value = ":".join([str(deep)] * 40 + [str(active / "work"), "/usr/bin", "/bin"])
        self.assertGreater(len(value.encode()), 4096)  # PATH_MAX
        self.live_process([WAITS], self.root, {"PATH": value})
        self.assertEqual([p for p in self.host_scan().problems if str(deep) in p], [])
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.host_scan()), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.folders(active, free)
        self.assertTrue((active / "work").is_dir(), out.getvalue())
        self.assertFalse(free.exists(), out.getvalue())
        self.assertEqual((step.removed, step.kept["held"], step.ok), (1, 1, True), out.getvalue())

    def test_a_handle_from_before_the_move_keeps_the_candidate_and_none_lets_it_go(self) -> None:
        # Sol's check of 8de8a5f4: a candidate renamed in its own parent could still be entered by its
        # hidden name, found by listing the parent, and a process that started in it during the walk
        # was removed. Staged, it can be reached only through a handle held from before the move,
        # which the read after the move sees: `held` (a process in it since before) is moved back,
        # and `free` (no handle) goes.
        held, free = self.root / "held", self.root / "free"
        for d in (held, free):
            (d / "sub").mkdir(parents=True)
        p = subprocess.Popen(["sleep", "infinity"], cwd=held / "sub")
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        for _ in range(100):
            if os.readlink(f"/proc/{p.pid}/cwd") == str(held / "sub"):
                break
            time.sleep(0.05)
        with mock.patch.object(self.m, "live_read", side_effect=self.reads_host_before_rm):
            step = self.folders(held, free)
        self.assertEqual(os.readlink(f"/proc/{p.pid}/cwd"), str(held / "sub"))
        self.assertFalse(free.exists())
        self.assertEqual((step.removed, step.kept["held"]), (1, 1))
        self.assertEqual(self.staged(), [])
        self.assertEqual(os.stat(self.staging).st_mode & 0o777, 0o700)

    def test_a_staged_candidate_is_not_found_by_listing_its_parent(self) -> None:
        # Sol's fixture at 8de8a5f4: after the read that judged it, during a fast walk, a process of
        # the same user listed the candidate's parent, found it under its hidden name, and started in
        # it; the rm then removed that process's working directory. Staged, the candidate is no longer
        # in its parent, and the process finds nothing to start in.
        parent = self.root / "parent"
        candidate = parent / "candidate"
        (candidate / "sub").mkdir(parents=True)
        elsewhere = self.root / "elsewhere"
        _ = elsewhere.write_text("x", encoding="utf-8")
        st = os.stat(elsewhere)
        started: list[subprocess.Popen[bytes]] = []
        real_go = self.m.TreeWalk.go

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.guard if not quiet else self.host_scan()
            scan.inodes[(st.st_dev, st.st_ino)] = "an object elsewhere on the filesystem, so the walk runs"
            return scan

        def listing_walk(walk: Any, held: Any, until: float) -> Any:
            if not candidate.exists() and not started:  # moved: start in whatever the parent lists
                for e in parent.iterdir():
                    if (e / "sub").is_dir():
                        p = subprocess.Popen(["sleep", "infinity"], cwd=e / "sub")
                        self.addCleanup(p.wait, CHILD_SECONDS)
                        self.addCleanup(p.kill)
                        started.append(p)
                        for _ in range(100):
                            if os.path.exists(f"/proc/{p.pid}/cwd") and os.readlink(f"/proc/{p.pid}/cwd").endswith("/sub"):
                                break
                            time.sleep(0.05)
            return real_go(walk, held, until)

        with mock.patch.object(self.m, "live_read", side_effect=read), \
                mock.patch.object(self.m.TreeWalk, "go", autospec=True, side_effect=listing_walk):
            _ = self.folders(candidate)
        deleted = [os.readlink(f"/proc/{p.pid}/cwd") for p in started if os.readlink(f"/proc/{p.pid}/cwd").endswith("(deleted)")]
        self.assertEqual(deleted, [], "a process's working directory was removed")
        self.assertEqual(started, [])
        self.assertFalse(candidate.exists())

    @unittest.skipUnless(SUDO, NEEDS_SUDO)
    def test_a_staged_tree_cannot_be_entered_by_path(self) -> None:
        # Sol's check of 8de8a5f4. Another user, who may enter the candidate where it was, gets EACCES
        # at its staged path while the read that judges it runs: the staging directory is the run's
        # user's (root's on a box), mode 0700.
        os.chmod(self.root, 0o755)
        candidate = self.root / "candidate"
        (candidate / "sub").mkdir(parents=True, mode=0o755)
        os.chmod(candidate, 0o755)

        def enter(path: Path) -> subprocess.CompletedProcess[str]:
            # bash, not sh: dash's cd says "can't cd to" with no errno.
            return subprocess.run(["sudo", "-n", "-u", "nobody", "bash", "-c", 'cd "$1"', "bash", str(path)],
                                  capture_output=True, text=True, check=False)

        if enter(candidate / "sub").returncode != 0:
            self.skipTest("nobody cannot reach the test's directory where it was")
        tried: list[subprocess.CompletedProcess[str]] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if quiet:
                tried.extend(enter(e / "sub") for e in self.staged())
            return self.guard

        with mock.patch.object(self.m, "live_read", side_effect=read):
            step = self.folders(candidate)
        self.assertEqual(len(tried), 1)
        self.assertNotEqual(tried[0].returncode, 0)
        self.assertIn("ermission denied", tried[0].stderr)
        self.assertFalse(candidate.exists())
        self.assertEqual(step.removed, 1)

    def test_a_candidate_with_no_trusted_staging_directory_is_kept(self) -> None:
        # The staging directory must be the run's user's, mode 0700, not a symlink, and on the
        # candidate's filesystem; else the candidate is kept and the step fails.
        shm = Path("/dev/shm")
        cases = {"open to others": 0o755, "a symlink": "link"}
        if shm.is_dir() and os.access(shm, os.W_OK) and os.stat(shm).st_dev != os.stat(self.root).st_dev:
            cases["on another filesystem"] = "shm"
        for case, how in cases.items():
            with self.subTest(case=case):
                candidate = self.root / "candidate"
                (candidate / "sub").mkdir(parents=True, exist_ok=True)
                staging = self.root / f"staging-{len(case)}"
                if how == "link":
                    real = self.root / "real-staging"
                    real.mkdir(mode=0o700, exist_ok=True)
                    staging.symlink_to(real)
                elif how == "shm":
                    other = tempfile.TemporaryDirectory(dir=shm)
                    self.addCleanup(other.cleanup)
                    staging = Path(other.name) / "staging"
                else:
                    staging.mkdir()
                    os.chmod(staging, int(how))
                out = io.StringIO()
                with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": str(staging)}), contextlib.redirect_stdout(out):
                    step = self.folders(candidate)
                self.assertTrue((candidate / "sub").exists(), out.getvalue())
                self.assertEqual((step.removed, step.kept["unknown"], step.ok), (0, 1, False))
                self.assertIn("cannot be staged", out.getvalue())

    def test_the_staging_directory_is_at_the_mount_point_of_the_candidate(self) -> None:
        # A rename does not cross a mount, so each candidate is staged at the mount point of the mount
        # it is on, as the kernel walks its path.
        findmnt = shutil.which("findmnt")
        if findmnt is None:
            self.skipTest("no findmnt")
        point, fsroot = subprocess.run([findmnt, "-n", "-o", "TARGET,FSROOT", "--target", str(self.root)], capture_output=True,
                                       text=True, check=True).stdout.split()
        if fsroot != "/":
            self.skipTest(f"the test's directory is on a bind of {fsroot} of its filesystem")
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": ""}):
            self.assertEqual(self.m.staging_dir(str(self.root)), (os.path.join(point, ".agent-clean-staging"), str(self.root)))

    def test_a_restore_never_renames_over_what_is_there(self) -> None:
        # Sol's check of 8de8a5f4: a live empty directory made at the old name between the check and
        # the rename back was replaced. The rename back never replaces anything: then the quarantine
        # stays, under its name, and is reported.
        name = self.root / "back"
        q = self.quarantined(name)
        q.mkdir()
        name.mkdir()  # made meanwhile, a live process's working directory
        p = subprocess.Popen(["sleep", "infinity"], cwd=name)
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        for _ in range(100):
            if os.readlink(f"/proc/{p.pid}/cwd") == str(name):
                break
            time.sleep(0.05)
        out = io.StringIO()
        # Whatever checked the old name before the rename saw nothing: the directory came right after.
        with mock.patch("os.path.lexists", return_value=False), contextlib.redirect_stdout(out):
            self.assertFalse(self.m.restore(str(q), str(name)))
        self.assertEqual(os.readlink(f"/proc/{p.pid}/cwd"), str(name))
        self.assertTrue(q.exists())
        self.assertIn(f"FAILED to rename {q} back to {name}", out.getvalue())

    def test_a_batch_of_candidates_is_judged_by_one_read(self) -> None:
        # Main's batching: all of a step's candidates are quarantined first (renames are cheap), then
        # one read of /proc, begun after the last rename, judges them all.
        candidates = [self.root / f"c{n}" for n in range(5)]
        for c in candidates:
            (c / "x").mkdir(parents=True)
        quiet: list[list[str]] = []

        def read(step: Any, quiet_read: bool = False, dry_as_user: bool = False) -> Any:
            if quiet_read:  # every candidate is staged when the read begins
                quiet.append([e.name for e in self.staged()])
            return self.guard

        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: read(step, quiet)):
            step = self.folders(*candidates)
        self.assertEqual(len(quiet), 1, quiet)
        self.assertEqual(len(quiet[0]), 5, quiet)
        self.assertEqual(step.removed, 5)
        self.assertFalse(any(c.exists() for c in candidates))

    def test_a_held_file_moved_in_after_the_walk_keeps_the_candidate(self) -> None:
        # Sol's check of 89025bc8: a file a process held was moved into the candidate after the walk,
        # and the candidate went. Now it is staged (moved out of its parent) and decided by a read
        # begun after that: the moved file, open in its holder, is seen there, and it is renamed back.
        candidate, outside = self.root / "candidate", self.root / "arrives"
        candidate.mkdir()
        _ = outside.write_text("x", encoding="utf-8")
        _ = self.held_open(outside)
        real_go = self.m.TreeWalk.go

        failed: list[BaseException] = []

        def move_after_walk(walk: Any, held: Any, until: float) -> Any:
            why = real_go(walk, held, until)
            if outside.exists():
                try:
                    os.rename(outside, candidate / "arrived")  # by its absolute path, after the walk said nothing
                except OSError as e:
                    failed.append(e)
            return why

        other = self.root / "other"  # a second candidate, so a walk runs while the first sits quarantined
        other.mkdir()
        st = os.stat(outside)

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.reads_host_before_rm(step, quiet)
            scan.inodes[(st.st_dev, st.st_ino)] = "the held file, so the walk runs"
            return scan

        with mock.patch.object(self.m, "live_read", side_effect=read), \
                mock.patch.object(self.m.TreeWalk, "go", autospec=True, side_effect=move_after_walk):
            step = self.folders(candidate, other)
        if failed:  # the move by the old path failed: the file is still where it was, held
            self.assertIsInstance(failed[0], FileNotFoundError)
            self.assertTrue(outside.exists())
        else:  # it arrived: the candidate is kept, the file in it
            self.assertTrue((candidate / "arrived").exists())
        self.assertEqual(self.staged(), [])

    def test_a_move_into_a_quarantined_candidate_by_its_old_path_fails(self) -> None:
        # Once quarantined, the candidate's old path is gone: a move into it by that path fails, and
        # the candidate, held by nothing, goes.
        candidate, late = self.root / "candidate", self.root / "late"
        candidate.mkdir()
        _ = late.write_text("x", encoding="utf-8")
        moved: list[BaseException] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if quiet:
                try:
                    os.rename(late, candidate / "late")
                except OSError as e:
                    moved.append(e)
            return self.guard

        with mock.patch.object(self.m, "live_read", side_effect=read):
            step = self.folders(candidate)
        self.assertTrue(moved and isinstance(moved[0], FileNotFoundError), moved)
        self.assertTrue(late.exists())
        self.assertFalse(candidate.exists())
        self.assertEqual(step.removed, 1)

    def test_a_quarantined_candidate_a_process_holds_is_renamed_back(self) -> None:
        # The read after the quarantine finds a process holding the candidate (its working directory,
        # which the kernel names by its staged path now): it is moved back, whole.
        candidate = self.root / "candidate"
        (candidate / "sub").mkdir(parents=True)
        started: list[subprocess.Popen[bytes]] = []
        real_stage = self.m.stage

        def stage(source: str, root: str, staging: str, name: str) -> None:
            real_stage(source, root, staging, name)
            if not started:
                started.append(subprocess.Popen(["sleep", "infinity"], cwd=Path(name) / "sub"))  # a handle inside
                self.addCleanup(started[-1].wait, CHILD_SECONDS)
                self.addCleanup(started[-1].kill)
                for _ in range(100):
                    if os.path.exists(f"/proc/{started[0].pid}/cwd") and os.readlink(f"/proc/{started[0].pid}/cwd").endswith("/sub"):
                        break
                    time.sleep(0.05)

        with mock.patch.object(self.m, "live_read", side_effect=self.reads_host_before_rm), \
                mock.patch.object(self.m, "stage", side_effect=stage):
            step = self.folders(candidate)
        for p in started:
            p.kill()
            _ = p.wait(CHILD_SECONDS)
        self.assertTrue(started)
        self.assertTrue((candidate / "sub").exists())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))
        self.assertEqual(self.staged(), [])

    def test_a_walk_that_outlasts_the_guard_age_is_followed_by_another_read(self) -> None:
        # Sol's check of 89025bc8: a walk of 1.1 s under a guard age of 1 s, during which a process
        # took up candidate/sub, ended in an rm against the read before the walk. Now a walk that
        # outlasts the guard age is followed by another read before the rm.
        candidate = self.root / "candidate"
        (candidate / "sub").mkdir(parents=True)
        other = self.root / "elsewhere"
        _ = other.write_text("x", encoding="utf-8")
        st = os.stat(other)
        started: list[subprocess.Popen[bytes]] = []
        real_go = self.m.TreeWalk.go

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.guard if not quiet else self.host_scan()
            scan.inodes[(st.st_dev, st.st_ino)] = "an object elsewhere on the filesystem, so the walk runs"
            return scan

        def slow_walk(walk: Any, held: Any, until: float) -> Any:
            if not started:
                started.append(subprocess.Popen(["sleep", "infinity"], cwd=Path(walk.q) / "sub"))
                self.addCleanup(started[-1].wait, CHILD_SECONDS)
                self.addCleanup(started[-1].kill)
                time.sleep(1.1)
            return real_go(walk, held, until)

        with mock.patch.object(self.m, "live_read", side_effect=read), \
                mock.patch.object(self.m.TreeWalk, "go", autospec=True, side_effect=slow_walk), \
                mock.patch.object(self.m, "RECHECK_SECONDS", 1), mock.patch.object(self.m, "RECHECK_SET", True):
            step = self.folders(candidate)
        for p in started:
            p.kill()
            _ = p.wait(CHILD_SECONDS)
        self.assertTrue(started)
        self.assertTrue((candidate / "sub").exists())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def quarantined(self, path: Path, suffix: str = "abc") -> Path:
        """The staged name a run of this process would give PATH, with SUFFIX for its random part."""
        self.staging.mkdir(mode=0o700, exist_ok=True)
        encoded = base64.urlsafe_b64encode(str(path).encode()).decode().rstrip("=")
        return self.staging / f"{os.getpid()}.{suffix}.{encoded}"

    def test_a_removing_run_renames_back_what_an_earlier_one_left_quarantined(self) -> None:
        # Sol's check of 8de8a5f4: the quarantined names were noted in a file under /run, lost on a
        # reboot, and a restore that failed dropped its note, so the next run said all was well while
        # the directory stayed hidden. Now each quarantine name carries the directory's own name: the
        # next removing run finds it under the steps' roots, renames it back never over anything, and
        # reports one whose name is taken, which stays for the run after.
        left, taken = self.root / "left", self.root / "taken"
        q_left, q_taken = self.quarantined(left), self.quarantined(taken)
        for d in (q_left, q_taken, taken):
            d.mkdir()
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(self.root)}), contextlib.redirect_stdout(out):
            self.assertFalse(self.m.restore_leftovers())
        self.assertTrue(left.exists())
        self.assertFalse(q_left.exists())
        self.assertTrue(q_taken.exists(), "a quarantine whose name is taken was dropped")
        self.assertIn(f"FAILED to rename {q_taken} back to {taken}", out.getvalue())
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(self.root)}), contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(self.m.restore_leftovers(), "the next run forgot it")

    # On sami-devbox on 2026-12-19 a run walked one staged session-tmp folder, with about 217,000
    # directories at its top level, for 3.5 h and said nothing; systemd stopped it at its TimeoutStartSec
    # of 5 h, in the next walk of that folder, and 14 folders stayed staged after it. These tests go
    # through settings, main, run_steps and os.scandir, which the script had before, so on a script
    # without the fix they fail on what it does, not on a name it lacks.

    def session_folders(self, *names: str) -> tuple[Path, list[Path]]:
        """A session root holding folders NAMES, each with a file in a directory; the root and the folders."""
        root = self.root / "session-tmp"
        made = []
        for name in names:
            (root / name / "sub").mkdir(parents=True)
            _ = (root / name / "sub" / "f").write_text("x", encoding="utf-8")
            made.append(root / name)
        return root, made

    def origin(self, path: Any) -> str:
        """The path PATH had before its folder was staged: a path under the staging directory taken back
        through its staged name (quarantined_from); any other as it is."""
        p = Path(os.fsdecode(path))
        if self.staging not in p.parents:
            return str(p)
        rel = p.relative_to(self.staging).parts
        return os.path.join(self.m.quarantined_from(str(self.staging / rel[0])) or rel[0], *rel[1:])

    @contextlib.contextmanager
    def listings(self, slow: Path | None = None, delay: float = 0.0, fail: Path | None = None,
                 entry_delay: float = 0.0, slow_fds: bool = False) -> Iterator[Counter[str]]:
        """os.scandir counted, each listing by the path its directory had before any staging; a listing
        under SLOW, or of an fd with SLOW_FDS, takes DELAY seconds longer to begin and ENTRY_DELAY longer
        for each entry, and one of FAIL's staged copy raises Terminated, as a SIGTERM does (take_sigterm)."""
        counts: Counter[str] = Counter()
        real = os.scandir

        class Slow:
            def __init__(self, it: Any) -> None:
                self.it = it

            def __iter__(self) -> Any:
                return self

            def __next__(self) -> Any:
                time.sleep(entry_delay)
                return next(self.it)

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *_: Any) -> None:
                self.it.close()

            def close(self) -> None:
                self.it.close()

        def scandir(path: Any = ".") -> Any:
            where = self.origin(path) if not isinstance(path, int) else ""
            counts[where] += 1
            if not isinstance(path, int) and fail is not None and where == str(fail) and Path(os.fsdecode(path)) != fail:
                raise self.m.Terminated("SIGTERM from a test")
            if (slow is not None and (where == str(slow) or where.startswith(f"{slow}/"))) or (slow_fds and isinstance(path, int)):
                time.sleep(delay)
                return Slow(real(path)) if entry_delay else real(path)
            return real(path)

        with mock.patch("os.scandir", side_effect=scandir):
            yield counts

    def run_main(self, args: list[str], *patches: Any, **settings: Any) -> tuple[int, str]:
        """main(ARGS) in this process, as root, with this test's read of /proc, under PATCHES and with
        SETTINGS as the script's module settings (made where the script has none); its exit code and
        what it said."""
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in (mock.patch.object(self.m, "ROOT", True), contextlib.redirect_stdout(out), *patches,
                          *(mock.patch.object(self.m, name, value, create=True) for name, value in settings.items())):
                _ = stack.enter_context(patch)
            code = self.m.main(args)
        return code, out.getvalue()

    def test_a_spent_time_budget_ends_the_run_cleanly_and_leaves_the_rest(self) -> None:
        # Past its time budget (AGENT_CLEAN_BUDGET_SECONDS) a run looks at no further folder and runs no
        # later step, says what it left for the next run, and exits 0.
        root, (a, b, c) = self.session_folders("a", "b", "c")
        log = self.root / "log.jsonl"
        real_remove = self.m.remove

        def remove(path: str, *args: Any, **kwargs: Any) -> Any:
            done = real_remove(path, *args, **kwargs)
            time.sleep(3)  # the 2 s budget runs out once a is removed
            return done

        code, said = self.run_main(["session-tmp", "stale-tmp", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root), "AGENT_CLEAN_LOG": str(log)}),
                                   mock.patch.object(self.m, "remove", side_effect=remove),
                                   QUARANTINE_BATCH=1, BUDGET_SECONDS=2)
        self.assertEqual(code, 0, said)
        self.assertFalse(a.exists(), said)
        self.assertTrue((b / "sub" / "f").exists() and (c / "sub" / "f").exists(), said)
        self.assertEqual(self.staged(), [])
        self.assertIn("session-tmp: time budget reached; 2 folders left for the next run", said)
        self.assertIn("time budget reached: stale-tmp not run; left for the next run", said)
        line = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual((line["ok"], line.get("budget_reached"), [s["step"] for s in line["steps"]]), (True, True, ["session-tmp"]))

    def test_the_time_budget_stops_a_walk_where_it_is_and_moves_its_batch_back(self) -> None:
        # x's walk runs into the budget part way: x is kept, and x and y, which nothing has decided, go
        # back to where they were; y is never walked.
        root, (a, x, y) = self.session_folders("a", "x", "y")
        for n in range(50):
            (x / f"d{n}").mkdir()
        log = self.root / "log.jsonl"
        with self.listings(slow=x, delay=0.1) as counts:
            code, said = self.run_main(["session-tmp", "--apply"],
                                       mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root), "AGENT_CLEAN_LOG": str(log)}),
                                       BUDGET_SECONDS=2)
        self.assertEqual(code, 0, said)
        self.assertFalse(a.exists(), said)
        self.assertTrue((x / "sub" / "f").exists() and (x / "d49").is_dir() and (y / "sub" / "f").exists(), said)
        self.assertEqual(self.staged(), [])
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual((step["removed"], step["kept"], step["ok"]), (1, {"budget": 2}, True), said)
        self.assertLess(sum(n for where, n in counts.items() if where == str(x) or where.startswith(f"{x}/")), 52, counts)
        self.assertFalse(any(where == str(y) or where.startswith(f"{y}/") for where in counts), counts)

    def test_a_walk_past_walk_seconds_waits_for_the_rest_and_goes_on_where_it_stopped(self) -> None:
        # One slow folder no longer holds up its batch: past AGENT_CLEAN_WALK_SECONDS its walk stops, it
        # stays staged, the others are decided, and at the step's end its walk goes on from where it
        # stopped. Each directory of each folder is listed once in the run.
        root, (a, x, y) = self.session_folders("a", "x", "y")
        for n in range(30):
            (x / f"d{n}").mkdir()
        directories = [str(x), str(x / "sub"), *(str(x / f"d{n}") for n in range(30))]
        out = io.StringIO()
        with self.listings(slow=x, delay=0.1) as counts, mock.patch.object(self.m, "WALK_SECONDS", 1, create=True), \
                contextlib.redirect_stdout(out):
            step = self.folders(a, x, y)
        said = out.getvalue()
        self.assertEqual((step.removed, step.ok), (3, True), said)
        self.assertFalse(any(d.exists() for d in (a, x, y)), said)
        self.assertEqual(self.staged(), [])
        removed = [line.split()[-1] for line in said.splitlines() if line.startswith("agent-clean: removed ")]
        self.assertEqual(removed, [str(a), str(y), str(x)], said)
        listed = {d: counts[d] for d in directories}
        self.assertTrue(all(listed.values()), listed)
        self.assertLessEqual(sum(listed.values()), len(directories) + 1, listed)  # the one it stopped in, once more
        self.assertEqual((counts[str(a)], counts[str(a / "sub")]), (1, 1))

    def test_a_walk_that_waits_keeps_what_its_batch_reads_held(self) -> None:
        # Sol's check of a2f3fb6a: x's walk passed WALK_SECONDS and waited; the batch's reads were
        # dropped when the batch was decided, and x went on a later read that no longer showed the
        # process holding x/sub/f by its inode. What every read since x was staged held still counts.
        root, (x,) = self.session_folders("x")
        st = os.stat(x / "sub" / "f")

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.m.Scan()
            if not quiet:  # only the step's first read sees the holder; each read after it is another scan
                scan.inodes[(st.st_dev, st.st_ino)] = "a process holds x/sub/f by its inode"
            scan.finish()
            return scan

        out = io.StringIO()
        with mock.patch.object(self.m, "live_read", side_effect=read), self.listings(slow=x, delay=1.5), \
                mock.patch.object(self.m, "WALK_SECONDS", 1, create=True), contextlib.redirect_stdout(out):
            step = self.folders(x)
        said = out.getvalue()
        self.assertTrue((x / "sub" / "f").exists(), said)
        self.assertEqual((step.removed, step.kept["held"]), (0, 1), said)
        self.assertEqual(self.staged(), [])

    def test_an_interrupted_batch_moves_every_folder_it_had_not_decided_back(self) -> None:
        # The SIGTERM came in the walk of x, after flush() had taken the batch off the step, so the
        # run's last flush found nothing and the rest stayed staged. Each folder not yet decided now
        # goes back before the run ends.
        root, (a, x, y) = self.session_folders("a", "x", "y")  # the step takes them in name order
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}), self.listings(fail=x), \
                contextlib.redirect_stdout(out):
            code = self.m.run_steps(["session-tmp"], True, [], True, time.time(), {})
        said = out.getvalue()
        self.assertEqual(code, 1, said)
        self.assertFalse(a.exists(), said)
        for d in (x, y):
            self.assertTrue((d / "sub" / "f").exists(), said)
        self.assertEqual(self.staged(), [])
        self.assertIn("session-tmp: stopped by Terminated: SIGTERM from a test", said)

    def test_a_folder_whose_rm_began_is_finished_by_the_next_run_and_never_moved_back(self) -> None:
        # A SIGTERM during x's rm: x is part removed. Right before its rm a staged folder takes a name
        # that says its rm began, and the run moves back only what it has not decided (y). The next run
        # removes x, with no walk and no read of /proc, and moves an undecided leftover back.
        root, (a, x, y) = self.session_folders("a", "x", "y")  # the step takes them in name order
        real_remove = self.m.remove

        def remove(path: str, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("name") == str(x):
                (Path(path) / "sub" / "f").unlink()  # the rm got this far
                raise self.m.Terminated("SIGTERM from a test")
            return real_remove(path, *args, **kwargs)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}), \
                mock.patch.object(self.m, "remove", side_effect=remove), contextlib.redirect_stdout(out):
            code = self.m.run_steps(["session-tmp"], True, [], True, time.time(), {})
        said = out.getvalue()
        self.assertEqual(code, 1, said)
        self.assertFalse(a.exists() or x.exists(), said)
        self.assertTrue((y / "sub" / "f").exists(), said)
        left = self.staged()
        self.assertEqual([(".removing-" in q.name, self.m.quarantined_from(str(q))) for q in left], [(True, str(x))])
        undecided = root / "undecided"
        (self.quarantined(undecided) / "sub").mkdir(parents=True)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}), \
                mock.patch.object(self.m, "live_read", side_effect=AssertionError("read /proc")), \
                self.listings() as counts, contextlib.redirect_stdout(out):
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertEqual(self.staged(), [])
        self.assertFalse(x.exists(), "a tree whose rm began was moved back")
        self.assertTrue((undecided / "sub").is_dir())
        self.assertIn(f"removed {x} (its rm began in an earlier run)", out.getvalue())
        self.assertIn(f"restored {undecided}, left staged by an earlier run", out.getvalue())
        self.assertFalse(any(where == str(x) or where.startswith(f"{x}/") for where in counts), counts)

    def test_a_silent_stretch_says_what_the_run_is_doing(self) -> None:
        # While the run says nothing for AGENT_CLEAN_PROGRESS_SECONDS, a line says what it is doing and
        # how far it has got, so a stall shows while it lasts.
        root, (x,) = self.session_folders("x")
        for n in range(3):
            (x / f"d{n}").mkdir()
        with self.listings(slow=x, delay=0.8):
            code, said = self.run_main(["session-tmp", "--apply"], mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}),
                                       PROGRESS_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertRegex(said, rf"agent-clean: still session-tmp: walking {re.escape(str(x))}, staged, for the inodes processes "
                               r"hold: \d+ s, \d+ entries")

    def test_no_in_process_step_reaches_a_root_the_test_did_not_name(self) -> None:
        # These tests read /proc through a scan of their own making, and once left the root settings
        # unset: a run of them against an older script went on into stale-tmp, whose default roots
        # took in this machine's /tmp. Every root setting the script has is set, empty, here.
        self.assertEqual(set(ROOT_SETTINGS), set(self.m.ROOT_SETTINGS))
        self.assertEqual({name: os.environ.get(name) for name in self.m.ROOT_SETTINGS}, dict.fromkeys(self.m.ROOT_SETTINGS, ""))

    def test_stale_tmp_stops_at_a_spent_time_budget(self) -> None:
        base = self.root / "stale"
        base.mkdir()
        f = base / "f"
        _ = f.write_text("x", encoding="utf-8")

        def slow_read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            time.sleep(1.5)  # the 1 s budget runs out during the step's read
            return self.guard

        code, said = self.run_main(["stale-tmp", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(base),
                                                                "AGENT_CLEAN_TEMP_BEFORE": str(time.time() + 3600)}),
                                   mock.patch.object(self.m, "live_read", side_effect=slow_read), BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertTrue(f.exists(), said)
        self.assertIn("; time budget reached; the rest is left for the next run", said)

    def test_a_read_past_its_end_starts_no_namespace_fallback(self) -> None:
        # Sol's check of a2f3fb6a: each network-namespace fallback had a 60 s limit of its own and the
        # read none, so 61 of them could run past the unit's hour. A read has one end now: past it, no
        # fallback starts and the read is not complete, so its step removes nothing.
        scan = self.m.Scan()
        scan.ends = time.monotonic() - 1  # its end has passed
        r, w = os.pipe()
        os.close(w)
        scan.netns_handles["net:[4026539999]"] = r  # release_netns closes it
        with mock.patch.object(self.m, "ROOT", True), \
                mock.patch.object(self.m, "netns_table", side_effect=AssertionError("a fallback started")) as fallback:
            try:
                self.m.namespace_tables(scan, {"net:[4026539999]": [(str(self.root / "gone" / "task" / "1"), "0")]})
            finally:
                scan.release_netns()
        self.assertEqual(fallback.call_count, 0)
        self.assertTrue(any("ran past" in problem for problem in scan.problems), scan.problems)

    def test_a_read_cut_at_its_end_in_a_namespace_pass_has_that_problem_only(self) -> None:
        # Sol's check of 30fbefe6: a pass over every thread that ran into the read's end left its own
        # sentence beside SCAN_LATE, so a read cut only by the budget looked like one with another
        # problem, and failed its step.
        scan = self.m.Scan()
        scan.ends = time.monotonic() + 0.3
        r, w = os.pipe()
        os.close(w)
        scan.netns_handles["net:[4026539999]"] = r  # release_netns closes it

        def threads_in(namespaces: Any, ends: float = 0.0) -> Any:
            time.sleep(0.5)  # the read's end passes during the pass
            return {}, "the read of /proc ran past its end"

        with mock.patch.object(self.m, "ROOT", True), mock.patch.object(self.m, "threads_in", side_effect=threads_in):
            try:
                self.m.namespace_tables(scan, {"net:[4026539999]": [(str(self.root / "gone" / "task" / "1"), "0")]})
            finally:
                scan.release_netns()
        self.assertEqual(len(scan.problems), 1, scan.problems)
        self.assertIn("ran past", scan.problems[0])

    def test_a_map_read_stops_at_the_read_end(self) -> None:
        # Sol's check of 30fbefe6: the read's end was checked in a process's fd table but not in its maps.
        scan = self.m.Scan()
        scan.ends = time.monotonic() - 1  # its end has passed
        added: list[Any] = []
        me = f"/proc/{os.getpid()}"
        self.m.read_maps(scan, lambda *args, **kwargs: added.append(args), me, me, False)
        self.assertEqual(added, [])

    def test_a_socket_table_read_stops_at_the_read_end(self) -> None:
        # Sol's check of 17279b7e: each row of a unix socket table had its path resolved past the read's
        # end, the host's table and each namespace's.
        scan = self.m.Scan()
        scan.ends = time.monotonic() - 1  # its end has passed
        table = b"Num       RefCount Protocol Flags    Type St Inode Path\n" + b"".join(
            b"0000000000000000: 00000002 00000000 00010000 0001 01 %d /run/held/agent%d.sock\n" % (4242 + n, n) for n in range(3))
        with mock.patch.object(scan, "add") as add:
            self.m.add_unix_table(scan, table)
        self.assertEqual(add.call_count, 0)

    def test_a_walk_stopped_at_the_budget_does_not_read_its_listing_on(self) -> None:
        # Sol's check of 30fbefe6: a walk that stopped read the rest of the listing under way into memory
        # before it returned, with no look at the clock, so a slow listing ran on past the budget.
        root, (x,) = self.session_folders("x")
        for n in range(80):
            _ = (x / f"f{n}").write_text("x", encoding="utf-8")
        began = time.monotonic()
        with self.listings(slow=x, entry_delay=0.05):
            code, said = self.run_main(["session-tmp", "--apply"], mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}),
                                       BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertTrue((x / "f79").exists(), said)
        self.assertLess(time.monotonic() - began, 2.5, said)  # its 80 entries take 4 s to list

    def test_the_budget_is_checked_before_each_listing_of_empty_directories(self) -> None:
        # Sol's check of a2f3fb6a: the walk looked at the clock only between entries, so a folder of
        # empty directories, each slow to list, was walked to its end past the budget. The clock is read
        # before each listing begins too.
        root, (x,) = self.session_folders("x")
        for n in range(12):
            (x / f"e{n}").mkdir()
        began = time.monotonic()
        with self.listings(slow=x, delay=0.5) as counts:
            code, said = self.run_main(["session-tmp", "--apply"], mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}),
                                       BUDGET_SECONDS=2)
        self.assertEqual(code, 0, said)
        self.assertTrue(all((x / f"e{n}").is_dir() for n in range(12)), said)
        self.assertLess(sum(n for where, n in counts.items() if where == str(x) or where.startswith(f"{x}/")), 14, counts)
        self.assertLess(time.monotonic() - began, 5, said)

    def test_a_spent_budget_starts_no_rm_of_a_leftover_and_still_moves_back_the_rest(self) -> None:
        # Sol's check of a2f3fb6a: the next run finished each leftover whose rm began with no look at
        # the budget, a chmod and an rm each. Past the budget none starts; an undecided leftover still
        # goes back.
        root = self.root / "session-tmp"
        root.mkdir()
        begun, undecided = root / "begun", root / "undecided"
        (self.quarantined(begun, "removing-abc") / "sub").mkdir(parents=True)
        (self.quarantined(undecided) / "sub").mkdir(parents=True)
        real_stagings, real_run = self.m.stagings, self.m.run
        commands: list[str] = []

        def stagings() -> Any:
            time.sleep(1.5)  # the 1 s budget runs out before the leftovers are looked at
            return real_stagings()

        def run(args: list[str], *rest: Any, **kwargs: Any) -> Any:
            commands.append(args[0])
            return real_run(args, *rest, **kwargs)

        code, said = self.run_main(["session-tmp", "--apply"], mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}),
                                   mock.patch.object(self.m, "stagings", side_effect=stagings),
                                   mock.patch.object(self.m, "run", side_effect=run), BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertEqual([c for c in commands if c in ("chmod", "rm")], [], said)
        self.assertTrue((undecided / "sub").is_dir(), said)
        self.assertEqual([self.m.quarantined_from(str(q)) for q in self.staged()], [str(begun)], said)

    def test_a_stop_while_a_folder_goes_back_moves_it_back_still(self) -> None:
        # Sol's check of a2f3fb6a: a folder was taken off the list before its move back, so a SIGTERM
        # right then left it staged and on no list. It stays on the list until it is back, and the stop
        # moves it back.
        root, (x,) = self.session_folders("x")
        st = os.stat(x / "sub" / "f")
        self.guard.inodes[(st.st_dev, st.st_ino)] = "a test's object"  # x is kept once walked, and goes back
        real_restore = self.m.restore
        calls: list[str] = []

        def restore(q: str, name: str) -> Any:
            calls.append(name)
            if len(calls) == 1:
                raise self.m.Terminated("SIGTERM from a test")  # the stop comes as it goes back
            return real_restore(q, name)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}), \
                mock.patch.object(self.m, "restore", side_effect=restore), contextlib.redirect_stdout(out):
            code = self.m.run_steps(["session-tmp"], True, [], True, time.time(), {})
        said = out.getvalue()
        self.assertEqual(code, 1, said)
        self.assertTrue((x / "sub" / "f").exists(), said)
        self.assertEqual(self.staged(), [])

    def test_a_read_a_rejected_candidate_brought_counts_for_the_staged_ones(self) -> None:
        # Sol's check of eabccd45: take() read /proc again for y, found y held, and returned before that
        # read's holds by inode joined its batch's; x, staged before, went on a later read that no
        # longer showed the process holding x/sub/f.
        root, (x, y) = self.session_folders("x", "y")
        st = os.stat(x / "sub" / "f")
        reads: list[Any] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.m.Scan()
            if len(reads) == 1:  # the read take() makes for y: x/sub/f by its inode, and y by its name
                scan.inodes[(st.st_dev, st.st_ino)] = "a process holds x/sub/f by its inode"
                scan.held.add(str(y))
            scan.finish()
            reads.append(scan)
            return scan

        out = io.StringIO()
        with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "RECHECK_SECONDS", 3), \
                mock.patch.object(self.m, "RECHECK_SET", True), contextlib.redirect_stdout(out):
            step = self.m.Step("session-tmp", True)
            self.assertTrue(step.first_read())
            self.assertTrue(step.take(str(x), str(root)))
            step.scan.taken = time.monotonic() - 10  # older than the guard age: y's take reads again
            self.assertFalse(step.take(str(y), str(root)))
            step.flush()
        said = out.getvalue()
        self.assertEqual(len(reads), 3, said)  # the first read, y's, and the batch's
        self.assertTrue((x / "sub" / "f").exists() and (y / "sub" / "f").exists(), said)
        self.assertEqual((step.removed, step.kept["held"]), (0, 2), said)
        self.assertEqual(self.staged(), [])

    def test_a_walk_that_waits_holds_no_handle_in_its_folder(self) -> None:
        # Sol's check of eabccd45: a walk that stopped kept its listing open, and the next read of this
        # machine's processes found this process holding the staged folder through it, so a slow folder
        # was always moved back. A stopped walk keeps the rest of its listing in memory, no fd.
        root, (x,) = self.session_folders("x")
        out = io.StringIO()
        with mock.patch.object(self.m, "live_read", side_effect=self.reads_host_before_rm), self.listings(slow=x, delay=1.5), \
                mock.patch.object(self.m, "WALK_SECONDS", 1, create=True), contextlib.redirect_stdout(out):
            step = self.folders(x)
        said = out.getvalue()
        self.assertFalse(x.exists(), said)
        self.assertEqual(step.removed, 1, said)
        self.assertEqual(self.staged(), [])

    def stuck_reader(self) -> tuple[list[str], Path]:
        """A stand-in for the child that reads /proc (READER): it notes its pid, starts a child of its own
        (a namespace's reader, say), opens five fds, and hangs. The command, and where it notes the pids."""
        marks = self.root / "marks"
        marks.mkdir(exist_ok=True)
        script = self.root / "reader.py"
        _ = script.write_text("import os, subprocess, sys, time\n"
                              f"open({str(marks / 'reader')!r}, 'w').write(str(os.getpid()))\n"
                              "kid = subprocess.Popen(['sleep', '60'])\n"
                              f"open({str(marks / 'kid')!r}, 'w').write(str(kid.pid))\n"
                              "held = [os.open('/', os.O_RDONLY) for _ in range(5)]\n"
                              "time.sleep(60)\n", encoding="utf-8")
        return [sys.executable, str(script)], marks

    @staticmethod
    def alive(pid: int) -> bool:
        """Whether process PID runs (a zombie does not)."""
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                return f.read().rsplit(b")", 1)[1].split()[0] != b"Z"
        except OSError:
            return False

    def test_a_read_that_overruns_is_killed_with_what_it_started_and_leaves_nothing_here(self) -> None:
        # Sol's check of 451f7ee8: an alarm cut the read wherever it was in this process, leaking the fds
        # it held and leaving a namespace reader it was starting. The read runs in a child, in a process
        # group of its own, killed whole at its end: nothing of it is left here, nor running.
        reader, marks = self.stuck_reader()

        def holding_args(pid_dir: str) -> Any:  # read here, a read holding an fd when its end comes
            _ = os.open("/", os.O_RDONLY)
            time.sleep(3)
            return []

        fds = len(os.listdir("/proc/self/fd"))
        began = time.monotonic()
        with mock.patch.object(self.m, "READER", reader, create=True), mock.patch.object(self.m, "GUARD_SECONDS", 1), \
                mock.patch.object(self.m, "walked_args", side_effect=holding_args), contextlib.redirect_stdout(io.StringIO()):
            scan = self.m.scan_processes()
        self.assertLess(time.monotonic() - began, 3)
        self.assertTrue(any("ran past" in problem for problem in scan.problems), scan.problems)
        self.assertEqual(len(os.listdir("/proc/self/fd")), fds, "the read left fds in this process")
        self.assertTrue((marks / "reader").exists() and (marks / "kid").exists(), "the read did not run in a child")
        for name in ("reader", "kid"):
            self.assertFalse(self.alive(int((marks / name).read_text(encoding="utf-8"))), f"its {name} still runs")

    def test_a_read_that_overruns_removes_nothing(self) -> None:
        # The step's read is killed at its end: not complete, so the step removes nothing and fails.
        root, (x,) = self.session_folders("x")
        reader, _ = self.stuck_reader()
        self.m = load_agent_clean()  # its own live_read, not this class's stand-in
        code, said = self.run_main(["session-tmp", "--apply"], mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}),
                                   mock.patch.object(self.m, "disks"), mock.patch.object(self.m, "box_uid", return_value=os.getuid() or 1000),
                                   READER=reader, GUARD_SECONDS=1, MIN_PROCESSES=0, MIN_FDS=0)
        self.assertEqual(code, 1, said)
        self.assertIn("session-tmp: the read of /proc is not complete (the read ran past", said)
        self.assertTrue((x / "sub" / "f").exists(), said)
        self.assertEqual(self.staged(), [])

    def test_no_read_starts_once_the_budget_is_spent(self) -> None:
        reader, marks = self.stuck_reader()
        reads: list[Any] = []
        with mock.patch.object(self.m, "READER", reader, create=True), \
                mock.patch.object(self.m, "scan_host", side_effect=lambda scan: reads.append(scan)), \
                contextlib.redirect_stdout(io.StringIO()):
            self.m.BUDGET.ends = time.monotonic() - 1  # spent
            scan = self.m.scan_processes()
        self.assertEqual(reads, [])
        self.assertFalse((marks / "reader").exists(), "a read started")
        self.assertTrue(any("ran past" in problem for problem in scan.problems), scan.problems)

    def test_a_stop_while_the_reader_starts_still_kills_it(self) -> None:
        # Sol's check of 212fcbe0: a SIGTERM (Terminated) that came while the reader was being started
        # left the parent before it knew the child, which then ran on. It is held back until the child
        # is known, and then kills it.
        reader, marks = self.stuck_reader()
        real_popen = subprocess.Popen
        main = threading.main_thread().ident
        assert main is not None

        def popen(*args: Any, **kwargs: Any) -> Any:
            child = real_popen(*args, **kwargs)
            for _ in range(100):  # the reader notes its pid and starts its own child
                if (marks / "kid").exists():
                    break
                time.sleep(0.05)
            signal.pthread_kill(main, signal.SIGUSR1)  # as take_sigterm's thread does on a SIGTERM
            return child

        put_back = self.m.take_sigterm()
        try:
            with mock.patch.object(self.m, "READER", reader, create=True), mock.patch.object(self.m, "GUARD_SECONDS", 30), \
                    mock.patch.object(self.m.subprocess, "Popen", side_effect=popen), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(self.m.Terminated):
                    _ = self.m.scan_processes()
        finally:
            put_back()
        for name in ("reader", "kid"):
            self.assertFalse(self.alive(int((marks / name).read_text(encoding="utf-8"))), f"its {name} still runs")

    def test_stale_tmp_stops_listing_at_the_budget(self) -> None:
        # Sol's check of 212fcbe0: os.fwalk read a directory's whole listing before the walk looked at
        # the budget. Each listing is read an entry at a time now, the budget checked before each.
        base = self.root / "stale"
        base.mkdir()
        for n in range(80):
            _ = (base / f"f{n}").write_text("x", encoding="utf-8")
        began = time.monotonic()
        with self.listings(entry_delay=0.05, slow_fds=True):
            code, said = self.run_main(["stale-tmp", "--apply"],
                                       mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(base),
                                                                    "AGENT_CLEAN_TEMP_BEFORE": str(time.time() + 3600)}),
                                       BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertLess(time.monotonic() - began, 2.5, said)  # its 80 entries take 4 s to list
        self.assertTrue(any(base.iterdir()), said)

    def test_a_search_for_folders_stops_at_the_budget(self) -> None:
        # Sol's check of 212fcbe0: the search for buck-out folders (find_dirs) read every listing whole
        # whatever the budget. It reads an entry at a time now, the budget checked before each.
        root = self.root / "src"
        for n in range(80):
            (root / f"repo{n}").mkdir(parents=True)
        began = time.monotonic()
        with self.listings(slow=root, entry_delay=0.05):
            code, said = self.run_main(["buck2"], mock.patch.dict(os.environ, {"AGENT_CLEAN_BUCK_ROOTS": str(root)}),
                                       BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertLess(time.monotonic() - began, 2.5, said)  # its 80 entries take 4 s to list

    def test_a_step_looks_at_no_further_folder_once_the_budget_is_spent(self) -> None:
        # Sol's check of 212fcbe0: the worktrees, buck2, bazel and go-caches steps checked each folder
        # (Step.guarded, a running build) after the budget ran out, until take() kept it. They stop at
        # the budget now, as session-tmp does, and say how many folders they left.
        root = self.root / "trees"
        for name in ("a", "b", "c"):
            (root / name).mkdir(parents=True)
            _ = (root / name / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
        looked: list[str] = []

        def guarded(step: Any, path: str, scan: Any) -> Any:
            looked.append(path)
            time.sleep(3)  # the 2 s budget runs out while a is looked at
            return ("held", "a test's process")

        code, said = self.run_main(["worktrees"], mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(root)}),
                                   mock.patch.object(self.m.Step, "guarded", autospec=True, side_effect=guarded),
                                   BUDGET_SECONDS=2)
        self.assertEqual(code, 0, said)
        self.assertEqual(looked, [str(root / "a")], said)
        self.assertIn("worktrees: time budget reached; 2 folders left for the next run", said)

    def test_root_expansion_stops_at_the_budget(self) -> None:
        # Sol's check of 24d4048a: roots() expanded a step's glob and resolved every match whatever the
        # budget. It looks at no further match once the budget is spent, and says so.
        base = self.root / "sessions"
        for n in range(30):
            (base / f"s{n:02}" / "session-tmp").mkdir(parents=True)
        real = os.path.realpath
        resolved: list[str] = []

        def realpath(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path).startswith(f"{base}/"):
                resolved.append(os.fsdecode(path))
                time.sleep(0.1)  # 30 matches take 3 s to resolve
            return real(path, *args, **kwargs)

        code, said = self.run_main(["session-tmp"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": f"{base}/*/session-tmp"}),
                                   mock.patch.object(self.m.os.path, "realpath", side_effect=realpath), BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertLess(len(resolved), 20, said)
        self.assertIn("AGENT_CLEAN_SESSION_ROOTS: time budget reached; the rest of its roots are left for the next run", said)

    def test_a_search_for_running_builds_stops_at_the_budget(self) -> None:
        # Sol's check of 24d4048a: whether a Go build runs (running) was read from every process
        # whatever the budget. It reads no further process once the budget is spent, and the cache
        # stays for the next run without failing the step.
        proc = self.root / "proc"
        for pid in range(1000, 1030):
            (proc / str(pid)).mkdir(parents=True)
            _ = (proc / str(pid) / "comm").write_text("bash\n", encoding="utf-8")
        caches = self.root / "caches"
        cache = caches / "cache1"
        cache.mkdir(parents=True)
        _ = (cache / "README").write_text(self.m.GO_README + "\n", encoding="utf-8")
        _ = (cache / "trim.txt").write_text("1\n", encoding="utf-8")
        real_open = open
        read: list[str] = []

        def slow_open(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path).startswith(f"{proc}/"):
                read.append(os.fsdecode(path))
                time.sleep(0.1)  # 30 processes take 3 s to read
            return real_open(path, *args, **kwargs)

        code, said = self.run_main(["go-caches", "--apply"], mock.patch.dict(os.environ, {"AGENT_CLEAN_GO_ROOTS": str(caches)}),
                                   mock.patch.object(self.m, "open", side_effect=slow_open, create=True),
                                   mock.patch.object(self.m, "PROC", str(proc)), BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertLess(len(read), 20, said)
        self.assertTrue(cache.exists(), said)

    def test_a_staged_folder_whose_lookup_fails_is_still_moved_back(self) -> None:
        # Sol's check of 30fcc229: put_back took a staged name it could not look up (os.path.lexists is
        # False on any error) for one already gone, so the folder stayed staged and the step reported
        # success. It is moved back all the same, and the step fails.
        root, (x,) = self.session_folders("x")
        step = self.m.Step("session-tmp", True)
        out = io.StringIO()
        failed: list[str] = []
        with contextlib.redirect_stdout(out):
            self.assertTrue(step.first_read())
            self.assertTrue(step.take(str(x), str(root)))
            q = step.pending[0].q
            real_lstat = os.lstat

            def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
                if not failed and os.fsdecode(path) == q:
                    failed.append(q)
                    raise OSError(errno.EIO, "Input/output error")
                return real_lstat(path, *args, **kwargs)

            with mock.patch("os.lstat", side_effect=lstat):
                step.put_back_all(self.m.BUDGET_KEEP)
        said = out.getvalue()
        self.assertEqual(failed, [q], said)
        self.assertTrue((x / "sub" / "f").exists(), said)
        self.assertEqual(self.staged(), [], said)
        self.assertFalse(step.ok, said)

    def test_a_glob_listing_stops_at_the_budget(self) -> None:
        # Sol's check of cc12d3d2: glob.iglob read a wildcard's whole directory before roots() looked at
        # the budget. The expansion (expand) reads each listing an entry at a time, the budget checked
        # before each.
        base = self.root / "sessions"
        for n in range(30):
            (base / f"s{n:02}" / "session-tmp").mkdir(parents=True)
        began = time.monotonic()
        with self.listings(slow=base, entry_delay=0.1):  # its 30 entries take 3 s to list
            code, said = self.run_main(["session-tmp"],
                                       mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": f"{base}/*/session-tmp"}),
                                       BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertLess(time.monotonic() - began, 2.5, said)
        self.assertIn("AGENT_CLEAN_SESSION_ROOTS: time budget reached; the rest of its roots are left for the next run", said)

    def test_the_expansion_of_a_root_matches_glob(self) -> None:
        # expand, which roots() uses in place of glob.glob, gives what glob.glob gives: no hidden name
        # for a wildcard without a leading dot, a symlink to a directory followed on the way, a file
        # only as the last part, and nothing for a part that is not there.
        base = self.root / "tree"
        for d in ("a/x", "b/x", ".h/x", "c"):
            (base / d).mkdir(parents=True)
        _ = (base / "f").write_text("x", encoding="utf-8")
        (base / "link").symlink_to(base / "a")
        for word in ("*/x", ".*/x", "*", "?/x", "[ab]/x", "*/nothing", "f/x", "link", "a/x"):
            pattern = f"{base}/{word}"
            self.assertEqual(sorted(self.m.expand(pattern) or []), sorted(glob.glob(pattern)), word)

    def test_a_liveness_check_stops_at_the_budget(self) -> None:
        # Sol's check of cc12d3d2: whether a Go process whose main thread is exiting still runs
        # (live_dir) read every thread's state whatever the budget. It reads no further thread once
        # the budget is spent, and counts the process as live, which keeps the cache.
        proc = self.root / "proc"
        exiting = "R 1 1000 1000 0 -1 4 0 0\n"  # flags 4: PF_EXITING
        (proc / "1000" / "task").mkdir(parents=True)
        _ = (proc / "1000" / "comm").write_text("go\n", encoding="utf-8")
        _ = (proc / "1000" / "stat").write_text(f"1000 (go) {exiting}", encoding="utf-8")
        for tid in range(2000, 2030):
            (proc / "1000" / "task" / str(tid)).mkdir()
            _ = (proc / "1000" / "task" / str(tid) / "stat").write_text(f"{tid} (go) {exiting}", encoding="utf-8")
        caches = self.root / "caches"
        cache = caches / "cache1"
        cache.mkdir(parents=True)
        _ = (cache / "README").write_text(self.m.GO_README + "\n", encoding="utf-8")
        _ = (cache / "trim.txt").write_text("1\n", encoding="utf-8")
        real_open = open
        read: list[str] = []

        def slow_open(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path).startswith(f"{proc}/1000/task/"):
                read.append(os.fsdecode(path))
                time.sleep(0.1)  # 30 threads take 3 s to read
            return real_open(path, *args, **kwargs)

        code, said = self.run_main(["go-caches", "--apply"], mock.patch.dict(os.environ, {"AGENT_CLEAN_GO_ROOTS": str(caches)}),
                                   mock.patch.object(self.m, "open", side_effect=slow_open, create=True),
                                   mock.patch.object(self.m, "PROC", str(proc)), BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertLess(len(read), 20, said)
        self.assertTrue(cache.exists(), said)

    def test_the_memory_pressure_wait_ends_at_the_budget(self) -> None:
        # Sol's check of 451f7ee8: a wait on memory pressure went on past the budget, up to
        # PRESSURE_WAIT, and then failed the run as paused out. It ends at the budget now: the folder
        # stays for the next run, and the run exits 0.
        root, (x,) = self.session_folders("x")
        self.pressure(70.7)
        code, said = self.run_main(["session-tmp", "--apply"], mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}),
                                   mock.patch.object(self.m, "PRESSURE_SLEEP", 1), mock.patch.object(self.m, "PRESSURE_WAIT", 6),
                                   BUDGET_SECONDS=2)
        self.assertEqual(code, 0, said)
        self.assertNotIn("paused out", said)
        self.assertIn("time budget reached", said)
        self.assertTrue((x / "sub" / "f").exists(), said)

    def test_a_table_read_stops_at_the_read_end(self) -> None:
        # Sol's check of eabccd45: a process's fd table was read on past the read's end.
        scan = self.m.Scan()
        scan.ends = time.monotonic() - 1  # its end has passed
        added: list[Any] = []
        self.m.read_fds(scan, lambda *args, **kwargs: added.append(args), f"/proc/{os.getpid()}/fd", f"/proc/{os.getpid()}/fdinfo", False)
        self.assertEqual(added, [])

    def test_a_stop_during_its_move_still_moves_a_folder_back(self) -> None:
        # Sol's check of eabccd45: the folder was listed only after its move, so a SIGTERM right after
        # the move left it staged and on no list.
        root, (x,) = self.session_folders("x")
        real_stage = self.m.stage

        def stage(*args: Any) -> None:
            real_stage(*args)
            raise self.m.Terminated("SIGTERM from a test")  # the stop comes right after the move

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}), \
                mock.patch.object(self.m, "stage", side_effect=stage), contextlib.redirect_stdout(out):
            code = self.m.run_steps(["session-tmp"], True, [], True, time.time(), {})
        self.assertEqual(code, 1, out.getvalue())
        self.assertTrue((x / "sub" / "f").exists(), out.getvalue())
        self.assertEqual(self.staged(), [])

    def test_a_read_with_another_problem_fails_its_step_at_the_budget_too(self) -> None:
        # Sol's check of eabccd45: a read that ended past the budget stopped its step without a failure
        # whatever else was wrong with it, so a process it could not read was never said.
        root, (x,) = self.session_folders("x")
        self.m = load_agent_clean()  # its own live_read, not this class's stand-in

        def processes() -> Any:
            time.sleep(1.5)  # the 1 s budget runs out during the read
            scan = self.m.Scan()
            scan.problems.append("process 4242 could not be read whole: Permission denied")
            scan.finish()
            return scan

        code, said = self.run_main(["session-tmp", "--apply"], mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}),
                                   mock.patch.object(self.m, "disks"), mock.patch.object(self.m, "box_uid", return_value=os.getuid() or 1000),
                                   mock.patch.object(self.m, "scan_processes", side_effect=processes), MIN_PROCESSES=0, MIN_FDS=0,
                                   BUDGET_SECONDS=1)
        self.assertEqual(code, 1, said)
        self.assertIn("not complete (process 4242 could not be read whole", said)
        self.assertTrue((x / "sub" / "f").exists(), said)

    def test_a_leftover_goes_back_even_when_its_root_has_gone(self) -> None:
        # Sol's fixture at 18f2df39: root/candidate was staged, then the emptied root went, and the
        # next run, finding staging directories only through the roots there now, reported all well
        # with the candidate still staged. Now every staging directory is found, and the parent is
        # made again, never through a symlink.
        root = self.root / "gone-root"
        candidate = root / "candidate"
        q = self.quarantined(candidate)
        (q / "work").mkdir(parents=True)
        (self.root / "elsewhere").mkdir()
        (self.root / "link").symlink_to(self.root / "elsewhere")
        through_link = self.quarantined(self.root / "link" / "c", "def")
        through_link.mkdir()
        out = io.StringIO()
        roots = {"AGENT_CLEAN_SESSION_ROOTS": f"{root} {self.root / 'link'}"}
        with mock.patch.dict(os.environ, roots), contextlib.redirect_stdout(out):
            self.assertFalse(self.m.restore_leftovers())  # the one through a symlink stays
        self.assertTrue((candidate / "work").is_dir(), out.getvalue())
        self.assertFalse(q.exists())
        self.assertEqual(os.stat(root).st_uid, os.stat(candidate).st_uid)
        self.assertIn(f"made {root} again", out.getvalue())
        self.assertTrue(through_link.exists())
        self.assertFalse((self.root / "elsewhere" / "c").exists())
        self.assertIn(f"{through_link} is staged for {self.root / 'link' / 'c'}, which is under no root", out.getvalue())

    def test_leftovers_are_found_at_every_filesystem_root_but_pseudo_ones(self) -> None:
        # Without AGENT_CLEAN_STAGING, the staging directories are those at the point of every mount of
        # a filesystem's root but a pseudo filesystem's. CI at d592659c: /sys/fs/bpf was asked, and its
        # lstat (EPERM) stopped every run. The reader of 684737ad: asking only the filesystems of the
        # roots configured now missed a leftover staged under an earlier root setting.
        point = self.root / "mnt"  # holds a root now
        (point / ".agent-clean-staging").mkdir(parents=True, mode=0o700)
        earlier = self.root / "earlier"  # held a root of an earlier setting only
        (earlier / ".agent-clean-staging").mkdir(parents=True, mode=0o700)
        bind = self.root / "bind"  # a bind of part of a filesystem: never a staging place
        (bind / ".agent-clean-staging").mkdir(parents=True, mode=0o700)
        table = self.root / "mountinfo"
        _ = table.write_text("2 1 0:30 / /sys/fs/bpf rw - bpf bpf rw\n7 1 0:31 / /sys rw - sysfs sysfs rw\n"
                             f"3 1 0:1 / {point} rw - ext4 /dev/a rw\n4 1 0:2 / {earlier} rw - ext4 /dev/b rw\n"
                             f"6 3 0:1 /sub {bind} rw - ext4 /dev/a rw\n", encoding="utf-8")
        mounts = self.m.mountinfo(str(table))
        real_lstat = os.lstat

        def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path).startswith(("/sys/fs/bpf", "/sys/")):
                raise PermissionError(errno.EPERM, "Operation not permitted", os.fsdecode(path))
            return real_lstat(path, *args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": "", "AGENT_CLEAN_SESSION_ROOTS": str(point / "session")}), \
                mock.patch.object(self.m, "mountinfo", return_value=mounts), mock.patch("os.lstat", side_effect=lstat):
            self.assertEqual(self.m.stagings(), (sorted([str(point / ".agent-clean-staging"), str(earlier / ".agent-clean-staging")]), []))

    def test_no_user_can_make_the_staging_search_fail(self) -> None:
        # The reader of eaefca75 (fx5): a box user's own .agent-clean-staging on a tmpfs failed every
        # recovery, and a FUSE mount refusing root (EACCES), or a dead one (ENOTCONN), made the search
        # raise. A staging directory not the run's user's with mode 0700, which no run staged into, is
        # passed over, and said. A FUSE or network mount whose root cannot be read is named apart (Sol's
        # check of 7e1df33f: what is staged there is not known); recovery passes it over, and says so.
        shm, fuse, dead = self.root / "shm", self.root / "fuse", self.root / "dead"
        (shm / "theirs" / "1.abc.L2V0Yy9wYXNzd2Q").mkdir(parents=True)
        (shm / ".agent-clean-staging").symlink_to(shm / "theirs")  # not a directory of the run's user (as one another made is not)
        for d in (fuse, dead):
            d.mkdir()
        table = self.root / "mountinfo"
        _ = table.write_text(f"3 1 0:40 / {shm} rw - tmpfs tmpfs rw\n4 1 0:41 / {fuse} rw - fuse.sshfs host: rw\n"
                             f"5 1 0:42 / {dead} rw - fuse fuse rw\n", encoding="utf-8")
        mounts = self.m.mountinfo(str(table))
        real_stat, real_lstat = os.stat, os.lstat

        def refused(real: Any, path: Any, *args: Any, **kwargs: Any) -> Any:
            p = os.fsdecode(path)
            if p == str(fuse) or p.startswith(str(fuse) + "/"):
                raise PermissionError(errno.EACCES, "Permission denied", p)
            if p == str(dead) or p.startswith(str(dead) + "/"):
                raise OSError(errno.ENOTCONN, "Transport endpoint is not connected", p)
            return real(path, *args, **kwargs)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": ""}), mock.patch.object(self.m, "mountinfo", return_value=mounts), \
                mock.patch("os.stat", side_effect=lambda p, *a, **k: refused(real_stat, p, *a, **k)), \
                mock.patch("os.lstat", side_effect=lambda p, *a, **k: refused(real_lstat, p, *a, **k)), contextlib.redirect_stdout(out):
            found, unreadable = self.m.stagings()
            self.assertTrue(self.m.restore_leftovers())
        self.assertEqual(found, [])
        self.assertEqual(len(unreadable), 2, unreadable)
        said = out.getvalue()
        self.assertIn(f"not looking in {shm / '.agent-clean-staging'}", said)
        self.assertIn(f"on {fuse} (fuse.sshfs), which cannot be read", said)
        self.assertIn(f"on {dead} (fuse), which cannot be read", said)
        self.assertTrue((shm / "theirs" / "1.abc.L2V0Yy9wYXNzd2Q").is_dir())

    def test_an_unreadable_network_mount_keeps_no_removed_trees_record(self) -> None:
        # Sol's check of 7e1df33f made the prune stop while an NFS mount that could not be read might
        # hold a staged worktree. A record now goes by name, so what another mount holds staged keeps
        # no removed tree's record (INFRA-9309).
        main, trees = self.worktrees("a")
        real_stagings = self.m.stagings

        def stagings() -> Any:
            found, _ = real_stagings()
            return found, [f"{self.root / 'nfs'} (nfs4), which cannot be read: [Errno 5] Input/output error"]

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "stagings", side_effect=stagings), contextlib.redirect_stdout(out):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertFalse((trees / "a").exists())
        self.assertTrue(step.ok, out.getvalue())
        self.assertEqual(self.records(main), [], out.getvalue())

    def test_a_stopped_walk_holds_every_alias_and_its_entry(self) -> None:
        # Sol's check of 7e1df33f: a confirmed translation held only the first alias and recorded no
        # entry, so a candidate under the second alias (a bind of the same directory) went. Every
        # confirmed alias is held now, and the parent and name always.
        first, second = self.root / "first", self.root / "second"
        first.mkdir()
        (second / "active").mkdir(parents=True)
        real_stat = os.stat

        def stat(path: Any, *args: Any, **kwargs: Any) -> Any:  # second: a bind of first
            return real_stat(first if os.fsdecode(path) == str(second) else path, *args, **kwargs)

        cwd = os.open(first, os.O_PATH | os.O_DIRECTORY)
        root = os.open("/", os.O_PATH | os.O_DIRECTORY)
        try:
            with mock.patch("os.stat", side_effect=stat):
                scan = self.m.Scan()
                scan.hold_walked(cwd, root, "active", "/proc/4242", lambda thread, name: [str(first), str(second)])
                scan.finish()
                step = self.m.Step("session-tmp", True)
                why = step.guarded(str(second / "active"), scan)
        finally:
            os.close(cwd)
            os.close(root)
        self.assertEqual(why[0] if why else None, "held")

    def test_a_parent_that_cannot_be_read_keeps_a_named_entry(self) -> None:
        # Sol's check of 7e1df33f: with the entry recorded, an EIO on its parent during the guard read
        # as "not named": the candidate went with no problem. It keeps the candidate now, and fails
        # the step.
        parent = self.root / "parent"
        (parent / "active").mkdir(parents=True)
        st = os.stat(parent)
        scan = self.m.Scan()
        scan.entries[(st.st_dev, st.st_ino, "active")] = "a process names it"
        scan.finish()
        real_stat = os.stat

        def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path) == str(parent):
                raise OSError(errno.EIO, "Input/output error", os.fsdecode(path))
            return real_stat(path, *args, **kwargs)

        step = self.m.Step("session-tmp", True)
        with mock.patch("os.stat", side_effect=stat):
            why = step.guarded(str(parent / "active"), scan)
        self.assertEqual(why[0] if why else None, "unknown")
        self.assertFalse(step.ok)

    def test_a_root_glob_that_matches_a_dangling_symlink_never_stops_recovery(self) -> None:
        # The reader of 684737ad: a glob of a root setting matching a dangling symlink made the search
        # for leftovers raise, so every run failed. The search does not read the settings now.
        (self.root / "g").mkdir()
        (self.root / "g" / "dangling").symlink_to(self.root / "missing")
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": "", "AGENT_CLEAN_WORKTREE_ROOTS": str(self.root / "g" / "*")}), \
                mock.patch.object(self.m, "mountinfo", return_value=[]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.m.stagings(), ([], []))
            self.assertTrue(self.m.restore_leftovers())

    def test_a_root_swapped_for_a_symlink_before_the_move_leads_nowhere(self) -> None:
        # The staging move used the candidate's path: a box user who swapped the root for a symlink
        # between the check that the candidate is under it (outside) and the move made root stage,
        # then remove, the same-named directory the symlink led to. Now the move is relative to the
        # parent as opened without following a symlink, and only while it is still under the root.
        root = self.root / "session"
        candidate = root / "victim"
        candidate.mkdir(parents=True)
        precious = self.root / "precious"
        _ = (precious / "victim").mkdir(parents=True)
        _ = (precious / "victim" / "data").write_text("not the root's", encoding="utf-8")
        real_outside = self.m.outside
        swapped: list[bool] = []

        def outside(path: str, under: str) -> Any:
            why = real_outside(path, under)
            if path == str(candidate) and not swapped:  # checked: now the root becomes a symlink
                os.rename(root, self.root / "session-real")
                root.symlink_to(precious)
                swapped.append(True)
            return why

        out = io.StringIO()
        with mock.patch.object(self.m, "outside", side_effect=outside), contextlib.redirect_stdout(out):
            step = self.folders(candidate)
        self.assertTrue(swapped)
        self.assertEqual((precious / "victim" / "data").read_text(encoding="utf-8"), "not the root's")
        self.assertTrue((self.root / "session-real" / "victim").is_dir())
        self.assertEqual(self.staged(), [])
        self.assertEqual((step.removed, step.kept["unknown"], step.ok), (0, 1, False), out.getvalue())

    def test_a_parent_made_again_is_private(self) -> None:
        # Sol's check of 146e2c43: a parent made again for a move back was 0755, whatever it had been,
        # exposing what came back. It is 0700 now, and said, so a person can widen it.
        candidate = self.root / "private" / "candidate"
        q = self.quarantined(candidate)
        q.mkdir()
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(self.root / "private")}), contextlib.redirect_stdout(out):
            self.assertTrue(self.m.restore_leftovers())
        self.assertTrue(candidate.is_dir())
        self.assertEqual(os.stat(self.root / "private").st_mode & 0o777, 0o700)
        self.assertIn(f"made {self.root / 'private'} again, with mode 0700", out.getvalue())

    def test_a_move_back_never_follows_a_parent_swapped_for_a_symlink(self) -> None:
        # Sol's check of 146e2c43: the parents were checked by lstat, then used by path, so a parent
        # swapped for a symlink after its check led the move back into another directory. Now each
        # part is opened without following a symlink and the move is made relative to the last.
        candidate = self.root / "p1" / "p2" / "candidate"
        (self.root / "p1").mkdir()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        q = self.quarantined(candidate)
        (q / "payload").mkdir(parents=True)
        real_mkdir = os.mkdir
        swapped: list[bool] = []

        def mkdir(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.path.basename(str(path)) == "p2" and not swapped:  # p1 checked: now swap it
                os.rename(self.root / "p1", self.root / "p1-real")
                (self.root / "p1").symlink_to(elsewhere)
                swapped.append(True)
            return real_mkdir(path, *args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(self.root / "p1")}), \
                mock.patch("os.mkdir", side_effect=mkdir), contextlib.redirect_stdout(io.StringIO()):
            _ = self.m.restore_leftovers()
        self.assertTrue(swapped)
        self.assertEqual(list(elsewhere.iterdir()), [], "the move back followed the symlink")
        self.assertTrue((self.root / "p1-real" / "p2" / "candidate" / "payload").is_dir())

    def test_a_worktree_whose_rm_failed_keeps_its_record(self) -> None:
        # Sol's check of 146e2c43: a worktree whose rm failed stayed staged, and removing a sibling
        # pruned the repository, which forgot it, so the next run moved back a broken tree. Only the
        # removed sibling's record goes now (INFRA-9309). A tree whose rm began is no longer whole, so
        # the next run finishes its removal, never moves it back, and its record stays: no walk of it
        # says which records it held.
        main, trees = self.worktrees("a", "b")
        real_remove = self.m.remove

        def remove(path: str, *args: Any, **kwargs: Any) -> Any:
            return False if kwargs.get("name") == str(trees / "b") else real_remove(path, *args, **kwargs)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "remove", side_effect=remove), contextlib.redirect_stdout(out):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
            left = self.staged()
            self.assertEqual([self.m.removal_began(str(q)) for q in left], [True], left)
            self.assertTrue(self.m.restore_leftovers())
        self.assertFalse((trees / "a").exists())
        self.assertFalse((trees / "b").exists(), "a tree whose rm began was moved back")
        self.assertEqual(self.staged(), [])
        self.assertFalse(step.ok)
        self.assertEqual(self.records(main), ["b"], out.getvalue())
        self.assertIn(f"removed {trees / 'b'} (its rm began in an earlier run)", out.getvalue())

    def test_a_worktree_whose_path_cannot_be_looked_up_keeps_its_record(self) -> None:
        # A review of 93823900: forget_records took a worktree path it could not look up
        # (os.path.lexists is False on any error) for one gone. The folder removed was a copy of a live
        # worktree, its .git naming that worktree's record, so an EACCES on the live one's lstat let
        # `git worktree remove --force --force` delete it with its uncommitted work. The record stays
        # now, the worktree with it, and the step fails.
        repo = self.pushed_clone(self.root / "repo")
        live = self.root / "live-wt"
        _ = self.git("worktree", "add", "-q", str(live), cwd=repo)
        _ = (live / "work.txt").write_text("uncommitted\n", encoding="utf-8")
        root = self.root / "session-tmp"
        root.mkdir()
        copy = root / "copy"
        _ = subprocess.run(["cp", "-a", str(live), str(copy)], check=True)
        real_lstat = os.lstat

        def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path).rstrip("/") == str(live):
                raise OSError(errno.EACCES, "Permission denied")
            return real_lstat(path, *args, **kwargs)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            step = self.m.Step("session-tmp", True)
            self.assertTrue(step.first_read())
            self.assertTrue(step.take(str(copy), str(root)))
            with mock.patch("os.lstat", side_effect=lstat):
                step.flush()
        said = out.getvalue()
        self.assertFalse(copy.exists(), said)
        self.assertTrue((live / "work.txt").exists(), said)
        self.assertFalse(step.ok, said)
        self.assertIn(f"FAILED: keep the git record of {live}: whether it is there cannot be told", said)

    def worktree_rm_fails(self, trees: Path, drop_git: bool, *patches: Any) -> tuple[Any, str]:
        """Run the worktree step on a and b of TREES with b's rm failing (after removing b's .git, with
        DROP_GIT), under PATCHES; the step and what it said."""
        real_remove = self.m.remove

        def remove(path: str, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("name") == str(trees / "b"):
                if drop_git:
                    (Path(path) / ".git").unlink()  # the rm got as far as b's .git
                return False
            return real_remove(path, *args, **kwargs)

        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in (mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}),
                          mock.patch.object(self.m, "remove", side_effect=remove), contextlib.redirect_stdout(out), *patches):
                _ = stack.enter_context(patch)
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        return step, out.getvalue()

    def test_a_worktree_another_step_left_staged_keeps_its_record(self) -> None:
        # Sol's check of 2c11219f: a linked worktree b under session-tmp whose removal failed stayed
        # staged as "no worktree", so the worktrees step's prune forgot it. Only a removed tree's
        # record goes now, whatever step staged it (INFRA-9309).
        main, trees = self.worktrees("a")
        session = self.root / "session"
        session.mkdir()
        b = session / "b"
        _ = self.git("worktree", "add", "-q", "--detach", str(b), cwd=main)
        real_remove = self.m.remove

        def remove(path: str, *args: Any, **kwargs: Any) -> Any:
            return False if kwargs.get("name") == str(b) else real_remove(path, *args, **kwargs)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "remove", side_effect=remove), contextlib.redirect_stdout(out):
            _ = self.folders(b)
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertFalse((trees / "a").exists())
        self.assertEqual(self.records(main), ["b"], out.getvalue())

    # Sol's check of 4b49f624: whatever the walk of a staged copy does not examine fully could hold a
    # worktree. A record goes only when the walk found it (INFRA-9309); anything else stays, and is said.

    def session_worktree_removed(self, make: Callable[[Path, Path], Path], *patches: Any) -> tuple[Path, Path, str]:
        """A repository and a session-tmp candidate MAKE(session, main) holding one of its worktrees,
        removed by session-tmp under PATCHES. The repository, the candidate, and what was said."""
        main = self.pushed_clone(self.root / "src" / "repo")
        session = self.root / "session"
        session.mkdir()
        candidate = make(session, main)
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in (contextlib.redirect_stdout(out), *patches):
                _ = stack.enter_context(patch)
            step = self.folders(candidate)
        self.assertFalse(candidate.exists(), out.getvalue())
        self.assertEqual(step.removed, 1, out.getvalue())
        return main, candidate, out.getvalue()

    def test_a_symlinked_git_file_keeps_its_record_and_is_said(self) -> None:
        # b's .git a symlink to its gitfile, which git follows: the walk recorded nothing.
        def make(session: Path, main: Path) -> Path:
            b = session / "b"
            _ = self.git("worktree", "add", "-q", "--detach", str(b), cwd=main)
            os.rename(b / ".git", b / "gitfile")
            (b / ".git").symlink_to("gitfile")
            return b

        main, b, said = self.session_worktree_removed(make)
        self.assertIn(f"{b} held what could not be read whole", said)
        self.assertEqual(self.records(main), ["b"], said)

    def test_a_worktree_inside_a_git_directory_is_found(self) -> None:
        # A linked worktree inside a .git directory of the candidate: the walk skipped .git directories.
        def make(session: Path, main: Path) -> Path:
            x = session / "x"
            (x / ".git").mkdir(parents=True)
            _ = self.git("worktree", "add", "-q", "--detach", str(x / ".git" / "inner"), cwd=main)
            return x

        main, x, said = self.session_worktree_removed(make)
        self.assertEqual(self.records(main), [], said)

    def test_a_subtree_on_another_filesystem_keeps_its_record_and_is_said(self) -> None:
        # A filesystem mounted in the candidate (stood in for: the staged copy's own device reads
        # differently from its children's) is not walked: it may hold any worktree.
        def make(session: Path, main: Path) -> Path:
            x = session / "x"
            x.mkdir()
            _ = self.git("worktree", "add", "-q", "--detach", str(x / "w"), cwd=main)
            return x

        real_lstat = os.lstat

        def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            st = real_lstat(path, *args, **kwargs)
            if Path(os.fsdecode(path)).parent == self.staging:  # the staged copy: another device than its children
                fields = list(st)
                fields[2] = st.st_dev + 1
                return os.stat_result(fields)
            return st

        main, x, said = self.session_worktree_removed(make, mock.patch("os.lstat", side_effect=lstat))
        self.assertIn(f"{x} held what could not be read whole", said)
        self.assertEqual(self.records(main), ["w"], said)

    def test_a_repository_path_that_is_not_utf8_never_strands_a_candidate(self) -> None:
        # A repository at a path with byte 0xff, its worktree under session-tmp: reading the gitfile
        # raised before the candidate was registered, so it stayed staged with nothing to decide it.
        main = self.pushed_clone(self.root / os.fsdecode(b"repo\xff"))
        session = self.root / "session"
        session.mkdir()
        b = session / "b"
        _ = self.git("worktree", "add", "-q", "--detach", str(b), cwd=main)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            step = self.folders(b)
        self.assertEqual(self.staged(), [], out.getvalue())
        self.assertFalse(b.exists())
        self.assertEqual(step.removed, 1)
        self.assertEqual(self.records(main), [], out.getvalue())

    def test_a_worktree_swapped_in_before_its_move_is_judged_by_its_staged_copy(self) -> None:
        # Sol's check of 2c11219f: the repository was recorded from the candidate before its move.
        # a-swap, a worktree of A, was replaced by a worktree of B before the move; its rm failed,
        # another worktree of B went, and B's prune forgot the one staged as a-swap. Only b2's record
        # goes now (INFRA-9309).
        main_a = self.pushed_clone(self.root / "src" / "A")
        main_b = self.pushed_clone(self.root / "src" / "B")
        trees, aside = self.root / "trees", self.root / "aside"
        aside.mkdir()
        _ = self.git("worktree", "add", "-q", "--detach", str(trees / "a-swap"), cwd=main_a)
        _ = self.git("worktree", "add", "-q", "--detach", str(trees / "b2"), cwd=main_b)
        _ = self.git("worktree", "add", "-q", "--detach", str(aside / "b-in"), cwd=main_b)
        real_outside, real_remove = self.m.outside, self.m.remove
        swapped: list[bool] = []

        def outside(path: str, under: str) -> Any:
            why = real_outside(path, under)
            if path == str(trees / "a-swap") and not swapped:  # checked: now B's worktree is in its place
                os.rename(trees / "a-swap", aside / "a-orig")
                os.rename(aside / "b-in", trees / "a-swap")
                swapped.append(True)
            return why

        def remove(path: str, *args: Any, **kwargs: Any) -> Any:
            return False if kwargs.get("name") == str(trees / "a-swap") else real_remove(path, *args, **kwargs)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "outside", side_effect=outside), mock.patch.object(self.m, "remove", side_effect=remove), \
                contextlib.redirect_stdout(out):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertTrue(swapped)
        self.assertFalse((trees / "b2").exists())
        self.assertEqual(self.records(main_b), ["b-in"], out.getvalue())

    def test_the_record_removed_is_the_one_the_staged_copy_names(self) -> None:
        # Sol's check of 525c6431: the prune was chosen from what the worktree root held before the
        # move; A's candidate replaced by a worktree of B, the removal pruned A only, and B kept its
        # registration of the removed worktree. The record goes by what the staged copy names.
        main_a = self.pushed_clone(self.root / "src" / "A")
        main_b = self.pushed_clone(self.root / "src" / "B")
        trees, aside = self.root / "trees", self.root / "aside"
        aside.mkdir()
        _ = self.git("worktree", "add", "-q", "--detach", str(trees / "tree"), cwd=main_a)
        _ = self.git("worktree", "add", "-q", "--detach", str(aside / "b-in"), cwd=main_b)
        real_outside = self.m.outside
        swapped: list[bool] = []

        def outside(path: str, under: str) -> Any:
            why = real_outside(path, under)
            if path == str(trees / "tree") and not swapped:  # after the check: B's worktree in its place
                os.rename(trees / "tree", aside / "a-orig")
                os.rename(aside / "b-in", trees / "tree")
                swapped.append(True)
            return why

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "outside", side_effect=outside), contextlib.redirect_stdout(io.StringIO()):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertTrue(swapped)
        self.assertEqual(step.removed, 1)
        self.assertEqual(self.records(main_b), [], "B kept the removed worktree registered")
        self.assertEqual(self.records(main_a), ["tree"], "A's record of the tree moved aside was touched")

    def test_a_staged_worktree_without_its_git_file_keeps_its_record(self) -> None:
        # Review of 76c5d6b5: the prune guard read the staged worktree's .git again, so once b's failed
        # rm had removed it, b counted as of no repository and the prune forgot b. Records are read
        # when a tree is staged, and only a removed tree's goes (INFRA-9309).
        main, trees = self.worktrees("a", "b")
        step, out = self.worktree_rm_fails(trees, True)
        self.assertFalse((trees / "a").exists())
        self.assertFalse(step.ok)
        self.assertEqual(self.records(main), ["b"], out)

    def test_a_staged_worktree_recorded_through_another_path_keeps_its_record(self) -> None:
        # Review of 76c5d6b5: a relative gitdir (git 2.48 --relative-paths) read from a staged name
        # that records the worktree through another path to the same repository (/home bound from
        # /mnt/nvme/home) gave another string, and the prune ran. Only a removed tree's record goes.
        main, trees = self.worktrees("a", "b")
        _ = (trees / "b" / ".git").write_text("gitdir: ../../.git/worktrees/b\n", encoding="utf-8")
        top = main.parent  # the test's "src"
        alias = self.root / "alias"
        alias.symlink_to(top)
        real_name = self.m.quarantine_name

        def name(source: str, staging: str) -> Any:
            return real_name(source.replace(str(top), str(alias), 1), staging)

        step, out = self.worktree_rm_fails(trees, False, mock.patch.object(self.m, "quarantine_name", side_effect=name))
        self.assertFalse((trees / "a").exists())
        self.assertFalse(step.ok)
        self.assertEqual(self.records(main), ["b"], out)

    def test_bazel_judges_an_output_base_by_its_staged_pid_file(self) -> None:
        # Review of 76c5d6b5: after the move, the output base's own check read the pid file at the old
        # path, which is gone, so a server that started meanwhile never kept it. It reads the staged
        # one now.
        root = self.root / "bazel"
        base = root / "out"
        (base / "server").mkdir(parents=True)
        real_stage = self.m.stage

        def stage(source: str, under: str, staging: str, name: str) -> None:
            real_stage(source, under, staging, name)
            _ = (Path(name) / "server" / "server.pid.txt").write_text(str(os.getpid()), encoding="utf-8")  # it started

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}), mock.patch.object(self.m, "stage", side_effect=stage), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.m.Step("bazel", True)
            self.m.step_bazel(step)
        self.assertTrue((base / "server" / "server.pid.txt").exists())
        self.assertEqual((step.removed, step.kept["running"]), (0, 1))

    def test_a_staging_directory_changed_after_its_check_is_not_used(self) -> None:
        # Review of 76c5d6b5: the staging directory was checked by path (staging_for), then used. Its
        # handle, as opened for the move, must still be the run's user's, mode 0700, on the
        # candidate's filesystem; else the candidate is kept and the step fails.
        candidate = self.root / "candidate"
        (candidate / "sub").mkdir(parents=True)
        opened = self.root / "opened"
        opened.mkdir()
        os.chmod(opened, 0o755)  # what the staging directory became after its check
        with mock.patch.object(self.m, "staging_for", return_value=(str(opened), str(candidate), None)), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(candidate)
        self.assertTrue((candidate / "sub").exists())
        self.assertEqual(list(opened.iterdir()), [])
        self.assertEqual((step.removed, step.kept["unknown"], step.ok), (0, 1, False))

    def test_a_leftover_recorded_through_its_filesystems_root_goes_back(self) -> None:
        # Review of 6c57232c: a staged name records the path through its filesystem's root mount
        # (/mnt/nvme/home/u/... where /home is a bind of /mnt/nvme/home), which never matched a ~
        # setting as text, and the inode check needed the parent, gone with .worktrees: the leftover
        # stayed staged and every run failed. Now a directory the roots' expansion reaches is placed
        # on the leftover's way by its device and inode, as /home is at /mnt/nvme/home on the box.
        nvme, home = self.root / "nvme", self.root / "home"
        (nvme / "home" / "u" / "src" / "repo").mkdir(parents=True)
        home.symlink_to(nvme / "home")  # the same directory, as the bind is on the box
        bind_case = nvme / "home" / "u" / "src" / "repo" / ".worktrees" / "a"
        q_bind = self.quarantined(bind_case)
        q_bind.mkdir()
        roots = {"AGENT_CLEAN_BUCK_ROOTS": str(home / "u" / "src"),
                 "AGENT_CLEAN_WORKTREE_ROOTS": f"{home / 'u' / 'src' / '*' / '.worktrees'} {home / 'u' / '.worktrees'}"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, roots), contextlib.redirect_stdout(out):
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertTrue(bind_case.is_dir())
        self.assertFalse(q_bind.exists())
        # The same through an existing root's directory on the way: a setting that names the root
        # through a symlink, so not as text, and the leftover's parent gone.
        real = self.root / "real"
        (real / "src" / "repo").mkdir(parents=True)
        (self.root / "link").symlink_to(real)
        inode_case = real / "src" / "repo" / ".worktrees" / "b"
        q_inode = self.quarantined(inode_case, "def")
        q_inode.mkdir()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BUCK_ROOTS": str(self.root / "link" / "src")}), \
                contextlib.redirect_stdout(out):
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertTrue(inode_case.is_dir())

    def recover(self, roots: dict[str, str], *patches: Any) -> str:
        """restore_leftovers() under the root settings ROOTS and PATCHES; what it said."""
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in (mock.patch.dict(os.environ, roots), contextlib.redirect_stdout(out), *patches):
                _ = stack.enter_context(patch)
            _ = self.m.restore_leftovers()
        return out.getvalue()

    # Sol's check of 2c11219f: recovery's text matching of the roots went wrong three ways. One rule
    # replaces it: a directory the roots' expansion reaches now must be on the leftover's way by device
    # and inode, and the rest must match the rest of the root as glob matches it.

    def test_recovery_takes_no_path_a_mount_hides(self) -> None:
        # A bind of disk/outside at allowed, then another filesystem stacked over allowed: the hidden
        # bind's alias does not count (allowed, here a plain directory, is the stacked one's root).
        T = self.root
        (T / "disk" / "outside").mkdir(parents=True)
        (T / "allowed").mkdir()
        hidden = T / "disk" / "outside" / "candidate"
        q = self.quarantined(hidden)
        q.mkdir()
        mounts = [self.m.Mount("1", "0", "/", "0:1", "/", None), self.m.Mount("10", "1", str(T / "disk"), "9:9", "/", None),
                  self.m.Mount("11", "1", str(T / "allowed"), "9:9", "/outside", None),
                  self.m.Mount("12", "11", str(T / "allowed"), "8:8", "/", None)]
        said = self.recover({"AGENT_CLEAN_SESSION_ROOTS": str(T / "allowed")}, mock.patch.object(self.m, "mountinfo", return_value=mounts))
        self.assertTrue(q.exists(), said)
        self.assertFalse(hidden.exists())
        self.assertIn(f"{q} is staged for {hidden}, which is under no root", said)

    def test_recovery_checks_every_part_the_expansion_has_by_identity(self) -> None:
        # Sol's check of 4b49f624: allowed is a bind of disk/outside, another mount covers
        # allowed/branch, and the setting is allowed/*/.worktrees: allowed's identity placed
        # disk/outside/branch/.worktrees/victim, though the expansion's allowed/branch is another
        # directory. Stood in for: allowed a symlink to disk/outside, and allowed/branch's stat that
        # of the covering mount's root.
        T = self.root
        (T / "disk" / "outside" / "branch").mkdir(parents=True)
        (T / "cover").mkdir()
        (T / "allowed").symlink_to(T / "disk" / "outside")
        victim = T / "disk" / "outside" / "branch" / ".worktrees" / "victim"
        q = self.quarantined(victim)
        q.mkdir()
        real_stat = os.stat

        def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path) == str(T / "allowed" / "branch"):
                return real_stat(T / "cover", *args, **kwargs)
            return real_stat(path, *args, **kwargs)

        said = self.recover({"AGENT_CLEAN_WORKTREE_ROOTS": str(T / "allowed" / "*" / ".worktrees")},
                            mock.patch("os.stat", side_effect=stat))
        self.assertTrue(q.exists(), said)
        self.assertFalse(victim.exists())
        self.assertIn(f"{q} is staged for {victim}, which is under no root", said)

    def test_recovery_takes_no_unreadable_part_for_a_missing_one(self) -> None:
        # Sol's check of b0fd90ba: in the covered-descendant case, an EIO on lstat(allowed/branch) made
        # os.path.lexists say it was missing, so the rest was matched as text and the hidden
        # directory moved. Only absence allows that now; any other error keeps the leftover, said.
        T = self.root
        (T / "disk" / "outside" / "branch").mkdir(parents=True)
        (T / "allowed").symlink_to(T / "disk" / "outside")
        victim = T / "disk" / "outside" / "branch" / ".worktrees" / "victim"
        q = self.quarantined(victim)
        q.mkdir()
        real_lstat = os.lstat

        def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fsdecode(path) == str(T / "allowed" / "branch"):
                raise OSError(errno.EIO, "Input/output error", os.fsdecode(path))
            return real_lstat(path, *args, **kwargs)

        said = self.recover({"AGENT_CLEAN_WORKTREE_ROOTS": str(T / "allowed" / "*" / ".worktrees")},
                            mock.patch("os.lstat", side_effect=lstat))
        self.assertTrue(q.exists(), said)
        self.assertFalse(victim.exists())
        self.assertIn(f"{q} is staged for {victim}, whose way cannot be read", said)

    def test_an_unreadable_path_is_never_taken_for_missing(self) -> None:
        # Sol's check of b0fd90ba: every other test of a path that decides a move or a delete gets
        # the same rule. An EIO on lstat or stat of the path:
        base = self.root / "bazel" / "out"
        (base / "server").mkdir(parents=True)
        pid_file = base / "server" / "server.pid.txt"
        gone = self.root / "gone"
        gone.mkdir()
        named = self.root / "named"
        named.mkdir()
        cases: dict[str, tuple[Path, Callable[[], Any], Callable[[Any], None]]] = {
            "an rm counts it removed": (gone, lambda: self.m.remove(str(gone), True),
                                        lambda r: self.assertFalse(r)),
            "Bazel takes no pid file for none": (pid_file, lambda: self.m.bazel_running(str(base)),
                                                 lambda r: self.assertEqual(r[0] if r else None, "unknown")),
            "outside takes it for no symlink": (self.root, lambda: self.m.outside(str(self.root / "x"), str(self.root)),
                                                lambda r: self.assertIsNotNone(r)),
            "the scan holds no named directory": (named, lambda: self.scan_named(str(named)),
                                                  lambda r: self.assertIsNotNone(r.tree_over(str(named / "f"), str(self.root)))),
        }
        for case, (path, call, check) in cases.items():
            with self.subTest(case=case):
                real_lstat, real_stat = os.lstat, os.stat

                def fail(real: Any, p: Any, *args: Any, path: Path = path, **kwargs: Any) -> Any:
                    if os.fsdecode(p) == str(path):
                        raise OSError(errno.EIO, "Input/output error", os.fsdecode(p))
                    return real(p, *args, **kwargs)

                with mock.patch("os.lstat", side_effect=lambda p, *a, **k: fail(real_lstat, p, *a, **k)), \
                        mock.patch("os.stat", side_effect=lambda p, *a, **k: fail(real_stat, p, *a, **k)), \
                        mock.patch.object(self.m, "run"), contextlib.redirect_stdout(io.StringIO()):
                    check(call())

    def scan_named(self, path: str) -> Any:
        """A scan holding PATH as a name in a process's arguments."""
        scan = self.m.Scan()
        scan.add(path, "named")
        scan.finish()
        return scan

    def test_recovery_wildcards_take_no_leading_dot(self) -> None:
        # Only projects/*/.worktrees: glob's * takes no leading dot, so projects/.private is no root.
        (self.root / "projects" / ".private").mkdir(parents=True)
        dotted = self.root / "projects" / ".private" / ".worktrees" / "victim"
        q = self.quarantined(dotted)
        q.mkdir()
        said = self.recover({"AGENT_CLEAN_WORKTREE_ROOTS": str(self.root / "projects" / "*" / ".worktrees")})
        self.assertTrue(q.exists(), said)
        self.assertFalse(dotted.exists())
        self.assertIn(f"{q} is staged for {dotted}, which is under no root", said)

    def test_recovery_places_a_leftover_under_a_root_reached_through_a_symlink(self) -> None:
        # link/src/*/.worktrees with link -> real: the leftover is named canonically, under real, and
        # its repo and .worktrees are gone; real/src, reached through link, places it.
        (self.root / "real" / "src").mkdir(parents=True)
        (self.root / "link").symlink_to(self.root / "real")
        canonical = self.root / "real" / "src" / "repo" / ".worktrees" / "a"
        q = self.quarantined(canonical)
        q.mkdir()
        said = self.recover({"AGENT_CLEAN_WORKTREE_ROOTS": str(self.root / "link" / "src" / "*" / ".worktrees")})
        self.assertTrue(canonical.is_dir(), said)
        self.assertFalse(q.exists())

    def test_a_leftover_for_a_path_under_no_root_is_left(self) -> None:
        # Review of 76c5d6b5: recovery moved back whatever path a staged name decoded to. Only a path
        # under a root of a step that stages directories goes back; any other is left, and said.
        inside = self.root / "session" / "ok"
        q_in = self.quarantined(inside)
        q_in.mkdir()
        (self.root / "session").mkdir()
        elsewhere = self.root / "etc" / "cron.d"
        q_out = self.quarantined(elsewhere, "def")
        q_out.mkdir()
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(self.root / "session")}), contextlib.redirect_stdout(out):
            self.assertFalse(self.m.restore_leftovers())
        self.assertTrue(inside.is_dir())
        self.assertFalse(elsewhere.exists())
        self.assertTrue(q_out.exists())
        self.assertIn(f"{q_out} is staged for {elsewhere}, which is under no root", out.getvalue())

    def test_a_directory_on_a_bind_is_staged_at_its_filesystems_root(self) -> None:
        # Sol's check of 146e2c43: staged under a bind of part of a filesystem, a directory was left
        # where nothing finds it once that bind goes. It is staged at the filesystem's root mount,
        # through it, and kept when that is not mounted.
        disk = self.root / "disk"
        candidate = disk / "sub" / "candidate"
        top = self.m.Mount("1", "0", "/", "0:1", "/", None)
        whole = self.m.Mount("10", "1", str(disk), "9:9", "/", None)
        part = self.m.Mount("11", "10", str(disk / "sub"), "9:9", "/sub", None)
        for case, mounts in (("the root mounted", [top, whole, part]), ("the root not mounted", [top, part._replace(parent="1")])):
            with self.subTest(case=case):
                (candidate / "x").mkdir(parents=True)
                seen: list[list[str]] = []

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    if quiet:
                        at_root = disk / ".agent-clean-staging"
                        seen.append(sorted(os.listdir(at_root)) if at_root.exists() else [])
                    return self.guard

                out = io.StringIO()
                with mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": ""}), \
                        mock.patch.object(self.m, "mountinfo", return_value=mounts), \
                        mock.patch.object(self.m, "live_read", side_effect=read), contextlib.redirect_stdout(out):
                    step = self.folders(candidate)
                self.assertFalse((disk / "sub" / ".agent-clean-staging").exists())
                if case == "the root mounted":
                    self.assertEqual(len(seen), 1)
                    self.assertEqual(len(seen[0]), 1)
                    self.assertFalse(candidate.exists())
                    self.assertEqual(step.removed, 1)
                else:
                    self.assertTrue((candidate / "x").exists())
                    self.assertEqual((step.removed, step.ok), (0, False))
                    self.assertIn("whose root is not mounted", out.getvalue())

    def test_a_path_too_long_to_stage_is_kept_and_fails_the_step(self) -> None:
        # Sol's check of 18f2df39: a candidate whose path is too long to carry in a staged name was
        # kept, rightly, but the step reported success.
        candidate = self.root / ("p" * 120) / ("c" * 120)
        (candidate / "sub").mkdir(parents=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            step = self.folders(candidate)
        self.assertTrue((candidate / "sub").exists())
        self.assertEqual((step.removed, step.kept["unknown"], step.ok), (0, 1, False))
        self.assertIn("too long to carry in a staged name", out.getvalue())

    def test_a_quarantine_never_renames_over_what_is_there(self) -> None:
        # Sol's check of 8de8a5f4: the quarantine name was fixed and os.rename replaced an empty
        # directory there, which a process had as its working directory. Now the name has a random
        # part, and the rename never replaces anything (renameat2 RENAME_NOREPLACE): a name taken is
        # passed over for another.
        candidate = self.root / "candidate"
        candidate.mkdir()
        q = self.quarantined(candidate, "fixed")
        q.mkdir()
        p = subprocess.Popen(["sleep", "infinity"], cwd=q)
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        for _ in range(100):
            if os.readlink(f"/proc/{p.pid}/cwd") == str(q):
                break
            time.sleep(0.05)
        suffixes = iter(["fixed", "other", "third"])
        with mock.patch.object(self.m.secrets, "token_hex", side_effect=lambda n=None: next(suffixes)):
            step = self.folders(candidate)
        self.assertEqual(os.readlink(f"/proc/{p.pid}/cwd"), str(q), "the live process's directory was replaced")
        self.assertFalse(candidate.exists())
        self.assertEqual(step.removed, 1)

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

    def test_a_folder_taken_up_after_the_first_read_is_kept(self) -> None:
        # A live directory (a working directory inside it) is kept: the processes are read again right
        # before each rm, so one that started after the first read is seen.
        candidate = self.root / "candidate"
        (candidate / "sub").mkdir(parents=True)
        p = subprocess.Popen(["sleep", "infinity"], cwd=candidate / "sub")
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        for _ in range(100):
            if os.readlink(f"/proc/{p.pid}/cwd") == str(candidate / "sub"):
                break
            time.sleep(0.05)
        with mock.patch.object(self.m, "live_read", side_effect=self.reads_host_before_rm), \
                mock.patch.object(self.m, "RECHECK_SECONDS", 0):
            step = self.folders(candidate)
        self.assertTrue(candidate.exists())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def test_an_rm_runs_with_one_file_system(self) -> None:
        # A dead directory goes whole, in place, with `rm -rf --one-file-system`, which never descends
        # into another filesystem mounted inside it.
        dead = self.root / "dead"
        (dead / "deep" / "er").mkdir(parents=True)
        _ = (dead / "deep" / "er" / "f").write_text("x", encoding="utf-8")
        real_run = self.m.run
        ran: list[list[str]] = []

        def recording_run(args: list[str], *rest: Any, **kwargs: Any) -> Any:
            ran.append(args)
            return real_run(args, *rest, **kwargs)

        out = io.StringIO()
        with mock.patch.object(self.m, "run", side_effect=recording_run), contextlib.redirect_stdout(out):
            step = self.folders(dead)
        # The rm runs on its staged name, in the staging directory (Step.take).
        self.assertEqual(len(ran), 1, ran)
        self.assertEqual(ran[0][:4], ["rm", "-rf", "--one-file-system", "--"])
        self.assertEqual(Path(ran[0][4]).parent, self.staging)
        self.assertEqual(self.m.quarantined_from(ran[0][4]), str(dead))
        self.assertFalse(dead.exists())
        self.assertEqual(step.removed, 1)
        self.assertIn(f"removed {dead}\n", out.getvalue())

    def test_a_pause_past_the_recheck_limit_reads_again_before_the_rm(self) -> None:
        # Sol's review of f3b13f75: the processes were read before the wait on memory pressure, so a
        # pause longer than the limit ended in an rm against an old read, and a working directory
        # taken up during the pause was lost.
        candidate = self.root / "candidate"
        (candidate / "sub").mkdir(parents=True)
        self.pressure(70.7)
        real_sleep = time.sleep
        started: list[subprocess.Popen[bytes]] = []

        def pause(seconds: float) -> None:
            if seconds != self.m.PRESSURE_SLEEP or started:
                return
            real_sleep(1.2)  # the pause outlasts the limit of 1 s
            started.append(subprocess.Popen(["sleep", "infinity"], cwd=candidate / "sub"))
            self.addCleanup(started[-1].wait, CHILD_SECONDS)
            self.addCleanup(started[-1].kill)
            for _ in range(100):
                if os.readlink(f"/proc/{started[0].pid}/cwd") == str(candidate / "sub"):
                    break
                real_sleep(0.05)
            self.pressure(1.0)

        with mock.patch.object(self.m, "live_read", side_effect=self.reads_host_before_rm), \
                mock.patch.object(self.m, "RECHECK_SECONDS", 1), mock.patch.object(self.m.time, "sleep", pause):
            step = self.folders(candidate)
        for p in started:
            p.kill()
            _ = p.wait(CHILD_SECONDS)
        self.assertTrue(started)
        self.assertTrue(candidate.exists())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def test_a_wait_under_the_recheck_limit_reads_again_before_the_rm(self) -> None:
        # Sol's check of 481a642b: a read under 60 s old was used after a wait on memory pressure, so a
        # working directory taken up during a 1 s wait was removed under its process. Any wait now
        # means a fresh read, whatever the read's age; in stale-tmp too, for a file opened meanwhile.
        for case in ("folders", "stale-tmp"):
            with self.subTest(case=case):
                self.m = load_agent_clean()  # a fresh run: its pace and its waiting so far
                quiet = mock.patch.object(self.m, "disks")
                quiet.start()
                self.addCleanup(quiet.stop)
                base = self.root / f"wait-{case}"
                candidate = base / "candidate"
                (candidate / "sub").mkdir(parents=True)
                _ = (candidate / "sub" / "f").write_text("x", encoding="utf-8")
                self.pressure(70.7)
                real_sleep = time.sleep
                started: list[subprocess.Popen[bytes]] = []
                reads: list[bool] = []

                def pause(seconds: float) -> None:
                    if seconds != self.m.PRESSURE_SLEEP or started:
                        return
                    real_sleep(1.0)  # well under the guard age
                    started.append(subprocess.Popen(["sleep", "infinity"], cwd=candidate / "sub"))
                    self.addCleanup(started[-1].wait, CHILD_SECONDS)
                    self.addCleanup(started[-1].kill)
                    for _ in range(100):
                        if os.readlink(f"/proc/{started[0].pid}/cwd") == str(candidate / "sub"):
                            break
                        real_sleep(0.05)
                    self.pressure(1.0)

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    reads.append(quiet)
                    if not reads[:-1]:  # the step's first read: the test's own, empty
                        return self.guard
                    return self.host_scan()

                with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m.time, "sleep", pause), \
                        mock.patch.object(self.m, "PRESSURE_EVERY", 1), \
                        mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(base),
                                                     "AGENT_CLEAN_TEMP_BEFORE": str(time.time() + 3600)}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    if case == "folders":
                        step = self.m.Step("session-tmp", True)
                        self.m.clean_folders(step, [(str(base), str(candidate))])
                    else:
                        step = self.m.Step("stale-tmp", True)
                        self.m.step_stale_tmp(step)
                for p in started:
                    p.kill()
                    _ = p.wait(CHILD_SECONDS)
                self.assertTrue(started)
                self.assertGreater(len(reads), 1, "no read after the wait")
                self.assertTrue((candidate / "sub" / "f").exists())
                self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def worktrees(self, *names: str) -> tuple[Path, Path]:
        main = self.pushed_clone(self.root / "src" / "repo")
        trees = main / ".worktrees"
        for name in names:
            _ = self.git("worktree", "add", "-q", "--detach", str(trees / name), cwd=main)
        return main, trees

    def host_scan(self) -> Any:
        fresh = self.m.Scan()
        self.m.scan_host(fresh)
        fresh.finish()
        return fresh

    def host_scan_now(self) -> Any:
        """host_scan, taken as begun when it is handed over: on a loaded machine a scan of this
        machine's processes takes seconds, longer than the guard ages these tests use, and would stop
        the step as too slow for the guard."""
        fresh = self.host_scan()
        fresh.taken = time.monotonic()
        return fresh

    def test_a_worktree_that_goes_live_during_a_slow_removal_is_kept(self) -> None:
        # Sol's review of f3b13f75: the worktree step never read the processes again, so a worktree
        # that became active while the first one was being removed was removed too. The reads are taken
        # as begun when handed over (host_scan_now): under load a scan here took over the 2 s guard age.
        _, trees = self.worktrees("a", "b")
        scans = [self.guard]
        real_remove = self.m.remove
        started: list[subprocess.Popen[bytes]] = []

        def remove_and_start(path: str, *args: Any, **kwargs: Any) -> Any:
            done = real_remove(path, *args, **kwargs)
            if not started:  # while a was being removed, work started in b, quarantined with it
                b = next(e for e in self.staged() if self.m.quarantined_from(str(e)) == str(trees / "b"))
                started.append(subprocess.Popen(["sleep", "infinity"], cwd=b))
                self.addCleanup(started[-1].wait, CHILD_SECONDS)
                self.addCleanup(started[-1].kill)
                for _ in range(100):
                    if os.readlink(f"/proc/{started[0].pid}/cwd") == str(b):
                        break
                    time.sleep(0.05)
                time.sleep(2.1)  # a slow rm: the batch's read is older than the guard age by b's turn
            return done

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False:
                                  scans.pop() if scans else self.host_scan_now()), \
                mock.patch.object(self.m, "remove", side_effect=remove_and_start), mock.patch.object(self.m, "RECHECK_SECONDS", 2), \
                mock.patch.object(self.m, "RECHECK_SET", True):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        for p in started:
            p.kill()
            _ = p.wait(CHILD_SECONDS)
        self.assertFalse((trees / "a").exists())
        self.assertTrue((trees / "b").exists())
        self.assertEqual((step.removed, step.kept["held"]), (1, 1))
        _ = self.git("-C", str(trees / "b"), "rev-parse", "--git-dir", cwd=self.root)  # still a worktree

    def test_a_worktree_held_after_its_move_keeps_its_record_while_its_sibling_goes(self) -> None:
        # Sol's fixture at 18f2df39: worktrees a and b of one repository; a process starts in b just
        # before its move, and the read after it holds b. But removing a ran `git worktree prune`
        # while b was still staged, so absent: the repository forgot b, which came back broken
        # (`git -C b rev-parse` exited 128). Only a removed tree's record goes now (INFRA-9309).
        main, trees = self.worktrees("a", "b")
        started: list[subprocess.Popen[bytes]] = []
        real_stage = self.m.stage

        def stage(source: str, *args: Any) -> None:
            if source == str(trees / "b") and not started:  # just before b's move, a process starts in it
                p = subprocess.Popen(["sleep", "infinity"], cwd=trees / "b")
                self.addCleanup(p.wait, CHILD_SECONDS)
                self.addCleanup(p.kill)
                started.append(p)
                for _ in range(100):
                    if os.readlink(f"/proc/{p.pid}/cwd") == str(trees / "b"):
                        break
                    time.sleep(0.05)
            real_stage(source, *args)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "live_read", side_effect=self.reads_host_before_rm), \
                mock.patch.object(self.m, "stage", side_effect=stage), contextlib.redirect_stdout(io.StringIO()):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertTrue(started)
        self.assertFalse((trees / "a").exists())
        self.assertEqual((step.removed, step.kept["held"], step.ok), (1, 1, True))
        r = subprocess.run(["git", "-C", str(trees / "b"), "rev-parse", "--git-dir"], capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        admin = main / ".git" / "worktrees"
        self.assertEqual(sorted(e.name for e in admin.iterdir()), ["b"], "a was not forgotten, or b was")

    def test_a_worktree_left_staged_keeps_its_record(self) -> None:
        # A worktree that could not be moved back stays staged for the next run: its record stays,
        # which would otherwise leave it broken, and the step fails. Its removed sibling's record goes.
        main, trees = self.worktrees("a", "b")
        real_restore = self.m.restore

        def restore(q: str, name: str) -> bool:
            return False if name == str(trees / "b") else real_restore(q, name)

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if quiet:  # the read after the move holds b
                b = next(e for e in self.staged() if self.m.quarantined_from(str(e)) == str(trees / "b"))
                scan = self.m.Scan()
                scan.add(str(b), "tree")
                scan.finish()
                return scan
            return self.guard

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "restore", side_effect=restore), \
                contextlib.redirect_stdout(out):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertFalse((trees / "a").exists())
        self.assertFalse(step.ok)
        self.assertEqual(self.records(main), ["b"], out.getvalue())

    def test_every_step_that_removes_reads_with_live_read(self) -> None:
        # Review of 0adabee5: go-caches, bazel, buck2 and worktrees read /proc with neither the root
        # check nor the floors. Each now reads with live_read; refused, it removes nothing.
        cache = self.root / "go" / "cache"
        cache.mkdir(parents=True)
        _ = (cache / "trim.txt").write_text("x", encoding="utf-8")
        _ = (cache / "README").write_text(self.m.GO_README + ".\n", encoding="utf-8")
        base = self.root / "bazel" / "base"
        (base / "server").mkdir(parents=True)
        out = self.root / "buck" / "x" / "buck-out"
        out.mkdir(parents=True)
        _, trees = self.worktrees("a")
        env = {"AGENT_CLEAN_GO_ROOTS": str(self.root / "go"), "AGENT_CLEAN_BAZEL_ROOTS": str(self.root / "bazel"),
               "AGENT_CLEAN_BUCK_ROOTS": str(self.root / "buck"), "AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}
        for name, target in (("go-caches", cache), ("bazel", base), ("buck2", out), ("worktrees", trees / "a")):
            with self.subTest(step=name):
                asked: list[tuple[str, bool]] = []

                def refused(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    asked.append((step.name, dry_as_user))
                    return None

                with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "live_read", side_effect=refused), \
                        mock.patch.object(self.m, "running", return_value=([], [])):
                    step = self.m.Step(name, True)
                    self.m.STEPS[name](step)
                self.assertEqual(asked, [(name, True)])
                self.assertTrue(target.exists())
                self.assertEqual(step.removed, 0)

    def test_a_failed_record_removal_fails_the_worktree_step(self) -> None:
        # Sol's review of f3b13f75: a failed `git worktree prune` left the worktree registered at its
        # removed path, and the step still read as fine. The same holds for the removal of the record.
        main, trees = self.worktrees("a")
        real_as_owner = self.m.as_owner

        def failing_remove(repo: str, args: list[str], timeout: int = 300) -> Any:
            if args[:2] == ["rm", "-rf"]:
                return subprocess.CompletedProcess(args, 1, "", "rm: cannot remove\n")
            return real_as_owner(repo, args, timeout)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "as_owner", side_effect=failing_remove), contextlib.redirect_stdout(out):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertFalse((trees / "a").exists())
        self.assertFalse(step.ok)
        self.assertIn(f"FAILED: removing the git record {main / '.git' / 'worktrees' / 'a'} of {trees / 'a'}", out.getvalue())
        self.assertIn("rm: cannot remove", out.getvalue())
        self.assertEqual(self.records(main), ["a"], out.getvalue())

    def test_a_worktree_that_comes_back_before_its_record_goes_keeps_its_files(self) -> None:
        # Sol's review of 19092139: `git worktree remove --force --force <path>` deletes whatever is at
        # the path when git runs. A live worktree that came back after the check that its path was
        # gone (here: moved aside while its copy was removed, and back, with a process in it, right
        # before the record's removal) was deleted with its uncommitted work. Only the record's own
        # directory goes now; the worktree keeps its files.
        repo = self.pushed_clone(self.root / "repo")
        live = self.root / "live-wt"
        aside = self.root / "aside"
        _ = self.git("worktree", "add", "-q", str(live), cwd=repo)
        _ = (live / "work.txt").write_text("uncommitted\n", encoding="utf-8")
        root = self.root / "session-tmp"
        root.mkdir()
        copy = root / "copy"
        _ = subprocess.run(["cp", "-a", str(live), str(copy)], check=True)
        live.rename(aside)
        real_as_owner = self.m.as_owner
        holders: list[subprocess.Popen[bytes]] = []

        def comes_back(repo_dir: str, args: list[str], timeout: int = 300) -> Any:
            if not holders:
                aside.rename(live)
                holders.append(subprocess.Popen(["sleep", "infinity"], cwd=live))
                self.addCleanup(holders[0].wait, CHILD_SECONDS)
                self.addCleanup(holders[0].kill)
            return real_as_owner(repo_dir, args, timeout)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            step = self.m.Step("session-tmp", True)
            self.assertTrue(step.first_read())
            self.assertTrue(step.take(str(copy), str(root)))
            with mock.patch.object(self.m, "as_owner", side_effect=comes_back):
                step.flush()
        said = out.getvalue()
        self.assertFalse(copy.exists(), said)
        self.assertEqual(len(holders), 1, said)
        self.assertTrue((live / "work.txt").exists(), said)

    # --- the git records of the worktrees a removed folder held (INFRA-9309) -----------------------
    # Every worktree an agent session adds is locked (shims/git, AGENTC-431), and `git worktree prune`
    # passes over a locked record for good: on sami-devbox on 2026-12-19 two clones held 1,122 records of
    # worktrees whose folders were gone, removed by this step and others. Each record of a worktree a
    # removed folder held goes now, by its path; no other record of any repository is touched.

    def locked_worktree(self, main: Path, path: Path) -> None:
        _ = self.git("worktree", "add", "-q", "--detach", "--lock", "--reason", AGENT_LOCK, str(path), cwd=main)

    def records(self, main: Path) -> list[str]:
        """The worktree records MAIN keeps, by the name of each one's directory under .git/worktrees."""
        admin = main / ".git" / "worktrees"
        return sorted(e.name for e in admin.iterdir()) if admin.is_dir() else []

    def fresh_guard(self) -> None:
        """A guard read of now: making worktrees on a loaded machine can outlast the guard age."""
        self.guard = self.m.Scan()
        self.guard.finish()

    def test_a_removed_folders_locked_worktree_record_goes_in_each_step_that_removes_folders(self) -> None:
        main = self.pushed_clone(self.root / "src" / "repo")
        trees, sessions, scratch = main / ".worktrees", self.root / "session-tmp", self.root / "scratch"
        cases = (("worktrees", self.m.step_worktrees, trees / "tw", trees / "tw", "tw"),
                 ("session-tmp", self.m.step_session_tmp, sessions / "s1", sessions / "s1" / "tmp.Xy3abc" / "sw", "sw"),
                 ("stale-folders", self.m.step_stale_folders, scratch / "review", scratch / "review" / "mw", "mw"))
        for _, _, _, tree, _ in cases:
            self.locked_worktree(main, tree)
        env = {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees), "AGENT_CLEAN_SESSION_ROOTS": str(sessions),
               "AGENT_CLEAN_FOLDER_ROOTS": str(scratch), "AGENT_CLEAN_FOLDER_DAYS": "0"}
        for name, run, folder, tree, record in cases:
            with self.subTest(step=name):
                self.assertIn(record, self.records(main), "the premise: git records the worktree")
                out = io.StringIO()
                self.fresh_guard()
                with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
                    step = self.m.Step(name, True)
                    run(step)
                self.assertFalse(folder.exists(), out.getvalue())
                self.assertTrue(step.ok, out.getvalue())
                self.assertNotIn(record, self.records(main), f"the record of {tree} outlived its folder:\n{out.getvalue()}")

    def test_a_folder_kept_from_staging_keeps_its_worktree_record(self) -> None:
        # a goes; b, which the read after its move holds, goes back, and its record stays with it.
        main = self.pushed_clone(self.root / "src" / "repo")
        trees = main / ".worktrees"
        for name in ("a", "b"):
            self.locked_worktree(main, trees / name)

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if quiet:  # the read after the move holds b
                b = next(e for e in self.staged() if self.m.quarantined_from(str(e)) == str(trees / "b"))
                scan = self.m.Scan()
                scan.add(str(b), "tree")
                scan.finish()
                return scan
            return self.guard

        out = io.StringIO()
        self.fresh_guard()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "live_read", side_effect=read), contextlib.redirect_stdout(out):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertFalse((trees / "a").exists(), out.getvalue())
        self.assertEqual((step.removed, step.kept["held"]), (1, 1), out.getvalue())
        self.assertEqual(self.records(main), ["b"], out.getvalue())
        _ = self.git("-C", str(trees / "b"), "rev-parse", "--git-dir", cwd=self.root)  # still a worktree

    def test_no_other_worktree_record_of_the_repository_is_touched(self) -> None:
        # The step's `git worktree prune` forgot every unlocked record whose folder this machine could
        # not see, wherever it was; seen from inside a box, that is every other box's live worktree.
        main = self.pushed_clone(self.root / "src" / "repo")
        trees, elsewhere = main / ".worktrees", self.root / "elsewhere"
        self.locked_worktree(main, trees / "a")
        self.locked_worktree(main, elsewhere / "c")
        _ = self.git("worktree", "add", "-q", "--detach", str(elsewhere / "d"), cwd=main)
        _ = subprocess.run(["git", "-C", str(main), "worktree", "unlock", str(elsewhere / "d")], capture_output=True, check=False)
        shutil.rmtree(elsewhere)  # not here: in another box, say, or deleted by hand
        out = io.StringIO()
        self.fresh_guard()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), contextlib.redirect_stdout(out):
            step = self.m.Step("worktrees", True)
            self.m.step_worktrees(step)
        self.assertFalse((trees / "a").exists(), out.getvalue())
        self.assertEqual(self.records(main), ["c", "d"], out.getvalue())

    def test_a_root_swapped_for_a_symlink_is_refused(self) -> None:
        # Sol's review of f3b13f75: a root swapped for a symlink after it was read led rm out of it.
        root, elsewhere = self.root / "session", self.root / "elsewhere"
        (root / "x").mkdir(parents=True)
        (elsewhere / "x").mkdir(parents=True)
        precious = elsewhere / "x" / "precious"
        _ = precious.write_text("work outside the roots", encoding="utf-8")
        real_age = self.m.dir_age

        def swap_then_age(path: str, cutoff: float) -> Any:
            if not root.is_symlink():
                root.rename(self.root / "session.real")
                root.symlink_to(elsewhere, target_is_directory=True)
            return real_age(path, cutoff)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(root)}), \
                mock.patch.object(self.m, "dir_age", side_effect=swap_then_age), contextlib.redirect_stdout(out):
            step = self.m.Step("session-tmp", True)
            self.m.step_session_tmp(step)
        self.assertTrue(precious.exists(), out.getvalue())
        self.assertFalse(step.ok)
        self.assertEqual(step.removed, 0)
        self.assertIn(f"refused: {root} is a symlink now", out.getvalue())

    def test_session_tmp_takes_only_directories(self) -> None:
        session = self.root / "session-tmp"
        session.mkdir()
        swap = session / "important.swap"
        _ = swap.write_bytes(b"not a directory")
        (session / "old").mkdir()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(session)}):
            step = self.m.Step("session-tmp", True)
            self.m.step_session_tmp(step)
        self.assertTrue(swap.exists())
        self.assertFalse((session / "old").exists())
        self.assertEqual((step.removed, step.kept["not-a-directory"]), (1, 1))

    def stale_folders(self, root: Path, cutoff: float | None = None, **roots: str) -> tuple[Any, str]:
        self.assertIn("stale-folders", self.m.STEPS)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_FOLDER_ROOTS": str(root), **roots}), \
                mock.patch.object(self.m, "folder_cutoff", return_value=cutoff or time.time() + 60, create=True), \
                contextlib.redirect_stdout(out):
            step = self.m.Step("stale-folders", True)
            self.m.STEPS["stale-folders"](step)
        return step, out.getvalue()

    def test_stale_folders_keeps_each_excluded_entry_with_a_reason(self) -> None:
        root = self.root / "folders"
        root.mkdir()
        names = ("gotmp", "agentbox", "box-cache", "omp-worktrees", "worktrees", "session-tmp", "tmp")
        for name in (*names, "gocache", ".hidden", "deletable"):
            (root / name).mkdir()
        file = root / "swap"
        _ = file.write_text("x", encoding="utf-8")
        link = root / "link"
        link.symlink_to(root / "deletable")
        step, said = self.stale_folders(root)
        for name in (*names, "gocache", ".hidden", "swap", "link"):
            self.assertTrue(os.path.lexists(root / name), said)
            self.assertIn(f"keep {root / name}:", said)
        self.assertFalse((root / "deletable").exists(), said)
        self.assertEqual(step.kept["infrastructure"], len(names), said)
        self.assertEqual(step.kept["never"], 1, said)
        self.assertEqual(step.kept["hidden"], 1, said)
        self.assertEqual(step.kept["not-a-directory"], 2, said)

    def test_stale_folder_keep_reasons_are_written_in_the_run_record(self) -> None:
        root = self.root / "folders"
        for name in (".hidden", "gotmp", "gocache", "held", "recent", "removable"):
            (root / name).mkdir(parents=True)
        _ = (root / "file").write_text("x", encoding="utf-8")
        (root / "configured" / "child").mkdir(parents=True)
        for name in ("jj", "failed-jj"):
            (root / name / ".jj" / "repo").mkdir(parents=True)
        main = self.pushed_clone(root / "git")
        self.locked_worktree(main, self.root / "external")
        held = root / "held" / "file"
        _ = held.write_text("held", encoding="utf-8")
        self.guard.add(str(held), "file")
        self.guard.finish()
        recent = root / "recent" / "file"
        _ = recent.write_text("old", encoding="utf-8")
        cutoff = time.time()
        time.sleep(0.05)
        _ = recent.write_text("new", encoding="utf-8")
        log = self.root / "record.jsonl"

        def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str] | None:
            return None if path.endswith("/failed-jj") else subprocess.CompletedProcess(args, 0, f"default {path}\nother {self.root / 'other'}\n", "")

        code, said = self.run_main(["stale-folders", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_FOLDER_ROOTS": str(root),
                                                                "AGENT_CLEAN_BUCK_ROOTS": str(root / "configured" / "child"),
                                                                "AGENT_CLEAN_LOG": str(log)}),
                                   mock.patch.object(self.m, "folder_cutoff", return_value=cutoff),
                                   mock.patch.object(self.m, "as_owner", side_effect=jj))
        self.assertEqual(code, 1, said)
        record = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual(record["steps"][0]["kept"],
                         {"hidden": 1, "infrastructure": 1, "never": 1, "not-a-directory": 1, "root": 1,
                          "held": 1, "recent": 1, "git-worktree": 1, "jj-workspace": 1, "unknown": 1}, said)
        self.assertFalse((root / "removable").exists(), said)

    def test_stale_folders_keeps_only_actual_roots_and_their_parents(self) -> None:
        root = self.root / "folders"
        protected = root / "repo-with-trees" / ".worktrees"
        protected.mkdir(parents=True)
        (root / "repo-without-trees").mkdir()
        (root / "custom-root").mkdir()
        step, said = self.stale_folders(root, AGENT_CLEAN_WORKTREE_ROOTS=f"{root}/*/.worktrees",
                                        AGENT_CLEAN_BUCK_ROOTS=str(root / "custom-root"))
        self.assertTrue(protected.is_dir(), said)
        self.assertTrue((root / "custom-root").is_dir(), said)
        self.assertFalse((root / "repo-without-trees").exists(), said)
        self.assertEqual(step.kept["root"], 2, said)

    def test_stale_folders_keeps_a_recent_file_deep_inside(self) -> None:
        root = self.root / "folders"
        old, recent = root / "old", root / "recent"
        (old / "deep").mkdir(parents=True)
        (recent / "deep").mkdir(parents=True)
        file = recent / "deep" / "file"
        _ = file.write_text("before", encoding="utf-8")
        cutoff = time.time()
        time.sleep(0.05)
        _ = file.write_text("changed", encoding="utf-8")
        step, said = self.stale_folders(root, cutoff)
        self.assertTrue(file.exists(), said)
        self.assertFalse(old.exists(), said)
        self.assertEqual(step.kept["recent"], 1, said)
        self.assertIn(str(file), said)

    def test_stale_folders_default_two_day_cutoff_keeps_only_the_newer_tree(self) -> None:
        root = self.root / "folders"
        old, recent = root / "old", root / "recent"
        old.mkdir(parents=True)
        recent.mkdir()
        file = recent / "future-mtime"
        _ = file.write_text("x", encoding="utf-8")
        now = time.time()
        os.utime(file, (now + 2 * DAY, now + 2 * DAY))
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_FOLDER_ROOTS": str(root)}), \
                mock.patch.object(self.m.time, "time", return_value=now + 3 * DAY), contextlib.redirect_stdout(out):
            _ = os.environ.pop("AGENT_CLEAN_FOLDER_DAYS", None)
            step = self.m.Step("stale-folders", True)
            self.m.step_stale_folders(step)
        self.assertTrue(recent.exists(), out.getvalue())
        self.assertFalse(old.exists(), out.getvalue())
        self.assertEqual(step.kept["recent"], 1, out.getvalue())

    def test_stale_folder_keeps_a_recent_ctime_even_when_mtime_is_old(self) -> None:
        root = self.root / "folders"
        file = root / "candidate" / "child" / "file"
        file.parent.mkdir(parents=True)
        _ = file.write_text("x", encoding="utf-8")
        cutoff = time.time()
        time.sleep(0.05)
        os.utime(file, (cutoff - 10 * DAY, cutoff - 10 * DAY))
        step, said = self.stale_folders(root, cutoff)
        self.assertTrue(file.exists(), said)
        self.assertEqual(step.kept["recent"], 1, said)

    def test_stale_folder_keeps_an_unreadable_walk_and_reports_failure(self) -> None:
        root = self.root / "folders"
        unreadable = root / "unreadable" / "child"
        unreadable.mkdir(parents=True)
        (root / "removable").mkdir()
        real = os.scandir

        def listing(path: Any = ".") -> Any:
            if isinstance(path, int) and os.readlink(f"/proc/self/fd/{path}") == str(unreadable):
                raise OSError(errno.EIO, "injected read failure")
            return real(path)

        with mock.patch.object(self.m.os, "scandir", side_effect=listing):
            step, said = self.stale_folders(root)
        self.assertTrue(unreadable.exists(), said)
        self.assertFalse((root / "removable").exists(), said)
        self.assertFalse(step.ok, said)
        self.assertEqual(step.kept["unknown"], 1, said)

    def test_stale_folder_walk_keeps_a_directory_changed_during_its_listing(self) -> None:
        root = self.root / "folders"
        child = root / "candidate" / "child"
        child.mkdir(parents=True)
        file = child / "file"
        _ = file.write_text("x", encoding="utf-8")
        cutoff = time.time()
        time.sleep(0.05)
        real = os.scandir
        changed: list[bool] = []

        def listing(path: Any = ".") -> Any:
            if isinstance(path, int) and os.readlink(f"/proc/self/fd/{path}") == str(child) and not changed:
                file.unlink()
                changed.append(True)
            return real(path)

        with mock.patch.object(self.m.os, "scandir", side_effect=listing):
            step, said = self.stale_folders(root, cutoff)
        self.assertEqual(changed, [True], said)
        self.assertTrue(child.exists(), said)
        self.assertEqual(step.kept["recent"], 1, said)

    def test_stale_folder_keeps_a_file_changed_just_before_staging(self) -> None:
        root = self.root / "folders"
        candidate = root / "candidate"
        candidate.mkdir(parents=True)
        file = candidate / "file"
        _ = file.write_text("before", encoding="utf-8")
        cutoff = time.time()
        time.sleep(0.05)
        stage = self.m.stage
        changed: list[bool] = []

        def change_then_stage(source: str, under: str, staging: str, name: str) -> None:
            _ = file.write_text("new work", encoding="utf-8")
            changed.append(True)
            stage(source, under, staging, name)

        with mock.patch.object(self.m, "stage", side_effect=change_then_stage):
            step, said = self.stale_folders(root, cutoff)
        self.assertEqual(changed, [True], said)
        self.assertEqual(file.read_text(encoding="utf-8"), "new work")
        self.assertEqual(step.kept["recent"], 1, said)

    def test_stale_folder_walk_does_not_follow_a_symlink(self) -> None:
        root = self.root / "folders"
        candidate = root / "candidate"
        candidate.mkdir(parents=True)
        outside = self.root / "outside"
        _ = outside.write_text("before", encoding="utf-8")
        (candidate / "link").symlink_to(outside)
        cutoff = time.time()
        time.sleep(0.05)
        _ = outside.write_text("recent", encoding="utf-8")
        step, said = self.stale_folders(root, cutoff)
        self.assertFalse(candidate.exists(), said)
        self.assertEqual(outside.read_text(encoding="utf-8"), "recent")
        self.assertEqual(step.removed, 1, said)

    def test_stale_folder_walk_keeps_the_folder_when_the_budget_expires(self) -> None:
        root = self.root / "folders"
        candidate = root / "candidate"
        candidate.mkdir(parents=True)
        _ = (candidate / "file").write_text("x", encoding="utf-8")

        def expire() -> bool:
            if self.m.DOING.what.startswith("stale-folders: checking changes in "):
                self.m.BUDGET.ends = time.monotonic() - 1
            return True

        with mock.patch.object(self.m.PACER, "tick", side_effect=expire):
            step, said = self.stale_folders(root)
        self.assertTrue(candidate.exists(), said)
        self.assertEqual(step.kept["budget"], 1, said)

    def test_stale_folders_keeps_a_bare_store_with_an_external_worktree(self) -> None:
        root = self.root / "folders"
        root.mkdir()
        source = self.pushed_clone(self.root / "source")
        bare = root / "bare.git"
        _ = self.git("clone", "--bare", str(source), str(bare), cwd=self.root)
        outside = self.root / "outside"
        _ = self.git("worktree", "add", "--detach", str(outside), cwd=bare)
        step, said = self.stale_folders(root)
        self.assertTrue(bare.exists() and outside.exists(), said)
        self.assertEqual(step.kept["git-worktree"], 1, said)
        self.assertEqual(self.git("cat-file", "-t", "HEAD", cwd=outside).strip(), "commit")

    def test_stale_folders_keeps_a_nested_bare_store_with_an_external_worktree(self) -> None:
        root = self.root / "folders"
        (root / "bundle").mkdir(parents=True)
        source = self.pushed_clone(self.root / "source")
        bare = root / "bundle" / "bare.git"
        _ = self.git("clone", "--bare", str(source), str(bare), cwd=self.root)
        outside = self.root / "outside"
        _ = self.git("worktree", "add", "--detach", str(outside), cwd=bare)
        step, said = self.stale_folders(root)
        self.assertTrue(bare.exists() and outside.exists(), said)
        self.assertEqual(step.kept["git-worktree"], 1, said)

    def test_stale_folders_keeps_a_recorded_shared_clone_donor(self) -> None:
        root = self.root / "folders"
        donor = self.pushed_clone(root / "donor")
        borrower = self.root / "borrower"
        _ = self.git("clone", "--shared", str(donor), str(borrower), cwd=self.root)
        _ = (donor / ".git" / "agent-workspace-borrowers").write_text(f"{borrower}\n", encoding="utf-8")
        step, said = self.stale_folders(root)
        self.assertTrue(donor.exists() and borrower.exists(), said)
        self.assertEqual(step.kept["borrowed"], 1, said)
        self.assertEqual(self.git("cat-file", "-t", "HEAD", cwd=borrower).strip(), "commit")

    def test_stale_folders_keeps_a_symlinked_gitdir_with_a_recorded_borrower(self) -> None:
        root = self.root / "folders"
        donor = self.pushed_clone(root / "donor")
        gitdir = self.root / "gitdir"
        (donor / ".git").rename(gitdir)
        (donor / ".git").symlink_to(gitdir, target_is_directory=True)
        borrower = self.root / "borrower"
        _ = self.git("clone", "--shared", str(donor), str(borrower), cwd=self.root)
        _ = (gitdir / "agent-workspace-borrowers").write_text(f"{borrower}\n", encoding="utf-8")
        step, said = self.stale_folders(root)
        self.assertTrue(donor.exists(), said)
        self.assertEqual(step.kept["borrowed"], 1, said)

    def test_stale_folders_keeps_an_unregistered_alternates_donor(self) -> None:
        root = self.root / "folders"
        donor = self.pushed_clone(root / "a-donor")
        borrower = root / "z-borrower"
        _ = self.git("clone", "--shared", str(donor), str(borrower), cwd=self.root)
        step, said = self.stale_folders(root)
        self.assertTrue(donor.exists(), said)
        self.assertEqual(step.kept["borrowed"], 1, said)

    def test_stale_folders_keeps_a_corrupt_reverse_gitdir_record(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "main")
        outside = self.root / "outside"
        self.locked_worktree(main, outside)
        record = main / ".git" / "worktrees" / "outside" / "gitdir"
        _ = record.write_text("not-a-gitdir-record\n", encoding="utf-8")
        step, said = self.stale_folders(root)
        self.assertTrue(main.exists(), said)
        self.assertEqual(step.kept["unknown"], 1, said)
        self.assertFalse(step.ok, said)

    def test_stale_folders_keeps_a_default_jj_workspace_outside_candidate(self) -> None:
        root = self.root / "folders"
        store = root / "store"
        (store / ".jj" / "repo").mkdir(parents=True)
        outside = self.root / "outside workspace"
        outside.mkdir()

        def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
            answer = f"default {outside}\n" if "root" in args[-1] else "default\n"
            return subprocess.CompletedProcess(args, 0, answer, "")

        with mock.patch.object(self.m, "as_owner", side_effect=jj):
            step, said = self.stale_folders(root)
        self.assertTrue(store.exists(), said)
        self.assertEqual(step.kept["jj-workspace"], 1, said)

    def test_jj_pointer_index_keeps_stores_used_by_nearby_workspaces(self) -> None:
        for depth in (0, 1):
            with self.subTest(depth=depth):
                root = self.root / f"folders-{depth}"
                store = root / "a-store" / ".jj" / "repo"
                store.mkdir(parents=True)
                workspace = root / "z-workspace" if depth == 0 else root / ".workspaces" / "workspace"
                (workspace / ".jj").mkdir(parents=True)
                _ = (workspace / ".jj" / "repo").write_text(os.path.relpath(store, workspace / ".jj") + "\n",
                                                            encoding="utf-8")

                def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
                    return subprocess.CompletedProcess(args, 0, f"default {path}\n", "")

                with mock.patch.object(self.m, "as_owner", side_effect=jj):
                    step, said = self.stale_folders(root)
                self.assertTrue(store.exists(), said)
                self.assertEqual(step.kept["workspace-store"], 1, said)

    def test_jj_pointer_index_resolves_dotdot_after_a_metadata_symlink(self) -> None:
        root = self.root / "folders"
        store = root / "a-store" / ".jj" / "repo"
        store.mkdir(parents=True)
        metadata = self.root / "other" / "metadata"
        metadata.mkdir(parents=True)
        workspace = root / "z-workspace"
        workspace.mkdir()
        (workspace / ".jj").symlink_to(metadata, target_is_directory=True)
        _ = (metadata / "repo").write_text(os.path.relpath(store, metadata) + "\n", encoding="utf-8")

        def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, f"default {path}\n", "")

        with mock.patch.object(self.m, "as_owner", side_effect=jj):
            step, said = self.stale_folders(root)
        self.assertTrue(store.exists(), said)
        self.assertEqual(step.kept["workspace-store"], 1, said)

    def test_jj_pointer_index_does_not_miss_a_store_after_a_prefix_lookalike(self) -> None:
        root = self.root / "folders"
        store = root / "a-store" / ".jj" / "repo"
        store.mkdir(parents=True)
        for name, target in (("y-decoy", root / "a-store-extra" / ".jj" / "repo"),
                             ("z-workspace", store)):
            marker = root / name / ".jj" / "repo"
            marker.parent.mkdir(parents=True)
            _ = marker.write_text(str(target) + "\n", encoding="utf-8")

        def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, f"default {path}\n", "")

        with mock.patch.object(self.m, "as_owner", side_effect=jj):
            step, said = self.stale_folders(root)
        self.assertTrue(store.exists(), said)
        self.assertEqual(step.kept["workspace-store"], 1, said)

    def test_jj_pointer_inside_candidate_does_not_keep_it(self) -> None:
        root = self.root / "folders"
        candidate = root / "bundle"
        store = candidate / "store" / ".jj" / "repo"
        store.mkdir(parents=True)
        workspace = candidate / "workspace"
        (workspace / ".jj").mkdir(parents=True)
        _ = (workspace / ".jj" / "repo").write_text(os.path.relpath(store, workspace / ".jj") + "\n",
                                                    encoding="utf-8")

        def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, f"default {path}\n", "")

        with mock.patch.object(self.m, "as_owner", side_effect=jj):
            step, said = self.stale_folders(root)
        self.assertFalse(candidate.exists(), said)
        self.assertEqual(step.removed, 1, said)

    def test_jj_pointer_index_is_built_once_per_run(self) -> None:
        root = self.root / "folders"
        hidden = root / ".workspaces"
        (hidden / "empty").mkdir(parents=True)
        real = os.scandir
        reads: list[str] = []

        def listing(path: Any = ".") -> Any:
            if path == str(hidden):
                reads.append(path)
            return real(path)

        code, said = self.run_main(["stale-folders", "stale-folders", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_FOLDER_ROOTS": str(root)}),
                                   mock.patch.object(self.m.os, "scandir", side_effect=listing))
        self.assertEqual(code, 0, said)
        self.assertEqual(reads, [str(hidden)], said)

    def test_jj_pointer_index_budget_exhaustion_keeps_candidates(self) -> None:
        root = self.root / "folders"
        candidate = root / "candidate"
        candidate.mkdir(parents=True)

        def expire() -> bool:
            if self.m.DOING.what == "stale-folders: indexing jj workspace pointers":
                self.m.BUDGET.ends = time.monotonic() - 1
            return True

        with mock.patch.object(self.m.PACER, "tick", side_effect=expire):
            step, said = self.stale_folders(root)
        self.assertTrue(candidate.exists(), said)
        self.assertEqual(step.removed, 0, said)

    def test_invalid_jj_pointer_makes_the_index_fail_closed(self) -> None:
        root = self.root / "folders"
        candidate = root / "candidate"
        candidate.mkdir(parents=True)
        pointer = root / "workspace" / ".jj" / "repo"
        pointer.parent.mkdir(parents=True)
        _ = pointer.write_text("", encoding="utf-8")
        code, said = self.run_main(["stale-folders", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_FOLDER_ROOTS": str(root)}),
                                   mock.patch.object(self.m, "folder_cutoff", return_value=time.time() + 60))
        self.assertEqual(code, 1, said)
        self.assertTrue(candidate.exists(), said)

    def test_jj_pointer_that_vanishes_during_indexing_fails_closed(self) -> None:
        root = self.root / "folders"
        candidate = root / "candidate"
        candidate.mkdir(parents=True)
        pointer = root / ".workspaces" / "workspace" / ".jj" / "repo"
        pointer.parent.mkdir(parents=True)
        _ = pointer.write_text(str(candidate / ".jj" / "repo") + "\n", encoding="utf-8")
        real = self.m.marker_text

        def read(path: str) -> str:
            if path == str(pointer):
                raise FileNotFoundError(path)
            return real(path)

        code, said = self.run_main(["stale-folders", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_FOLDER_ROOTS": str(root)}),
                                   mock.patch.object(self.m, "marker_text", side_effect=read),
                                   mock.patch.object(self.m, "folder_cutoff", return_value=time.time() + 60))
        self.assertEqual(code, 1, said)
        self.assertTrue(candidate.exists(), said)

    def test_recent_jj_store_is_kept_when_default_root_looks_internal(self) -> None:
        root = self.root / "folders"
        old, recent = root / "old", root / "recent"
        for store in (old, recent):
            (store / ".jj" / "repo" / "deep").mkdir(parents=True)
        changed = recent / ".jj" / "repo" / "deep" / "entry"
        _ = changed.write_text("x", encoding="utf-8")
        now = time.time()
        os.utime(changed, (now + 2 * DAY, now + 2 * DAY))

        def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, f"default {self.origin(path)}\n", "")

        with mock.patch.dict(os.environ, {}), mock.patch.object(self.m.time, "time", return_value=now + 31 * DAY), \
                mock.patch.object(self.m, "as_owner", side_effect=jj):
            _ = os.environ.pop("AGENT_CLEAN_JJ_KEEP_DAYS", None)
            step, said = self.stale_folders(root)
        self.assertTrue(recent.exists(), said)
        self.assertFalse(old.exists(), said)
        self.assertEqual(step.kept["jj-recent"], 1, said)

    def test_symlinked_jj_directory_cannot_bypass_the_store_age_check(self) -> None:
        root = self.root / "folders"
        store = root / "store"
        store.mkdir(parents=True)
        metadata = self.root / "metadata"
        (metadata / "repo").mkdir(parents=True)
        changed = metadata / "repo" / "entry"
        _ = changed.write_text("x", encoding="utf-8")
        (store / ".jj").symlink_to(metadata, target_is_directory=True)
        now = time.time()
        os.utime(changed, (now + 2 * DAY, now + 2 * DAY))

        def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, f"default {path}\n", "")

        with mock.patch.dict(os.environ, {}), mock.patch.object(self.m.time, "time", return_value=now + 31 * DAY), \
                mock.patch.object(self.m, "as_owner", side_effect=jj):
            _ = os.environ.pop("AGENT_CLEAN_JJ_KEEP_DAYS", None)
            step, said = self.stale_folders(root)
        self.assertTrue(store.exists(), said)
        self.assertFalse(step.ok, said)
        self.assertEqual(step.kept["unknown"], 1, said)

    def test_jj_workspace_list_runs_only_before_staging(self) -> None:
        root = self.root / "folders"
        store = root / "store"
        (store / ".jj" / "repo").mkdir(parents=True)
        calls: list[str] = []

        def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
            calls.append(path)
            return subprocess.CompletedProcess(args, 0, f"default {path}\n", "")

        with mock.patch.object(self.m, "as_owner", side_effect=jj):
            step, said = self.stale_folders(root)
        self.assertFalse(store.exists(), said)
        self.assertEqual(step.removed, 1, said)
        self.assertEqual(calls, [str(store)], said)

    def test_worktree_restored_during_freshness_retry_keeps_its_store(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "main")
        outside, aside = self.root / "outside", self.root / "aside"
        self.locked_worktree(main, outside)
        outside.rename(aside)
        inode_walk = self.m.TreeWalk.go
        scans: list[Any] = []
        walked: list[bool] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if len(scans) == 2:
                aside.rename(outside)
            scan = self.m.Scan()
            scan.finish()
            scans.append(scan)
            return scan

        def slow_inode(walk: Any, held: Any, until: float) -> Any:
            result = inode_walk(walk, held, until)
            if not walked:
                scans[-1].taken = time.monotonic() - 120
                walked.append(True)
            return result

        with mock.patch.object(self.m, "live_read", side_effect=read), \
                mock.patch.object(self.m.TreeWalk, "go", autospec=True, side_effect=slow_inode):
            step, said = self.stale_folders(root)
        self.assertGreaterEqual(len(scans), 3, said)
        self.assertTrue(main.exists() and outside.exists(), said)
        self.assertEqual(step.kept["git-worktree"], 1, said)

    def test_borrower_added_during_freshness_retry_keeps_its_source(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "main")
        borrower = self.root / "borrower"
        borrower.mkdir()
        inode_walk = self.m.TreeWalk.go
        scans: list[Any] = []
        walked: list[bool] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if len(scans) == 2:
                staged = self.staged()
                self.assertEqual(len(staged), 1)
                _ = (staged[0] / ".git" / "agent-workspace-borrowers").write_text(f"{borrower}\n", encoding="utf-8")
            scan = self.m.Scan()
            scan.finish()
            scans.append(scan)
            return scan

        def slow_inode(walk: Any, held: Any, until: float) -> Any:
            result = inode_walk(walk, held, until)
            if not walked:
                scans[-1].taken = time.monotonic() - 120
                walked.append(True)
            return result

        with mock.patch.object(self.m, "live_read", side_effect=read), \
                mock.patch.object(self.m.TreeWalk, "go", autospec=True, side_effect=slow_inode):
            step, said = self.stale_folders(root)
        self.assertGreaterEqual(len(scans), 3, said)
        self.assertTrue(main.exists(), said)
        self.assertEqual(step.kept["borrowed"], 1, said)

    def test_stale_folders_fails_closed_when_a_root_glob_cannot_be_read(self) -> None:
        root = self.root / "folders"
        candidate = root / "bundle"
        (candidate / "project" / "output").mkdir(parents=True)
        real = os.scandir

        def listing(path: Any = ".") -> Any:
            if path == str(candidate):
                raise OSError(errno.EIO, "injected glob error")
            return real(path)

        code, said = self.run_main(["stale-folders", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_FOLDER_ROOTS": str(root),
                                                                "AGENT_CLEAN_BUCK_ROOTS": f"{candidate}/*/output"}),
                                   mock.patch.object(self.m.os, "scandir", side_effect=listing),
                                   mock.patch.object(self.m, "folder_cutoff", return_value=time.time() + 60))
        self.assertEqual(code, 1, said)
        self.assertTrue(candidate.exists(), said)

    def test_stale_folders_keeps_all_candidates_if_a_folder_root_cannot_be_listed(self) -> None:
        first, second = self.root / "first", self.root / "second"
        candidate = first / "candidate"
        candidate.mkdir(parents=True)
        second.mkdir()
        real = os.scandir

        def listing(path: Any = ".") -> Any:
            if path == str(second):
                raise OSError(errno.EIO, "injected root error")
            return real(path)

        code, said = self.run_main(["stale-folders", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_FOLDER_ROOTS": f"{first} {second}"}),
                                   mock.patch.object(self.m.os, "scandir", side_effect=listing),
                                   mock.patch.object(self.m, "folder_cutoff", return_value=time.time() + 60))
        self.assertEqual(code, 1, said)
        self.assertTrue(candidate.exists(), said)

    def test_stale_folder_recency_walk_is_not_repeated_on_a_freshness_retry(self) -> None:
        root = self.root / "folders"
        candidate = root / "candidate"
        (candidate / "child").mkdir(parents=True)
        _ = (candidate / "child" / "file").write_text("old", encoding="utf-8")
        real = self.m.folder_walk
        walks: list[str] = []
        scans: list[Any] = []
        inode_walk = self.m.TreeWalk.go
        walked: list[bool] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.m.Scan()
            scan.finish()
            scans.append(scan)
            return scan

        def age(path: str, cutoff: float, **kwargs: Any) -> Any:
            walks.append(path)
            if kwargs.get("original"):
                scans[-1].taken = time.monotonic() - 120
            return real(path, cutoff, **kwargs)

        def slow_inode(walk: Any, held: Any, until: float) -> Any:
            result = inode_walk(walk, held, until)
            if not walked:
                scans[-1].taken = time.monotonic() - 120
                walked.append(True)
            return result

        with mock.patch.object(self.m, "live_read", side_effect=read), \
                mock.patch.object(self.m, "folder_walk", side_effect=age), \
                mock.patch.object(self.m.TreeWalk, "go", autospec=True, side_effect=slow_inode):
            step, said = self.stale_folders(root)
        self.assertFalse(candidate.exists(), said)
        self.assertTrue(step.ok, said)
        self.assertEqual(walks, [str(candidate)], said)
        self.assertGreaterEqual(len(scans), 3, said)

    def test_stale_folders_keeps_a_clone_with_a_linked_worktree_outside(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "main")
        outside = self.root / "outside"
        self.locked_worktree(main, outside)
        step, said = self.stale_folders(root)
        self.assertTrue(main.exists() and outside.exists(), said)
        self.assertEqual(step.kept["git-worktree"], 1, said)

    def test_stale_folder_keeps_a_worktree_restored_after_the_initial_check(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "main")
        outside = self.root / "outside"
        aside = self.root / "aside"
        self.locked_worktree(main, outside)
        outside.rename(aside)
        stage = self.m.stage
        restored: list[bool] = []

        def restore_then_stage(source: str, under: str, staging: str, name: str) -> None:
            aside.rename(outside)
            restored.append(True)
            stage(source, under, staging, name)

        with mock.patch.object(self.m, "stage", side_effect=restore_then_stage):
            step, said = self.stale_folders(root)
        self.assertEqual(restored, [True], said)
        self.assertTrue(main.exists() and outside.exists(), said)
        self.assertEqual(step.kept["git-worktree"], 1, said)

    def test_stale_folders_removes_a_clone_whose_worktree_is_inside(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "main")
        self.locked_worktree(main, main / "inner")
        step, said = self.stale_folders(root)
        self.assertFalse(main.exists(), said)
        self.assertEqual(step.removed, 1, said)

    def test_stale_folder_keeps_a_worktree_recreated_at_the_old_path_after_staging(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "main")
        self.locked_worktree(main, main / "inner")
        stage = self.m.stage
        staged: list[Path] = []

        def recreate_after_stage(source: str, under: str, staging: str, name: str) -> None:
            stage(source, under, staging, name)
            staged.append(Path(name))
            (main / "inner").mkdir(parents=True)

        with mock.patch.object(self.m, "stage", side_effect=recreate_after_stage):
            step, said = self.stale_folders(root)
        self.assertEqual(len(staged), 1, said)
        self.assertTrue((staged[0] / ".git").is_dir(), said)
        self.assertEqual(step.kept["git-worktree"], 1, said)
        self.assertFalse(step.ok, said)  # the recreated old name prevents a move back

    def test_stale_folders_keeps_a_clone_when_a_gitdir_record_cannot_be_read(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "main")
        self.locked_worktree(main, self.root / "outside")
        record = main / ".git" / "worktrees" / "outside" / "gitdir"
        record.unlink()
        step, said = self.stale_folders(root)
        self.assertTrue(main.exists(), said)
        self.assertEqual(step.kept["unknown"], 1, said)

    def test_stale_folder_keeps_a_nested_clone_with_an_external_worktree(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "bundle" / "repo")
        self.locked_worktree(main, self.root / "external")
        step, said = self.stale_folders(root)
        self.assertTrue(main.exists(), said)
        self.assertEqual(step.kept["git-worktree"], 1, said)

    def test_stale_folder_removes_a_nested_clone_with_an_internal_worktree(self) -> None:
        root = self.root / "folders"
        main = self.pushed_clone(root / "bundle" / "repo")
        self.locked_worktree(main, root / "bundle" / "other")
        step, said = self.stale_folders(root)
        self.assertFalse((root / "bundle").exists(), said)
        self.assertEqual(step.removed, 1, said)

    def test_stale_folder_keeps_a_nested_jj_store_with_other_workspaces(self) -> None:
        root = self.root / "folders"
        repo = root / "bundle" / "repo"
        (repo / ".jj" / "repo").mkdir(parents=True)

        def jj(path: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, f"default {path}\nother {self.root / 'other'}\n", "")

        with mock.patch.object(self.m, "as_owner", side_effect=jj):
            step, said = self.stale_folders(root)
        self.assertTrue(repo.exists(), said)
        self.assertEqual(step.kept["jj-workspace"], 1, said)

    def test_stale_folders_keeps_jj_stores_with_other_workspaces_or_failed_queries(self) -> None:
        root = self.root / "folders"
        for name in ("shared", "broken", "failed", "default"):
            (root / name / ".jj" / "repo").mkdir(parents=True)

        def jj(repo: str, args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str] | None:
            self.assertEqual(args[:5], ["jj", "--ignore-working-copy", "-R", repo, "workspace"])
            if repo.endswith("/broken"):
                return None
            if repo.endswith("/failed"):
                return subprocess.CompletedProcess(args, 1, "", "failed")
            answer = f"default {repo}\nother {self.root / 'other'}\n" if repo.endswith("/shared") else f"default {repo}\n"
            return subprocess.CompletedProcess(args, 0, answer, "")

        with mock.patch.object(self.m, "as_owner", side_effect=jj):
            step, said = self.stale_folders(root)
        self.assertTrue(all((root / name).exists() for name in ("shared", "broken", "failed")), said)
        self.assertFalse((root / "default").exists(), said)
        self.assertEqual(step.kept["jj-workspace"], 1, said)
        self.assertEqual(step.kept["unknown"], 2, said)

    @unittest.skipUnless(shutil.which("jj"), "needs jj")
    def test_stale_folders_keeps_a_real_jj_store_with_another_workspace(self) -> None:
        root = self.root / "folders"
        root.mkdir()
        main = root / "main"
        env = {**os.environ, "JJ_USER": "test", "JJ_EMAIL": "test@example.com"}
        _ = subprocess.run(["jj", "git", "init", str(main)], env=env, capture_output=True, text=True,
                           check=True, timeout=60)
        _ = subprocess.run(["jj", "-R", str(main), "workspace", "add", "--name", "other", str(self.root / "other")],
                           env=env, capture_output=True, text=True, check=True, timeout=60)
        step, said = self.stale_folders(root)
        self.assertTrue(main.exists(), said)
        self.assertEqual(step.kept["jj-workspace"], 1, said)

    def test_loop_backing_file_holds_its_folder_in_a_host_scan(self) -> None:
        root = self.root / "folders"
        image = root / "image-owner" / "disk image.img"
        image.parent.mkdir(parents=True)
        _ = image.write_bytes(b"image")
        sysblock = self.root / "sysblock"
        backing = sysblock / "loop0" / "loop" / "backing_file"
        backing.parent.mkdir(parents=True)
        _ = backing.write_text(f"{image}\n", encoding="utf-8")
        (sysblock / "loop1").mkdir()
        proc = self.root / "proc"
        (proc / "net").mkdir(parents=True)
        _ = (proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
        scan = self.m.Scan()
        with mock.patch.object(self.m, "SYS_BLOCK", str(sysblock), create=True), \
                mock.patch.object(self.m, "PROC", str(proc)), mock.patch.object(self.m, "REAL_PROC", False):
            self.m.scan_host(scan)
        scan.finish()
        self.assertFalse(scan.problems, scan.problems)
        self.assertIsNotNone(scan.user_of(str(image.parent)))
        self.guard = scan
        step, said = self.stale_folders(root)
        self.assertTrue(image.exists(), said)
        self.assertEqual(step.kept["held"], 1, said)

    def test_an_unreadable_loop_backing_file_makes_the_host_scan_incomplete(self) -> None:
        sysblock = self.root / "sysblock"
        backing = sysblock / "loop0" / "loop" / "backing_file"
        backing.mkdir(parents=True)
        proc = self.root / "proc"
        (proc / "net").mkdir(parents=True)
        _ = (proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
        scan = self.m.Scan()
        with mock.patch.object(self.m, "SYS_BLOCK", str(sysblock), create=True), \
                mock.patch.object(self.m, "PROC", str(proc)), mock.patch.object(self.m, "REAL_PROC", False):
            self.m.scan_host(scan)
        self.assertTrue(scan.problems, scan.problems)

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

    def test_the_read_right_before_an_rm_scans_the_containers(self) -> None:
        # Sol's review of 1909adc8: the last read skipped the containers' scans, and with them a box
        # process that holds the folder through its mount. The last read is the full one: here a box's
        # process, translated to the host, begins to hold the folder after the first scan saw nothing.
        folder = self.root / "folder"
        folder.mkdir()
        loaded = load_agent_clean()

        def box_holds(scan: Any) -> None:
            scan.add(str(folder), "tree")  # as a box's process, its path translated to the host, gives it

        def reads(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if not quiet:
                return self.guard
            # The host scan is stubbed as complete and empty: ROOT=True does not make this test root, so
            # a real one would fail on other users' processes (the CI runner's /proc/1/cwd).
            with mock.patch.object(loaded, "ROOT", True), mock.patch.object(loaded, "MIN_PROCESSES", 0), \
                    mock.patch.object(loaded, "MIN_FDS", 0), mock.patch.object(loaded, "scan_host", box_holds), \
                    mock.patch.object(loaded, "scan_processes", side_effect=lambda: read_here(loaded)):
                return loaded.live_read(step, quiet=True)

        with mock.patch.object(self.m, "live_read", side_effect=reads), mock.patch.object(self.m, "RECHECK_SECONDS", 0):
            step = self.folders(folder)
        self.assertTrue(folder.exists())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    # --- a lookup openat2 answers with EAGAIN (INFRA-9309) -------------------------------------------
    # openat2(RESOLVE_IN_ROOT) answers EAGAIN when it cannot be sure a `..` on the way stayed in the
    # root (a rename or mount raced it), and says the caller may retry (openat2(2)). A container's npm
    # bin links are relative, with `..`, so a lookup racing a mount or rename needs the retry.

    def removal_through_flaky_lookups(self, fails: int) -> tuple[Any, Path, list[str], str]:
        """session-tmp on one dead folder, its reads of a scratch /proc whose process 4242, in another
        mount namespace, names /workspace/bin/tool, a relative link with `..`; the first FAILS lookups
        in its root answer EAGAIN. The step, the folder, the paths looked up, and what was said."""
        view = self.root / "viewroot"
        (view / "workspace" / "lib").mkdir(parents=True)
        _ = (view / "workspace" / "lib" / "tool.js").write_text("x", encoding="utf-8")
        (view / "workspace" / "bin").mkdir()
        (view / "workspace" / "bin" / "tool").symlink_to("../lib/tool.js")
        st = os.stat(self.root)
        dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
        proc = HostScan.real_mount_proc(self.root / "proc", self.root, Path("/dev/null"), "0")
        d = proc / "4242"
        for at in (d, d / "task" / "4242"):
            (at / "ns").mkdir()
            (at / "ns" / "mnt").symlink_to("mnt:[7]")
            (at / "root").unlink()
            (at / "root").symlink_to(view)
        _ = (d / "cmdline").write_bytes(b"node\0/workspace/bin/tool\0")
        _ = (d / "mountinfo").write_text(f"10 9 0:99 / / rw - tmpfs tmpfs rw\n11 10 {dev} / /workspace rw - ext4 /dev/x rw\n",
                                         encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": str(self.root),
                                          "AGENT_CLEAN_PROC_LINKS": "1"}):
            loaded = load_agent_clean()
        real_call = loaded.openat2_call
        asked: list[str] = []

        def openat2_call(dirfd: int, path: str, resolve: int) -> int:  # one openat2(2) call; openat2 tries again
            if resolve == loaded.RESOLVE_IN_ROOT:  # stat_in_root's lookup in a process's root
                asked.append(path)
                if len(asked) <= fails:
                    raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN), path)
            return real_call(dirfd, path, resolve)

        real_scan_host = loaded.scan_host

        def scan_host(scan: Any) -> None:
            # As this user: ROOT=True below only lets live_read run. Read as root, the machine's own
            # mounts (a container's overlay) would fail this user's stat and stop every step.
            with mock.patch.object(loaded, "ROOT", False), \
                    mock.patch.object(loaded, "openat2_call", side_effect=openat2_call):
                real_scan_host(scan)

        def reads(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            with mock.patch.object(loaded, "ROOT", True), mock.patch.object(loaded, "MIN_PROCESSES", 0), \
                    mock.patch.object(loaded, "MIN_FDS", 0), mock.patch.object(loaded, "box_uid", return_value=os.getuid()), \
                    mock.patch.object(loaded, "scan_host", side_effect=scan_host), \
                    mock.patch.object(loaded, "scan_processes", side_effect=lambda: read_here(loaded)):
                return loaded.live_read(step, quiet=quiet)

        folder = self.root / "sessions" / "dead"
        (folder / "x").mkdir(parents=True)
        out = io.StringIO()
        with mock.patch.object(self.m, "live_read", side_effect=reads), contextlib.redirect_stdout(out):
            step = self.folders(folder)
        return step, folder, asked, out.getvalue()

    def test_a_lookup_that_answers_eagain_twice_is_tried_again_and_the_folder_goes(self) -> None:
        step, folder, asked, said = self.removal_through_flaky_lookups(fails=2)
        self.assertEqual(asked[:3], ["workspace/bin/tool"] * 3, said)
        self.assertNotIn("cannot be looked up in its view", said)
        self.assertFalse(folder.exists(), said)
        self.assertEqual(step.removed, 1, said)

    def test_a_lookup_that_always_answers_eagain_stops_the_step_after_its_2_s_of_tries(self) -> None:
        # Tried at once for 200 tries, then every 10 ms, until 2 s from its first EAGAIN (real time here).
        step, folder, asked, said = self.removal_through_flaky_lookups(fails=1_000_000)
        self.assertGreater(len(asked), 200, said)
        self.assertEqual(set(asked), {"workspace/bin/tool"}, said)
        self.assertIn("/workspace/bin/tool, which the process at", said)
        tried = re.search(r"cannot be looked up in its view: \[Errno 11\] Resource temporarily unavailable "
                          r"\((\d+) tries over (\d+\.\d) ms\)", said)
        assert tried is not None, said
        self.assertEqual(int(tried.group(1)), len(asked), said)
        self.assertGreaterEqual(float(tried.group(2)), 2000.0, said)
        self.assertTrue((folder / "x").is_dir(), said)
        self.assertEqual((step.removed, step.stopped), (0, True), said)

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
        with mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m.time, "sleep", sleep), \
                contextlib.redirect_stdout(out):
            step = self.m.Step("session-tmp", True)
            self.m.clean_folders(step, [(str(folder.parent), str(folder))])
        self.assertEqual(slept.count(self.m.PRESSURE_SLEEP), 1, slept)  # (other code sleeps a millisecond)
        self.assertFalse(folder.exists(), out.getvalue())
        self.assertEqual(step.removed, 1)
        self.assertIn("memory pressure: full avg10 70.7 is over 10; waiting", out.getvalue())
        self.assertIn("memory pressure is down again after 15 s; going on", out.getvalue())

    def test_pressure_past_the_cap_stops_the_step_and_keeps_the_rest(self) -> None:
        for case in ("folders", "stale-tmp"):
            with self.subTest(case=case):
                self.m = load_agent_clean()  # a fresh run: its pace and its waiting so far
                live = mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.guard)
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
                with mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m, "PRESSURE_WAIT", 30), \
                        mock.patch.object(self.m.time, "sleep", lambda seconds: None), contextlib.redirect_stdout(out):
                    if case == "folders":
                        with mock.patch.object(self.m, "remove", side_effect=remove_then_press):
                            step = self.m.Step("session-tmp", True)
                            self.m.clean_folders(step, [(str(base), str(first)), (str(base), str(second))])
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

    def test_the_read_right_before_an_rm_is_held_to_the_floors(self) -> None:
        # Sol's review of 7792a501: the last read skipped the floors: one process and one open file
        # passed floors of 1,000 and 10,000.
        folder = self.root / "folder"
        folder.mkdir()
        loaded = load_agent_clean()

        def reads(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if not quiet:
                return self.guard
            # A complete, empty scan (stubbed), so the floor alone stops the step.
            with mock.patch.object(loaded, "ROOT", True), mock.patch.object(loaded, "MIN_PROCESSES", 10**9), \
                    mock.patch.object(loaded, "scan_host", lambda scan: None):
                return loaded.live_read(step, quiet=True)

        with mock.patch.object(self.m, "live_read", side_effect=reads), mock.patch.object(self.m, "RECHECK_SECONDS", 0):
            step = self.folders(folder)
        self.assertTrue(folder.exists())
        self.assertTrue(step.stopped)
        self.assertFalse(step.ok)
        self.assertEqual(step.removed, 0)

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
                live = mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.guard)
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
                with mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m, "PRESSURE_WAIT", 30), \
                        mock.patch.object(self.m.time, "sleep", slept.append), mock.patch.object(self.m, "disks"), \
                        contextlib.redirect_stdout(out):
                    step = self.m.Step("session-tmp", True)
                    self.m.clean_folders(step, [(str(folder.parent), str(folder))])
                said = out.getvalue()
                self.assertTrue(folder.exists(), said)
                self.assertEqual(step.removed, 0, said)
                self.assertEqual(slept.count(self.m.PRESSURE_SLEEP), 2, said)  # it waited, then stopped at the cap
                self.assertEqual(said.count("taking it as over 10"), 1, said)  # the read error is said once
                self.assertIn("paused out on memory pressure: full avg10 unreadable is over 10 after 30 s", said)
                self.pressure(0.0)

    def posting(self) -> contextlib.ExitStack:
        """The run's notice goes through this checkout's scripts/fleet-alert to the stand-in gcloud in
        ROOT/gcloud (gcloud_stub), as this user: a removing run has ROOT set, which would run the helper
        through runuser, as only root can (AlertCommand pins that command)."""
        stack = contextlib.ExitStack()
        _ = stack.enter_context(mock.patch.dict(os.environ, {"AGENT_CLEAN_ALERT": str(FLEET_ALERT),
                                                             **gcloud_env(self.root / "gcloud")}))
        real = self.m.alert_command

        def as_this_user(args: list[str]) -> list[str] | str:
            with mock.patch.object(self.m, "ROOT", False):
                return real(args)

        _ = stack.enter_context(mock.patch.object(self.m, "alert_command", as_this_user))
        return stack

    def test_low_disk_from_two_invocations_uses_one_condition_key(self) -> None:
        with self.posting():
            for invocation in ("11111111111111111111111111111111", "22222222222222222222222222222222"):
                with mock.patch.dict(os.environ, {"INVOCATION_ID": invocation}):
                    self.m.notice([], True, ["disk 1 GiB free"], 300, "", 1.0)
        keys = [p["notification"]["key"] for p in published(self.root / "gcloud")]
        self.assertEqual(keys, [f"agent-clean/{HOST}/disk-low"] * 2)

    def test_a_spent_wait_ends_the_run_and_posts(self) -> None:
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
                mock.patch.dict(self.m.STEPS, {"session-tmp": walking, "stale-tmp": walking}), self.posting(), \
                mock.patch.object(self.m, "ROOT", True), \
                mock.patch.object(self.m, "PRESSURE_EVERY", 1), mock.patch.object(self.m, "PRESSURE_WAIT", 0):
            code = self.m.main(["session-tmp", "stale-tmp", "--apply"])
        self.assertEqual(code, 1)
        self.assertEqual(ran, ["session-tmp"])
        line = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual([(s["step"], s["paused"], s["error"]) for s in line["steps"]],
                         [("session-tmp", True, "paused out on memory pressure")])
        [post] = published(self.root / "gcloud")
        notification = post["notification"]
        self.assertEqual(notification["program"], "agent-clean")
        self.assertRegex(notification["key"], rf"^agent-clean/{re.escape(HOST)}/failed/[0-9a-f.]+$")
        self.assertIn("session-tmp (paused out on memory pressure) failed", notification["summary"])
        self.assertEqual(line["told"], notification["summary"])

    def test_a_busy_process_that_never_settles_keeps_what_it_holds_and_stops_nothing_else(self) -> None:
        # The owner's decision at 27ad3192: with every fd table checked again after the read, a process
        # opening and closing thousands of files a second never settles (the reviewer's fixture, 3 of 3
        # scans at about 15,000 opens/s), and one such process stopped the whole step. It fails closed
        # for itself only now: what any read of it showed is held by its inode, and the scan goes on.
        # Here it keeps held/work/open open throughout, so held stays; free, which it never touched, goes.
        # The test's tree is a root, so its filesystem is one a step cleans, whose objects a read
        # holds by inode (MountSpaces.cleaned).
        self.enterContext(mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(self.root)}))
        held, free, churn = self.root / "held", self.root / "free", self.root / "churn"
        for d in (held / "work", free / "work", churn):
            d.mkdir(parents=True)
        _ = (held / "work" / "open").write_text("x", encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-c", CHURN, str(churn), "16", str(held / "work" / "open")],
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        assert p.stdout is not None
        self.assertEqual(p.stdout.readline().strip(), "in")
        line, scan = None, self.m.Scan()
        for _ in range(3):  # it churns far faster than a check of its table: unsettled, nearly always at once
            scan = self.host_scan()
            self.assertEqual([q for q in scan.problems if str(p.pid) in q], [])
            line = next((u for u in scan.unsettled if u.startswith(f"{p.pid} (")), None)
            if line is not None:
                break
        self.assertIsNotNone(line, "it settled in each of 3 scans")
        self.assertRegex(line or "", r"; [1-9][0-9]* objects it showed are held by their inode")
        opened = os.stat(held / "work" / "open")
        self.assertIn((opened.st_dev, opened.st_ino), scan.inodes)
        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False: self.host_scan()), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.folders(held, free)
        self.assertTrue((held / "work").is_dir(), out.getvalue())
        self.assertFalse(free.exists(), out.getvalue())
        self.assertEqual((step.removed, step.kept["held"], step.ok), (1, 1, True), out.getvalue())

    def test_taking_sigterm_leaves_nothing_changed_when_it_fails_or_is_interrupted(self) -> None:
        # Sol's check of 514da67a: a helper thread that failed to start left SIGTERM blocked and
        # SIGUSR1's handler changed; and a SIGTERM while the helper stopped (Terminated, raised in
        # thread.join) left both changed too. A setup that fails part way is undone now, and the end
        # puts both back whatever happens.
        before_handler = signal.getsignal(signal.SIGUSR1)
        before_mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])

        def as_before() -> None:
            _ = signal.pthread_sigmask(signal.SIG_SETMASK, before_mask)
            signal.signal(signal.SIGUSR1, before_handler)

        self.addCleanup(as_before)
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            with self.assertRaises(RuntimeError):
                _ = self.m.take_sigterm()
        self.assertEqual((signal.pthread_sigmask(signal.SIG_BLOCK, []), signal.getsignal(signal.SIGUSR1)),
                         (before_mask, before_handler))
        put_back = self.m.take_sigterm()
        self.assertIn(signal.SIGTERM, signal.pthread_sigmask(signal.SIG_BLOCK, []))
        with mock.patch.object(threading.Thread, "join", side_effect=self.m.Terminated("SIGTERM from a test")):
            with self.assertRaises(self.m.Terminated):
                put_back()
        self.assertEqual((signal.pthread_sigmask(signal.SIG_BLOCK, []), signal.getsignal(signal.SIGUSR1)),
                         (before_mask, before_handler))

    def test_a_step_that_raises_still_logs_and_posts(self) -> None:
        # Sol's review of 2b28d28f: a run that raised wrote no log line and sent no notice.
        log = self.root / "log.jsonl"

        def crashing(step: Any) -> None:
            raise OSError("a live process's stat failed")

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_LOG": str(log), "AGENT_CLEAN_NOTIFY": "1"}), \
                mock.patch.dict(self.m.STEPS, {"session-tmp": crashing}), self.posting(), \
                mock.patch.object(self.m, "ROOT", True):
            code = self.m.main(["session-tmp", "--apply"])
        self.assertEqual(code, 1)
        # main takes SIGTERM while it runs (take_sigterm) and puts it back: the mask 43693be7 left
        # blocked passed to every process this test process started after, and slowed CI's later tests.
        self.assertNotIn(signal.SIGTERM, signal.pthread_sigmask(signal.SIG_BLOCK, []))
        line = json.loads(log.read_text(encoding="utf-8"))
        self.assertFalse(line["ok"])
        self.assertEqual(line["steps"][0]["error"], "OSError: a live process's stat failed")
        [post] = published(self.root / "gcloud")
        notification = post["notification"]
        self.assertEqual(notification["program"], "agent-clean")
        self.assertRegex(notification["key"], rf"^agent-clean/{re.escape(HOST)}/failed/[0-9a-f.]+$")
        self.assertIn("session-tmp (OSError: a live process's stat failed) failed", notification["summary"])
        self.assertEqual(line["told"], notification["summary"])

    def test_a_run_whose_leftovers_did_not_go_back_posts_as_failed(self) -> None:
        # Every step worked, and what an earlier run left staged could not be moved back: the run
        # fails, and its notice says so under the failed key, not as a disk under its floor.
        log = self.root / "log.jsonl"
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_LOG": str(log), "AGENT_CLEAN_NOTIFY": "1"}), \
                mock.patch.dict(self.m.STEPS, {"session-tmp": lambda step: None}), \
                mock.patch.object(self.m, "restore_leftovers", return_value=False), self.posting(), \
                mock.patch.object(self.m, "ROOT", True):
            code = self.m.main(["session-tmp", "--apply"])
        self.assertEqual(code, 1)
        line = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual([(s["step"], s["ok"]) for s in line["steps"]], [("session-tmp", True)])
        [post] = published(self.root / "gcloud")
        notification = post["notification"]
        self.assertRegex(notification["key"], rf"^agent-clean/{re.escape(HOST)}/failed/[0-9a-f.]+$")
        self.assertTrue(notification["summary"].startswith(
            f"AGENT-CLEAN FAILED on {HOST}: moving back what earlier runs left staged failed. It removed 0"),
            notification["summary"])


if __name__ == "__main__":
    _ = unittest.main()
