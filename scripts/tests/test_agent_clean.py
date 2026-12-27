#!/usr/bin/env python3
"""devbox/agent-clean: the disk cleanup of a dev box, which keeps whatever it cannot prove free.

Each step removes only what no process holds and what holds no work, and every check fails closed: a
scan of the processes that cannot read a live process whole, a container scan that fails or does not
finish, a Docker query that fails or a pid file that cannot be read keeps what it was about and fails
the run; a git, jj or fetch call that fails keeps its folder as UNKNOWN.

The steps agent-clean.timer runs that remove folders and files (session-tmp, scratch-mktemp,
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

import ast
import base64
import contextlib
import ctypes
import errno
import gc
import glob
import importlib.machinery
import io
import json
import mmap
import os
import pwd
import re
import selectors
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
import weakref
from collections import Counter
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from typing import Any, cast, final, override
from unittest import mock

from scripts.tests.envoy_cli_stub import ENVOY_CLI, Listener, envoy_cli_env
from scripts.tests.gcloud_stub import FLEET_ALERT, gcloud_env, published, refusals
from scripts.tests.gcloud_stub import calls as gcloud_calls
from shims.tests.bounded_launch import BoundedTestCase

SCRIPT = Path(__file__).resolve().parents[2] / "devbox" / "agent-clean"
# The script's CLI as root, for a test: a process of uid 0 reads no setting for the PATH of its commands
# (command_env), so this loads it and sets that PATH (ROOT_PATH) to AGENT_CLEAN_PATH, the stubs first, as
# only code already run as root can. Its Bazel workers take their run's PATH (remove_guarded_bazel).
AS_ROOT = """
import importlib.machinery, os, sys, types
script = sys.argv[1]
loader = importlib.machinery.SourceFileLoader("agent_clean", script)
m = types.ModuleType(loader.name)
m.__file__ = script
loader.exec_module(m)
m.ROOT_PATH.value = os.environ.get("AGENT_CLEAN_PATH") or m.ROOT_PATH.value
sys.exit(m.main(sys.argv[2:]))
"""


def script_argv() -> list[str]:
    """How a test starts the script's CLI: through AS_ROOT when it runs as root."""
    return [sys.executable, "-I", "-c", AS_ROOT, str(SCRIPT)] if IS_ROOT else [sys.executable, str(SCRIPT)]


# Every root setting of the script (its ROOT_SETTINGS): a test sets each, empty unless it names its own,
# so no step it runs reaches a default root (/tmp, ~/.cache) of this machine.
ROOT_SETTINGS = ("AGENT_CLEAN_GO_ROOTS", "AGENT_CLEAN_BAZEL_ROOTS", "AGENT_CLEAN_BUCK_ROOTS", "AGENT_CLEAN_WORKTREE_ROOTS",
                 "AGENT_CLEAN_SESSION_ROOTS", "AGENT_CLEAN_SCRATCH_ROOTS", "AGENT_CLEAN_STALE_ROOTS")
# A notice's key names the host as agent-clean does: its short name.
HOST = socket.gethostname().split(".")[0]
IS_ROOT = os.getuid() == 0
ME = pwd.getpwuid(os.getuid()).pw_name
OLD = "2026-01-01T00:00:00.123456789Z"
NEW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
CAPABILITY_TIMEOUT = 15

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


SUDO_PROBE = ("sudo", "-n", "true")
NEEDS_SUDO = "needs `sudo -n` to run as root"


@cache
def capability_failure(command: tuple[str, ...]) -> tuple[str, bool]:
    if shutil.which(command[0]) is None:
        return f"{command[0]} is unavailable", False
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=CAPABILITY_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return f"`{' '.join(command)}` did not answer within {CAPABILITY_TIMEOUT}s", True
    return (result.stderr.strip() or f"exit {result.returncode}", False) if result.returncode else ("", False)


def require_capability(test: unittest.TestCase, command: tuple[str, ...], reason: str) -> None:
    failure, timed_out = capability_failure(command)
    if timed_out:
        test.fail(f"{reason}: {failure}")
    if failure:
        test.skipTest(f"{reason}: {failure}")


@final
class AgentClean(BoundedTestCase):
    home: Path = Path()
    log: Path = Path()
    env: dict[str, str] = {}
    gcloud: Path = Path()
    sudo_cleanup = False

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = self.root.resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        stubs = self.root / "bin"
        stubs.mkdir()
        docker = stubs / "docker"
        _ = docker.write_text(DOCKER_STUB, encoding="utf-8")
        docker.chmod(0o755)
        self.log = self.root / "docker.log"
        # As root, the script finds its commands on AGENT_CLEAN_PATH (command_env): the stubs first, as on PATH.
        self.env = {"PATH": f"{stubs}:{os.environ['PATH']}", "AGENT_CLEAN_PATH": f"{stubs}:{os.environ['PATH']}",
                    "HOME": str(self.home), "USER": ME,
                    "STUB_LOG": str(self.log), "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C",
                    **{name: "" for name in ROOT_SETTINGS}, "AGENT_CLEAN_DISKS": "",
                    # The run's lock in the test's tree, and a calm pressure file: no test waits on this box's memory.
                    "AGENT_CLEAN_LOCK": str(self.root / "run-lock" / "run.lock"),
                    "AGENT_CLEAN_STAGING": str(self.root / ".staging"),
                    "AGENT_CLEAN_PRESSURE_FILE": str(self.root / "pressure")}
        _ = (self.root / "pressure").write_text(CALM, encoding="utf-8")
        # CLI tests model the census unless they explicitly run the real scan in a private namespace.
        self.env["AGENT_CLEAN_PROC"] = str(self.fake_proc(4242, name="idle-proc", files=(self.root / "pressure",)))
        # The stand-in gcloud a notice's fleet-alert publishes to, and its record of each call.
        self.gcloud = self.root / "gcloud"

    def require_sudo(self) -> None:
        require_capability(self, SUDO_PROBE, NEEDS_SUDO)
        if not self.sudo_cleanup:
            # Only a fixture that used sudo can leave root-owned files in this directory.
            self.addCleanup(subprocess.run, ["sudo", "-n", "timeout", str(CHILD_SECONDS), "rm", "-rf", "--", str(self.root)],
                            timeout=CHILD_SECONDS + CAPABILITY_TIMEOUT, check=True)
            self.sudo_cleanup = True

    def clean(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """The script with ARGS: as this user, or as root through `sudo -n` when it removes (--apply
        needs root), skipping the test where sudo does not work."""
        if "--apply" in args and not IS_ROOT:
            return self.as_root(*args, **extra)
        return subprocess.run([*script_argv(), *args], env={**self.env, **extra}, capture_output=True,
                              text=True, timeout=300, check=False)

    def clean_fixture(self, *args: str, proc: Path | str | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
        """Run the CLI with the fixture census and an explicit bound on its reader."""
        if proc is not None:
            extra["AGENT_CLEAN_PROC"] = str(proc)
        return self.clean(*args, AGENT_CLEAN_GUARD_SECONDS=str(CAPABILITY_TIMEOUT), **extra)

    def root_prefix(self, **extra: str) -> list[str]:
        """`sudo -n env` with this test's settings, this user as the box user and floors a small machine
        passes: what runs the script, or a test's own code that loads it, as root."""
        self.require_sudo()
        env = {**self.env, "AGENT_CLEAN_USER": ME, "AGENT_CLEAN_MIN_PROCESSES": "1", "AGENT_CLEAN_MIN_FDS": "1", **extra}
        return ["sudo", "-n", "env", *(f"{k}={v}" for k, v in env.items())]

    def root_command(self, *args: str, **extra: str) -> list[str]:
        """The script as root (AS_ROOT), with root_prefix's settings."""
        return [*self.root_prefix(**extra), sys.executable, "-I", "-c", AS_ROOT, str(SCRIPT), *args]

    def as_root(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(self.root_command(*args, **extra), capture_output=True, text=True, timeout=600, check=False)

    def root_file(self, path: Path) -> None:
        """A file root owns at PATH."""
        self.require_sudo()
        _ = subprocess.run(["sudo", "-n", "install", "-m", "644", "-o", "root", "-g", "root", "/dev/null", str(path)],
                           check=True)

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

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

    def test_as_root_a_live_process_it_cannot_read_keeps_everything(self) -> None:
        require_capability(self, ("unshare", "-r", "true"), "needs `unshare -r` to be root without sudo")
        require_capability(self, ("sudo", "-n", "-u", "nobody", "true"), "needs to start a fixture as another user")
        out = self.buck_outs("old")["old"]
        # Keep a process with different real credentials alive by holding its stdin open.
        foreign = subprocess.Popen(["timeout", "--kill-after=2s", "300s", "sudo", "-n", "-u", "nobody", "/bin/sh",
                                    "-c", 'printf "%s\\n" "$$"; exec /bin/cat'],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert foreign.stdin is not None and foreign.stdout is not None
        self.addCleanup(foreign.stdout.close)
        self.addCleanup(foreign.wait, CHILD_SECONDS)
        self.addCleanup(foreign.stdin.close)
        pid = child_ready(self, foreign)
        self.assertRegex(pid, r"^[1-9][0-9]*$")
        process = Path("/proc") / pid
        self.assertEqual(process.stat().st_uid, pwd.getpwnam("nobody").pw_uid)
        # The census adds just this real kernel record to the readable fixture row.
        entry = Path(self.env["AGENT_CLEAN_PROC"]) / pid
        entry.symlink_to(process)
        command = ["unshare", "-r", sys.executable, str(SCRIPT), "--apply", "buck2"]
        env = {**self.env, "AGENT_CLEAN_MIN_PROCESSES": "1", "AGENT_CLEAN_MIN_FDS": "1",
               "AGENT_CLEAN_GUARD_SECONDS": str(CAPABILITY_TIMEOUT)}
        guarded = self.launch(command, env=env)
        self.assertEqual(guarded.returncode, 1, guarded.stdout + guarded.stderr)
        self.assertTrue(out.is_dir(), guarded.stdout)
        self.assertIn(f"process {pid} could not be read whole: [Errno 13]", guarded.stdout)
        self.assertIn("buck2: the read of /proc is not complete", guarded.stdout)

        # With the same command and readable row, omitting the foreign PID allows removal.
        entry.unlink()
        control = self.launch(command, env=env)
        self.assertEqual(control.returncode, 0, control.stdout + control.stderr)
        self.assertFalse(out.exists(), control.stdout)

    def test_as_root_every_process_is_read_and_a_kernel_thread_is_no_failure(self) -> None:
        self.require_sudo()
        outs = self.buck_outs("free", "held")
        proc = self.fake_proc(4242, files=(outs["held"] / "v2" / "db",))
        _ = subprocess.run(["sudo", "-n", "chown", "nobody", str(proc / "4242")], timeout=CAPABILITY_TIMEOUT, check=True)
        _ = self.fake_proc(4243, comm="kworker")
        (proc / "4243" / "exe").unlink()
        for entry in (proc / "4243", proc / "4243" / "task" / "4243"):
            _ = (entry / "stat").write_text("4243 (kworker) S 2 0 0 0 -1 2097216 0 0\n", encoding="utf-8")
        r = self.clean_fixture("--apply", "buck2", proc=proc)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("cannot tell what holds what", r.stdout)
        self.assertFalse(outs["free"].exists(), r.stdout)
        self.assertIn(f"keep {outs['held']}: a process holds {outs['held']}/v2/db", r.stdout)

    def clean_in_private_proc(self, shell: str, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """Use real procfs for mount tests, without inspecting the box's unrelated processes."""
        self.require_sudo()
        unshare = shutil.which("unshare")
        if unshare is None:
            self.skipTest("cannot bind-mount here: unshare is unavailable")
        env = {**self.env, "AGENT_CLEAN_PROC": "/proc", "AGENT_CLEAN_USER": ME,
               "AGENT_CLEAN_MIN_PROCESSES": "1", "AGENT_CLEAN_MIN_FDS": "1", **extra}
        result = self.launch([
            "sudo", "-n", unshare, "--mount", "--pid", "--fork", "--kill-child", "--mount-proc",
            "env", *(f"{k}={v}" for k, v in env.items()), "/bin/bash", "-c", shell, "clean-fixture", *args,
        ], env={"PATH": os.defpath, "LC_ALL": "C"})
        if result.returncode == 77 or (result.stderr.startswith("unshare:") and "Operation not permitted" in result.stderr):
            self.skipTest(f"cannot bind-mount in an isolated namespace: {result.stderr.strip()}")
        return result

    def clean_with_nested_mount(self, source: Path, mount: Path, cwd: Path, *names: str) -> subprocess.CompletedProcess[str]:
        # The holder shares the fixture's PID namespace but has a different mount table.
        return self.clean_in_private_proc(
            """
            exec 3< <(
                unshare --mount -- /bin/sh -ec '
                    mount --bind "$1" "$2" || { echo unavailable; exit 77; }
                    cd "$3"
                    shift 3
                    exec "$@"
                ' hold-mount "${@:2}"
            )
            if ! IFS= read -r -t 15 state <&3; then
                echo "mount fixture did not report readiness" >&2
                exit 1
            fi
            case "$state" in
                unavailable) exit 77;;
                ready) exec "$1" "$AGENT_CLEAN_TEST_SCRIPT" buck2;;
                *) echo "unexpected mount fixture readiness: $state" >&2; exit 1;;
            esac
            """,
            sys.executable, str(source), str(mount), str(cwd), sys.executable, "-c",
            "import threading; print('ready', flush=True); threading.Event().wait()", *names,
            AGENT_CLEAN_TEST_SCRIPT=str(SCRIPT),
        )

    def test_a_process_in_another_mount_namespace_holds_the_host_path_of_its_mount(self) -> None:
        self.require_sudo()
        # The docker exec scan is gone: as root the host reads every process, a box's too, and names its
        # paths as the host sees them. Here a process in a mount namespace of its own sits in `inside`,
        # where that namespace binds boxed's buck-out: boxed is kept, as the box's view alone would not.
        outs = self.buck_outs("boxed", "free")
        inside = self.root / "inside"
        inside.mkdir()
        r = self.clean_with_nested_mount(outs["boxed"], inside, inside)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {outs['boxed']}: a process holds {outs['boxed']}", r.stdout)
        self.assertIn(f"would remove {outs['free']}", r.stdout)

    def test_what_a_process_in_another_mount_namespace_names_through_its_binds_is_held(self) -> None:
        self.require_sudo()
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
        r = self.clean_with_nested_mount(self.root / "src", inside, self.root, "inside/named/buck-out", "ln")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {outs['named']}", r.stdout)
        self.assertIn(f"keep {outs['linked']}", r.stdout)
        self.assertIn(f"would remove {outs['free']}", r.stdout)

    def test_a_namespace_whose_only_thread_left_is_read_through_the_held_handle(self) -> None:
        self.require_sudo()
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
        m = load_agent_clean()
        self.assertEqual(m.Step("buck2", False).guarded(str(out), fixture_scan(m, p.pid)),
                         ("held", f"a process holds {out}/agent.1"))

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
        m = load_agent_clean()
        why = m.Step("buck2", False).guarded(str(out), fixture_scan(m, p.pid))
        self.assertIsNotNone(why)
        self.assertEqual(why[0], "held")
        self.assertIn(str(out), why[1])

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
        m = load_agent_clean()
        scan = fixture_scan(m, p.pid)
        step = m.Step("buck2", False)
        for name in ("with space", "active,session"):
            self.assertEqual(step.guarded(str(outs[name]), scan), ("held", f"a process holds {outs[name]}"))
        self.assertIsNone(step.guarded(str(outs["free"]), scan))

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
        said = child_ready(self, p)
        if said == "no unshare":
            self.skipTest("this machine refuses unshare(CLONE_FILES)")
        self.assertEqual(said, "ok")
        self.assertNotIn(str(out), Path(f"/proc/{p.pid}/cmdline").read_text(encoding="utf-8", errors="replace"))
        self.assertNotIn(str(out), Path(f"/proc/{p.pid}/environ").read_text(encoding="utf-8", errors="replace"))
        # The control: with each thread taken to share its process's fd table, so no worker's table is
        # read, nothing holds the file.
        m = load_agent_clean()

        def holds(shares: Any) -> bool:
            with mock.patch.object(m, "shares_files", shares):
                scan = fixture_scan(m, p.pid)
            return scan.user_of(str(held)) is not None

        self.assertTrue(holds(m.shares_files))
        self.assertFalse(holds(lambda pid, tid: True))

    def hold_lock_as_root(self) -> subprocess.Popen[str]:
        """A root process holding the run's lock, as a removing run would, until its stdin closes."""
        self.require_sudo()
        code = ("import fcntl, os, sys; lock = sys.argv[1]; os.makedirs(os.path.dirname(lock), 0o755, exist_ok=True); "
                "fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644); fcntl.flock(fd, fcntl.LOCK_EX); "
                "print('held', flush=True); sys.stdin.read()")
        p = subprocess.Popen(["sudo", "-n", sys.executable, "-c", code, self.env["AGENT_CLEAN_LOCK"]],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert p.stdin is not None and p.stdout is not None
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.stdin.close)
        self.assertEqual(child_ready(self, p), "held")
        return p

    def test_a_second_removing_run_walks_nothing_while_one_holds_the_lock(self) -> None:
        # One removing run walks at a time: hand-run walks of these trees drove the box to full memory
        # pressure, so a second run must not add a walk of its own.
        out = self.buck_outs("old")["old"]
        holder = self.hold_lock_as_root()
        r = self.clean_fixture("--apply", "buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"another agent-clean run holds {self.env['AGENT_CLEAN_LOCK']}, so this one walks nothing", r.stdout)
        self.assertTrue(out.exists(), r.stdout)
        assert holder.stdin is not None
        holder.stdin.close()
        _ = holder.wait(CHILD_SECONDS)
        r = self.clean_fixture("--apply", "buck2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(out.exists(), r.stdout)

    def test_the_script_runs_on_the_system_python_whatever_python3_a_path_names(self) -> None:
        # Review of 02762557: `#!/usr/bin/env python3` took the interpreter from the PATH the caller had,
        # before the run fixed its own (command_env), so a root shell with a user's directory first on PATH
        # ran that user's python3 as root. The script names /usr/bin/python3, as agent-clean.service assumes.
        fakes, ran = self.root / "user-bin", self.root / "ran"
        fakes.mkdir()
        _ = (fakes / "python3").write_text(f'#!/bin/sh\necho python3 >>"{ran}"\n', encoding="utf-8")
        (fakes / "python3").chmod(0o755)
        r = subprocess.run([str(SCRIPT)], env={**self.env, "PATH": f"{fakes}:/usr/bin:/bin"}, capture_output=True, text=True,
                           timeout=120, check=False)
        self.assertFalse(ran.exists(), r.stdout + r.stderr)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("usage: agent-clean", r.stderr)

    def test_a_direct_run_loads_no_module_from_the_callers_python_path(self) -> None:
        # Review of 428b9975: `#!/usr/bin/python3` read PYTHONPATH, so `sudo --preserve-env=PYTHONPATH` ran a
        # caller's sitecustomize.py as root before the cleaner loaded. The interpreter runs isolated (-I).
        lib, ran = self.root / "user-lib", self.root / "ran"
        lib.mkdir()
        _ = (lib / "sitecustomize.py").write_text(f"open({str(ran)!r}, 'a').write('sitecustomize\\n')\n", encoding="utf-8")
        r = subprocess.run([str(SCRIPT)], env={**self.env, "PYTHONPATH": str(lib)}, capture_output=True, text=True,
                           timeout=120, check=False)
        self.assertFalse(ran.exists(), r.stdout + r.stderr)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("usage: agent-clean", r.stderr)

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
        r = self.clean_fixture("--apply", "buck2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"cannot take the run's lock {lock}", r.stderr)
        self.assertTrue(out.exists(), r.stdout)
        lock.parent.rmdir()
        r = self.clean_fixture("--apply", "buck2")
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

    def test_session_tmp_removes_a_dead_folder_whole_whatever_it_holds(self) -> None:
        self.require_sudo()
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
        r = self.clean_fixture("--apply", "session-tmp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for folder in (unpushed.parent, dirty.parent, owned, foreign):
            self.assertFalse(folder.exists(), r.stdout)
            self.assertIn(f"removed {folder}\n", r.stdout)
        self.assertEqual(list(s.iterdir()), [])

    def test_session_tmp_keeps_a_live_or_recent_folder(self) -> None:
        self.require_sudo()
        # Only liveness and the folder's own age keep it: a working directory or a path named in an
        # environment inside it, a mount in it, or a change to the folder itself in the age.
        s = self.session_root()
        held, named, dead = s / "held", s / "named", s / "dead"
        for folder in (held, named, dead):
            (folder / "sub").mkdir(parents=True)
        age = self.aged()
        proc = self.fake_proc(4242, cwd=held / "sub", files=(self.root / "pressure",))
        _ = self.fake_proc(4243)
        _ = (proc / "4243" / "environ").write_bytes(f"SOME_DIR={named}/x\0".encode())
        r = self.clean_fixture("--apply", "session-tmp", proc=proc, **age)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, f"keep {held}: a process holds {held}/sub")
        self.assertRegex(r.stdout, f"keep {named}: a process holds {named}/x")
        self.assertTrue(held.exists() and named.exists(), r.stdout)
        self.assertFalse(dead.exists(), r.stdout)
        # A folder made again is kept while its own age holds it.
        fresh = s / "fresh"
        fresh.mkdir()
        r = self.clean_fixture("--apply", "session-tmp", proc=proc)
        self.assertTrue(fresh.exists(), r.stdout)
        self.assertIn(f"keep {fresh}: it changed in the last 48 h", r.stdout)

    def test_a_bind_mount_inside_keeps_the_folder_and_its_source(self) -> None:
        self.require_sudo()
        # rm runs with --one-file-system, which skips another filesystem; a bind mount of the same
        # filesystem is caught first, by the mount table: a folder with anything mounted in it is kept.
        s = self.session_root()
        dead = s / "dead"
        (dead / "mnt").mkdir(parents=True)
        source = self.root / "source"
        source.mkdir()
        _ = (source / "keep-me").write_text("x", encoding="utf-8")
        r = self.clean_in_private_proc(
            'mount --bind "$1" "$2" || exit 77; shift 2; exec "$@"',
            str(source), str(dead / "mnt"), sys.executable, str(SCRIPT), "--apply", "session-tmp", **self.aged(),
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {dead}: a filesystem is mounted", r.stdout)
        self.assertTrue((source / "keep-me").exists(), r.stdout)

    def test_scratch_mktemp_takes_only_old_mktemp_folders(self) -> None:
        self.require_sudo()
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
        r = self.clean_fixture("--apply", "scratch-mktemp", **self.aged())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(made.exists(), r.stdout)
        self.assertFalse(unpushed.exists(), r.stdout)  # what it holds does not keep it
        self.assertTrue(named.exists(), r.stdout)
        self.assertTrue(gocache.exists(), r.stdout)
        self.assertIn(f"keep {gocache}: never touched (the shared GOCACHE)", r.stdout)
        self.assertTrue(swap.exists(), r.stdout)
        self.assertIn("2 directories named as mktemp names them; 1 named folders left alone", r.stdout)

    def stale_root(self) -> Path:
        stale = self.root / "stale"
        stale.mkdir()
        self.env["AGENT_CLEAN_STALE_ROOTS"] = str(stale)
        return stale

    def test_stale_tmp_removes_old_files_no_process_may_reach(self) -> None:
        self.require_sudo()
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

    def test_stale_tmp_deletes_in_counted_batches(self) -> None:
        self.require_sudo()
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

    def test_stale_tmp_stops_on_a_blind_or_stale_read_of_proc(self) -> None:
        self.require_sudo()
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
        self.assertRegex(notification["summary"], r"^AGENT-CLEAN FAILED on \S+: stale-tmp "
                         r"\(refused: it reads what every process holds, as root, and this run is not root; "
                         r"1 failure\) failed\. It removed 0")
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
        # The box dry run of a05083af: "scratch-mktemp: stopped by Terminated: signal 15", which nobody
        # there meant to send. The stopped step's line names the sender now (sigwaitinfo).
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

    def test_gocache_trim_dry_run_removes_nothing_and_says_what_it_would(self) -> None:
        # As this user, without --apply: gocache-trim reads no /proc, since Go takes a missing entry
        # for a miss (its own trim runs while builds run), so its dry run needs no root.
        shared = self.go_cache("gocache")
        old, fresh = shared / "ab" / "entry-d", shared / "ab" / "fresh-a"
        _ = fresh.write_text("x", encoding="utf-8")
        t = time.time_ns() - 26 * 3600 * 10**9
        os.utime(old, ns=(t, t))
        r = self.clean("gocache-trim")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(old.exists() and fresh.exists(), r.stdout)
        self.assertIn("gocache-trim (dry run: nothing is removed)", r.stdout)
        self.assertIn(f"gocache-trim: {shared}: would remove 1 entries last used over 25 h ago, 0.0 GiB, of 2 looked at",
                      r.stdout)

    def test_a_fifo_in_place_of_a_go_readme_holds_up_no_go_step(self) -> None:
        # The review of dbb3cc9b: README was opened to read its first line, and a FIFO in its place
        # blocked the run there. Go's markers are opened without blocking and must be regular files.
        shared = self.go_cache("gocache")
        (shared / "README").unlink()
        os.mkfifo(shared / "README")
        r = subprocess.run([sys.executable, str(SCRIPT), "gocache-trim", "go-caches"], env=self.env,
                           capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"gocache-trim: {shared} is not a Go build cache", r.stdout)
        self.assertIn("go-caches: no Go build cache found", r.stdout)

    def test_gocache_trim_runs_isolated_and_the_script_imports_only_the_standard_library(self) -> None:
        # dotfiles#915 made the shebang `/usr/bin/python3 -I`, so no module of a caller's PYTHONPATH or
        # user site directory is loaded. The step keeps that true: the script imports the standard library
        # alone, and each worker it starts is a fork of this interpreter, so it runs isolated too.
        imported: set[str] = set()
        for node in ast.walk(ast.parse(SCRIPT.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(sorted(imported - sys.stdlib_module_names), [], "the script imports what is not in the standard library")
        shared = self.go_cache("gocache")
        t = time.time_ns() - 26 * 3600 * 10**9
        os.utime(shared / "ab" / "entry-d", ns=(t, t))
        lib, ran = self.root / "user-lib", self.root / "ran"
        lib.mkdir()
        for name in ("sitecustomize", *sorted(imported)):  # each module the script imports, shadowed
            _ = (lib / f"{name}.py").write_text(f"open({str(ran)!r}, 'a').write({name!r} + '\\n')\n", encoding="utf-8")
        r = subprocess.run([str(SCRIPT), "gocache-trim"], env={**self.env, "PYTHONPATH": str(lib)},
                           capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(ran.exists(), r.stdout + r.stderr)
        self.assertIn(f"gocache-trim: {shared}: would remove 1 entries last used over 25 h ago", r.stdout)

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
        proc = self.fake_proc(os.getpid(), files=(self.root / "pressure",))
        r = self.clean_fixture("--apply", "bazel", proc=proc)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(ended.exists(), r.stdout)
        self.assertFalse(no_pid.exists(), r.stdout)
        self.assertIn(f"keep {running}: its server, pid {os.getpid()}, runs", r.stdout)
        self.assertIn(f"keep {garbled}: its server.pid.txt holds no pid", r.stdout)

    def test_bazel_orphans_removes_a_serverless_base_with_a_gone_workspace(self) -> None:
        base = self.bazel_base("orphan", "4194303999")
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(self.root / "gone "))
        (self.root / "gone").mkdir()  # The exact path matters: this is not the workspace.
        r = self.clean_fixture("--apply", "bazel-orphans", "--bazel-workers=2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(base.exists(), r.stdout)

    def test_bazel_orphans_keeps_a_base_with_an_existing_workspace(self) -> None:
        base = self.bazel_base("idle", None)
        workspace = self.root / "still here"
        workspace.mkdir()
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(workspace))
        r = self.clean_fixture("bazel-orphans")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {base}:", r.stdout)

    def test_bazel_orphans_keeps_a_base_with_a_missing_or_empty_marker(self) -> None:
        missing = self.bazel_base("missing", None)
        empty = self.bazel_base("empty", None)
        (empty / "DO_NOT_BUILD_HERE").touch()
        r = self.clean_fixture("bazel-orphans")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for base in (missing, empty):
            self.assertIn(f"keep {base}:", r.stdout)

    @unittest.skipIf(IS_ROOT, "root can read protected directories")
    def test_bazel_orphans_keeps_a_base_when_workspace_lookup_is_denied(self) -> None:
        base = self.bazel_base("undecidable", None)
        protected = self.root / "protected"
        protected.mkdir()
        self.addCleanup(protected.chmod, 0o700)
        protected.chmod(0)
        workspace = protected / "workspace"
        with self.assertRaises(PermissionError):
            _ = workspace.stat()
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(workspace))
        r = self.clean_fixture("bazel-orphans")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {base}:", r.stdout)
        self.assertIn("Permission denied", r.stdout)

    def test_bazel_orphans_keeps_a_live_server_even_when_the_workspace_is_gone(self) -> None:
        base = self.bazel_base("running", str(os.getpid()))
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(self.root / "gone"))
        proc = self.fake_proc(os.getpid(), files=(self.root / "pressure",))
        r = self.clean_fixture("bazel-orphans", proc=proc)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"keep {base}: its server, pid {os.getpid()}, runs", r.stdout)

    def test_bazel_orphans_never_removes_cache_or_install(self) -> None:
        shared = [self.bazel_base(name, None) for name in ("cache", "install")]
        for base in shared:
            _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(self.root / "gone"))
        r = self.clean_fixture("--apply", "bazel-orphans")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(all(base.is_dir() for base in shared), r.stdout)

    @contextlib.contextmanager
    def after_directory_chmod(self, hook: str) -> Iterator[None]:
        # A worker also loads this copy, so the hook runs after the real permission walk in both modes.
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index('WRITABLE_DIRECTORIES = """')
        end = source.index('\n"""', start)
        script = self.root / "agent-clean-with-chmod-hook"
        _ = script.write_text(source[:end] + "\n" + hook + source[end:], encoding="utf-8")
        with mock.patch.object(sys.modules[__name__], "SCRIPT", script):
            yield

    def test_bazel_orphans_rechecks_the_workspace_after_chmod(self) -> None:
        for workers in (1, 2):
            with self.subTest(workers=workers):
                base = self.bazel_base(f"returns-{workers}", None)
                workspace = self.root / f"workspace-{workers}"
                _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(workspace))
                with self.after_directory_chmod(f"os.mkdir({str(workspace)!r})"):
                    r = self.clean_fixture("--apply", "bazel-orphans", f"--bazel-workers={workers}")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(workspace.is_dir(), r.stdout)
                self.assertTrue(base.is_dir(), r.stdout)
                self.assertIn(f"keep {base}: its workspace still exists", r.stdout)

    def test_bazel_orphans_discards_a_duplicate_after_a_workspace_refusal(self) -> None:
        for workers in (1, 2):
            with self.subTest(workers=workers):
                base = self.bazel_base(f"duplicate-{workers}", None)
                workspace = self.root / f"workspace-{workers}"
                _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(workspace))
                hook = f"""
from pathlib import Path
os.mkdir({str(workspace)!r})
os.mkdir({str(base)!r})
(Path({str(base)!r}) / "new").write_text("replacement")
"""
                log = self.root / f"run-{workers}.jsonl"
                with self.after_directory_chmod(hook):
                    r = self.clean_fixture("--apply", "bazel-orphans", f"--bazel-workers={workers}", AGENT_CLEAN_LOG=str(log))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual([(p.name, p.read_text()) for p in base.iterdir()], [("new", "replacement")])
                remaining = subprocess.check_output(["sudo", "-n", "ls", "-A", "--", str(self.root / ".staging")],
                                                    text=True, timeout=CAPABILITY_TIMEOUT)
                self.assertEqual(remaining, "", r.stdout)
                [step] = json.loads(log.read_text())["steps"]
                self.assertEqual((step["removed"], step.get("kept", {})), (1, {}), r.stdout)

    def test_bazel_overlaps_only_the_configured_number_of_guarded_removals(self) -> None:
        idle = [self.bazel_base(f"idle-{i}", None) for i in range(5)]
        running = self.bazel_base("running", str(os.getpid()))
        held = self.bazel_base("held", None)
        proc = self.fake_proc(os.getpid(), files=(held / "execroot" / "ro" / "f",))
        rm = self.root / "bin" / "rm"
        events = self.root / "unlink-events"
        _ = rm.write_text(f"""#!/usr/bin/python3
import os, pathlib, sys, time
events = pathlib.Path({str(events)!r})
def log(message):
    with events.open("a") as f:
        f.write(message + "\\n")
log("start")
end = time.monotonic() + 3
while events.read_text().splitlines().count("start") < 2:
    if time.monotonic() >= end:
        sys.exit("the second guarded removal did not start")
    time.sleep(0.01)
time.sleep(0.15)
log("end")
os.execv("/usr/bin/rm", ["/usr/bin/rm", *sys.argv[1:]])
""", encoding="utf-8")
        rm.chmod(0o755)
        r = self.clean_fixture("--apply", "bazel", "--bazel-workers=2", proc=proc)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        active = peak = 0
        for event in events.read_text(encoding="utf-8").splitlines():
            active += 1 if event == "start" else -1
            peak = max(peak, active)
        self.assertEqual((active, peak), (0, 2))
        self.assertTrue(all(not p.exists() for p in idle), r.stdout)
        self.assertTrue(held.is_dir(), r.stdout)
        self.assertTrue(running.is_dir(), r.stdout)

    def test_bazel_removal_workers_run_at_nice_19_and_idle_io(self) -> None:
        require_capability(self, ("ionice", "-c3", "true"), "needs idle I/O scheduling")
        bases = [self.bazel_base(f"idle-{i}", None) for i in range(2)]
        rm = self.root / "bin" / "rm"
        priorities = self.root / "worker-priorities"
        _ = rm.write_text(f"""#!/usr/bin/python3
import os, subprocess, sys
worker = os.getppid()
nice = os.getpriority(os.PRIO_PROCESS, worker)
io_class = subprocess.check_output(["ionice", "-p", str(worker)], text=True).strip()
with open({str(priorities)!r}, "a") as f:
    f.write(f"{{nice}} {{io_class}}\\n")
os.execv("/usr/bin/rm", ["/usr/bin/rm", *sys.argv[1:]])
""", encoding="utf-8")
        rm.chmod(0o755)
        r = self.clean_fixture("--apply", "bazel", "--bazel-workers=2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(priorities.read_text(encoding="utf-8").splitlines(), ["19 idle", "19 idle"])
        self.assertTrue(all(not p.exists() for p in bases), r.stdout)

    def test_bazel_removals_continue_and_log_once_when_setting_idle_io_fails(self) -> None:
        bases = [self.bazel_base(f"idle-{i}", None) for i in range(2)]
        ionice = self.root / "bin" / "ionice"
        _ = ionice.write_text("#!/bin/sh\necho 'Operation not permitted' >&2\nexit 1\n", encoding="utf-8")
        ionice.chmod(0o755)
        log = self.root / "clean.jsonl"
        r = self.clean_fixture("--apply", "bazel", "--bazel-workers=2", AGENT_CLEAN_LOG=str(log))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(all(not p.exists() for p in bases), r.stdout)
        warning = "cannot set idle I/O scheduling for Bazel removal workers"
        self.assertEqual(r.stdout.count(warning), 1, r.stdout + r.stderr)
        self.assertEqual(log.read_text(encoding="utf-8").count(warning), 1)

    def test_bazel_worker_checks_server_again_after_chmod_before_rm(self) -> None:
        base = self.bazel_base("idle", None)
        hook = f"""
from pathlib import Path
(Path(path) / "server" / "server.pid.txt").write_text({str(os.getpid())!r})
"""
        proc = self.fake_proc(os.getpid(), files=(self.root / "pressure",))
        with self.after_directory_chmod(hook):
            r = self.clean_fixture("--apply", "bazel", "--bazel-workers=2", proc=proc)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((base / "execroot" / "ro" / "f").is_file(), r.stdout)
        self.assertTrue((base / "server" / "server.pid.txt").is_file(), r.stdout)
        self.assertIn(f"its server, pid {os.getpid()}, runs", r.stdout)

    def test_interrupted_bazel_workers_stop_and_undecided_bases_go_back(self) -> None:
        bases = [self.bazel_base(f"idle-{i}", None) for i in range(3)]
        rm = self.root / "bin" / "rm"
        workers = self.root / "unlink-pids"
        _ = rm.write_text(f"""#!/usr/bin/python3
import fcntl, os, pathlib, signal, sys, time
worker = os.getppid()
cleaner = int(pathlib.Path(f"/proc/{{worker}}/stat").read_text().rsplit(")", 1)[1].split()[1])
with open({str(workers)!r}, "a+") as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    f.seek(0)
    other = f.read()
    f.write(f"{{os.getpid()}}\\n")
    f.flush()
    if other:
        os.kill(cleaner, signal.SIGTERM)
time.sleep(15)
pathlib.Path({str(workers.with_suffix(".finished"))!r}).touch()
sys.exit("the interrupted cleaner did not stop its removals")
""", encoding="utf-8")
        rm.chmod(0o755)
        r = self.clean_fixture("--apply", "bazel", "--bazel-workers=2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("stopped by Terminated", r.stdout)
        pids = workers.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(pids), 2)
        self.assertFalse(workers.with_suffix(".finished").exists(), r.stdout)
        leftovers = subprocess.check_output(
            ["sudo", "-n", "/usr/bin/find", str(self.root / ".staging"), "-mindepth", "1", "-maxdepth", "1", "-printf", "%f\n"],
            text=True, timeout=CAPABILITY_TIMEOUT).splitlines()
        self.assertEqual(len(leftovers), 2)
        self.assertTrue(all(".removing-" in name for name in leftovers), leftovers)
        self.assertTrue(bases[2].is_dir(), r.stdout)

    def test_bazel_parent_kills_rm_if_its_worker_dies(self) -> None:
        base = self.bazel_base("idle", None)
        rm = self.root / "bin" / "rm"
        started = self.root / "rm-started"
        continued = self.root / "rm-continued"
        _ = rm.write_text(f"""#!/usr/bin/python3
import os, pathlib, signal, time
pathlib.Path({str(started)!r}).write_text(str(os.getpid()))
os.kill(os.getppid(), signal.SIGKILL)
time.sleep(3)
pathlib.Path({str(continued)!r}).touch()
""", encoding="utf-8")
        rm.chmod(0o755)
        r = self.clean_fixture("--apply", "bazel", "--bazel-workers=2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        pid = int(started.read_text(encoding="utf-8"))
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            pass
        else:
            try:
                with selectors.DefaultSelector() as selector:
                    _ = selector.register(fd, selectors.EVENT_READ)
                    stopped = selector.select(0.5)
                    if not stopped:
                        _ = selector.select(4)  # let the control finish before fixture cleanup
                    self.assertTrue(stopped, "rm is still running after its worker exited")
            finally:
                os.close(fd)
        self.assertFalse(continued.exists())
        self.assertFalse(base.exists(), r.stdout)

    def test_the_public_cli_cannot_bypass_the_bazel_removal_guards(self) -> None:
        base = self.bazel_base("held", str(os.getpid()))
        r = self.as_root("--remove-staged-bazel", "inf", str(base), str(base), "0", "0")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertTrue(base.is_dir(), r.stdout)

    def bazel_with_unstatable_path(self, mount: str, kind: str = "fd", *,
                                   step: str = "bazel") -> tuple[Path, str, subprocess.CompletedProcess[str]]:
        """Run a cleanup step as root and inject EACCES at one path lookup."""
        if step == "scratch-mktemp":
            scratch = self.root / "scratch"
            base = scratch / "idle.abcD12"
            (base / "execroot" / "ro").mkdir(parents=True)
            (base / "execroot" / "ro" / "f").touch()
            self.env["AGENT_CLEAN_SCRATCH_ROOTS"] = str(scratch)
            self.env["AGENT_CLEAN_TEMP_AGE"] = "0"
        else:
            base = self.bazel_base("unused", None)
        alias = self.root / "alias"
        alias.mkdir()
        held = alias / "entry"
        if mount == "bind":
            held.symlink_to(base / "execroot" / "ro" / "f")
        else:
            _ = held.write_text("open", encoding="utf-8")
        if kind != "fd":
            require_capability(self, ("test", "-w", "/dev/shm"), "needs writable /dev/shm")
            external = tempfile.TemporaryDirectory(dir="/dev/shm")
            self.addCleanup(external.cleanup)
            alias = Path(external.name)
            if step == "scratch-mktemp" and mount == "other":
                # The unrelated filesystem can be a root of another step in this same run.
                self.env["AGENT_CLEAN_BAZEL_ROOTS"] = str(alias)
            held = alias / "entry" if kind in ("map", "view") else alias
            if kind == "view" and mount == "symlink":
                held.symlink_to(base / "execroot" / "ro" / "f")
            elif kind == "map" or (kind == "view" and mount != "missing"):
                _ = held.write_text("entry", encoding="utf-8")
        proc = self.fake_proc(4242, files=(held if kind == "fd" else self.root / "pressure",), cmdline=b"",
                              cwd=held if kind == "cwd" else Path("/"))
        d = proc / "4242"
        own = proc / "self"
        own.mkdir()
        dev = os.stat(base).st_dev
        root_dev = f"{os.major(dev)}:{os.minor(dev)}"
        link = d / "fd" / "3"
        if kind == "fd":
            root_row = f"1 0 {root_dev} / / rw - ext4 /dev/fixture rw\n"
            _ = (own / "mountinfo").write_text(root_row, encoding="utf-8")
            if mount != "unreadable":
                row = (f"2 1 {root_dev} {base} {alias} rw - ext4 /dev/fixture rw\n" if mount == "bind" else
                       f"2 1 0:12345 / {alias} rw - tmpfs tmpfs rw\n")
                _ = (d / "mountinfo").write_text(root_row + row, encoding="utf-8")
            else:
                (d / "mountinfo").mkdir()  # even root cannot read it as a mount table
            (d / "fdinfo").mkdir()
            _ = (d / "fdinfo" / "3").write_text("pos:\t0\nflags:\t0100000\nmnt_id:\t2\nino:\t11\n", encoding="utf-8")
            if mount == "vanishes":
                (d / "fd" / "4").symlink_to(self.root / "pressure")
                _ = (d / "fdinfo" / "4").write_text("pos:\t0\nflags:\t0100000\nmnt_id:\t1\nino:\t12\n", encoding="utf-8")
        else:
            self.assertNotEqual(dev, alias.stat().st_dev, "the fixture needs a distinct filesystem")
            mount_rows = Path("/proc/self/mountinfo").read_bytes()
            if kind == "view":
                # Model a separate namespace using the real mount IDs for the test files. Its
                # fixture table has no overlay backing paths for the scanner to inspect.
                mount_rows = b"".join(
                    row.partition(b" - ")[0] + b" - ext4 fixture rw\n" if b" - overlay " in row else row
                    for row in mount_rows.splitlines(keepends=True)
                )
                (d / "ns").mkdir()
                (d / "ns" / "mnt").symlink_to("mnt:[4242]")
                _ = (d / "environ").write_bytes(os.fsencode(f"FIXTURE_PATH={held}\0"))
            _ = (own / "mountinfo").write_bytes(mount_rows)
            _ = (d / "mountinfo").write_bytes(mount_rows)
            (d / "fdinfo").mkdir()
            fd = os.open(self.root / "pressure", os.O_PATH | os.O_CLOEXEC)
            try:
                _ = (d / "fdinfo" / "3").write_bytes(Path(f"/proc/self/fdinfo/{fd}").read_bytes())
            finally:
                os.close(fd)
            if kind in ("cwd", "root"):
                link = d / kind
                if kind == "root":
                    (d / "root").unlink()
                    (d / "root").symlink_to(held)
            elif kind == "map":
                st = held.stat()
                device = f"{os.major(st.st_dev):x}:{os.minor(st.st_dev):x}"
                _ = (d / "maps").write_text(f"1000-2000 r--p 00000000 {device} {st.st_ino} {held}\n", encoding="utf-8")
                link = d / "map_files" / "1000-2000"
                link.parent.mkdir()
                link.symlink_to(held)
        log = self.root / "run.jsonl"
        prefix = self.root_prefix(AGENT_CLEAN_PROC=str(proc), AGENT_CLEAN_PROC_LINKS="1", AGENT_CLEAN_LOG=str(log))
        # The fault must survive both the initial and post-staging scans; only replace spawning
        # the child, then use its real scan and the same round trip through the scan record.
        code = """
import errno, json, os, runpy, sys
from unittest import mock

script, link, path, kind, mount, base, *args = sys.argv[1:]
m = runpy.run_path(script)
main = m["main"]
m = main.__globals__
m["ROOT_PATH"].value = os.environ.get("AGENT_CLEAN_PATH") or m["ROOT_PATH"].value  # as AS_ROOT does
real_stat, real_open = os.stat, os.open
real_stat_in_root = m["stat_in_root"]

def stat_in_root(root, text):
    if kind == "view" and text == path:
        raise PermissionError(errno.EACCES, "Permission denied", text.lstrip("/"))
    return real_stat_in_root(root, text)

def stat(name, *args, **kwargs):
    if name == link and kind not in ("root", "view"):
        if mount == "vanishes":
            os.unlink(name)
        raise PermissionError(errno.EACCES, "Permission denied", name)
    return real_stat(name, *args, **kwargs)

def open_path(name, *args, **kwargs):
    if name == path and kind != "view":
        raise PermissionError(errno.EACCES, "Permission denied", name)
    return real_open(name, *args, **kwargs)

def reader(scan):
    if mount == "legacy":
        scan.cleanup_root = ""
    m["scan_host"](scan, workers=2)
    state = json.loads(json.dumps(m["scan_state"](scan)))
    m["load_state"](scan, state)

with mock.patch.dict(m, read_in_child=reader, stat_in_root=stat_in_root):
    with mock.patch.object(os, "stat", stat), mock.patch.object(os, "open", open_path):
        if args == ["--apply", "recovery"]:
            staging = os.environ["AGENT_CLEAN_STAGING"]
            os.mkdir(staging, mode=0o700)
            q = m["quarantine_name"](base, staging, "bazel", m["BAZEL_PID_TAG"])
            staged = m["removing_name"](q)
            os.rename(base, staged)
            sys.exit(0 if m["restore_leftovers"]() and not os.path.exists(staged) else 1)
        sys.exit(main(args))
"""
        cmd = [*prefix, sys.executable, "-c", code, str(SCRIPT), str(link), str(held), kind, mount, str(base), "--apply", step]
        return base, str(held), subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)

    def check_staged_recovery_with_unreadable_fd(self, blocker: str = "") -> None:
        # No current cleanup root points at this leftover from an earlier configuration.
        base = self.root / "old-bazel" / "out"
        encoded = base64.urlsafe_b64encode(os.fsencode(base)).decode().rstrip("=")
        staging = Path(self.env["AGENT_CLEAN_STAGING"])
        staged = staging / f"123.removing-fixture.{encoded}"
        payload = staged / "payload"
        staging.mkdir(mode=0o700)
        staged.mkdir()
        payload.touch()
        alias = self.root / "alias"
        alias.hardlink_to(payload)  # the synthetic bind exposes the same device and inode
        other = self.root / "podcert" / "credential-bundle.pem"
        other.parent.mkdir()
        other.touch()
        proc = self.fake_proc(4242, files=(other, self.root / "pressure"), cmdline=b"")
        fake = proc / "4242"
        fd = fake / "fd"
        info = fake / "fdinfo"
        info.mkdir()
        dev = staged.stat().st_dev
        device = f"{os.major(dev)}:{os.minor(dev)}"
        independent = "0:12345" if device != "0:12345" else "0:12346"
        host_row = f"1 0 {device} / / rw - ext4 fixture rw\n"
        mount_row = f"2 1 {independent} / {other.parent} rw - tmpfs tmpfs rw\n"
        (proc / "self").mkdir()
        (proc / "self" / "mountinfo").write_text(host_row, encoding="utf-8")
        (fake / "mountinfo").write_text(host_row + mount_row, encoding="utf-8")
        (info / "3").write_text("pos:\t0\nflags:\t0100000\nmnt_id:\t2\nino:\t11\n", encoding="utf-8")
        (info / "4").write_text("pos:\t0\nflags:\t0100000\nmnt_id:\t1\nino:\t12\n", encoding="utf-8")

        code = """
import errno, os, runpy, sys
from unittest import mock

script, fd, blocker, *args = sys.argv[1:]
m = runpy.run_path(script)["main"].__globals__
real_stat, real_listdir = os.stat, os.listdir

def stat(path, *args, **kwargs):
    if path in (fd + "/3", fd + "/6"):
        raise PermissionError(errno.EACCES, "Permission denied", path)
    return real_stat(path, *args, **kwargs)

def listdir(path):
    if blocker == "unlistable" and path == fd:
        raise PermissionError(errno.EACCES, "Permission denied", path)
    return real_listdir(path)

with mock.patch.dict(m, ROOT=True, READER=[*sys.orig_argv[:3], script, fd, blocker, "--read-proc"]), \\
     mock.patch.object(os, "stat", stat), mock.patch.object(os, "listdir", listdir):
    sys.exit(m["main"](args) if args else (0 if m["restore_leftovers"]() else 1))
"""

        log = self.root / "run.jsonl"

        def recover(fault: str = "", *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-c", code, str(SCRIPT), str(fd), fault, *args], text=True,
                                  capture_output=True, timeout=30, check=False,
                                  env={**self.env, "AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_PROC_LINKS": "1",
                                       "AGENT_CLEAN_MIN_PROCESSES": "1", "AGENT_CLEAN_MIN_FDS": "1",
                                       "AGENT_CLEAN_PROC_WORKERS": "2", "AGENT_CLEAN_LOG": str(log)})

        if blocker:
            if blocker == "same-device":
                (info / "3").write_text("pos:\t0\nflags:\t0100000\nmnt_id:\t1\nino:\t11\n", encoding="utf-8")
            elif blocker == "bind":
                (fake / "mountinfo").write_text(
                    host_row + mount_row + f"3 1 {device} {payload} {alias} rw - ext4 fixture rw\n",
                    encoding="utf-8")
                (fd / "5").symlink_to(alias)
                (info / "5").write_text(f"pos:\t0\nflags:\t0100000\nmnt_id:\t3\nino:\t{payload.stat().st_ino}\n",
                                        encoding="utf-8")
            elif blocker in ("btrfs", "named"):
                target = alias if blocker == "btrfs" else payload
                fs = "btrfs" if blocker == "btrfs" else "tmpfs"
                (fd / "3").unlink()
                (fd / "3").symlink_to(target)
                # mountinfo can report the superblock device, not the subvolume's stat device.
                (fake / "mountinfo").write_text(
                    host_row + f"2 1 {independent} {payload} {target} rw - {fs} fixture rw\n", encoding="utf-8")
            held = recover(blocker)
            self.assertTrue(payload.is_file(), held.stdout + held.stderr)
            self.assertIn("a process holds" if blocker == "bind" else "the read of /proc is not complete",
                          held.stdout)
            if blocker == "same-device":
                (info / "3").write_text("pos:\t0\nflags:\t0100000\nmnt_id:\t2\nino:\t11\n", encoding="utf-8")
            elif blocker == "bind":
                (fd / "5").unlink()
            elif blocker in ("btrfs", "named"):
                (fd / "3").unlink()
                (fd / "3").symlink_to(other)
                (fake / "mountinfo").write_text(host_row + mount_row, encoding="utf-8")
        # A second descriptor for the same file is a second diagnostic, not a second filesystem.
        (fd / "6").symlink_to(other)
        (info / "6").write_bytes((info / "3").read_bytes())
        # Release only the blocker; the unreadable foreign file is still open.
        free = recover("", "--apply", "docker-volumes")
        self.assertEqual(free.returncode, 0, free.stdout + free.stderr)
        self.assertFalse(staged.exists(), free.stdout)
        self.assertIn(f"passed over {str(other)!r}", free.stdout)
        passed_over = free.stdout.count("staging recovery: passed over ")
        self.assertEqual(passed_over, 2, free.stdout)
        record = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual(record["passed_over_count"], passed_over, record)

    def test_staged_recovery_passes_over_a_denied_fd_on_another_device(self) -> None:
        self.check_staged_recovery_with_unreadable_fd()

    def test_staged_recovery_keeps_a_denied_fd_on_its_device(self) -> None:
        self.check_staged_recovery_with_unreadable_fd("same-device")

    def test_staged_recovery_keeps_an_unlistable_fd_table(self) -> None:
        self.check_staged_recovery_with_unreadable_fd("unlistable")

    def test_staged_recovery_keeps_a_bind_of_a_staged_inode(self) -> None:
        self.check_staged_recovery_with_unreadable_fd("bind")

    def test_staged_recovery_keeps_a_denied_btrfs_alias_with_a_different_mount_device(self) -> None:
        self.check_staged_recovery_with_unreadable_fd("btrfs")

    def test_staged_recovery_keeps_a_denied_path_that_names_the_staged_payload(self) -> None:
        self.check_staged_recovery_with_unreadable_fd("named")

    def test_staged_recovery_passes_over_a_denied_view_lookup_on_another_device(self) -> None:
        _, held, r = self.bazel_with_unstatable_path("other", "view", step="recovery")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"passed over {held!r}", r.stdout)

    def test_bazel_passes_over_a_denied_fd_on_another_device(self) -> None:
        base, held, r = self.bazel_with_unstatable_path("other")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(base.exists(), r.stdout)
        self.assertIn("passed over", r.stdout)
        self.assertIn(held, r.stdout)
        line = json.loads((self.root / "run.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(line["steps"][0]["removed"], 1)
        self.assertTrue(any(held in saved for saved in line["steps"][0]["passed_over"]), line)
        self.assertEqual(line["passed_over_count"], len(line["steps"][0]["passed_over"]), line)

    def test_bazel_passes_over_a_denied_cwd_on_another_device(self) -> None:
        base, held, r = self.bazel_with_unstatable_path("other", "cwd")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(base.exists(), r.stdout)
        self.assertTrue(any("passed over" in line and held in line for line in r.stdout.splitlines()), r.stdout)

    def test_bazel_passes_over_a_denied_map_on_another_device(self) -> None:
        base, held, r = self.bazel_with_unstatable_path("other", "map")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(base.exists(), r.stdout)
        self.assertTrue(any("passed over" in line and held in line for line in r.stdout.splitlines()), r.stdout)

    def test_bazel_passes_over_a_denied_root_name_on_another_device(self) -> None:
        base, held, r = self.bazel_with_unstatable_path("other", "root")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(base.exists(), r.stdout)
        self.assertTrue(any("passed over" in line and held in line for line in r.stdout.splitlines()), r.stdout)

    def test_bazel_cannot_pass_over_a_denied_fd_on_a_bind_of_its_device(self) -> None:
        base, _, r = self.bazel_with_unstatable_path("bind")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(base.is_dir(), r.stdout)
        self.assertIn("the read of /proc is not complete", r.stdout)

    def test_bazel_cannot_pass_over_a_denied_fd_without_mountinfo(self) -> None:
        base, _, r = self.bazel_with_unstatable_path("unreadable")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(base.is_dir(), r.stdout)
        self.assertIn("the read of /proc is not complete", r.stdout)

    def test_bazel_rereads_a_process_when_a_denied_fd_closes_during_the_lookup(self) -> None:
        base, _, r = self.bazel_with_unstatable_path("vanishes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(base.exists(), r.stdout)
        self.assertNotIn("passed over", r.stdout)

    def test_bazel_passes_over_a_denied_view_lookup_on_another_device(self) -> None:
        base, held, r = self.bazel_with_unstatable_path("other", "view")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(base.exists(), r.stdout)
        self.assertTrue(any("passed over" in line and held in line for line in r.stdout.splitlines()), r.stdout)

    def test_bazel_cannot_pass_over_a_denied_view_lookup_through_a_symlink_to_its_device(self) -> None:
        base, _, r = self.bazel_with_unstatable_path("symlink", "view")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(base.is_dir(), r.stdout)
        self.assertIn("cannot be looked up in its view", r.stdout)

    def test_bazel_cannot_pass_over_a_denied_view_lookup_that_does_not_reach_the_file(self) -> None:
        base, _, r = self.bazel_with_unstatable_path("missing", "view")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(base.is_dir(), r.stdout)
        self.assertIn("cannot be looked up in its view", r.stdout)

    def test_scratch_mktemp_passes_over_a_denied_view_lookup_on_another_device(self) -> None:
        base, held, r = self.bazel_with_unstatable_path("other", "view", step="scratch-mktemp")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(base.exists(), r.stdout)
        self.assertTrue(any("scratch-mktemp: passed over" in line and held in line for line in r.stdout.splitlines()), r.stdout)
        self.assertIn("is outside the roots for this step", r.stdout)

    def test_scratch_mktemp_keeps_a_denied_view_lookup_through_a_symlink_to_its_device(self) -> None:
        base, _, r = self.bazel_with_unstatable_path("symlink", "view", step="scratch-mktemp")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(base.is_dir(), r.stdout)
        self.assertIn("cannot be looked up in its view", r.stdout)

    def test_scratch_mktemp_legacy_reader_does_not_pass_over_a_denied_view_lookup(self) -> None:
        base, _, r = self.bazel_with_unstatable_path("legacy", "view", step="scratch-mktemp")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(base.is_dir(), r.stdout)
        self.assertIn("cannot be looked up in its view", r.stdout)

    @unittest.skipIf(IS_ROOT, "root reads every file")
    def test_bazel_keeps_an_output_base_whose_pid_file_cannot_be_read(self) -> None:
        base = self.bazel_base("hidden", "1")
        (base / "server" / "server.pid.txt").chmod(0)
        r = self.clean_fixture("bazel")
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
        proc = self.fake_proc(4242, files=(outs["b"] / "v2" / "db",))
        r = self.clean_fixture("--apply", "buck2", proc=proc)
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
        proc = self.fake_proc(4242, cwd=trees / "held", files=(self.root / "pressure",))
        fixture = {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees), "AGENT_CLEAN_PROC": str(proc)}
        r = self.clean("worktrees", **fixture)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ("branch", "clean", "detached", "dirty"):
            self.assertIn(f"would remove {trees}/{name}", r.stdout)
        self.assertIn(f"keep {trees}/held: a process holds {trees}/held", r.stdout)
        if IS_ROOT:
            r = self.launch([*script_argv(), "--apply", "worktrees"], env={**self.env, **fixture})
        else:
            r = self.launch(self.root_command("--apply", "worktrees", **fixture), env={"PATH": os.defpath, "LC_ALL": "C"})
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
        self.assertIn("root is not absolute: AGENT_CLEAN_BUCK_ROOTS contains 'src'", r.stdout + r.stderr)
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
# A removing run still going (InProcess.live_run): the script loaded as a module in a process of its
# own, which takes an flock on its lock, stages each directory it is given with the script's own names
# (quarantine_name, stage; mark_removal for one marked), prints those names as one JSON line, and holds
# all of it until its stdin closes.
LIVE_RUN = """
import fcntl, importlib.machinery, json, os, sys, types
script, lock, staging, items = sys.argv[1:]
loader = importlib.machinery.SourceFileLoader("agent_clean", script)
m = types.ModuleType(loader.name)
m.__file__ = script
loader.exec_module(m)
fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
names = []
for step, path, marked in json.loads(items):
    q = m.quarantine_name(path, staging, step, m.BAZEL_PID_TAG if step in m.BAZEL_STEPS else "")
    m.stage(path, os.path.dirname(path), staging, q)
    names.append(m.mark_removal(q) if marked else q)
print(json.dumps(names), flush=True)
sys.stdin.read()
"""


def child_ready(test: unittest.TestCase, child: subprocess.Popen[Any]) -> str:
    """Read one readiness line without an unbounded pipe read."""
    assert child.stdout is not None
    deadline = time.monotonic() + CHILD_SECONDS
    line = bytearray()
    with selectors.DefaultSelector() as ready:
        _ = ready.register(child.stdout, selectors.EVENT_READ)
        while not line.endswith(b"\n"):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not ready.select(remaining):
                test.fail(f"fixture process {child.pid} did not send its readiness line in {CHILD_SECONDS}s")
            byte = os.read(child.stdout.fileno(), 1)
            if not byte:
                break
            line.extend(byte)
    return line.decode().strip()


def fixture_scan(m: Any, *pids: int) -> Any:
    """Read the real kernel records for the fixture's processes, not every process on this box."""
    # The collector refuses an incomplete /proc view that omits itself.
    wanted = {str(os.getpid()), *(str(pid) for pid in pids)}
    listdir = os.listdir

    def listed(path: Any = ".") -> Any:
        entries = listdir(path)
        return [pid for pid in entries if pid in wanted] if path == m.PROC else entries

    scan = m.Scan()
    with mock.patch.object(m.os, "listdir", new=listed):
        m.scan_host(scan)
    scan.finish()
    return scan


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
    require_capability(test, SUDO_PROBE, "needs a second mount of the test's filesystem, or `sudo -n` to make one")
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


@final
class SkewedClock:
    """The time module, with a monotonic clock that stands still but for what a test moves it on
    (SKEW), so a read of /proc can take minutes in none, and a loaded machine moves no time a test
    asserts; patched in as a loaded script's `time`. Its sleep moves the clock on and returns at
    once, then calls WOKEN when a test gave one."""

    def __init__(self, woken: Callable[[], None] | None = None) -> None:
        self.base = time.monotonic()
        self.skew = 0.0
        self.woken = woken

    def monotonic(self) -> float:
        return self.base + self.skew

    def sleep(self, seconds: float) -> None:
        self.skew += seconds
        if self.woken is not None:
            self.woken()

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def mapped_line(address: str, target: Path, name: str | Path | None = None) -> str:
    """A maps row with the real device and inode of the object reached by its map_files link."""
    st = os.stat(target)
    return (f"{address} r--p 0 {os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x} "
            f"{st.st_ino} {target if name is None else name}\n")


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
        # ROOT is set: the script's commands are found on AGENT_CLEAN_PATH, here the stubs first (command_env).
        path = f"{stubs}:{os.environ['PATH']}"
        env = mock.patch.dict(os.environ, {"PATH": path, "AGENT_CLEAN_PATH": path, "STUB_LOG": str(self.log),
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

    def test_logging_a_docker_failure_does_not_turn_it_into_a_budget_stop(self) -> None:
        step = self.m.Step("docker", True)
        spent = False
        say = self.m.say

        def slow_journal(line: str) -> None:
            nonlocal spent
            if "error from daemon" in line:
                spent = True  # the deadline passes while the journal writes the diagnostic
            say(line)

        result = subprocess.CompletedProcess(["docker", "builder", "prune"], 1, "", "error from daemon")
        with mock.patch.object(self.m, "run", return_value=result) as run, \
                mock.patch.object(self.m.BUDGET, "spent", side_effect=lambda: spent), \
                mock.patch.object(self.m, "say", side_effect=slow_journal), contextlib.redirect_stdout(io.StringIO()):
            self.m.step_docker(step)
        self.assertFalse(step.ok)
        self.assertEqual(run.call_count, 1)

    def test_docker_image_commands_have_current_progress_labels(self) -> None:
        real_run = self.m.run
        progress: list[tuple[str, str]] = []
        image = {"Id": "sha256:old", "Created": OLD, "RepoTags": [], "RepoDigests": []}

        def run(args: list[str], **kwargs: Any) -> Any:
            command = " ".join(args[1:3])
            if command in ("builder prune", "image prune", "ps -aq", "image rm"):
                progress.append((command, self.m.DOING.what))
            return real_run(args, **kwargs)

        step = self.m.Step("docker", True)
        env = {"STUB_DOCKER_IMAGES": "sha256:old", "STUB_DOCKER_IMAGES_JSON": json.dumps([image])}
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "run", side_effect=run), \
                contextlib.redirect_stdout(io.StringIO()):
            self.m.step_docker(step)
        self.assertTrue(step.ok)
        self.assertEqual(self.calls("image rm"), ["image rm sha256:old"])
        self.assertEqual(progress, [("builder prune", "docker: pruning build cache"),
                                    ("image prune", "docker: pruning dangling images"),
                                    ("ps -aq", "docker: finding unused old images"),
                                    ("image rm", "docker: removing old images")])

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

    def test_volume_rm_reports_a_timeout_or_a_launch_error(self) -> None:
        _ = self.volume("idle3", 3)
        real_run = subprocess.run
        args = ["docker", "volume", "rm", "idle3"]
        for failure, expected in (
            (subprocess.TimeoutExpired(args, 600), "timed out after 600 s"),
            (OSError(errno.EACCES, "Permission denied", "docker"),
             "could not start: [Errno 13] Permission denied: 'docker'"),
        ):
            with self.subTest(failure=failure):
                def run(command: list[str], **kwargs: Any) -> Any:
                    if command == args:
                        raise failure
                    return real_run(command, **kwargs)

                with mock.patch.object(subprocess, "run", side_effect=run):
                    step, said = self.run_step(True)
                self.assertFalse(step.ok)
                self.assertIn(f"keep volume idle3: docker volume rm failed: {expected}", said)

    def test_volume_docker_queries_replace_the_file_walk_progress(self) -> None:
        _ = self.volume("idle3", 3)
        real_run = self.m.run
        progress: list[str] = []

        def run(args: list[str], **kwargs: Any) -> Any:
            if args[:2] == ["docker", "volume"]:
                progress.append(self.m.DOING.what)
            return real_run(args, **kwargs)

        with mock.patch.object(self.m, "run", side_effect=run):
            step, said = self.run_step(True)
        self.assertTrue(step.ok, said)
        self.assertEqual(progress, ["docker-volumes: listing unused volumes",
                                    "docker-volumes: inspecting volumes",
                                    "docker-volumes: checking whether volume idle3 is still unused",
                                    "docker-volumes: removing volume idle3"])

    def test_failed_steps_alert_with_the_first_cause_and_failure_count(self) -> None:
        for name in ("a-fails", "b-fails", "c-kept"):
            _ = self.volume(name, 3)
        env = {"STUB_DOCKER_DANGLING": "a-fails b-fails c-kept",
               "STUB_DOCKER_VOLUMES_JSON": json.dumps(self.volumes),
               "STUB_DOCKER_RM_FAIL": "a-fails b-fails", "STUB_DOCKER_IN_USE": "c-kept",
               "STUB_DOCKER_FAIL": "ps-a", "AGENT_CLEAN_NOTIFY": "1", "AGENT_CLEAN_DISKS": ""}
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "alerted", return_value="") as post, \
                contextlib.redirect_stdout(io.StringIO()):
            code = self.m.run_steps(["docker-volumes", "docker"], True, [], True, time.time(), {})
        self.assertEqual(code, 1)
        self.assertEqual(post.call_count, 1)
        summary = post.call_args.args[1]
        self.assertIn("docker-volumes (docker volume rm failed: Error response from daemon: "
                      "remove a-fails: input/output error (volume a-fails); 2 failures)", summary)
        self.assertIn("docker (docker ps -a failed: stub docker: ps-a failed; 1 failure)", summary)
        self.assertNotIn("b-fails", summary)
        self.assertNotIn("c-kept", summary)

    def test_a_long_first_cause_leaves_room_for_later_failed_steps(self) -> None:
        staged = self.root / ("s" * 220)
        destination = self.root / ("d" * 160)
        staged.mkdir()
        destination.mkdir()

        def put_back(step: Any) -> None:
            cause = self.m.restore(str(staged), str(destination))
            self.assertIsNotNone(cause)
            step.fail(cause)

        def fail_query(step: Any) -> None:
            raise OSError(f"{step.name} could not read the mount table: {'x' * 600}")

        env = {"AGENT_CLEAN_NOTIFY": "1", "AGENT_CLEAN_DISKS": ""}
        with mock.patch.dict(os.environ, env), \
                mock.patch.dict(self.m.STEPS, {"session-tmp": put_back, "docker": fail_query}), \
                mock.patch.object(self.m, "alerted", return_value="") as post, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = self.m.run_steps(["session-tmp", "docker"], False, [], True, time.time(), {})
        self.assertEqual(code, 1)
        summary = post.call_args.args[1]
        self.assertIn("session-tmp (cannot restore staged directory: File exists", summary)
        self.assertIn("docker (OSError: docker could not read the mount table:", summary)
        self.assertEqual(summary.count("; 1 failure)"), 2)
        self.assertIn("`journalctl -u agent-clean`", summary)
        self.assertLessEqual(len(summary), 600)

    def test_the_same_guard_failure_fits_in_one_alert_for_all_steps(self) -> None:
        guarded = ["go-caches", "bazel", "buck2", "worktrees", "session-tmp", "scratch-mktemp", "stale-tmp"]
        scan = self.m.Scan()
        scan.finish()
        env = {"AGENT_CLEAN_NOTIFY": "1", "STUB_DOCKER_FAIL": "ps-a volume-ls"}
        with mock.patch.dict(os.environ, env), mock.patch.dict(self.m.STEPS, dict.fromkeys(guarded, self.m.live_read)), \
                mock.patch.object(self.m, "scan_processes", return_value=scan), \
                mock.patch.object(self.m, "box_uid", return_value=1000), \
                mock.patch.object(self.m, "free_space", return_value={"/mnt/scratch": (0, 1), "/mnt/nvme": (0, 1)}), \
                mock.patch.object(self.m, "alerted", return_value="") as post, contextlib.redirect_stdout(io.StringIO()):
            code = self.m.run_steps([*guarded, "docker", "docker-volumes"], False, [], True, time.time(), {})
        self.assertEqual(code, 1)
        self.assertEqual(post.call_count, 1)
        summary = post.call_args.args[1]
        self.assertIn("go-caches, bazel, buck2, worktrees, session-tmp, scratch-mktemp, stale-tmp "
                      "(the read of /proc is blind: under ", summary)
        self.assertIn("; 1 failure each)", summary)
        self.assertIn("docker (docker ps -a failed: stub docker: ps-a failed; 1 failure)", summary)
        self.assertIn("docker-volumes (docker volume ls failed: stub docker: volume-ls failed; 1 failure)", summary)
        self.assertIn("/mnt/scratch 0 GiB free; /mnt/nvme 0 GiB free", summary)

    def test_a_crowded_alert_prioritizes_distinct_failure_causes(self) -> None:
        # Every step that reads /proc fails on it; gocache-trim reads none, and docker-volumes fails below.
        steps = [self.m.Step(name, False) for name in self.m.STEPS if name not in ("docker-volumes", "gocache-trim")]
        for pid, step in enumerate(steps, 100):
            step.fail(f"could not read process map for {pid}")
        volume_step = self.m.Step("docker-volumes", False)
        with mock.patch.dict(os.environ, {"PATH": str(self.root / "missing"), "AGENT_CLEAN_PATH": str(self.root / "missing")}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.m.step_docker_volumes(volume_step)
        with mock.patch.object(self.m, "alerted", return_value="") as post, \
                mock.patch.object(socket, "gethostname", return_value="test-devbox"), contextlib.redirect_stdout(io.StringIO()):
            _ = self.m.notice([*steps, volume_step], False, ["/mnt/nvme 1 GiB free", "/mnt/scratch 2 GiB free"], 300,
                              "/var/lib/agent-clean/log.jsonl", time.time())
        summary = post.call_args.args[1]
        for pid, step in enumerate(steps, 100):
            self.assertIn(f"{step.name} (could not read process map for {pid}; 1×)", summary)
        self.assertIn("docker-volumes (could not start: [Errno 2]", summary)
        self.assertIn("2 disks under 300 GiB", summary)
        self.assertIn("`journalctl -u agent-clean`", summary)
        self.assertLessEqual(len(summary), 600)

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

        with mock.patch.object(m, "net_namespace", ns), mock.patch.object(m, "add_unix_sockets", add_unix):
            scan = fixture_scan(m, *(kid.pid for kid in kids))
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
            if path == m.PROC:
                wanted = {str(os.getpid()), str(kid.pid), *(str(j.pid) for j in joiners)}
                return [entry for entry in real_listdir(path) if entry in wanted]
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
        pid = str(os.getpid())
        tasks = os.path.join(m.PROC, pid, "task")
        me = os.path.join(tasks, pid)

        def listdir(path: Any = ".") -> list[str]:
            self.assertIn(path, (m.PROC, tasks))
            return [pid]

        def leaving(task: str) -> bool:
            self.assertEqual(task, me)
            raise OSError(errno.EIO, "Input/output error", task)

        with mock.patch.object(m, "net_namespace", return_value=FAKE_NS), \
                mock.patch.object(m, "leaving", leaving), mock.patch.object(m.os, "listdir", side_effect=listdir):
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

        with mock.patch.object(m, "net_namespace", ns), mock.patch.object(m, "start_time", start), \
                mock.patch.object(m, "add_unix_sockets", add):
            scan = fixture_scan(m, kid.pid)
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
        # On sami-devbox on 2026-12-19 a dockerd thread seen in a container's namespace had gone back
        # by the time its table was read, and scratch-mktemp stopped (INFRA-9309). The threads in the
        # namespace now are looked up, and its table read through one of them.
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
        # A manual run on main at 14:12Z stopped session-tmp and scratch-mktemp on "cannot read the unix
        # sockets of net:[4026560659]: /proc/1952738/task/1952738 left it, and no thread is in it now".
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

        with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m, "ROOT", True), \
                mock.patch.object(m, "mountinfo", side_effect=lambda path, **kw: (
                    [] if path == f"/proc/{kid.pid}/mountinfo" else real_mountinfo(path, **kw))):
            scan = fixture_scan(m, kid.pid)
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

            with mock.patch.object(m, "live_dir", side_effect=stale_then_real):
                scan = fixture_scan(m, kid.pid)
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

    def test_a_map_retry_keeps_the_process_mounts_in_the_final_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            host = Path(tmp) / "host"
            mounted = host / "held"
            mounted.mkdir(parents=True)
            (proc / "self").mkdir(parents=True)
            (proc / "net").mkdir()
            _ = (proc / "self" / "mountinfo").write_text(
                "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
                f"2 1 259:3 / {host} rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            _ = (proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
            process = proc / "4242"
            (process / "ns").mkdir(parents=True)
            (process / "ns" / "mnt").symlink_to("mnt:[7]")
            (process / "root").symlink_to("/")
            _ = (process / "stat").write_text("4242 (fixture) S 1 1 1\n", encoding="utf-8")
            _ = (process / "mountinfo").write_text(
                "10 9 8:1 / / rw - ext4 /dev/sda1 rw\n"
                "11 10 259:3 /held /workspace rw - ext4 /dev/nvme0n3 rw\n", encoding="utf-8")
            env = {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_PROC_LINKS": "",
                   "AGENT_CLEAN_STALE_ROOTS": str(host)}
            with mock.patch.dict(os.environ, env):
                m = load_agent_clean()
            for workers in (1, 4):
                attempts: list[int] = []

                def read(*_args: Any, **_kwargs: Any) -> None:
                    attempts.append(1)
                    if len(attempts) == 1:
                        raise m.MapRace("mapping vanished")

                scan = m.Scan()
                with mock.patch.object(m, "read_whole", side_effect=read):
                    m.scan_host(scan, workers=workers)
                scan.finish()
                self.assertEqual(len(attempts), 2)
                self.assertEqual(scan.problems, [])
                self.assertIn(str(mounted), scan.held)

    @staticmethod
    def fake_view_process(proc: Path, leader_mounts: str, worker_mounts: str, worker_cwd: str) -> None:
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
        _ = (d / "comm").write_text("fixture\n", encoding="utf-8")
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
                    elif not problem:  # every inode's reason is a live path to that inode
                        for identity, why in scan.inodes.items():
                            with self.subTest(identity=identity, why=why):
                                try:
                                    reached = os.stat(why)
                                except OSError as error:
                                    self.fail(f"inode reason is not a live path: {why!r}: {error}")
                                self.assertEqual((reached.st_dev, reached.st_ino), identity, why)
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
            _ = maps.write_text(mapped_line("00001000-00002000", other) +
                                mapped_line("00005000-00006000", second), encoding="utf-8")
            real_stat = os.stat
            moved: list[bool] = []

            def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(d / "map_files" / "5000-6000") and not moved:  # 1000-2000 read already
                    moved.append(True)
                    (d / "map_files" / "1000-2000").unlink()
                    (d / "map_files" / "1000-2000").symlink_to(dead / "inside")  # mapped over it
                    _ = maps.write_text(mapped_line("00001000-00002000", dead / "inside") +
                                        mapped_line("00005000-00006000", second), encoding="utf-8")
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
            _ = maps.write_text(mapped_line("00001000-00002000", dead / "inside", other), encoding="utf-8")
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
                    _ = maps.write_text(mapped_line("00005000-00006000", dead / "inside", other), encoding="utf-8")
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
        # sami-devbox, the dry run of 55585ab7: scratch-mktemp stopped at entry 46 of 8,538 on "could
        # not be read whole: [Errno 36] File name too long: /proc/2363504/fd/1999", an fd open on a
        # directory whose path is over PATH_MAX, which readlink cannot give. Its object is held by the
        # device and inode a stat through the fd link reaches now, and the read goes on.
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
            scan = fixture_scan(m, p.pid)
            self.assertEqual([q for q in scan.problems if str(p.pid) in q], [])
            self.assertIn((deep.st_dev, deep.st_ino), scan.inodes)

    def test_a_map_that_vanishes_counts_while_any_thread_of_the_process_lives(self) -> None:
        # A mapped link belongs to the process, not its leader: a live worker makes three
        # vanishing looks unsettled, while an unmapped range permits a fresh whole read.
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
            _ = (worker / "maps").write_text(mapped_line("00001000-00002000", live), encoding="utf-8")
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
                        Path(target).unlink(missing_ok=True)
                        _ = (worker / "maps").write_text("", encoding="utf-8")
                    raise FileNotFoundError(2, "No such file or directory", target)
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "stat", side_effect=stat):
                m.scan_host(scan)
            scan.finish()
            if unmapped:
                self.assertEqual(scan.problems, [])
            else:
                self.assertEqual(scan.problems, [])
                self.assertTrue(any("4242" in line and "3 attempts" in line for line in scan.unsettled),
                                scan.unsettled)
                st = os.stat(live)
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_a_process_that_changes_while_it_is_read_is_read_again_whole(self) -> None:
        # Sol's check of ca9067a1: when a map's range was gone on its check, the read only asked whether
        # it was unmapped, and never read what replaced it: the same file mapped again at another
        # range under a name that is not its own, or a new image after an exec. Now such a process is
        # read again whole (executable, every thread's working directory and root, fds, maps, each
        # checked afresh). If three map reads race, the read retains every object those reads showed
        # and reports the process as unsettled.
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
                stable = mapped_line("000f0000-000f1000", pack) if case in GIT else ""
                first_target = live if case == "remapped" else old_image
                _ = (worker / "maps").write_text(stable + mapped_line("00001000-00002000", first_target, named),
                                                 encoding="utf-8")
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
                        p.unlink(missing_ok=True)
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
                        stable = mapped_line("000f0000-000f1000", pack) if case in GIT else ""
                        row = mapped_line(f"{start:08x}-{start + 0x1000:08x}", target, named)
                        _ = (worker / "maps").write_text(stable + row, encoding="utf-8")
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
                else:
                    self.assertEqual(moves[0], 3)
                    self.assertEqual(scan.problems, [])
                    self.assertTrue(any("4242" in line and "3 attempts" in line for line in scan.unsettled),
                                    scan.unsettled)
                    st = os.stat(pack)
                    self.assertIn((st.st_dev, st.st_ino), scan.inodes)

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

    def test_a_foreign_file_resolves_each_distinct_host_spelling_once_per_observation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "viewroot" / "workspace"
            workspace.mkdir(parents=True)
            path, alias = workspace / "file", Path(tmp) / "alias"
            first, second = workspace / "first", workspace / "second"
            first.touch()
            second.touch()
            path.symlink_to(first)
            alias.symlink_to(path)
            m = self.scratch_view_module(tmp, workspace, b"tool\0")
            to_host, names_of = m.MountSpaces.to_host, m.Scan.names_of
            resolved: list[str] = []

            def host_paths(spaces: Any, view: Any, name: str) -> list[str]:
                if name == "/workspace/file":
                    return [str(path), str(alias)]
                return to_host(spaces, view, name)

            def observe(_scan: Any, _d: str, _src: str, _pid: str, add: Callable[..., None], *args: Any) -> None:
                add(str(path), "file")
                path.unlink()
                path.symlink_to(second)
                add(str(path), "file")

            def resolve(scan: Any, spelling: str, through: str,
                        link: str | None, info: str | None) -> Any:
                if spelling in (str(path), str(alias)):
                    resolved.append(spelling)
                return names_of(scan, spelling, through, link, info)

            scan = m.Scan()
            with mock.patch.object(m, "read_whole", side_effect=observe), \
                    mock.patch.object(m.MountSpaces, "to_host", host_paths), \
                    mock.patch.object(m.Scan, "names_of", resolve):
                m.scan_host(scan)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertIn(str(alias), scan.held)
            self.assertEqual(resolved.count(str(alias)), 2)
            self.assertEqual(resolved.count(str(path)), 2)
            for target in (first, second):
                st = target.stat()
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)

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
            _ = (d / "maps").write_text(mapped_line("00001000-00002000", chrome) +
                                        mapped_line("00003000-00004000", chrome) +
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
            _ = (d / "maps").write_text(mapped_line("00001000-00002000", chrome), encoding="utf-8")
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

    def scan_named_fd(self, source: str, text: str, number: str, fault: str = "", *,
                      foreign: bool = False) -> tuple[Any, Any, Path]:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        root = Path(tmpdir.name)
        staged = root / "staged"
        staged.mkdir()
        payload = staged / "payload"
        payload.touch()
        proc = self.real_mount_proc(root / "proc", Path("/"), Path("/dev/null"), self.real_mount_id(payload))
        process = proc / "4242"
        if foreign:
            for at in (process, process / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "pid").symlink_to("pid:[4026532999]")
        (process / "fd" / "3").unlink()
        (process / "fdinfo" / "3").unlink()
        names = process / source
        names.write_bytes(os.fsencode(text) + b"\0")
        link = process / "fd" / number
        real_readlink, real_listdir = os.readlink, os.listdir
        table_listed = False

        def listdir(path: Any) -> list[str]:
            nonlocal table_listed
            if path == str(link.parent):
                table_listed = True
            return real_listdir(path)

        def open_path(path: Any, *args: Any, **kwargs: Any) -> Any:
            # Model an fd opened just after the table read. Only reading the named fd can see it.
            if path == str(names) and fault != "closed" and not link.is_symlink():
                self.assertTrue(table_listed, "the fixture's fd must appear after the ordinary fd scan")
                link.symlink_to(payload)
                (process / "fdinfo" / number).write_text(f"mnt_id:\t{self.real_mount_id(payload)}\n")
            return open(path, *args, **kwargs)

        def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
            if fault == "unreadable" and path == str(link):
                raise OSError(errno.EIO, "fixture cannot read fd", path)
            return real_readlink(path, *args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_PROC_LINKS": "1"}):
            m = load_agent_clean()
        scan = m.Scan()
        scan.recovery_stagings = (str(staged),)
        with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "open", open_path, create=True), \
                mock.patch.object(m.os, "readlink", readlink), mock.patch.object(m.os, "listdir", listdir), \
                mock.patch.object(m, "proc_numbers", return_value=None):
            m.scan_host(scan)
        scan.finish()
        return m, scan, staged

    def test_named_fd_in_argv_keeps_a_staged_directory(self) -> None:
        m, scan, staged = self.scan_named_fd("cmdline", "/dev/fd/3#asset", "3")
        self.assertEqual(scan.problems, [])
        self.assertIsNotNone(walk_held(m, staged, scan))

    def test_named_fd_in_environment_keeps_a_staged_directory(self) -> None:
        m, scan, staged = self.scan_named_fd("environ", "INPUT=/proc/self/fd/0", "0")
        self.assertEqual(scan.problems, [])
        self.assertIsNotNone(walk_held(m, staged, scan))

    def test_named_fd_aliases_keep_a_staged_directory(self) -> None:
        for path, number in (("/proc/thread-self/fd/3#asset", "3"), ("/dev/stdin#in", "0"),
                             ("/dev/stdout#out", "1"), ("/dev/stderr#err", "2")):
            with self.subTest(path=path):
                m, scan, staged = self.scan_named_fd("cmdline", path, number, foreign=True)
                self.assertEqual(scan.problems, [])
                self.assertIsNotNone(walk_held(m, staged, scan))

    def test_named_fd_that_is_closed_holds_nothing(self) -> None:
        m, scan, staged = self.scan_named_fd("cmdline", "/dev/fd/3#asset", "3", "closed")
        self.assertEqual(scan.problems, [])
        self.assertIsNone(walk_held(m, staged, scan))

    def test_named_fd_that_is_unreadable_makes_the_scan_incomplete(self) -> None:
        _, scan, _ = self.scan_named_fd("cmdline", "/dev/fd/3#asset", "3", "unreadable")
        self.assertTrue(any("fixture cannot read fd" in problem and "/4242/fd/3" in problem
                            for problem in scan.problems), scan.problems)

    def test_unplaceable_procfs_path_in_this_namespace_makes_the_scan_incomplete(self) -> None:
        _, scan, _ = self.scan_named_fd("cmdline", "/proc/self/cwd", "3", "closed")
        self.assertTrue(any("cannot place" in problem and "/proc/self/cwd" in problem
                            for problem in scan.problems), scan.problems)

    def test_unplaceable_procfs_path_in_another_namespace_does_not_stop_the_scan(self) -> None:
        # An ordinary procfs magic link still goes through the root lookup and the thread walk.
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
            _ = (d / "cmdline").write_bytes(b"tool\0--work\0/proc/self/cwd\0")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "stat_in_root", wraps=m.stat_in_root) as lookup, \
                    mock.patch.object(m, "proc_numbers", return_value=None) as proc_numbers:
                m.scan_host(scan)
            lookup.assert_any_call(str(d / "root"), "/proc/self/cwd")
            proc_numbers.assert_called()
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertIn("/proc/self/cwd", scan.held)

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

    def test_unplaceable_procfs_path_in_another_pid_namespace_leaves_other_holds_intact(self) -> None:
        # Even when a procfs `self` cannot be placed, the process's open files and working directory
        # still count. An anonymous [heap] map has no map_files entry to read.
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / "dead"
            (dead / "sub").mkdir(parents=True)
            _ = (dead / "open").write_text("x", encoding="utf-8")
            proc = self.real_mount_proc(Path(tmp) / "proc", dead / "sub", dead / "open", self.real_mount_id(dead))
            d = proc / "4242"
            for at in (d, d / "task" / "4242"):
                (at / "ns").mkdir()
                (at / "ns" / "pid").symlink_to("pid:[4026532999]")
            _ = (d / "cmdline").write_bytes(b"tool\0--work\0/proc/self/cwd\0")
            _ = (d / "maps").write_text("00005000-00006000 rw-p 00000000 00:00 0 [heap]\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_STALE_ROOTS": tmp,
                                              "AGENT_CLEAN_PROC_LINKS": "1"}):
                m = load_agent_clean()
            scan = m.Scan()
            with mock.patch.object(m, "proc_numbers", return_value=None):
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

            def mounts(path: str, **kwargs: Any) -> Any:
                if path == f"/proc/{kid.pid}/mountinfo":
                    if opened := kwargs.get("opened"):
                        opened()
                    return [m.Mount("11", "10", "/workspace", dev, within, [])]
                return real_mountinfo(path, **kwargs)

            with mock.patch.object(m.os, "readlink", side_effect=readlink), mock.patch.object(m, "mountinfo", side_effect=mounts), \
                    mock.patch.object(m, "ROOT", True):
                scan = fixture_scan(m, kid.pid)
            # Unrelated paths and mapped addresses can contain these digits too.
            mentions_child = re.compile(rf"\bprocess {kid.pid}\b|/proc/{kid.pid}/")
            ours = [(problem, reach) for problem, reach in scan.scoped if mentions_child.search(problem)]
            self.assertEqual([problem for problem, _ in ours],
                             [f"process {kid.pid} could not be read whole: [Errno 13] Permission denied: '/proc/{kid.pid}/cwd'"])
            self.assertIn(os.path.realpath(boxed), [os.path.realpath(r) for r in ours[0][1]])
            self.assertEqual([p for p in scan.problems if mentions_child.search(p)], [])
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

                    with mock.patch.object(m.os, "readlink", side_effect=vanishing):
                        scan = fixture_scan(m, kid.pid)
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
        env = mock.patch.dict(os.environ, {"AGENT_CLEAN_USER": ME, "AGENT_CLEAN_TEMP_AGE": "0", "GIT_CONFIG_NOSYSTEM": "1",
                                           "GIT_CONFIG_GLOBAL": "/dev/null", "AGENT_CLEAN_DISKS": "",
                                           "AGENT_CLEAN_LOCK": str(self.root / "agent-clean.lock"),
                                           "AGENT_CLEAN_PRESSURE_FILE": str(self.root / "pressure"),
                                           **{name: "" for name in ROOT_SETTINGS}})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_CLEAN_QUARANTINE_BATCH", None)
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

    def reads_before_rm(self, quiet: bool, *pids: int) -> Any:
        return fixture_scan(self.m, *pids) if quiet else self.guard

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

    def test_stale_tmp_keeps_files_on_a_device_the_scan_passed_over(self) -> None:
        base = self.root / "stale"
        base.mkdir()
        candidate = base / "old"
        candidate.touch()
        dev = base.stat().st_dev
        self.guard.passed_over["a path on a device passed over before this root appeared"] = f"{os.major(dev)}:{os.minor(dev)}"
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(base),
                                          "AGENT_CLEAN_TEMP_BEFORE": str(time.time() + 3600)}), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.m.Step("stale-tmp", True)
            self.m.step_stale_tmp(step)
        self.assertTrue(candidate.exists())
        self.assertEqual(step.removed, 0)
        self.assertFalse(step.ok)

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
        # Short symlink targets lead through a tree deeper than PATH_MAX and back to sessions/active.
        # The kernel's stat reaches it, but Python's realpath raises ENAMETOOLONG.
        # The object the kernel reaches must still be held by its inode.
        active = self.root / "sessions" / "active"
        (active / "work").mkdir(parents=True)
        part = "d" * 200
        jump = "/".join([part] * 5)  # 1004 bytes: fits even on XFS
        fd = os.open(self.root, os.O_DIRECTORY)
        try:
            for level in range(30):
                os.mkdir(part, dir_fd=fd)
                down = os.open(part, os.O_DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = down
                if (level + 1) % 5 == 0 and level < 29:
                    os.symlink(jump, f"s{level // 5 + 2}", dir_fd=fd)
            os.symlink("/".join([".."] * 30) + "/sessions/active", "s7", dir_fd=fd)
        finally:
            os.close(fd)
        os.symlink(jump, self.root / "s1")
        named = self.root.joinpath(*(f"s{i}" for i in range(1, 8)))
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
        self.assertEqual(child_ready(self, p), "in")
        with mock.patch.object(self.m, "live_read",
                               side_effect=lambda step, quiet=False, dry_as_user=False: fixture_scan(self.m, p.pid)), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(sibling)
        self.assertTrue((sibling / "work").is_dir())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    def live_process(self, args: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
        """A live Python process running ARGS (its code first) in CWD, with ENV added to its
        environment, once it says it is ready."""
        p = subprocess.Popen([sys.executable, "-c", *args], cwd=cwd, stdout=subprocess.PIPE, text=True,
                             env={**os.environ, **(env or {})})
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        said = child_ready(self, p)
        if said == "no unshare":
            self.skipTest("this machine refuses unshare(CLONE_FS)")
        self.assertEqual(said, "in")
        return p.pid

    def scanned_keeps(self, target: Path, pid: int) -> None:
        """session-tmp keeps TARGET when a real fixture process holds it."""
        with mock.patch.object(self.m, "live_read",
                               side_effect=lambda step, quiet=False, dry_as_user=False: fixture_scan(self.m, pid)), \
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
        worker = child_ready(self, p)
        real_shares = self.m.shares_fs
        moved: list[bool] = []

        def shares(pid: str, tid: str) -> bool:
            answer = real_shares(pid, tid)
            if tid == worker and not moved:  # asked, and said to share: now it unshares and moves
                assert p.stdin is not None and p.stdout is not None
                _ = p.stdin.write("go\n")
                p.stdin.flush()
                self.assertEqual(child_ready(self, p), "moved")
                moved.append(True)
            return answer

        with mock.patch.object(self.m, "shares_fs", side_effect=shares):
            self.scanned_keeps(active, p.pid)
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
        pid = self.live_process([WAITS, str(alias / "sessions" / "active")], self.root)
        self.scanned_keeps(active, pid)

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
        pid = self.live_process([WAITS, f"{up}/proc/self/cwd/../active"], here)
        self.scanned_keeps(active, pid)

    def test_a_walk_through_procfs_self_is_never_shared(self) -> None:
        # Sol's check of ecb87a5d: two live processes, in a/here and b/here, name
        # /proc/self/cwd/../active; each reaches its own active, but the walk of the same absolute text
        # was shared, and b's active went. A walk through procfs's self or a process's link is the
        # thread's own now.
        actives = []
        pids = []
        for name in ("a", "b"):
            (self.root / name / "here").mkdir(parents=True)
            active = self.root / name / "active"
            (active / "work").mkdir(parents=True)
            actives.append(active)
            pids.append(self.live_process([WAITS, "/proc/self/cwd/../active"], self.root / name / "here"))
        with mock.patch.object(self.m, "live_read",
                               side_effect=lambda step, quiet=False, dry_as_user=False: fixture_scan(self.m, *pids)), \
                contextlib.redirect_stdout(io.StringIO()):
            step = self.folders(*actives)
        self.assertTrue(all((a / "work").is_dir() for a in actives))
        self.assertEqual((step.removed, step.kept["held"]), (0, 2))

    def test_no_walk_stands_for_another_processs(self) -> None:
        # The first process walks reference -> a/active. The link then changes to b/active:
        # a walk reused for the other process would leave b/active unheld.
        for workers in (1, 4):
            with self.subTest(workers=workers):
                base = self.root / str(workers)
                here = base / "here"
                here.mkdir(parents=True)
                actives = [base / "a" / "active", base / "b" / "active"]
                for active in actives:
                    (active / "work").mkdir(parents=True)
                reference = here / "reference"
                reference.symlink_to(actives[0])
                pids = [self.live_process([WAITS, "reference"], here) for _ in range(2)]
                retargeted: list[bool] = []
                walk_lock = threading.Lock()
                real_walk = self.m.walk_from
                real_scan_host = self.m.scan_host

                def walk(*args: Any, **kwargs: Any) -> Any:
                    if args[2] != "reference":
                        return real_walk(*args, **kwargs)
                    # Keep the first walk's fd while changing the link, before the other walk.
                    with walk_lock:
                        done = real_walk(*args, **kwargs)
                        if not retargeted:
                            reference.unlink()
                            reference.symlink_to(actives[1])
                            retargeted.append(True)
                        return done

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    reference.unlink()
                    reference.symlink_to(actives[0])
                    retargeted.clear()
                    return fixture_scan(self.m, *pids)

                with mock.patch.object(self.m, "walk_from", side_effect=walk), \
                        mock.patch.object(self.m, "scan_host", side_effect=lambda scan: real_scan_host(scan, workers=workers)), \
                        mock.patch.object(self.m, "live_read", side_effect=read), \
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
        pids = [self.live_process([WAITS], self.root, {"LOOKUP": str(reference)}) for _ in range(2)]
        retargeted: list[bool] = []
        retarget_lock = threading.Lock()  # serialize the fixture's symlink change, not the scan
        real_names_of = self.m.Scan.names_of

        def names_of(scan: Any, path: str, through: str, link: str | None, info: str | None) -> Any:
            if path != str(reference):
                return real_names_of(scan, path, through, link, info)
            with retarget_lock:
                names = real_names_of(scan, path, through, link, info)
                if not retargeted:  # after the first resolution, before the second
                    reference.unlink()
                    reference.symlink_to(actives[1])
                    retargeted.append(True)
                return names

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            reference.unlink()
            reference.symlink_to(actives[0])
            retargeted.clear()
            return fixture_scan(self.m, *pids)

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
        self.assertEqual(child_ready(self, mover), "in")
        steady = self.live_process([WAITS, "../active"], a / "here")

        def move(to: Path) -> None:
            assert mover.stdin is not None and mover.stdout is not None
            _ = mover.stdin.write(f"{to}\n")
            mover.stdin.flush()
            self.assertEqual(child_ready(self, mover), "moved")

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
            return fixture_scan(self.m, mover.pid, steady)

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
        pid = self.live_process([WAITS, "--", "-ref/../active"], here)
        self.scanned_keeps(active, pid)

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
        pid = self.live_process([code, "../active", str(sessions / "w")], elsewhere)
        self.scanned_keeps(active, pid)

    def held_open(self, path: Path) -> subprocess.Popen[str]:
        """A process that holds PATH open, whatever it is renamed to."""
        p = subprocess.Popen([sys.executable, "-c", "import sys, threading; f = open(sys.argv[1]); print('in', flush=True); "
                              "threading.Event().wait()",
                              str(path)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        self.assertEqual(child_ready(self, p), "in")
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
            scan = fixture_scan(self.m)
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

    def test_a_read_too_slow_for_its_guard_stops_the_step_unless_a_hold_keeps_it(self) -> None:
        # Sol's reviews of 4077ade6 and d35fba8f (PR #941), in guard_refusal's order: a read handed over
        # older than its guard age (1.1 s against 1 s) stops the step, failed, also when the run's time
        # budget ran out after that guard age did and before the check: through the walk, which stops at
        # the budget (WALK), a Bazel workspace check that answers for the budget (WORKSPACE-BUDGET), or
        # live_read, which gave no read back past the budget (HANDOVER: the real live_read, its read
        # handed over at 1.125 s, the budget at 1.0625 s). Likewise a last read too old for its guard by
        # such a workspace check (LAST: each read 1.125 s old by the check of the staged name, the budget
        # at 1.0625 s on the last). A hold keeps it whatever the read's age: its workspace (WORKSPACE), or
        # an inode the walk finds (INODE; round six's too_slow before the walk failed it). The controls:
        # a budget that ran out first is the budget's, and fails nothing.
        loaded = load_agent_clean()
        real_guarded = self.m.Step.guarded
        budget_keep = self.m.BUDGET_KEEP
        cases: tuple[tuple[str, float | None, Any, str], ...] = (
            # name, the budget (s after the read began; None: none), what the workspace check says, outcome
            ("walk", 1.05, None, "stopped"),
            ("walk-budget-first", 0.95, None, "deferred"),
            ("workspace-budget", 1.05, budget_keep, "stopped"),
            ("workspace-budget-first", 0.95, budget_keep, "deferred"),
            ("handover", 1.0625, None, "stopped"),
            ("handover-budget-first", 0.9375, None, "deferred"),
            ("handover-preempted", 1.0625, None, "stopped"),
            ("handover-preempted-budget-first", 0.9375, None, "deferred"),
            ("last", 1.0625, budget_keep, "last"),
            ("last-budget-first", 0.9375, budget_keep, "deferred"),
            ("workspace", None, ("workspace", "its workspace still exists"), "workspace"),
            ("inode", None, None, "held"),
            ("none", None, None, "stopped"),
        )
        for name, budget_at, answer, outcome in cases:
            with self.subTest(case=name):
                candidate = self.root / f"candidate-{name}"
                (candidate / "sub").mkdir(parents=True)
                held = candidate / "sub" / "f"
                _ = held.write_text("held")
                st = os.stat(held)
                clock = SkewedClock()
                loaded.time = clock
                budget = self.m.Budget()
                quiet_reads: list[Any] = []
                last = name.startswith("last")

                preempted = "preempted" in name
                real_age = self.m.Step.guard_age

                def processes(**_: Any) -> Any:
                    # handed over 1.125 s after it began; PREEMPTED: done at 0.875 s, its process held up
                    # until 1.125 s before the budget's check (Sol's review of 5641c20f)
                    clock.skew += 0.875 if preempted else 1.125
                    scan = loaded.Scan()
                    scan.finish()
                    return scan

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    if not quiet:
                        return fixture_scan(self.m)  # the first read: begun just now
                    began = clock.monotonic()
                    if budget_at is not None and not last:
                        budget.ends = began + budget_at  # pyright: ignore[reportAttributeAccessIssue]
                    if name.startswith("handover"):
                        moved: list[bool] = []

                        def guard_age(step: Any, scan: Any, began: float = began, moved: list[bool] = moved) -> Any:
                            if preempted and not moved:  # its first question after the read: held up there
                                moved.append(True)
                                clock.skew = began - clock.base + 1.125
                            return real_age(step, scan)

                        with mock.patch.object(loaded, "ROOT", True), mock.patch.object(loaded, "box_uid", return_value=os.getuid() or 1000), \
                                mock.patch.object(loaded, "MIN_PROCESSES", 0), mock.patch.object(loaded, "MIN_FDS", 0), \
                                mock.patch.object(loaded, "BUDGET", budget), mock.patch.object(loaded, "scan_processes", side_effect=processes), \
                                mock.patch.object(self.m.Step, "guard_age", autospec=True, side_effect=guard_age):
                            scan = loaded.live_read(step, quiet=True)
                    else:
                        scan = fixture_scan(self.m)
                        scan.taken = began
                        if not last:
                            clock.skew += 1.1  # handed over 1.1 s after it began
                    if scan is not None:
                        quiet_reads.append(scan)
                        if name == "inode":
                            scan.inodes[(st.st_dev, st.st_ino)] = "a process holds sub/f by its inode"
                    return scan

                def guarded(step: Any, path: str, scan: Any) -> Any:
                    if last and any(scan is r for r in quiet_reads) and self.staging in Path(path).parents:
                        clock.skew += 1.125  # too old for its guard by the check of the staged name
                    return real_guarded(step, path, scan)

                def also(path: str) -> Any:
                    if self.staging not in Path(path).parents:
                        return None  # before the move
                    if last:
                        if len(quiet_reads) < self.m.READS:
                            return None
                        if budget_at is not None:
                            budget.ends = quiet_reads[-1].taken + budget_at  # pyright: ignore[reportAttributeAccessIssue]
                    return answer

                with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "RECHECK_SECONDS", 1), \
                        mock.patch.object(self.m, "RECHECK_SET", True), mock.patch.object(self.m, "time", clock), \
                        mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m.Step, "guarded", autospec=True, side_effect=guarded), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    step = self.m.Step("session-tmp", True)
                    self.assertTrue(step.first_read() and step.take(str(candidate), str(candidate.parent), also=also), out.getvalue())
                    step.flush()
                said = out.getvalue()
                self.assertTrue(held.exists(), said)
                self.assertEqual(self.staged(), [], said)
                too_slow = "longer than the final guard's age of 1 s, so no candidate could pass the guard"
                too_old = f"no read of /proc stayed within the guard age (1 s) until its rm, in {self.m.READS} reads"
                if outcome == "stopped":
                    self.assertEqual((step.removed, step.ok, step.stopped), (0, False, True), said)
                    self.assertIn(too_slow, said)
                elif outcome == "last":
                    self.assertEqual((step.removed, step.ok), (0, False), said)
                    self.assertIn(too_old, said)
                elif outcome == "deferred":
                    self.assertEqual((step.removed, step.ok), (0, True), said)
                    self.assertNotIn(too_slow, said)
                    self.assertNotIn(too_old, said)
                else:
                    self.assertEqual((step.removed, step.kept[outcome], step.ok, step.stopped), (0, 1, True, False), said)

    def test_a_read_take_finds_too_slow_is_the_budget_s_when_the_budget_ran_out_first(self) -> None:
        # Sol's review of 5641c20f (PR #941): take's re-read, done in time and held up before take read its
        # age (1.125 s against a 1 s guard), stopped the step as too slow, failed, also when the budget
        # had run out first (at 0.9375 s): that is the budget's, as in guard_refusal, and fails nothing.
        # The control: a budget that ran out after the guard age did (at 1.0625 s) still stops the step.
        for budget_at, stopped in ((0.9375, False), (1.0625, True)):
            with self.subTest(budget_at=budget_at):
                candidate = self.root / f"candidate-{budget_at}"
                (candidate / "sub").mkdir(parents=True)
                clock = SkewedClock()
                budget = self.m.Budget()
                quiet_reads: list[Any] = []

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    scan = fixture_scan(self.m)
                    scan.taken = began = clock.monotonic()
                    if quiet:
                        quiet_reads.append(scan)
                        budget.ends = began + budget_at  # pyright: ignore[reportAttributeAccessIssue]
                        clock.skew += 1.125  # done in time, and held up until take reads its age
                    return scan

                with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "RECHECK_SECONDS", 1), \
                        mock.patch.object(self.m, "RECHECK_SET", True), mock.patch.object(self.m, "time", clock), \
                        mock.patch.object(self.m, "BUDGET", budget), contextlib.redirect_stdout(io.StringIO()) as out:
                    step = self.m.Step("session-tmp", True)
                    self.assertTrue(step.first_read(), out.getvalue())
                    clock.skew += 2  # the step's read is too old by the time take begins: it reads again
                    took = step.take(str(candidate), str(candidate.parent))
                said = out.getvalue()
                self.assertFalse(took, said)
                self.assertEqual(len(quiet_reads), 1, said)
                self.assertTrue((candidate / "sub").is_dir(), said)
                too_slow = "longer than the final guard's age of 1 s, so no candidate could pass the guard"
                if stopped:
                    self.assertEqual((step.ok, step.stopped, step.kept["unknown"]), (False, True, 1), said)
                    self.assertIn(too_slow, said)
                else:
                    self.assertEqual((step.ok, step.stopped, step.kept["budget"]), (True, False, 1), said)
                    self.assertNotIn(too_slow, said)

    def test_a_last_read_held_up_past_its_guard_and_the_budget_fails_its_step(self) -> None:
        # Sol's review of 5641c20f (PR #941): on the last of READS reads, each before it too old by the
        # check of the staged name, the read was in time (0.875 s against a 1 s guard) as judge sampled
        # it after the pressure check, and the process was held up 0.25 s before the next reading of the
        # clock. Held up before the check of its age for its rm (STALL 1), the budget's stop (at 1.0625 s)
        # hid that its guard ran out first; held up after that check cleared it (STALL 2), the budget's
        # keep let it skip the guard at its rm (remove_judged). Each is the guard's now, and fails the
        # step. The controls: a budget that ran out first (at 0.9375 s) is the budget's, and with no
        # hold-up the candidate goes.
        real_guarded = self.m.Step.guarded
        for budget_at, stall, outcome in ((1.0625, 1, "last"), (0.9375, 1, "budget"), (1.0625, 2, "guard"),
                                          (0.9375, 2, "budget"), (1.0625, None, "removed")):
            with self.subTest(budget_at=budget_at, stall=stall):
                candidate = self.root / f"candidate-{budget_at}-{stall}"
                (candidate / "sub").mkdir(parents=True)
                clock = SkewedClock()
                real_clock = clock.monotonic
                budget = self.m.Budget()
                pacer = self.m.Pacer()
                real_check = pacer.check
                reads: list[Any] = []
                after_check: list[float] = []
                checked: list[bool] = []

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    scan = fixture_scan(self.m)
                    scan.taken = clock.monotonic()
                    if quiet:
                        reads.append(scan)
                        if len(reads) == self.m.READS:
                            budget.ends = scan.taken + budget_at  # pyright: ignore[reportAttributeAccessIssue]
                    return scan

                def guarded(step: Any, path: str, scan: Any) -> Any:
                    if reads and reads[-1] is scan and self.staging in Path(path).parents:
                        clock.skew += 0.875 if len(reads) == self.m.READS else 1.125
                    return real_guarded(step, path, scan)

                def check() -> bool:
                    result = real_check()
                    if len(reads) == self.m.READS:
                        checked.append(True)
                    return result

                def monotonic(stall: int | None = stall) -> float:
                    if checked and len(after_check) < 3:  # the clock's readings after the last pressure check
                        if len(after_check) == stall:
                            clock.skew += 0.25  # held up before this reading
                        after_check.append(real_clock())
                    return real_clock()

                with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "RECHECK_SECONDS", 1), \
                        mock.patch.object(self.m, "RECHECK_SET", True), mock.patch.object(self.m, "time", clock), \
                        mock.patch.object(clock, "monotonic", side_effect=monotonic), mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m, "PACER", pacer), mock.patch.object(pacer, "check", side_effect=check), \
                        mock.patch.object(self.m.Step, "guarded", autospec=True, side_effect=guarded), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    step = self.m.Step("session-tmp", True)
                    self.assertTrue(step.first_read() and step.take(str(candidate), str(candidate.parent)), out.getvalue())
                    step.flush()
                said = out.getvalue()
                self.assertEqual(len(reads), self.m.READS, said)
                self.assertEqual(self.staged(), [], said)
                too_old = f"no read of /proc stayed within the guard age (1 s) until its rm, in {self.m.READS} reads"
                expired = f"the removal guard of {candidate} expired before its rm began"
                if outcome == "removed":
                    self.assertEqual((step.removed, step.ok), (1, True), said)
                    continue
                self.assertTrue((candidate / "sub").is_dir(), said)
                if outcome == "budget":
                    self.assertEqual((step.removed, step.kept["budget"], step.ok), (0, 1, True), said)
                else:
                    self.assertEqual((step.removed, step.kept["unknown"], step.ok), (0, 1, False), said)
                    self.assertIn(too_old if outcome == "last" else expired, said)

    def test_a_hold_its_walk_shows_keeps_a_candidate_a_workspace_check_stopped_for_the_budget(self) -> None:
        # Sol's review of a21bd725 (PR #941): judge's second read, 61 s old against a 60 s guard, named by
        # its inode a file the walk of the staged directory had listed after the first read; the workspace
        # check stopped for the budget, spent since that read and after its guard age, and that keep, ahead
        # of the walk in the hold expression, hid the hold: the step failed as too slow. A finished walk's
        # hold needs no walk, and keeps it whatever the budget. The controls: with no hold it fails as too
        # slow; with no budget stop the hold keeps it.
        for budget_stops, held in ((True, True), (True, False), (False, True)):
            with self.subTest(budget_stops=budget_stops, held=held):
                root = self.root / f"bazel-{budget_stops}-{held}"
                orphan = root / "orphan"
                payload = orphan / "execroot" / "payload"
                payload.parent.mkdir(parents=True)
                _ = payload.write_text("whole")
                key = (payload.stat().st_dev, payload.stat().st_ino)
                clock = SkewedClock(woken=lambda: self.pressure(0))
                budget = self.m.Budget()
                quiet_reads: list[Any] = []

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    scan = fixture_scan(self.m)
                    scan.taken = clock.monotonic()
                    if quiet:
                        quiet_reads.append(scan)
                        if len(quiet_reads) == 1:
                            self.pressure(50)  # the run waits after this read, so judge reads again
                        elif len(quiet_reads) == 2:
                            if held:
                                scan.inodes[key] = "a fixture process, by its inode"
                            if budget_stops:
                                budget.ends = clock.monotonic() + 60.5  # pyright: ignore[reportAttributeAccessIssue]
                            clock.skew += 61
                    return scan

                def workspace(_: str) -> Any:
                    return self.m.BUDGET_KEEP if budget.spent() else None

                with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m, "PACER", self.m.Pacer()), mock.patch.object(self.m, "live_read", side_effect=read), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    step = self.m.Step("bazel-orphans", True)
                    self.assertTrue(step.first_read(), out.getvalue())
                    self.assertTrue(step.take(str(orphan), str(root), writable=True, also=workspace), out.getvalue())
                    step.flush()
                said = out.getvalue()
                self.assertEqual(len(quiet_reads), 2, said)
                self.assertEqual(payload.read_text(), "whole", said)
                if held:
                    self.assertEqual((step.ok, step.stopped, step.kept["held"]), (True, False, 1), said)
                else:
                    self.assertEqual((step.ok, step.stopped), (False, True), said)
                    self.assertIn("longer than the final guard's age of 60 s", said)

    def test_a_read_exactly_its_guard_age_old_as_it_came_is_too_old_for_it(self) -> None:
        # Sol's review of e39fc86b (PR #941): take and judge judged a read too slow only when it came more
        # than its guard age old (late > age), while guard_refusal has a read exactly its guard age old
        # expired. A read exactly 1 s old against a 1 s guard, then a check that took the clock on to 1.125 s
        # and answered for the budget (spent at 1.0625 s, after the guard), was a budget keep, failing
        # nothing. The controls: 1.125 s old fails as before; the budget first (0.875 s) is the budget's.
        for where in ("take", "judge"):
            for age, budget_at, fails in ((1.0, 1.0625, True), (1.125, 1.0625, True), (1.0, 0.875, False)):
                with self.subTest(where=where, age=age, budget_at=budget_at):
                    candidate = self.root / f"exact-{where}-{age}-{budget_at}"
                    (candidate / "sub").mkdir(parents=True)
                    clock = SkewedClock()
                    budget = self.m.Budget()
                    quiet_reads: list[Any] = []

                    def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                        scan = fixture_scan(self.m)
                        scan.taken = clock.monotonic()
                        if quiet:
                            quiet_reads.append(scan)
                            budget.ends = scan.taken + budget_at  # pyright: ignore[reportAttributeAccessIssue]
                            clock.skew += age  # its age as it is handed over
                        return scan

                    def check(_: str) -> Any:  # a check that takes the clock on, and answers for the budget
                        if quiet_reads and age == 1.0 and budget_at > 1:
                            clock.skew += 0.125
                        return self.m.BUDGET_KEEP if budget.spent() else None

                    with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "RECHECK_SECONDS", 1), \
                            mock.patch.object(self.m, "RECHECK_SET", True), mock.patch.object(self.m, "time", clock), \
                            mock.patch.object(self.m, "BUDGET", budget), mock.patch.object(self.m, "PACER", self.m.Pacer()), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        step = self.m.Step("session-tmp", True)
                        self.assertTrue(step.first_read(), out.getvalue())
                        if where == "take":
                            clock.skew += 2  # the step's read is too old by the time take begins: it reads again
                            self.assertFalse(step.take(str(candidate), str(candidate.parent), also=check), out.getvalue())
                        else:
                            self.assertTrue(step.take(str(candidate), str(candidate.parent), also=check), out.getvalue())
                            step.flush()
                    said = out.getvalue()
                    self.assertEqual(len(quiet_reads), 1, said)
                    self.assertTrue((candidate / "sub").is_dir(), said)
                    self.assertEqual((step.ok, step.stopped), (not fails, fails), said)
                    if fails:
                        self.assertIn("the final guard's age of 1 s, so no candidate could pass the guard", said)

    def test_a_hold_a_parked_walk_listed_keeps_a_candidate_past_its_guard(self) -> None:
        # Sol's review of e39fc86b (PR #941): a walk parked at WALK_SECONDS had listed the staged
        # directory's own inode; the next read, 61 s old against a 60 s guard with the budget spent since,
        # held that inode, yet the step failed as too slow. Two paths lost the hold: a workspace check's
        # budget keep (the check of what the walk listed required a finished walk), and with no such
        # check, the walk going on to its deadline, the budget, before its listed inodes were checked.
        # What a walk listed is checked first, done or not. The controls: with no hold, too slow.
        for path, held in (("workspace", True), ("workspace", False), ("walk", True), ("walk", False)):
            with self.subTest(path=path, held=held):
                root = self.root / f"parked-{path}-{held}"
                orphan = root / "orphan"
                payload = orphan / "execroot" / "payload"
                payload.parent.mkdir(parents=True)
                _ = payload.write_text("whole")
                key = (orphan.stat().st_dev, orphan.stat().st_ino)
                clock = SkewedClock()
                budget = self.m.Budget()
                quiet_reads: list[Any] = []

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    scan = fixture_scan(self.m)
                    scan.taken = clock.monotonic()
                    if quiet:
                        quiet_reads.append(scan)
                        if len(quiet_reads) == 2:
                            if held:
                                scan.inodes[key] = "a fixture process, by its inode"
                            budget.ends = clock.monotonic() + 60.5  # pyright: ignore[reportAttributeAccessIssue]
                            clock.skew += 61
                    return scan

                def workspace(_: str) -> Any:
                    return self.m.BUDGET_KEEP if budget.spent() else None

                with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m, "PACER", self.m.Pacer()), mock.patch.object(self.m, "live_read", side_effect=read), \
                        mock.patch.object(self.m, "WALK_SECONDS", 0), contextlib.redirect_stdout(io.StringIO()) as out:
                    step = self.m.Step("bazel-orphans", True)
                    self.assertTrue(step.first_read(), out.getvalue())
                    self.assertTrue(step.take(str(orphan), str(root), writable=True,
                                              also=workspace if path == "workspace" else None), out.getvalue())
                    step.flush()
                    [item] = step.slow
                    self.assertFalse(item.walk.done, out.getvalue())  # parked, its own inode listed
                    self.assertIn(key[1], item.walk.inos, out.getvalue())
                    step.finish_slow()
                said = out.getvalue()
                self.assertEqual(len(quiet_reads), 2, said)
                self.assertEqual(payload.read_text(), "whole", said)
                if held:
                    self.assertEqual((step.ok, step.stopped, step.kept["held"]), (True, False, 1), said)
                else:
                    self.assertEqual((step.ok, step.stopped), (False, True), said)
                    self.assertIn("longer than the final guard's age of 60 s", said)

    def test_a_hold_on_a_candidate_itself_keeps_it_when_a_workspace_check_stopped_for_the_budget(self) -> None:
        # The same in take (Sol's review of a21bd725, PR #941): its re-read, 1.125 s old as it was handed
        # over against a 1 s guard, held the candidate itself by its inode, and a check stopped for the
        # budget (spent at 1.0625 s, after the guard age): that keep hid held_itself, and the step failed as
        # too slow. The control: with no hold it still fails as too slow.
        for held in (True, False):
            with self.subTest(held=held):
                candidate = self.root / f"held-{held}"
                (candidate / "sub").mkdir(parents=True)
                key = (candidate.stat().st_dev, candidate.stat().st_ino)
                clock = SkewedClock()
                budget = self.m.Budget()

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    scan = fixture_scan(self.m)
                    scan.taken = began = clock.monotonic()
                    if quiet:
                        if held:
                            scan.inodes[key] = "a fixture process, by its inode"
                        budget.ends = began + 1.0625  # pyright: ignore[reportAttributeAccessIssue]
                        clock.skew += 1.125  # done in time, and held up until take reads its age
                    return scan

                with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "RECHECK_SECONDS", 1), \
                        mock.patch.object(self.m, "RECHECK_SET", True), mock.patch.object(self.m, "time", clock), \
                        mock.patch.object(self.m, "BUDGET", budget), contextlib.redirect_stdout(io.StringIO()) as out:
                    step = self.m.Step("session-tmp", True)
                    self.assertTrue(step.first_read(), out.getvalue())
                    clock.skew += 2  # the step's read is too old by the time take begins: it reads again
                    took = step.take(str(candidate), str(candidate.parent),
                                     also=lambda _: self.m.BUDGET_KEEP if budget.spent() else None)
                said = out.getvalue()
                self.assertFalse(took, said)
                self.assertTrue((candidate / "sub").is_dir(), said)
                if held:
                    self.assertEqual((step.ok, step.stopped, step.kept["held"]), (True, False, 1), said)
                else:
                    self.assertEqual((step.ok, step.stopped, step.kept["unknown"]), (False, True, 1), said)
                    self.assertIn("longer than the final guard's age of 1 s", said)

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

    def test_a_later_read_slower_than_the_guard_age_has_its_own_and_the_candidate_goes(self) -> None:
        # sami-devbox, 2026-12-27 13:42:21Z (INFRA-586): session-tmp's first read of /proc took 125.0 s,
        # which set a guard age of 197 s; a read before a later rm took 239.9 s, older than that as it
        # was handed over, so the step removed nothing more, failed, and told #fleet-alerts. Runs failed
        # so every few hours. A staged directory can be reached only through a reference made before
        # its move, which any read begun after the move sees, however long the read takes
        # (test_a_handle_from_before_the_move_keeps_the_candidate_and_none_lets_it_go): such a read has
        # a guard age of its own now, said, and the step's stays. AGENT_CLEAN_RECHECK_SECONDS, when
        # set, is still used as is, and such a read still stops the step. The module's clock models the
        # reads (live_read as root, over an empty read): the first takes no time, so the guard age is
        # 60 s, and the one after the move takes 100 s.
        loaded = load_agent_clean()
        clock = SkewedClock()
        loaded.time = clock
        for setting in (False, True):
            with self.subTest(set=setting):
                candidate = self.root / f"candidate-{setting}"
                (candidate / "sub").mkdir(parents=True)
                reads: list[bool] = []

                def processes(**_: Any) -> Any:
                    if len(reads) > 1:
                        clock.skew += 100  # the read after the move
                    scan = loaded.Scan()
                    scan.finish()
                    return scan

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    reads.append(quiet)
                    with mock.patch.object(loaded, "ROOT", True), mock.patch.object(loaded, "box_uid", return_value=os.getuid() or 1000), \
                            mock.patch.object(loaded, "MIN_PROCESSES", 0), mock.patch.object(loaded, "MIN_FDS", 0), \
                            mock.patch.object(loaded, "scan_processes", side_effect=processes):
                        return loaded.live_read(step, quiet=quiet)

                with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "time", clock), \
                        mock.patch.object(self.m, "RECHECK_SECONDS", 60), mock.patch.object(self.m, "RECHECK_SET", setting), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    step = self.folders(candidate)
                said = out.getvalue()
                self.assertEqual(reads, [False, True], said)
                self.assertEqual(self.staged(), [], said)
                if setting:
                    self.assertTrue((candidate / "sub").is_dir(), said)
                    self.assertEqual((step.removed, step.ok, step.stopped), (0, False, True), said)
                    self.assertIn("the read of /proc took 100.0 s, longer than the final guard's age of 60 s", said)
                else:
                    self.assertFalse(candidate.exists(), said)
                    self.assertEqual((step.removed, step.ok, step.stopped, step.recheck), (1, True, False, 60), said)
                    self.assertIn("session-tmp: a read of /proc took 100.0 s; the final guard takes that read at most "
                                  "160 s old", said)

    def test_a_read_s_guard_age_is_its_own_and_the_step_s_stays(self) -> None:
        # Sol's review of the first fix, which raised the step's guard age to the slowest read's: a fast
        # read after a slow one, a staging recovery and a Bazel removal worker's deadline then all had the
        # slow read's longer age. Only a read that took longer than the step's age has its own now; one
        # that fit (150 s, though 150 x 1.5 + 10 is 235) keeps the step's (bug-finder and Sol's final
        # review: test_bazel_recovery_keeps_a_staged_duplicate_when_its_scan_expires).
        step = self.m.Step("session-tmp", True)
        step.recheck = 197  # a first read of 125 s
        ages: dict[float, float] = {}
        for took in (240.0, 150.0, 5.0, 0.0):
            scan = self.m.Scan()
            scan.took = took
            ages[took] = step.guard_age(scan)
        self.assertEqual((ages, step.recheck), ({240.0: 370, 150.0: 197, 5.0: 197, 0.0: 197}, 197))
        scan = self.m.Scan()
        scan.took = 240.0
        with mock.patch.object(self.m, "RECHECK_SET", True):
            self.assertEqual(step.guard_age(scan), 197)

    def test_a_candidate_memory_pressure_follows_each_read_for_is_left_for_the_next_run(self) -> None:
        # sami-devbox, 2026-12-27 07:54:49Z (INFRA-586): scratch-mktemp kept a directory and failed,
        # saying no read of /proc stayed within the guard age (346 s) until its rm, in 3 reads. Its
        # re-reads took 135 s and 196 s, well within it: the run waited on memory pressure right after
        # each read, and a read with a wait since it began clears nothing for removal. Memory pressure,
        # not the reads, kept it: it goes back, left for the next run, said, and the step does not fail;
        # AGENT_CLEAN_PRESSURE_WAIT fails the run when the pressure lasts. Sol's review: a read already
        # older than its guard age as the run began to wait was too old, whatever the wait (AGE 61: the
        # check of the staged name outlasts it), and the step fails, as before. Sol's review of 4077ade6:
        # a read exactly its guard age old (60) is expired too, as guard_refusal has it; and the budget,
        # running out during the last wait (BUDGET), hid the guard that ran out first. The control: a
        # read 59 s old as the wait began, whose budget runs out first, is the budget's. Sol's review of
        # d35fba8f: a sleep that outlasts PRESSURE_SLEEP (OVERSLEEP 2 s) made a read 59 s old as the wait
        # began look 61 s old, and the step failed; the wait's start is read from the clock now. Sol's
        # review of 763f41b0: that clock was read before the line saying so, which can take its own time
        # (STALL 2 s): a read 59 s old as the check began was 61 s old as the sleep began, and passed.
        real_guarded = self.m.Step.guarded
        real_say = self.m.say
        for age, budget_first, failed, oversleep, stall in ((0, False, False, 0, 0), (61, False, True, 0, 0),
                                                            (61, True, True, 0, 0), (60, False, True, 0, 0),
                                                            (59, True, False, 0, 0), (59, False, False, 2, 0),
                                                            (59, False, True, 0, 2)):
            with self.subTest(age=age, budget=budget_first, oversleep=oversleep, stall=stall):
                candidate = self.root / f"candidate-{age}-{budget_first}-{oversleep}-{stall}"
                (candidate / "sub").mkdir(parents=True)
                clock = SkewedClock()

                def woken(clock: SkewedClock = clock, oversleep: int = oversleep) -> None:
                    self.pressure(0.0)  # down again after one wait
                    clock.skew += oversleep  # the sleep outlasted what it asked for

                def say(message: str, *args: Any, clock: SkewedClock = clock, stall: int = stall, **kwargs: Any) -> Any:
                    result = real_say(message, *args, **kwargs)
                    if message.endswith("; waiting"):
                        clock.skew += stall  # saying it took this long
                    return result

                clock.woken = woken
                budget = self.m.Budget()
                flags: list[bool] = []
                reads: list[Any] = []

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    flags.append(quiet)
                    scan = self.m.Scan()
                    scan.finish()
                    if quiet:
                        reads.append(scan)
                        self.pressure(50.0)  # over the line at the check before the rm this read is for
                    return scan

                def guarded(step: Any, path: str, scan: Any) -> Any:
                    if any(scan is r for r in reads) and self.staging in Path(path).parents:
                        clock.skew += age
                        if budget_first and len(reads) == self.m.READS:  # it runs out during the last wait
                            budget.ends = clock.monotonic() + (0.5 if age < 60 else 1)
                    return real_guarded(step, path, scan)

                with mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "time", clock), \
                        mock.patch.object(self.m, "BUDGET", budget), mock.patch.object(self.m, "say", side_effect=say), \
                        mock.patch.object(self.m.Step, "guarded", autospec=True, side_effect=guarded), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    step = self.folders(candidate)
                said = out.getvalue()
                self.assertEqual(flags, [False, *[True] * self.m.READS], said)
                self.assertTrue((candidate / "sub").is_dir(), said)
                self.assertEqual(self.staged(), [], said)
                left = (f"keep {candidate}: the run waited on memory pressure after its last read of /proc, in "
                        f"{self.m.READS} reads; left for the next run")
                too_old = f"no read of /proc stayed within the guard age (60 s) until its rm, in {self.m.READS} reads"
                if failed:
                    self.assertEqual((step.removed, step.kept["unknown"], step.ok), (0, 1, False), said)
                    self.assertIn(too_old, said)
                    self.assertNotIn(left, said)
                elif budget_first:
                    self.assertEqual((step.removed, step.kept["budget"], step.ok), (0, 1, True), said)
                    self.assertNotIn(too_old, said)
                else:
                    self.assertEqual((step.removed, step.kept["unknown"], step.ok, step.stopped), (0, 1, True, False), said)
                    self.assertIn(left, said)
                    self.assertNotIn(too_old, said)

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

        def processes(cleanup_root: str = "") -> Any:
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
        self.assertEqual(child_ready(self, p), "in")
        scan = fixture_scan(self.m, p.pid)
        self.assertEqual(scan.problems, [])
        self.assertIn((deep.st_dev, deep.st_ino), scan.inodes)
        with mock.patch.object(self.m, "live_read",
                               side_effect=lambda step, quiet=False, dry_as_user=False: fixture_scan(self.m, p.pid)), \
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
        pid = self.live_process([WAITS], self.root, {"OUT": out_path})
        self.assertEqual(fixture_scan(self.m, pid).problems, [])
        with mock.patch.object(self.m, "live_read",
                               side_effect=lambda step, quiet=False, dry_as_user=False: fixture_scan(self.m, pid)), \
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
        pid = self.live_process([WAITS], self.root, {"PATH": value})
        self.assertEqual([p for p in fixture_scan(self.m, pid).problems if str(deep) in p], [])
        with mock.patch.object(self.m, "live_read",
                               side_effect=lambda step, quiet=False, dry_as_user=False: fixture_scan(self.m, pid)), \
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

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            return fixture_scan(self.m, p.pid) if quiet else self.guard

        with mock.patch.object(self.m, "live_read", side_effect=read):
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
            scan = self.guard if not quiet else fixture_scan(self.m, *(p.pid for p in started))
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

    def test_a_staged_tree_cannot_be_entered_by_path(self) -> None:
        require_capability(self, SUDO_PROBE, NEEDS_SUDO)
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
            self.assertIn("File exists", self.m.restore(str(q), str(name)))
        self.assertEqual(os.readlink(f"/proc/{p.pid}/cwd"), str(name))
        self.assertTrue(q.exists())
        self.assertIn(f"FAILED to rename {q} back to {name}", out.getvalue())

    def test_session_tmp_judges_each_batch_of_up_to_20_with_one_read(self) -> None:
        candidates = [self.root / f"c{n}" for n in range(21)]
        for c in candidates:
            (c / "x").mkdir(parents=True)
        staged_counts: list[int] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            if quiet:
                staged_counts.append(len(self.staged()))
            return self.guard

        with mock.patch.object(self.m, "live_read", side_effect=read):
            step = self.folders(*candidates)
        self.assertEqual(staged_counts, [20, 1])
        self.assertEqual(step.removed, 21)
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
            scan = self.reads_before_rm(quiet)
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

        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False:
                               self.reads_before_rm(quiet, *(p.pid for p in started))), \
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
            scan = self.guard if not quiet else fixture_scan(self.m, *(p.pid for p in started))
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
            if fail is not None and not isinstance(path, int) and where == str(fail) and Path(os.fsdecode(path)) != fail:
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

    # --- gocache-trim ----------------------------------------------------------------------------

    def shared_gocache(self, root: str = "scratch", name: str = "gocache") -> Path:
        """A Go build cache at ROOT/NAME under the test's tree, as Go's cache.Open makes one: its README,
        trim.txt and the 256 subdirectories 00 to ff. At gocache, the top of a root, it is the shared
        GOCACHE every session builds in."""
        cache = self.root / root / name
        cache.mkdir(parents=True)
        _ = (cache / "README").write_text("This directory holds cached build artifacts from the Go build system.\n"
                                          + "Run \"go clean -cache\" if the directory is getting too large.\n", encoding="utf-8")
        _ = (cache / "trim.txt").write_text("1798134799", encoding="utf-8")
        for i in range(256):
            (cache / f"{i:02x}").mkdir()
        return cache

    @staticmethod
    def used(path: Path, hours_ago: float) -> Path:
        """PATH, its mtime set HOURS_AGO hours ago: when Go last marked the entry used."""
        t = time.time_ns() - int(hours_ago * 3600 * 10**9)
        os.utime(path, ns=(t, t), follow_symlinks=False)
        return path

    def entry(self, cache: Path, name: str, hours_ago: float) -> Path:
        """A cache entry file NAME (an action's -a or an output's -d) in the subdirectory its first two
        letters name, last used HOURS_AGO hours ago."""
        path = cache / name[:2] / name
        _ = path.write_bytes(b"x" * 8192)
        return self.used(path, hours_ago)

    def go_roots(self, *roots: Path, **more: str) -> Any:
        return mock.patch.dict(os.environ, {"AGENT_CLEAN_GO_ROOTS": " ".join(map(str, roots)), **more})

    def test_gocache_trim_removes_the_entries_unused_for_25_hours_and_keeps_the_rest(self) -> None:
        # Go trims the shared GOCACHE itself only of entries unused for 5 days, once a day.
        # gocache-trim removes each unused for 25 hours (a day, and the hour Go's mtime may lag a use
        # by), as Go's own trim picks them: a cached executable (a -d directory) goes whole too. The
        # cache is under its cap (400 GiB), so the age rule is all that removes.
        cache = self.shared_gocache()
        old = [self.entry(cache, "ab01-a", 26), self.entry(cache, "ab02-d", 26), self.entry(cache, "ff03-a", 48)]
        fresh = [self.entry(cache, "ab04-a", 24), self.entry(cache, "cd05-d", 0)]
        tool, new_tool = cache / "12" / "1206-d", cache / "12" / "1207-d"
        for d in (tool, new_tool):
            d.mkdir()
            _ = (d / "stringer").write_bytes(b"x" * 8192)
        _ = self.used(tool, 26), self.used(new_tool, 1)
        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)))
        self.assertEqual(code, 0, said)
        self.assertEqual([p for p in [*old, tool] if p.exists()], [], said)
        self.assertEqual([p for p in [*fresh, new_tool, new_tool / "stringer"] if not p.exists()], [], said)
        self.assertEqual(sorted(p.name for p in cache.iterdir()), sorted(["README", "trim.txt", *(f"{i:02x}" for i in range(256))]))
        self.assertIn(f"gocache-trim: {cache}: removed 4 entries last used over 25 h ago", said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual((step["step"], step["ok"], step["removed"]), ("gocache-trim", True, 4), step)
        self.assertGreaterEqual(step["bytes"], 4 * 8192, step)
        self.assertEqual(step["kept"].get("recent"), 3, step)

    def test_gocache_trim_keeps_an_entry_used_exactly_at_the_limit_as_go_does(self) -> None:
        # Go's trimSubdir removes an entry when info.ModTime().Before(cutoff): one whose mtime is the
        # cutoff itself stays. The cutoff is a whole second, so a filesystem that keeps only seconds
        # stores it as it is, and one nanosecond before it is still before it there.
        cache = self.shared_gocache()
        cutoff = (time.time_ns() // 10**9 - 30 * 3600) * 10**9
        at, before = cache / "ab" / "ab01-a", cache / "ab" / "ab02-a"
        for path, t in ((at, cutoff), (before, cutoff - 1)):
            _ = path.write_bytes(b"x")
            os.utime(path, ns=(t, t))
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(self.m, "gocache_cutoff", return_value=cutoff, create=True))
        self.assertEqual(code, 0, said)
        self.assertTrue(at.exists(), said)
        self.assertFalse(before.exists(), said)

    def test_gocache_trim_never_removes_the_cache_its_subdirectories_or_what_go_keeps_beside_them(self) -> None:
        # Everything here is a month unused, the cache directory and its subdirectories too, and one
        # subdirectory is emptied by the trim: still only entries in 00 to ff go. Every removal call
        # the run makes is recorded, so a step that so much as tried to remove the cache directory, a
        # subdirectory or a name Go keeps (README, trim.txt, testexpire.txt, fuzz) fails here even
        # where the removal itself would fail (an rmdir of a full directory).
        cache = self.shared_gocache()
        before = os.stat(cache)
        _ = (cache / "testexpire.txt").write_text("1798134799\n", encoding="utf-8")
        (cache / "fuzz" / "example.com" / "FuzzX").mkdir(parents=True)
        _ = (cache / "fuzz" / "example.com" / "FuzzX" / "seed-a").write_text("go test fuzz v1\n", encoding="utf-8")
        _ = (cache / "stray-d").write_text("x", encoding="utf-8")  # an entry's name outside 00 to ff
        (cache / "0A").mkdir()  # not one of Go's subdirectories, which are lowercase
        _ = (cache / "0A" / "0a01-a").write_text("x", encoding="utf-8")
        _ = (cache / "00" / "notes.txt").write_text("x", encoding="utf-8")  # not an entry's name
        target = self.root / "outside-a"
        _ = target.write_text("x", encoding="utf-8")
        (cache / "02" / "0201-a").symlink_to(target)  # Go makes no symlink; one is never followed
        gone = self.entry(cache, "0101-a", 24 * 30)  # the one entry: its subdirectory is left empty
        month = time.time_ns() - 30 * 24 * 3600 * 10**9
        for here, dirs, files in os.walk(cache, topdown=False):
            for name in [*files, *dirs, "."]:
                os.utime(os.path.join(here, name), ns=(month, month), follow_symlinks=False)
        os.utime(target, ns=(month, month))
        record = self.root / "removals"  # a file, as the workers are processes of their own

        def recorder(real: Callable[..., Any]) -> Callable[..., Any]:
            def remove(path: Any, *args: Any, dir_fd: int | None = None, **kwargs: Any) -> Any:
                at = os.readlink(f"/proc/self/fd/{dir_fd}") if dir_fd is not None else os.getcwd()
                with open(record, "a", encoding="utf-8") as f:
                    _ = f.write(os.path.join(at, os.fsdecode(path)) + "\n")
                return real(path, *args, dir_fd=dir_fd, **kwargs) if dir_fd is not None else real(path, *args, **kwargs)
            return remove

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   *(mock.patch.object(os, name, side_effect=recorder(getattr(os, name)))
                                     for name in ("unlink", "remove", "rmdir", "removedirs")),
                                   mock.patch.object(shutil, "rmtree", side_effect=recorder(shutil.rmtree)))
        self.assertEqual(code, 0, said)
        self.assertFalse(gone.exists(), said)
        removed = record.read_text(encoding="utf-8").splitlines()
        self.assertIn(str(gone), removed, "the record sees the workers' removals")
        subdirs = {f"{i:02x}" for i in range(256)}
        wrong = [p for p in removed if p.startswith(f"{self.root}/") and not (
            os.path.dirname(os.path.relpath(p, cache)) in subdirs and p.endswith(("-a", "-d")))]
        self.assertEqual(wrong, [], said)
        self.assertEqual(os.stat(cache).st_ino, before.st_ino, "the same directory, not one made again in its place")
        for kept in ("README", "trim.txt", "testexpire.txt", "fuzz/example.com/FuzzX/seed-a", "stray-d", "0A/0a01-a",
                     "00/notes.txt", "01", "02/0201-a", *subdirs):
            self.assertTrue(os.path.lexists(cache / kept), f"{kept}: {said}")
        self.assertTrue(target.exists(), said)

    def test_gocache_trim_leaves_every_other_go_cache_to_go_caches(self) -> None:
        # Only the shared GOCACHE, gocache at the top of a root, is trimmed in place; any other Go
        # cache (a worktree's own, Go's default go-build) is go-caches', which removes it whole while
        # no Go build runs. A gocache that is not a Go cache, or is a symlink, is left alone too.
        shared = self.shared_gocache()
        deeper, default = self.shared_gocache("scratch/wt"), self.shared_gocache("scratch", "go-build")
        plain = self.root / "nvme" / "gocache"
        (plain / "ab").mkdir(parents=True)  # no README or trim.txt: not a Go build cache
        linked = self.root / "cache"
        linked.mkdir()
        (linked / "gocache").symlink_to(deeper)
        trimmed = self.entry(shared, "ab01-a", 26)
        others = [self.entry(c, "ab01-a", 26) for c in (deeper, default)]
        _ = (plain / "ab" / "ab01-a").write_text("x", encoding="utf-8")
        others.append(self.used(plain / "ab" / "ab01-a", 26))
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", self.root / "nvme", linked))
        self.assertEqual(code, 0, said)
        self.assertFalse(trimmed.exists(), said)
        self.assertEqual([p for p in others if not p.exists()], [], said)
        self.assertNotIn(f"{deeper}:", said)
        self.assertNotIn(f"{default}:", said)

    def test_gocache_trim_never_follows_a_subdirectory_swapped_for_a_symlink(self) -> None:
        # Root runs the step in a directory the box user writes: a subdirectory swapped for a symlink
        # would take an unlink anywhere. It is opened without following one, kept and said, and the
        # step fails, so the run's notice tells the box's fan.
        cache = self.shared_gocache()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        bait = elsewhere / "ff01-a"
        _ = bait.write_text("x", encoding="utf-8")
        _ = self.used(bait, 26)
        (cache / "ff").rmdir()
        (cache / "ff").symlink_to(elsewhere)
        trimmed = self.entry(cache, "ab01-a", 26)
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"))
        self.assertEqual(code, 1, said)
        self.assertTrue(bait.exists(), said)
        self.assertFalse(trimmed.exists(), said)
        self.assertIn(f"keep {cache}/ff: cannot open it", said)

    def test_gocache_trim_stops_at_the_time_budget_and_leaves_the_cache_whole(self) -> None:
        # Past the run's time budget the step removes no further entry and says it stopped, whether the
        # age rule or the cap picked what it removes; each entry goes by one unlink, so what it leaves
        # is a valid cache: every subdirectory, README and trim.txt in place, each entry there or not.
        # The budget leaves a loaded box's setup up to 4 s before the first round of unlinks: a 1 s
        # budget removed nothing at times, the setup alone outlasting it (PR #941, a 1.2 s delay).
        real_unlink = os.unlink

        def slow_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
            real_unlink(path, *args, **kwargs)
            time.sleep(2.5)  # 2 workers: the 4 s budget runs out in their second round

        for case, hours_ago, settings in (("age", 26, {}), ("cap", 10, {"GOCACHE_CAP_BYTES": 0})):
            with self.subTest(case):
                cache = self.shared_gocache(f"scratch-{case}")
                entries = [self.entry(cache, f"{i:02x}01-a", hours_ago) for i in range(8)]
                log = self.root / f"log-{case}.jsonl"
                # A lock of its own: a removing run holds the run's lock until its process exits.
                code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(cache.parent, AGENT_CLEAN_LOG=str(log)),
                                           mock.patch.object(os, "unlink", side_effect=slow_unlink), BUDGET_SECONDS=4,
                                           LOCK=str(self.root / f"lock-{case}" / "run.lock"), GOCACHE_WORKERS=2, **settings)
                self.assertEqual(code, 0, said)
                left = [p for p in entries if p.exists()]
                self.assertTrue(0 < len(left) < len(entries), said)
                self.assertIn(f"gocache-trim: time budget reached; {cache}: ", said)
                self.assertIn("subdirectories left for the next run", said)
                self.assertTrue((cache / "README").is_file() and (cache / "trim.txt").is_file(), said)
                self.assertEqual([f"{i:02x}" for i in range(256) if not (cache / f"{i:02x}").is_dir()], [], said)
                line = json.loads(log.read_text(encoding="utf-8"))
                self.assertEqual((line["ok"], line["budget_reached"], line["steps"][0]["removed"]),
                                 (True, True, len(entries) - len(left)), line)

    def test_gocache_trim_removes_with_as_many_workers_as_its_setting_and_no_more(self) -> None:
        # On sami-devbox an unlink of a cache entry waits on XFS's deferred inode inactivation: one at a
        # time ran at about 96 files a second, 16 processes at 403 to 1,722, and 16 threads of one
        # process at 24 to 2,324. So the subdirectories are worked on by AGENT_CLEAN_GOCACHE_WORKERS
        # processes at once. Each unlink here writes its process and its start and end to a file
        # the processes share, and takes 0.3 s.
        for workers in (1, 4):
            with self.subTest(workers=workers):
                cache = self.shared_gocache(f"scratch-{workers}")
                entries = [self.entry(cache, f"{i:02x}01-a", 26) for i in range(16)]
                calls = self.root / f"unlinks-{workers}"
                real_unlink = os.unlink

                def unlink(path: Any, *args: Any, calls: Path = calls, **kwargs: Any) -> None:
                    began = time.monotonic()
                    real_unlink(path, *args, **kwargs)
                    time.sleep(0.3)
                    with open(calls, "a", encoding="utf-8") as f:
                        _ = f.write(f"{os.getpid()} {began} {time.monotonic()}\n")

                code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(cache.parent),
                                           mock.patch.object(os, "unlink", side_effect=unlink),
                                           LOCK=str(self.root / f"lock-{workers}" / "run.lock"), GOCACHE_WORKERS=workers)
                self.assertEqual(code, 0, said)
                self.assertEqual([p for p in entries if p.exists()], [], said)
                rows = [line.split() for line in calls.read_text(encoding="utf-8").splitlines()]
                pids = {int(pid) for pid, _, _ in rows}
                self.assertEqual(len(pids), workers, rows)
                self.assertNotIn(os.getpid(), pids, "the work is the workers', not the run's own process")
                most = max(sum(float(b) <= float(t) < float(e) for _, b, e in rows) for _, t, _ in rows)
                self.assertEqual(most, workers, rows)

    @staticmethod
    def blocks(*paths: Path) -> list[int]:
        """The bytes each of PATHS takes on disk, as the step counts them (st_blocks)."""
        return [os.stat(p).st_blocks * 512 for p in paths]

    def test_gocache_trim_over_its_cap_removes_the_oldest_entries_first_down_to_the_cap(self) -> None:
        # Without -trimpath Go keys each package's compile by its absolute directory (buildActionID in
        # cmd/go/internal/work/exec.go), so every worktree adds its own copy of each package, and the
        # cache outgrows any age rule within a day. Past the age rule, a cache still over its cap
        # (AGENT_CLEAN_GOCACHE_CAP_GIB) loses entries oldest first, and only until it is under the
        # cap. Directory order is not age order here: the newest entry is in 00, the oldest in ff.
        cache = self.shared_gocache()
        ages = {"00": 4, "40": 6, "80": 8, "c0": 10, "e0": 12, "ff": 14}
        entries = {sub: self.entry(cache, f"{sub}01-a", hours) for sub, hours in ages.items()}
        sizes = dict(zip(entries, self.blocks(*entries.values()), strict=True))
        cap = sum(sizes.values()) - sizes["ff"] - sizes["e0"]  # the two oldest must go, and no more
        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   GOCACHE_CAP_BYTES=cap)
        self.assertEqual(code, 0, said)
        self.assertEqual(sorted(sub for sub, p in entries.items() if not p.exists()), ["e0", "ff"], said)
        self.assertIn(f"gocache-trim: {cache}: removed 0 entries last used over 25 h ago", said)
        self.assertIn("; then 2 more, oldest first, ", said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual((step["ok"], step["removed"], step["bytes"]), (True, 2, sizes["ff"] + sizes["e0"]), step)

    def test_gocache_trim_under_its_cap_after_the_age_rule_removes_nothing_more(self) -> None:
        # The cap counts what the age rule left: what that removed no longer counts against it.
        cache = self.shared_gocache()
        old = self.entry(cache, "0001-a", 26)
        kept = [self.entry(cache, "4001-a", 10), self.entry(cache, "8001-a", 5)]
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   GOCACHE_CAP_BYTES=sum(self.blocks(*kept)))
        self.assertEqual(code, 0, said)
        self.assertFalse(old.exists(), said)
        self.assertEqual([p for p in kept if not p.exists()], [], said)
        self.assertIn(f"gocache-trim: {cache}: removed 1 entries last used over 25 h ago", said)
        self.assertNotIn("oldest first", said)

    def test_gocache_trim_never_removes_an_entry_used_within_the_floor_even_over_its_cap(self) -> None:
        # Never anything used in the last 2 hours, the on-call's rule: Go marks an entry used only once
        # its mtime is over an hour old, so an entry used 2 hours ago can show an mtime up to 3 hours
        # old, and the floor (AGENT_CLEAN_GOCACHE_FLOOR_HOURS) is 3 hours. No cap removes an entry
        # within it. The cache stays over its cap, which the step says, and the run does not fail.
        cache = self.shared_gocache()
        inside = [self.entry(cache, "0001-a", 0.5), self.entry(cache, "4001-d", 2.9)]
        outside = self.entry(cache, "8001-a", 4)
        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   GOCACHE_CAP_BYTES=0)
        self.assertEqual(code, 0, said)
        self.assertFalse(outside.exists(), said)
        self.assertEqual([p for p in inside if not p.exists()], [], said)
        self.assertIn("; then 1 more, oldest first, ", said)
        self.assertIn("; still over its cap of 0.0 GiB: ", said)
        self.assertIn("in 2 entries last used within the floor of 3 h, which it never removes", said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual((step["ok"], step["removed"], step["kept"].get("floor")), (True, 1, 2), step)

    def test_gocache_trim_says_why_when_entries_used_since_its_read_keep_it_over_its_cap(self) -> None:
        # The box dry run at 2026-12-25 10:18Z ended 0.6 GiB over the cap with 332.7 GiB in the floor:
        # between the step's read and its cap pass, builds used entries, and a trim by hand was
        # removing some. That is not the floor's doing, and the step must not say it is. Here the
        # oldest entry is used again between the two passes, so the cap's pass passes it over.
        cache = self.shared_gocache()
        oldest, newer = self.entry(cache, "0001-a", 10), self.entry(cache, "4001-a", 8)
        held = self.entry(cache, "8001-a", 1)
        real = self.m.gocache_pass
        calls: list[int] = []

        def passes(*args: Any) -> Any:
            calls.append(1)
            if len(calls) == 2:  # the removing pass begins: a build uses the oldest entry
                _ = self.used(oldest, 0)
            return real(*args)

        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   mock.patch.object(self.m, "gocache_pass", side_effect=passes, create=True),
                                   GOCACHE_CAP_BYTES=sum(self.blocks(newer, held)))
        self.assertEqual(code, 0, said)
        self.assertEqual([p for p in (oldest, newer, held) if not p.exists()], [], said)
        self.assertIn("; still over its cap of 0.0 GiB: entries were used or removed since it read them; "
                      + "the next run goes on", said)
        self.assertNotIn("within the floor", said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual((step["ok"], step["removed"], step["kept"].get("floor")), (True, 0, None), step)

    def test_gocache_trim_refuses_a_floor_under_3_hours_an_age_limit_under_it_a_negative_cap_or_no_workers(self) -> None:
        # A floor or an age limit under 3 hours could take an entry used in the last 2, whose mtime
        # Go may not have refreshed for an hour more.
        cache = self.shared_gocache()
        old = self.entry(cache, "ab01-a", 26)
        for n, settings in enumerate(({"GOCACHE_FLOOR_HOURS": 2}, {"GOCACHE_HOURS": 2}, {"GOCACHE_CAP_BYTES": -2**30},
                                      {"GOCACHE_WORKERS": 0})):
            with self.subTest(**settings):
                # A lock of its own: a removing run holds the run's lock until its process exits.
                code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                           LOCK=str(self.root / f"lock-{n}" / "run.lock"), **settings)
                self.assertEqual(code, 1, said)
                self.assertTrue(old.exists(), said)
                self.assertIn("gocache-trim: refused: AGENT_CLEAN_GOCACHE_FLOOR_HOURS must be 3 or more, "
                              + "AGENT_CLEAN_GOCACHE_HOURS no less than it, AGENT_CLEAN_GOCACHE_CAP_GIB 0 or more and "
                              + "AGENT_CLEAN_GOCACHE_WORKERS 1 or more", said)
                self.assertIn("; removing nothing", said)

    def test_gocache_trim_removes_only_in_the_tree_it_checked_when_a_parent_is_swapped(self) -> None:
        # The review of dbb3cc9b: the cache was checked by its path and opened again by it, with
        # O_NOFOLLOW on the last part only, so a parent swapped for a symlink in between led the trim
        # into another tree. It is opened once now, a part at a time from /, and used by that handle.
        cache = self.shared_gocache()
        checked = self.entry(cache, "ab01-a", 26)
        other = self.shared_gocache("elsewhere")
        bait = self.entry(other, "ab02-a", 26)
        real = self.m.trim_gocache

        def swapped(*args: Any) -> Any:
            (self.root / "scratch").rename(self.root / "scratch.checked")
            (self.root / "scratch").symlink_to(self.root / "elsewhere")
            return real(*args)

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(self.m, "trim_gocache", side_effect=swapped))
        self.assertEqual(code, 0, said)
        self.assertTrue(bait.exists(), said)
        self.assertFalse((self.root / "scratch.checked" / checked.relative_to(self.root / "scratch")).exists(), said)

    def test_gocache_trim_refuses_a_cache_with_a_filesystem_mounted_in_it(self) -> None:
        # A bind mount of the same filesystem at a subdirectory, or a mount in a cached executable's
        # directory, has the cache's device: the mount table says what is mounted there.
        cache = self.shared_gocache()
        old = self.entry(cache, "ab01-a", 26)
        mountinfo = self.root / "mountinfo"
        _ = mountinfo.write_text("1 0 8:1 / / rw - xfs /dev/md127 rw\n"
                                 + f"36 1 8:1 /x {cache}/00 rw - xfs /dev/md127 rw\n", encoding="utf-8")
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   MOUNTINFO=str(mountinfo))
        self.assertEqual(code, 1, said)
        self.assertTrue(old.exists(), said)
        self.assertIn(f"gocache-trim: {cache}: a filesystem is mounted at or under it ({cache}/00)", said)

    def test_gocache_trim_removes_a_cached_executable_by_a_walk_that_stays_on_its_device(self) -> None:
        # A cached executable is a directory: it goes by a walk of handles that refuses another device.
        top = self.root / "t"
        tool = top / "1206-d"
        (tool / "sub").mkdir(parents=True)
        _ = (tool / "stringer").write_bytes(b"x" * 8192)
        _ = (tool / "sub" / "f").write_bytes(b"x" * 8192)
        fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        dev, mnt = os.stat(tool).st_dev, self.m.fd_mount_id(fd)
        with self.assertRaises(OSError):  # what a filesystem mounted in it would show
            _ = self.m.gocache_tree("1206-d", fd, dev + 1, mnt, True)
        self.assertTrue((tool / "sub" / "f").exists() and (tool / "stringer").exists())
        self.assertGreaterEqual(self.m.gocache_tree("1206-d", fd, dev, mnt, False), 2 * 8192)
        self.assertTrue((tool / "sub" / "f").exists())
        self.assertGreaterEqual(self.m.gocache_tree("1206-d", fd, dev, mnt, True), 2 * 8192)
        self.assertFalse(tool.exists())

    def test_gocache_trim_kills_a_worker_stuck_in_a_removal_at_the_budget(self) -> None:
        # The review of dbb3cc9b: the run waited on its workers with no deadline. Past the budget,
        # a worker still in a removal after GOCACHE_GRACE_SECONDS is killed and reaped.
        cache = self.shared_gocache()
        entries = [self.entry(cache, f"{i:02x}01-a", 26) for i in range(4)]

        def stuck(*_: Any, **__: Any) -> None:
            time.sleep(40)

        log = self.root / "log.jsonl"
        began = time.monotonic()
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   mock.patch.object(os, "unlink", side_effect=stuck), BUDGET_SECONDS=1,
                                   GOCACHE_GRACE_SECONDS=1)
        self.assertLess(time.monotonic() - began, 20, said)
        self.assertEqual(code, 0, said)
        self.assertEqual([p for p in entries if not p.exists()], [], said)
        self.assertIn("; stopped at the time budget", said)
        self.assertTrue(json.loads(log.read_text(encoding="utf-8"))["budget_reached"], said)

    def test_gocache_trim_says_the_budget_stopped_it_in_its_last_subdirectory(self) -> None:
        # The review of dbb3cc9b: a deadline in the last subdirectory, with nothing left to hand out,
        # read as a pause on memory pressure, and the log's budget_reached stayed false.
        cache = self.shared_gocache()
        entries = [self.entry(cache, f"ff{i:02x}-a", 26) for i in range(6)]
        real_unlink = os.unlink

        def slow(path: Any, *args: Any, **kwargs: Any) -> None:
            real_unlink(path, *args, **kwargs)
            time.sleep(0.6)

        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   mock.patch.object(os, "unlink", side_effect=slow), BUDGET_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertTrue(any(p.exists() for p in entries), said)
        self.assertIn("; stopped at the time budget", said)
        self.assertNotIn("paused out", said)
        self.assertTrue(json.loads(log.read_text(encoding="utf-8"))["budget_reached"], said)

    def test_gocache_trim_under_a_deadline_leaves_no_older_entry_while_a_newer_one_went(self) -> None:
        # The cap removes an hour of the oldest at a time, each hour a pass of its own, so a deadline
        # never leaves an entry while a newer one has gone (but within an hour).
        cache = self.shared_gocache()
        older, newer = self.entry(cache, "ff01-a", 20), self.entry(cache, "0001-a", 5)
        real_unlink = os.unlink

        def slow(path: Any, *args: Any, **kwargs: Any) -> None:
            real_unlink(path, *args, **kwargs)
            time.sleep(4.5)  # past the 4 s budget, which leaves a loaded box's setup up to 4 s (PR #941)

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(os, "unlink", side_effect=slow), BUDGET_SECONDS=4, GOCACHE_CAP_BYTES=0)
        self.assertEqual(code, 0, said)
        self.assertFalse(older.exists(), said)
        self.assertTrue(newer.exists(), said)

    def test_gocache_trim_skips_an_entry_used_between_its_first_look_and_its_removal(self) -> None:
        # Go's own trimSubdir looks, then removes. Right before a removal the step reads the entry's
        # mtime again, and keeps one a go command used since. The cap is judged after the age rule,
        # from what it left: the kept entry counts, and the next oldest goes in its place.
        cache = self.shared_gocache()
        target, fresh = self.entry(cache, "ab01-a", 26), self.entry(cache, "cd01-a", 5)
        removing, touched = self.root / "removing", self.root / "touched"
        real_pass, real_stat = self.m.gocache_pass, os.stat
        calls: list[int] = []

        def passes(*args: Any) -> Any:
            calls.append(1)
            if len(calls) == 2:  # the first removing pass begins
                removing.touch()
            return real_pass(*args)

        def look(path: Any, *args: Any, **kwargs: Any) -> Any:
            st = real_stat(path, *args, **kwargs)
            if path == "ab01-a" and removing.exists() and not touched.exists():
                touched.touch()
                os.utime(path, dir_fd=kwargs.get("dir_fd"), follow_symlinks=False)  # a go command uses it now
            return st

        log = self.root / "log.jsonl"
        cap = self.blocks(fresh)[0]
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   mock.patch.object(self.m, "gocache_pass", side_effect=passes, create=True),
                                   mock.patch.object(os, "stat", side_effect=look), GOCACHE_CAP_BYTES=cap)
        self.assertEqual(code, 0, said)
        self.assertTrue(target.exists(), said)
        self.assertFalse(fresh.exists(), said)
        self.assertNotIn("still over its cap", said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual((step["removed"], step["kept"].get("refreshed")), (1, 1), step)

    def test_gocache_trim_refuses_a_root_with_a_symlink_on_its_path(self) -> None:
        # The re-review of ccf17b8a: roots() resolved a root with realpath, and a part swapped for a
        # symlink in the meantime sent the trim to another tree's gocache. Its roots are not resolved
        # now, and one with a symlink anywhere on its path is refused.
        other = self.shared_gocache("elsewhere")
        bait = self.entry(other, "ab01-a", 26)
        (self.root / "link").symlink_to(self.root / "elsewhere")
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "link"))
        self.assertEqual(code, 0, said)
        self.assertTrue(bait.exists(), said)
        self.assertIn(f"gocache-trim: refused root {self.root / 'link'}: ", said)

    def test_gocache_tree_keeps_a_directory_swapped_between_its_listing_and_its_open(self) -> None:
        # As shutil.rmtree does: a directory the walk opens must be the one its listing read.
        top = self.root / "t"
        tool = top / "1206-d"
        (tool / "sub").mkdir(parents=True)
        _ = (tool / "sub" / "f").write_bytes(b"x")
        fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        dev = os.stat(tool).st_dev
        real_stat = os.stat

        def listing(path: Any, *args: Any, **kwargs: Any) -> Any:
            st = real_stat(path, *args, **kwargs)
            if path == "sub":  # the listing saw another directory than the one now there
                return os.stat_result((st.st_mode, st.st_ino + 1, *tuple(st)[2:]))
            return st

        mnt = self.m.fd_mount_id(fd)
        with mock.patch.object(os, "stat", side_effect=listing), self.assertRaises(OSError):
            _ = self.m.gocache_tree("1206-d", fd, dev, mnt, True)
        self.assertTrue((tool / "sub" / "f").exists())

    def test_gocache_trim_finishes_a_cached_executable_whose_files_another_removed_meanwhile(self) -> None:
        # The re-review of ccf17b8a: a file of a cached executable gone before its unlink left the
        # directory half removed, counted as nothing and said nowhere.
        cache = self.shared_gocache()
        tool = cache / "12" / "1206-d"
        tool.mkdir()
        for name in ("a", "b"):
            _ = (tool / name).write_bytes(b"x" * 8192)
        _ = self.used(tool, 26)
        real_unlink = os.unlink

        def raced(path: Any, *args: Any, **kwargs: Any) -> None:  # another process takes it first
            real_unlink(path, *args, **kwargs)
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)

        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   mock.patch.object(os, "unlink", side_effect=raced))
        self.assertEqual(code, 0, said)
        self.assertFalse(tool.exists(), said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual((step["removed"], step["kept"].get("vanished")), (1, 2), step)

    def test_gocache_trim_workers_die_with_the_run(self) -> None:
        # Each worker asks the kernel for SIGKILL when the run that forked it ends (PR_SET_PDEATHSIG).
        cache = self.shared_gocache()
        _ = [self.entry(cache, f"{i:02x}01-a", 26) for i in range(4)]
        record = self.root / "workers"
        real_unlink = os.unlink

        def unlink(path: Any, *args: Any, **kwargs: Any) -> None:
            sig = ctypes.c_int(0)
            _ = ctypes.CDLL(None, use_errno=True).prctl(2, ctypes.byref(sig))  # PR_GET_PDEATHSIG
            with open(record, "a", encoding="utf-8") as f:
                _ = f.write(f"{os.getppid()} {sig.value}\n")
            real_unlink(path, *args, **kwargs)

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(os, "unlink", side_effect=unlink), GOCACHE_WORKERS=2)
        self.assertEqual(code, 0, said)
        rows = [line.split() for line in record.read_text(encoding="utf-8").splitlines()]
        self.assertEqual({(int(ppid), int(sig)) for ppid, sig in rows}, {(os.getpid(), int(signal.SIGKILL))}, rows)

    def test_gocache_trim_leaks_no_pipe_when_a_signal_comes_as_a_fork_returns(self) -> None:
        # The re-review of ccf17b8a: the run unblocked signals before it closed the worker's ends of
        # the two pipes, so a signal then left both open. A signal at that unblocking is raised here.
        cache = self.shared_gocache()
        _ = self.entry(cache, "ab01-a", 26)
        me = os.getpid()
        pipes: list[tuple[int, int]] = []
        armed = [False]
        real_pipe, real_mask = os.pipe, signal.pthread_sigmask

        def pipe() -> tuple[int, int]:
            ends = real_pipe()
            if os.getpid() == me:
                pipes.extend((fd, os.fstat(fd).st_ino) for fd in ends)
            return ends

        def mask(how: Any, signals: Any) -> Any:
            old = real_mask(how, signals)
            if os.getpid() == me:
                if how == signal.SIG_BLOCK and set(signals) == set(signal.valid_signals()):
                    armed[0] = True
                elif how == signal.SIG_SETMASK and armed[0]:
                    armed[0] = False
                    raise RuntimeError("a signal as the fork returns")
            return old

        def still_open(fd: int, ino: int) -> bool:
            try:
                st = os.fstat(fd)
            except OSError:
                return False
            return stat.S_ISFIFO(st.st_mode) and st.st_ino == ino

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(os, "pipe", side_effect=pipe),
                                   mock.patch.object(signal, "pthread_sigmask", side_effect=mask), GOCACHE_WORKERS=1)
        self.assertEqual(code, 1, said)
        self.assertEqual(len(pipes), 4, pipes)
        self.assertEqual([fd for fd, ino in pipes if still_open(fd, ino)], [], said)

    def test_gocache_trim_waits_out_its_grace_without_spinning(self) -> None:
        # The re-review of ccf17b8a: past the budget the wait for the workers had no floor, and spun.
        cache = self.shared_gocache()
        _ = [self.entry(cache, f"{i:02x}01-a", 26) for i in range(2)]
        me = os.getpid()
        calls = [0]
        real_select = self.m.select.select

        def counting(*args: Any) -> Any:
            if os.getpid() == me and self.m.BUDGET.left() <= 0:  # the waits in the grace, past the budget
                calls[0] += 1
            return real_select(*args)

        def stuck(*_: Any, **__: Any) -> None:
            time.sleep(40)

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(os, "unlink", side_effect=stuck),
                                   mock.patch.object(self.m.select, "select", side_effect=counting),
                                   BUDGET_SECONDS=1, GOCACHE_GRACE_SECONDS=1)
        self.assertEqual(code, 0, said)
        self.assertLess(calls[0], 30, said)  # 0.1 s at least each, in a grace of 1 s

    def test_gocache_trim_counts_no_entry_another_removed_against_its_cap(self) -> None:
        # An entry past the age limit that another removes first is gone: the cap, judged after the
        # age rule from what it left, does not count it, and reports no cache over its cap.
        cache = self.shared_gocache()
        gone, fresh = self.entry(cache, "ab01-a", 26), self.entry(cache, "cd01-a", 5)
        real_pass = self.m.gocache_pass
        calls: list[int] = []

        def passes(*args: Any) -> Any:
            calls.append(1)
            if len(calls) == 2:  # another removes it before the age rule comes to it
                gone.unlink()
            return real_pass(*args)

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(self.m, "gocache_pass", side_effect=passes),
                                   GOCACHE_CAP_BYTES=self.blocks(fresh)[0])
        self.assertEqual(code, 0, said)
        self.assertTrue(fresh.exists(), said)
        self.assertNotIn("still over its cap", said)

    def test_gocache_trim_takes_the_oldest_day_of_the_age_rule_first(self) -> None:
        # The age rule goes a day past the limit at a time, oldest first, each day a pass of its own,
        # so a deadline never leaves a 72 h entry while a 26 h one went.
        cache = self.shared_gocache()
        older, newer = self.entry(cache, "ff01-a", 72), self.entry(cache, "0001-a", 26)
        real_unlink = os.unlink

        def slow(path: Any, *args: Any, **kwargs: Any) -> None:
            real_unlink(path, *args, **kwargs)
            time.sleep(4.5)  # past the 4 s budget, which leaves a loaded box's setup up to 4 s (PR #941)

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(os, "unlink", side_effect=slow), BUDGET_SECONDS=4)
        self.assertEqual(code, 0, said)
        self.assertFalse(older.exists(), said)
        self.assertTrue(newer.exists(), said)

    def test_gocache_trim_checks_mounts_under_the_name_the_kernel_gives_the_cache_now(self) -> None:
        # The third review of 31896cbb: the cache's parent renamed after the cache was opened, and
        # before the mount table was read, left the check comparing the old path while the table
        # named the new one, and a bind mount in it passed. The name compared is the kernel's for
        # the open cache, checked to still be that directory; a name that is not is refused.
        for case in ("renamed", "elsewhere"):
            with self.subTest(case):
                cache = self.shared_gocache(f"scratch-{case}")
                old = self.entry(cache, "ab01-a", 26)
                moved = self.root / f"moved-{case}"
                (self.root / "elsewhere").mkdir(exist_ok=True)
                mountinfo = self.root / f"mountinfo-{case}"
                _ = mountinfo.write_text(f"36 1 8:1 /x {moved}/gocache/00 rw - xfs /dev/md127 rw\n", encoding="utf-8")
                real_markers, real_readlink = self.m.go_cache_markers, os.readlink

                def markers(fd: int, cache: Path = cache, moved: Path = moved) -> bool:
                    if not moved.exists():
                        cache.parent.rename(moved)  # between the open and the mount table
                    return real_markers(fd)

                def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
                    frame = sys._getframe(1)
                    while frame is not None and frame.f_code.co_name != "shared_gocaches":
                        frame = frame.f_back
                    if str(path).startswith("/proc/self/fd/") and frame is not None:
                        return str(self.root / "elsewhere")  # a name that is not the open cache
                    return real_readlink(path, *args, **kwargs)

                patches = [mock.patch.object(self.m, "go_cache_markers", side_effect=markers)] if case == "renamed" else \
                    [mock.patch.object(os, "readlink", side_effect=readlink)]
                code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(cache.parent), *patches,
                                           MOUNTINFO=str(mountinfo), LOCK=str(self.root / f"lock-{case}" / "run.lock"))
                self.assertEqual(code, 1, said)
                where = moved / "gocache" if case == "renamed" else cache
                self.assertTrue((where / old.relative_to(cache)).exists(), said)
                self.assertIn("a filesystem is mounted at or under it" if case == "renamed" else "its name changed", said)

    def test_gocache_trim_warns_over_its_cap_when_refreshed_entries_stay(self) -> None:
        # The third review of 31896cbb: an aged file refreshed before the removing pass looked at it,
        # or a cached executable refreshed between its two looks, stayed uncounted, and 16,384 bytes
        # on an 8,192-byte cap drew no warning. What is left is now measured by the removing pass.
        for case in ("file-before", "directory-between"):
            with self.subTest(case):
                cache = self.shared_gocache(f"scratch-{case}")
                held = self.entry(cache, "ef01-a", 1)  # inside the floor: no cap removes it
                if case == "file-before":
                    target = self.entry(cache, "ab01-a", 26)
                else:
                    target = cache / "ab" / "ab01-d"
                    target.mkdir()
                    _ = (target / "tool").write_bytes(b"x" * 8192)
                    _ = self.used(target, 26)
                removing, touched = self.root / f"removing-{case}", self.root / f"touched-{case}"
                real_pass, real_stat = self.m.gocache_pass, os.stat
                calls: list[int] = []

                def passes(*args: Any, case: str = case, target: Path = target, removing: Path = removing,
                           calls: list[int] = calls) -> Any:
                    calls.append(1)
                    if len(calls) == 2:
                        if case == "file-before":
                            _ = self.used(target, 0)  # used before the removing pass looks at it
                        removing.touch()
                    return real_pass(*args)

                def look(path: Any, *args: Any, case: str = case, removing: Path = removing, touched: Path = touched,
                         **kwargs: Any) -> Any:
                    st = real_stat(path, *args, **kwargs)
                    if case == "directory-between" and path == "ab01-d" and removing.exists() and not touched.exists():
                        touched.touch()
                        os.utime(path, dir_fd=kwargs.get("dir_fd"), follow_symlinks=False)  # used between the looks
                    return st

                code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(cache.parent),
                                           mock.patch.object(self.m, "gocache_pass", side_effect=passes),
                                           mock.patch.object(os, "stat", side_effect=look),
                                           GOCACHE_CAP_BYTES=self.blocks(held)[0],
                                           LOCK=str(self.root / f"lock-{case}" / "run.lock"))
                self.assertEqual(code, 0, said)
                self.assertTrue(target.exists() and held.exists(), said)
                self.assertIn("; still over its cap of 0.0 GiB", said)

    def test_gocache_trim_worker_whose_death_signal_cannot_be_set_does_nothing(self) -> None:
        # The third review of 31896cbb: with prctl failing, the worker went on, outlived its run and
        # removed. It exits at once now, non-zero, and the run reports it.
        cache = self.shared_gocache()
        entries = [self.entry(cache, f"{i:02x}01-a", 26) for i in range(4)]
        real_libc = self.m.LIBC

        class Failing:
            @staticmethod
            def prctl(*_: Any) -> int:
                return -1

            def __getattr__(self, name: str) -> Any:
                return getattr(real_libc, name)

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   LIBC=Failing(), GOCACHE_WORKERS=2)
        self.assertEqual(code, 1, said)
        self.assertEqual([p for p in entries if not p.exists()], [], said)
        self.assertIn("gocache-trim's worker ", said)

    def test_gocache_bands_plans_from_the_occupied_minutes_not_every_day(self) -> None:
        # The third review of 31896cbb: the planner walked every day of the span and every occupied
        # minute in each, so 400 minutes spread over 120 years took 1.2 s before any budget check.
        minute = 60 * 10**9
        day = 86400 * 10**9
        start = (time.time_ns() // minute - 120 * 365 * 1440) * minute
        histogram = Counter({(start + k * (120 * 365 * day // 400)) // minute: 8192 for k in range(400)})
        until = max(histogram) * minute + minute
        began = time.monotonic()
        spans = self.m.gocache_bands(histogram, until, day)
        self.assertLess(time.monotonic() - began, 0.3)
        self.assertEqual(len(spans), 400)
        self.assertTrue(all(lo < hi <= until for lo, hi in spans) and spans == sorted(spans))
        self.assertTrue(all(any(lo <= m * minute < hi for lo, hi in spans) for m in histogram))

    def mounts(self, other: str) -> Any:
        """fd_mount_id patched: a directory whose kernel name ends in OTHER is on mount 99, all else on 7."""
        def mount_id(fd: int) -> int:
            return 99 if os.readlink(f"/proc/self/fd/{fd}").endswith(other) else 7
        return mock.patch.object(self.m, "fd_mount_id", side_effect=mount_id, create=True)

    def test_gocache_trim_keeps_a_subdirectory_on_another_mount_found_by_its_handle(self) -> None:
        # The review of a58da8c7: a mount found by its path in the mount table can be missed by a
        # rename around the table's read. Each directory the trim opens is now checked by its
        # handle (mnt_id in /proc/self/fdinfo) to be on the cache's own mount, which a bind mount
        # of the same filesystem is not, whatever its path.
        for case in ("plain", "renamed-around-the-read"):
            with self.subTest(case):
                cache = self.shared_gocache(f"scratch-{case}")
                held, free = self.entry(cache, "0001-a", 26), self.entry(cache, "ab01-a", 26)
                moved = self.root / f"moved-{case}"
                mountinfo = self.root / f"mountinfo-{case}"
                _ = mountinfo.write_text(f"36 1 8:1 /x {moved}/gocache/00 rw - xfs /dev/md127 rw\n", encoding="utf-8")
                real = self.m.mounts_at_or_under

                def around(path: str, cache: Path = cache, moved: Path = moved) -> Any:
                    cache.parent.rename(moved)  # away, as the table is read
                    try:
                        return real(path)
                    finally:
                        moved.rename(cache.parent)  # and back

                patches = [self.mounts("/gocache/00")]
                if case == "renamed-around-the-read":
                    patches.append(mock.patch.object(self.m, "mounts_at_or_under", side_effect=around))
                code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(cache.parent), *patches,
                                           MOUNTINFO=str(mountinfo), LOCK=str(self.root / f"lock-{case}" / "run.lock"))
                self.assertEqual(code, 1, said)
                self.assertTrue(held.exists(), said)
                self.assertFalse(free.exists(), said)
                self.assertIn(f"keep {cache}/00: it is on another mount", said)

    def test_gocache_trim_keeps_a_cached_executable_with_a_mount_inside(self) -> None:
        cache = self.shared_gocache()
        tool = cache / "12" / "1206-d"
        (tool / "sub").mkdir(parents=True)
        _ = (tool / "sub" / "f").write_bytes(b"x" * 8192)
        _ = self.used(tool, 26)
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   self.mounts("/1206-d/sub"))
        self.assertEqual(code, 1, said)
        self.assertTrue((tool / "sub" / "f").exists(), said)
        self.assertIn(f"keep {tool}: ", said)
        self.assertIn("on another mount", said)

    def test_gocache_trim_refuses_a_cache_bound_at_gocache_from_another_mount(self) -> None:
        # The review of a6ab6389: the cache was opened with plain opens and its own mnt_id taken as
        # the baseline, so an outside cache bound at gocache passed, and root removed its entries.
        # gocache is opened from its root's handle by openat2 (RESOLVE_NO_XDEV), and must be on the
        # root's mount. Here everything at or under gocache reads as mount 99, the root as 7.
        cache = self.shared_gocache()
        old = self.entry(cache, "ab01-a", 26)

        def mount_id(fd: int) -> int:
            return 99 if "/gocache" in os.readlink(f"/proc/self/fd/{fd}") else 7

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(self.m, "fd_mount_id", side_effect=mount_id, create=True))
        self.assertEqual(code, 1, said)
        self.assertTrue(old.exists(), said)
        self.assertIn(f"gocache-trim: {cache}: it is not on its root's mount", said)

    def test_gocache_trim_keeps_a_cached_executable_whole_when_a_directory_in_it_is_another_mount(self) -> None:
        # The review of a6ab6389: the walk unlinked the files it met before it came to the mount,
        # leaving the entry half stripped, and counted it as unknown. Every directory in it is now
        # walked first, removing nothing, and a mount anywhere keeps it whole, counted as a mount.
        cache = self.shared_gocache()
        tool = cache / "12" / "1206-d"
        (tool / "sub").mkdir(parents=True)
        siblings = [tool / f"f{i:02d}" for i in range(20)]
        for f in [*siblings, tool / "sub" / "g"]:
            _ = f.write_bytes(b"x" * 8192)
        _ = self.used(tool, 26)
        aged = self.entry(cache, "ab01-a", 26)  # so a removing pass runs, and comes to the entry too
        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   self.mounts("/1206-d/sub"))
        self.assertEqual(code, 1, said)
        self.assertFalse(aged.exists(), said)
        self.assertEqual([f for f in siblings if not f.exists()], [], said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual(step["kept"].get("mount"), 1, step)

    def test_gocache_trim_keeps_a_cached_executable_whole_when_a_file_in_it_is_bound(self) -> None:
        # The review of 78b05c5a: the walk before a removal looked at directories only, so a file
        # bound from another mount went unseen: the removal unlinked its siblings, then failed on it.
        # Every entry of the tree, files too, is now opened as an O_PATH handle and checked first.
        cache = self.shared_gocache()
        tool = cache / "12" / "1206-d"
        tool.mkdir()
        siblings = [tool / f"f{i:02d}" for i in range(20)]
        for f in [*siblings, tool / "bound"]:
            _ = f.write_bytes(b"x" * 8192)
        _ = self.used(tool, 26)
        aged = self.entry(cache, "ab01-a", 26)  # so a removing pass runs, and comes to the entry too
        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   self.mounts("/1206-d/bound"))
        self.assertEqual(code, 1, said)
        self.assertFalse(aged.exists(), said)
        self.assertIn(f"keep {tool}: a file in it is on another mount", said)
        self.assertEqual([f for f in siblings if not f.exists()], [], said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual(step["kept"].get("mount"), 1, step)

    def listed(self, last: bool, name: str) -> Any:
        """os.listdir patched to give NAME last (LAST) or first, so a test knows what a walk meets first."""
        real = os.listdir
        return mock.patch.object(os, "listdir", side_effect=lambda *args: sorted(real(*args), key=lambda n: (n == name) == last))

    def test_gocache_trim_says_a_cached_executable_was_partly_removed_when_a_mount_appears_mid_walk(self) -> None:
        # A directory that becomes another mount after the walk before the removal (a bind moved in
        # by a rename) stops the removal part way. That is accepted: Go makes the entry again, and
        # nothing outside the cache is touched. It is said as it is, with what went, and counted as a
        # mount. The walk meets the files first here.
        cache = self.shared_gocache()
        tool = cache / "12" / "1206-d"
        (tool / "sub").mkdir(parents=True)
        for f in [*(tool / f"f{i:02d}" for i in range(5)), tool / "sub" / "g"]:
            _ = f.write_bytes(b"x" * 8192)
        _ = self.used(tool, 26)
        reads = self.root / "sub-reads"

        def mount_id(fd: int) -> int:
            if os.readlink(f"/proc/self/fd/{fd}").endswith("/1206-d/sub"):
                with open(reads, "a", encoding="utf-8") as f:
                    _ = f.write("read\n")
                if len(reads.read_text(encoding="utf-8").splitlines()) >= 3:  # the first pass, the walk, then this
                    return 99
            return 7

        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   mock.patch.object(self.m, "fd_mount_id", side_effect=mount_id, create=True),
                                   self.listed(True, "sub"))
        self.assertEqual(code, 1, said)
        self.assertEqual(sorted(p.name for p in tool.iterdir()), ["sub"], said)  # its 5 files went
        self.assertIn(f"keep {tool}: partly removed (5 went before it): a directory in it became another mount "
                      + "during the run", said)
        self.assertNotIn("kept whole", said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual(step["kept"].get("mount"), 1, step)

    def test_gocache_trim_says_kept_whole_when_the_removal_meets_the_mount_before_removing_anything(self) -> None:
        # The review of c6ac4478: a mount the removal met first, with every member still there, was
        # said to be "partly removed". The walk counts what it removes, and says "kept whole" for 0.
        cache = self.shared_gocache()
        tool = cache / "12" / "1206-d"
        (tool / "sub").mkdir(parents=True)
        files = [tool / f"f{i:02d}" for i in range(5)]
        for f in [*files, tool / "sub" / "g"]:
            _ = f.write_bytes(b"x" * 8192)
        _ = self.used(tool, 26)
        reads = self.root / "sub-reads"

        def mount_id(fd: int) -> int:
            if os.readlink(f"/proc/self/fd/{fd}").endswith("/1206-d/sub"):
                with open(reads, "a", encoding="utf-8") as f:
                    _ = f.write("read\n")
                if len(reads.read_text(encoding="utf-8").splitlines()) >= 3:
                    return 99
            return 7

        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   mock.patch.object(self.m, "fd_mount_id", side_effect=mount_id, create=True),
                                   self.listed(False, "sub"))
        self.assertEqual(code, 1, said)
        self.assertEqual([f for f in files if not f.exists()], [], said)  # 0 removed
        self.assertIn(f"keep {tool}: a directory in it is on another mount (mnt_id 99, not 7); kept whole", said)
        self.assertNotIn("partly removed", said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual(step["kept"].get("mount"), 1, step)

    def test_gocache_trim_reports_a_busy_file_in_a_cached_executable_as_a_mount(self) -> None:
        # The review of c6ac4478: a file bind moved in after the walk before the removal made its
        # unlink fail with EBUSY, counted as a plain failure. It is a mount, and said so, with what
        # went before it.
        cache = self.shared_gocache()
        tool = cache / "12" / "1206-d"
        tool.mkdir()
        files = [tool / f"f{i:02d}" for i in range(3)]
        for f in [*files, tool / "bound"]:
            _ = f.write_bytes(b"x" * 8192)
        _ = self.used(tool, 26)
        real_unlink = os.unlink

        def unlink(path: Any, *args: Any, **kwargs: Any) -> None:
            if path == "bound":
                raise OSError(errno.EBUSY, "Device or resource busy", path)
            real_unlink(path, *args, **kwargs)

        log = self.root / "log.jsonl"
        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch", AGENT_CLEAN_LOG=str(log)),
                                   mock.patch.object(os, "unlink", side_effect=unlink), self.listed(True, "bound"))
        self.assertEqual(code, 1, said)
        self.assertEqual(sorted(p.name for p in tool.iterdir()), ["bound"], said)
        self.assertIn(f"keep {tool}: partly removed (3 went before it): a file in it became another mount during the run",
                      said)
        step = json.loads(log.read_text(encoding="utf-8"))["steps"][0]
        self.assertEqual((step["kept"].get("mount"), step["kept"].get("failed")), (1, None), step)

    def test_gocache_trim_starts_no_command_so_none_can_take_a_path_the_run_inherited(self) -> None:
        # dotfiles#915: as root, every command a run starts finds its program on the fixed system PATH
        # (command_env), never on a PATH a run by hand inherited. gocache-trim starts none at all: it
        # unlinks each entry itself, in workers it forks. A command a later version starts must go
        # through run(), which gives it that PATH, and this test is what says so.
        cache = self.shared_gocache()
        old, fresh = self.entry(cache, "ab01-a", 26), self.entry(cache, "cd02-a", 1)
        started: list[str] = []

        def refuse(args: Any = (), *rest: Any, **kwargs: Any) -> Any:
            started.append(str(args) if isinstance(args, (str, bytes)) else " ".join(str(a) for a in args))
            raise AssertionError(f"gocache-trim started a command: {started[-1]}")

        code, said = self.run_main(["gocache-trim", "--apply"], self.go_roots(self.root / "scratch"),
                                   mock.patch.object(subprocess, "Popen", side_effect=refuse),
                                   mock.patch.object(os, "posix_spawn", side_effect=refuse))
        self.assertEqual((code, started), (0, []), said)
        self.assertFalse(old.exists(), said)
        self.assertTrue(fresh.exists(), said)

    def test_gocache_trim_worker_command_env_uses_the_runs_fixed_path(self) -> None:
        # A forked worker inherits ROOT_PATH, which command_env uses to set PATH for run().
        cache = self.shared_gocache()
        old = self.entry(cache, "ab01-a", 26)
        seen = self.root / "worker-path"
        real = self.m.gocache_subdir

        def subdir(*args: Any, **kwargs: Any) -> Any:
            with open(seen, "a", encoding="utf-8") as f:
                _ = f.write(f"{(self.m.command_env() or {})['PATH']}\n")
            return real(*args, **kwargs)

        code, said = self.run_main(["gocache-trim", "--apply"],
                                   self.go_roots(self.root / "scratch", PATH=str(self.root / "user-bin"),
                                                 AGENT_CLEAN_PATH=""),
                                   mock.patch.object(self.m, "gocache_subdir", side_effect=subdir))
        self.assertEqual(code, 0, said)
        self.assertFalse(old.exists(), said)
        self.assertEqual(set(seen.read_text(encoding="utf-8").split()), {self.m.SYSTEM_PATH}, said)

    def test_all_runs_gocache_trim_after_go_caches(self) -> None:
        ran: list[str] = []

        def step(s: Any) -> None:
            ran.append(str(s.name))

        code, said = self.run_main(["all"], mock.patch.dict(self.m.STEPS, dict.fromkeys(self.m.STEPS, step)))
        self.assertEqual(code, 0, said)
        self.assertEqual(ran[:2], ["go-caches", "gocache-trim"], said)
        self.assertNotIn("bazel-orphans", ran)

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

    def test_an_interrupted_guard_alerts_but_a_restore_collision_does_not(self) -> None:
        root, (x,) = self.session_folders("x")

        def read(step: Any, **kwargs: Any) -> Any:
            if not x.exists():  # just after staging, another process uses the old name
                x.mkdir()
                (x / "precious").touch()
                raise self.m.Terminated("SIGTERM from a test")
            return self.guard

        env = {"AGENT_CLEAN_SESSION_ROOTS": str(root), "AGENT_CLEAN_NOTIFY": "1"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "live_read", side_effect=read), \
                mock.patch.object(self.m, "alerted", return_value="") as post, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = self.m.run_steps(["session-tmp", "docker"], True, [], True, time.time(), {})
        self.assertEqual(code, 1)
        self.assertTrue((x / "precious").exists())
        [staged] = self.staged()
        self.assertTrue((staged / "sub" / "f").exists())
        self.assertIn(f"keep {x} staged at {staged}", out.getvalue())
        self.assertIn("session-tmp (Terminated: SIGTERM from a test; 1 failure)", post.call_args.args[1])

    def test_a_pressure_stop_alerts_but_a_restore_collision_does_not(self) -> None:
        root, (x,) = self.session_folders("x")
        check = self.m.PACER.check

        def pause_after_staging() -> bool:
            if not x.exists():
                x.mkdir()
                (x / "precious").touch()
                self.pressure(70.0)
            return check()

        env = {"AGENT_CLEAN_SESSION_ROOTS": str(root), "AGENT_CLEAN_NOTIFY": "1"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "PRESSURE_WAIT", 0), \
                mock.patch.object(self.m.PACER, "check", side_effect=pause_after_staging), \
                mock.patch.object(self.m, "alerted", return_value="") as post, contextlib.redirect_stdout(out):
            code = self.m.run_steps(["session-tmp", "docker"], True, [], True, time.time(), {})
        self.assertEqual(code, 1)
        self.assertTrue((x / "precious").exists())
        [staged] = self.staged()
        self.assertTrue((staged / "sub" / "f").exists())
        self.assertIn(f"keep {x} staged at {staged}", out.getvalue())
        self.assertIn("session-tmp (paused out on memory pressure; 1 failure)", post.call_args.args[1])

    def test_a_folder_whose_rm_began_is_finished_by_the_next_run_and_never_moved_back(self) -> None:
        # A SIGTERM during x's rm: x is part removed. Right before its rm a staged folder takes a name
        # that says its rm began, and the run moves back only what it has not decided (y). The next run
        # rechecks the partially removed tree before removing it, and moves an undecided leftover back.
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
                mock.patch.object(self.m, "live_read", return_value=self.guard) as read, \
                self.listings() as counts, contextlib.redirect_stdout(out):
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        read.assert_called_once()
        self.assertEqual(self.staged(), [])
        self.assertFalse(x.exists(), "a tree whose rm began was moved back")
        self.assertTrue((undecided / "sub").is_dir())
        self.assertIn(f"removed {x} (its rm began in an earlier run)", out.getvalue())
        self.assertIn(f"restored {undecided}, left staged by an earlier run", out.getvalue())
        self.assertEqual((counts[str(x)], counts[str(x / "sub")]), (1, 1), counts)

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

    def test_the_default_session_roots_take_in_src_gotmp(self) -> None:
        # On sami-devbox on 2026-12-27 sessions made their scratch folders with mktemp under ~/src/.gotmp
        # (465 GiB in 1,253 folders, 929 of them older than 3 days), which no step's roots named, so
        # nothing removed a dead one. It is a session root by default, as the session-tmp folders are.
        with mock.patch.dict(os.environ), mock.patch.object(self.m, "box_home", return_value="/home/someone"):
            os.environ.pop("AGENT_CLEAN_SESSION_ROOTS", None)
            self.assertIn("/home/someone/src/.gotmp", self.m.root_words("AGENT_CLEAN_SESSION_ROOTS"))

    def test_the_default_scratch_roots_take_in_the_nvme_scratch_folders(self) -> None:
        # On sami-devbox on 2026-12-27, 740 mktemp folders directly under /mnt/nvme/sami (213 GiB) and 225
        # under /mnt/nvme/sami/scratch were all over 2 days old, and neither folder was a default
        # scratch-mktemp root. The step's mktemp-name rule applies there as it does under /mnt/scratch/<user>.
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENT_CLEAN_SCRATCH_ROOTS", None)
            words = self.m.root_words("AGENT_CLEAN_SCRATCH_ROOTS")
        user = self.m.USER
        self.assertEqual(words, [f"/mnt/scratch/{user}", f"/mnt/nvme/{user}", f"/mnt/nvme/{user}/scratch"])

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
        self.m.read_maps(scan, lambda *args, **kwargs: added.append(args), me, me)
        self.assertEqual(added, [])

    def test_a_later_map_range_with_a_changed_path_is_anchored_again(self) -> None:
        maps, directory = self.root / "maps", self.root / "map_files"
        target = self.root / "target"
        _ = target.write_text("mapped", encoding="utf-8")
        directory.mkdir(exist_ok=True)
        for name in ("1000-2000", "2000-3000", "3000-4000"):
            (directory / name).symlink_to(target)
        first = mapped_line("1000-2000", target, "/mapped")
        later = mapped_line("2000-3000", target, "/mapped")
        alias = mapped_line("3000-4000", target, "/alias")
        _ = maps.write_text(first + later + alias, encoding="utf-8")
        scan = self.m.Scan()
        opened: list[tuple[str, str | None]] = []

        def add(path: str, kind: str, link: str | None = None, *_args: Any) -> None:
            opened.append((path, os.path.basename(link) if link else None))
            if len(opened) == 1:
                _ = maps.write_text(first + later.replace("/mapped", "/alias") + alias, encoding="utf-8")

        src = str(self.root)
        with mock.patch.object(self.m, "CHECK_LINKS", True):
            with self.assertRaises(self.m.MapRace):
                self.m.read_maps(scan, add, src, src)
            self.assertEqual(opened, [("/mapped", "1000-2000"), ("/alias", "3000-4000")])
            opened.clear()
            self.m.read_maps(scan, add, src, src)
        self.assertEqual(opened, [("/mapped", "1000-2000"), ("/alias", "2000-3000")])
        self.assertEqual(scan.problems, [])

    def test_a_map_range_is_only_deduplicated_after_an_anchor_succeeds(self) -> None:
        maps, directory = self.root / "maps", self.root / "map_files"
        target = self.root / "target"
        _ = target.write_text("mapped", encoding="utf-8")
        directory.mkdir(exist_ok=True)
        for i in range(1, 4):
            (directory / f"{i}000-{i + 1}000").symlink_to(target)
        _ = maps.write_text("".join(mapped_line(f"{i}000-{i + 1}000", target, "/mapped")
                                    for i in range(1, 4)), encoding="utf-8")
        src = str(self.root)
        for gone in (True, False):
            with self.subTest(gone=gone):
                scan = self.m.Scan()
                opened: list[str | None] = []

                def add(path: str, kind: str, link: str | None = None, *_: Any) -> None:
                    opened.append(os.path.basename(link) if link else None)
                    if len(opened) == 1:
                        if gone:
                            raise self.m.MapRace("first map link vanished")
                        scan.problems.append("first map link was unreadable")

                with mock.patch.object(self.m, "CHECK_LINKS", True):
                    if gone:
                        with self.assertRaises(self.m.MapRace):
                            self.m.read_maps(scan, add, src, src)
                    else:
                        self.m.read_maps(scan, add, src, src)
                self.assertEqual(opened, ["1000-2000", "2000-3000", "3000-4000"] if gone else ["1000-2000", "2000-3000"])
                self.assertEqual(scan.problems, [] if gone else ["first map link was unreadable"])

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
            commands.append("chmod" if self.is_directory_chmod(args) else args[0])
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

        def restore(q: str, name: str, on_collision: Any) -> Any:
            calls.append(name)
            if len(calls) == 1:
                raise self.m.Terminated("SIGTERM from a test")  # the stop comes as it goes back
            return real_restore(q, name, on_collision)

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

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            return fixture_scan(self.m) if quiet else self.guard

        with mock.patch.object(self.m, "live_read", side_effect=read), self.listings(slow=x, delay=1.5), \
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
                              "from pathlib import Path\n"
                              f"marks = Path({str(marks)!r})\n"
                              "def publish(name, pid):\n"
                              "    temporary = marks / (name + '.pending')\n"
                              "    temporary.write_text(str(pid))\n"
                              "    temporary.replace(marks / name)\n"
                              "publish('reader', os.getpid())\n"
                              "kid = subprocess.Popen(['sleep', '60'])\n"
                              "publish('kid', kid.pid)\n"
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

        # A new Popen can collect a prior test's child and close its pipes. Measure where there
        # are no earlier children, and compare descriptor identities, not just their count.
        check = """
import os, runpy, sys, time

scan_processes = runpy.run_path(sys.argv[1])["scan_processes"]

def holding_args(pid_dir):
    os.open("/", os.O_RDONLY)
    time.sleep(3)
    return []

def descriptors():
    found = {}
    for fd in os.listdir("/proc/self/fd"):
        try:
            found[fd] = os.readlink(f"/proc/self/fd/{fd}")
        except FileNotFoundError:
            pass  # the descriptor used by listdir itself is already closed
    return found

scan_processes.__globals__.update(READER=sys.argv[2:], GUARD_SECONDS=1, walked_args=holding_args)
before = descriptors()
began = time.monotonic()
scan = scan_processes()
after = descriptors()
assert time.monotonic() - began < 3, "the read ran too long"
assert any("ran past" in problem for problem in scan.problems), scan.problems
assert after == before, f"the read changed parent fds: before={before}, after={after}"
"""
        checked = subprocess.run([sys.executable, "-I", "-c", check, str(SCRIPT), *reader],
                                 capture_output=True, text=True, timeout=CHILD_SECONDS, check=False)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertTrue((marks / "reader").exists() and (marks / "kid").exists(), "the read did not run in a child")
        # communicate() waits for the reader, not for its child to stop after SIGKILL.
        deadline = time.monotonic() + 5
        for name in ("reader", "kid"):
            pid = int((marks / name).read_text(encoding="utf-8"))
            while self.alive(pid) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(self.alive(pid), f"its {name} still runs")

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

        def processes(cleanup_root: str = "") -> Any:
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

    def run_bazel_with_worker_start(self, base: Path, start: Callable[[Path], None], *, expire: bool = False) -> tuple[int, str]:
        real_popen = subprocess.Popen
        dispatched = False

        def fresh_scan(*_: Any, **__: Any) -> Any:
            scan = self.m.Scan()
            scan.finish()
            return scan

        def popen(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
            nonlocal dispatched
            if argv[1:3] == ["-I", "-c"] and "remove_guarded_bazel" in argv[3]:
                [staged] = [p for p in self.staged() if self.m.quarantined_from(str(p)) == str(base)]
                dispatched = True
                start(staged)
                if expire:
                    # Expire the worker's deadline after the parent has decided, without a short
                    # guard or a sleep that also makes the parent's own check fail on a loaded host.
                    self.assertGreater(float(argv[6]), time.monotonic())
                    argv = [*argv[:6], repr(time.monotonic() - 1), *argv[7:]]
            return real_popen(argv, *args, **kwargs)

        code, said = self.run_main(["--apply", "bazel", "--bazel-workers=2"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent),
                                                                "AGENT_CLEAN_STAGING": str(self.staging)}),
                                   mock.patch.object(self.m, "live_read", side_effect=fresh_scan),
                                   mock.patch.object(self.m.subprocess, "Popen", side_effect=popen),
                                   LOCK=str(self.root / f"{base.name}.lock"), RECHECK_SECONDS=60, RECHECK_SET=True)
        self.assertTrue(dispatched, said)
        return code, said

    def test_bazel_worker_rechecks_its_guard_age_and_server_after_launch(self) -> None:
        for name in ("expired", "live-server"):
            with self.subTest(name=name), contextlib.ExitStack() as handles:
                _ = handles.enter_context(mock.patch.object(self, "staging", self.root / f"staging-{name}"))
                base = self.root / name / name
                (base / "server").mkdir(parents=True)
                payload = base / "server" / "payload"
                _ = payload.write_bytes(b"held")

                def after_guard(staged: Path) -> None:
                    _ = handles.enter_context((staged / "server" / "payload").open("rb"))
                    if name == "live-server":
                        _ = (staged / "server" / "server.pid.txt").write_text(str(os.getpid()), encoding="utf-8")

                _, said = self.run_bazel_with_worker_start(base, after_guard, expire=name == "expired")
                self.assertTrue(payload.is_file(), said)
                self.assertEqual(self.staged(), [], said)
                self.assertIn("guard expired" if name == "expired" else "its server, pid", said)
                shutil.rmtree(base)

    def test_a_bazel_worker_whose_guard_expired_fails_its_step(self) -> None:
        # INFRA-586 (PR #941's review): a Bazel removal worker whose read of /proc passed its guard age
        # before its rm refused, the parent moved the base back, kept as "unknown", and the run exited
        # 0, so nobody saw that removal could not keep within the guard age. Now the step fails, said.
        base = self.root / "bazel" / "out"
        (base / "execroot").mkdir(parents=True)
        payload = base / "execroot" / "payload"
        _ = payload.write_bytes(b"whole")
        code, said = self.run_bazel_with_worker_start(base, lambda _: None, expire=True)
        self.assertEqual(code, 1, said)
        self.assertTrue(payload.is_file(), said)
        self.assertEqual(self.staged(), [], said)
        self.assertIn(f"keep {base}: the removal guard expired", said)
        self.assertIn(f"the removal guard of {base} expired before its rm began", said)

    def test_a_directory_whose_guard_expires_before_its_rm_goes_back_and_its_step_fails(self) -> None:
        # INFRA-586 (PR #941's review): Step.remove_judged began the rm of a directory of any step but
        # bazel-orphans with no look at its read's guard age, so a folder a process took up after that
        # read could be removed however old the read was by then; and a serial bazel-orphans removal
        # whose guard expired went back with its step passing. Each now checks the guard age right
        # before its rm, after any chmod, as a Bazel removal worker does, and one whose guard expired
        # goes back and fails its step, said. DECIDED: the read passes its guard age just after the
        # judge cleared the directory; CHMOD: during the chmod before its rm; MARK: during the rename
        # that marks its rm as begun, which bazel-orphans makes after the guard (Sol's review of
        # d4b6d2bb: its rm then began after the guard expired).
        for name in ("session-tmp", "bazel-orphans"):
            for when in ("decided", "chmod", "mark"):
                with self.subTest(name=name, when=when):
                    root = self.root / f"{name}-{when}"
                    candidate = root / "candidate"
                    (candidate / "sub").mkdir(parents=True)
                    clock = SkewedClock()
                    real_outside, real_run, real_mark = self.m.outside, self.m.run, self.m.mark_removal

                    def outside(path: str, top: str) -> Any:
                        if when == "decided" and self.staging in Path(path).parents:  # the judge's last check
                            clock.skew += 3600
                        return real_outside(path, top)

                    def run(args: list[str], **kwargs: Any) -> Any:
                        result = real_run(args, **kwargs)
                        if when == "chmod" and self.is_directory_chmod(args):
                            clock.skew += 3600
                        return result

                    def mark(path: str, prefix: str = self.m.REMOVING) -> str:
                        marked = real_mark(path, prefix)
                        if when == "mark":
                            clock.skew += 3600
                        return marked

                    step = self.m.Step(name, True)
                    with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "outside", side_effect=outside), \
                            mock.patch.object(self.m, "run", side_effect=run), mock.patch.object(self.m, "mark_removal", side_effect=mark), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertTrue(step.take(str(candidate), str(root), writable=True, also=lambda _: None))
                        step.flush()
                    said = out.getvalue()
                    self.assertTrue((candidate / "sub").is_dir(), said)
                    self.assertEqual(self.staged(), [], said)
                    self.assertEqual((step.removed, step.kept["unknown"], step.ok), (0, 1, False), said)
                    self.assertIn(f"keep {candidate}: the removal guard expired", said)
                    self.assertIn(f"the removal guard of {candidate} expired before its rm began", said)

    def test_a_bazel_orphans_worker_whose_guard_expires_in_its_mark_puts_it_back(self) -> None:
        # Sol's review of d4b6d2bb (PR #941): a bazel-orphans removal worker checked its guard, then
        # renamed the directory to mark its rm as begun, then began the rm with no look at the guard
        # again, so a slow rename let the rm begin after the guard expired. It checks again after the
        # rename now; one whose guard expired by then takes its mark off, so the parent moves it back
        # from its staged name, and refuses (BAZEL_WORKER_KEPT, GUARD_EXPIRED; BazelRemovals.finish
        # fails the step). The control: a rename that takes no time, and the rm goes on.
        for seconds in (0, 3600):
            with self.subTest(rename_seconds=seconds):
                clock = SkewedClock()
                staged = self.root / f"{os.getpid()}-abcdef.{seconds}~bazel-orphans~out"
                (staged / "execroot").mkdir(parents=True)
                _ = (staged / "execroot" / "payload").write_bytes(b"whole")
                marked = Path(self.m.removing_name(str(staged)))
                expires = clock.monotonic() + 60
                real_mark = self.m.mark_removal

                def mark(path: str, prefix: str = self.m.REMOVING) -> str:
                    done = real_mark(path, prefix)
                    clock.skew += seconds
                    return done

                reader, writer = os.pipe()
                lock = os.open(self.root / "worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "mark_removal", side_effect=mark), \
                            mock.patch.object(self.m, "bazel_removal_hold", return_value=None), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        code = self.m.remove_guarded_bazel("inf", repr(expires), str(staged), "fixture", "1", str(lock),
                                                           str(writer), "1")  # it closes WRITER
                    report = os.read(reader, 4096)
                finally:
                    os.close(reader)
                    os.close(lock)
                said = out.getvalue()
                self.assertFalse(marked.exists(), said)
                if seconds:
                    self.assertEqual((code, report), (self.m.BAZEL_WORKER_KEPT, b"unknown\nthe removal guard expired"), said)
                    self.assertEqual((staged / "execroot" / "payload").read_bytes(), b"whole", said)
                else:
                    self.assertEqual((code, report), (0, self.m.BAZEL_WORKER_BEGAN), said)
                    self.assertFalse(staged.exists(), said)

    def test_a_guard_that_expires_before_the_budget_fails_its_step_at_the_rm(self) -> None:
        # Sol's review of f9f7ab7a (PR #941): when the chmod before an rm came back past both the guard
        # and the run's time budget, the removal was taken for the budget's stop, which fails nothing,
        # though the guard had run out first. The deadline that passed first decides now. GUARD: the
        # guard runs out a second before the budget; BUDGET: a second after it, where the budget's stop
        # stands as on main (session-tmp leaves the directory marked for the next run to finish;
        # bazel-orphans, which marks only after the chmod, moves it back).
        for name in ("session-tmp", "bazel-orphans"):
            for first in ("guard", "budget"):
                with self.subTest(name=name, first=first):
                    root = self.root / f"{name}-{first}-first"
                    candidate = root / "candidate"
                    (candidate / "sub").mkdir(parents=True)
                    clock = SkewedClock()
                    budget = self.m.Budget()
                    deadlines: list[float] = []
                    real_remove_judged, real_run = self.m.Step.remove_judged, self.m.run

                    def remove_judged(step: Any, item: Any, staged: str, expires: float) -> Any:
                        deadlines.append(expires)
                        return real_remove_judged(step, item, staged, expires)

                    def run(args: list[str], **kwargs: Any) -> Any:
                        result = real_run(args, **kwargs)
                        if self.is_directory_chmod(args):  # it comes back 2 s past the guard
                            budget.ends = deadlines[0] + (1 if first == "guard" else -1)
                            clock.skew = deadlines[0] + 2 - clock.base
                        return result

                    step = self.m.Step(name, True)
                    with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "BUDGET", budget), \
                            mock.patch.object(self.m, "run", side_effect=run), \
                            mock.patch.object(self.m.Step, "remove_judged", remove_judged), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertTrue(step.take(str(candidate), str(root), writable=True, also=lambda _: None))
                        step.flush()
                    said = out.getvalue()
                    self.assertEqual(len(deadlines), 1, said)
                    self.assertEqual((step.removed, step.ok), (0, first == "budget"), said)
                    if first == "guard":
                        self.assertTrue((candidate / "sub").is_dir(), said)
                        self.assertEqual(self.staged(), [], said)
                        self.assertIn(f"the removal guard of {candidate} expired before its rm began", said)
                    else:
                        self.assertNotIn("expired before its rm began", said)
                        if name == "bazel-orphans":
                            self.assertTrue((candidate / "sub").is_dir(), said)
                            self.assertEqual(self.staged(), [], said)
                        else:
                            self.assertFalse(candidate.exists(), said)
                            self.assertTrue([q for q in self.staged() if self.m.removal_began(str(q))], said)
                            shutil.rmtree(self.staging)

    def test_a_bazel_worker_whose_guard_expires_before_the_budget_refuses_for_the_guard(self) -> None:
        # Sol's review of f9f7ab7a (PR #941): a removal worker whose chmod came back past its guard and
        # the run's time budget refused for the budget, which fails nothing, though its guard had run
        # out first. The deadline that passed first decides, as in Step.remove_judged.
        for first in ("guard", "budget"):
            with self.subTest(first=first):
                clock = SkewedClock()
                staged = self.root / f"{os.getpid()}-abcdef.{first}~bazel-orphans~out"
                (staged / "execroot").mkdir(parents=True)
                _ = (staged / "execroot" / "payload").write_bytes(b"whole")
                expires = clock.monotonic() + 60
                ends = expires + (1 if first == "guard" else -1)
                real_run = self.m.run

                def run(args: list[str], **kwargs: Any) -> Any:
                    result = real_run(args, **kwargs)
                    if self.is_directory_chmod(args):  # it comes back 2 s past the guard
                        clock.skew += 62
                    return result

                reader, writer = os.pipe()
                lock = os.open(self.root / "worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "run", side_effect=run), \
                            mock.patch.object(self.m, "bazel_removal_hold", return_value=None), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        code = self.m.remove_guarded_bazel(repr(ends), repr(expires), str(staged), "fixture", "1", str(lock),
                                                           str(writer), "1")  # it closes WRITER
                    report = os.read(reader, 4096)
                finally:
                    os.close(reader)
                    os.close(lock)
                said = out.getvalue()
                why = self.m.GUARD_EXPIRED if first == "guard" else self.m.BUDGET_KEEP
                self.assertEqual((code, report), (self.m.BAZEL_WORKER_KEPT, "\n".join(why).encode()), said)
                self.assertEqual((staged / "execroot" / "payload").read_bytes(), b"whole", said)

    def test_a_discard_whose_guard_expires_before_the_budget_fails_recovery(self) -> None:
        # Sol's review of f9f7ab7a (PR #941): recovery took a staged duplicate whose chmod came back past
        # its guard and the run's time budget for a deferral, though its guard had run out first. The
        # deadline that passed first decides: GUARD fails recovery; BUDGET leaves the copy, as on main.
        # Either way the copy stays, marked as a discard the next run checks again.
        for first in ("guard", "budget"):
            with self.subTest(first=first):
                clock = SkewedClock()
                budget = self.m.Budget()
                base, staged = self.staged_bazel_duplicate(name=f"discard-{first}")
                recovery = self.m.Step("staging recovery", True)
                recovery.recovery_stagings = (str(self.staging),)
                recovery.recheck = 60
                real_run = self.m.run

                def run(args: list[str], **kwargs: Any) -> Any:
                    result = real_run(args, **kwargs)
                    if self.is_directory_chmod(args):  # it comes back 2 s past the guard, 60 s after the read
                        budget.ends = clock.base + (61 if first == "guard" else 59)
                        clock.skew = 62
                    return result

                with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m, "run", side_effect=run), \
                        mock.patch.object(self.m, "live_read", side_effect=self.scoped_recovery_scan), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    ok = self.m.recover_removal(recovery, str(staged), str(base), None, duplicate=True)
                said = out.getvalue()
                self.assertEqual(ok, first == "budget", said)
                copies = [q for q in self.staged() if self.m.quarantined_from(str(q)) == str(base)]
                self.assertEqual(len(copies), 1, said)
                self.assertTrue((copies[0] / "execroot" / "old").is_file(), said)
                self.assertIn("the removal guard expired" if first == "guard" else "the run's time budget is spent", said)

    def test_a_read_stale_before_the_budget_runs_out_fails_recovery(self) -> None:
        # Sol's review of f9f7ab7a (PR #941): live_read took a read past GUARD_SECONDS for the budget's
        # stop, which fails nothing, whenever the run's time budget had also run out by its end, though
        # the read went stale first. The deadline that passed first decides: a read of 602 s with the
        # budget at 601 s is stale and fails recovery; with the budget at 599 s it is the budget's stop.
        loaded = load_agent_clean()
        real = types.FunctionType(loaded.live_read.__code__, self.m.__dict__, "live_read", loaded.live_read.__defaults__)
        for budget_seconds in (599, 601):
            with self.subTest(budget=budget_seconds):
                clock = SkewedClock()
                budget = self.m.Budget()
                budget.ends = clock.monotonic() + budget_seconds
                base, staged = self.staged_bazel_duplicate(name=f"stale-{budget_seconds}")
                recovery = self.m.Step("staging recovery", True)
                recovery.recovery_stagings = (str(self.staging),)

                def processes(**_: Any) -> Any:
                    scan = self.m.Scan()
                    scan.finish()
                    clock.skew += 602
                    return scan

                with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m, "ROOT", True), mock.patch.object(self.m, "box_uid", return_value=os.getuid() or 1000), \
                        mock.patch.object(self.m, "MIN_PROCESSES", 0), mock.patch.object(self.m, "MIN_FDS", 0), \
                        mock.patch.object(self.m, "GUARD_SECONDS", 600), mock.patch.object(self.m, "scan_processes", side_effect=processes), \
                        mock.patch.object(self.m, "live_read", side_effect=real), contextlib.redirect_stdout(io.StringIO()) as out:
                    ok = self.m.recover_removal(recovery, str(staged), str(base), None, duplicate=True)
                said = out.getvalue()
                stale_first = budget_seconds > 600
                self.assertEqual((ok, recovery.ok), (not stale_first, not stale_first), said)
                self.assertTrue((staged / "execroot" / "old").is_file(), said)
                self.assertIn("the read of /proc is stale" if stale_first else "the run's time budget is spent", said)

    def test_a_collision_waits_for_the_next_run_while_a_removal_worker_runs(self) -> None:
        # Sol's review of f9f7ab7a (PR #941): a collision's recovery ran while a Bazel removal worker of
        # the step was active; a read of /proc that failed in it stopped the step, and the worker went on
        # to remove what it had been given all the same. A collision now waits for the next run's
        # recovery while a worker runs. The worker is held at its start until the parent reaps it.
        root = self.root / "workers"
        a, b = root / "a", root / "b"
        gate = self.root / "worker-gate"
        for candidate in (a, b):  # orphans: each names a workspace that is gone (bazel_workspace_hold)
            (candidate / "execroot").mkdir(parents=True)
            _ = (candidate / "execroot" / "payload").write_bytes(b"old")
            _ = (candidate / "DO_NOT_BUILD_HERE").write_text(str(self.root / "absent-workspace"))
        original_popen, original_reap = subprocess.Popen, self.m.BazelRemovals.reap
        recovery_reads: list[str] = []
        reaped: list[int] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            scan = self.m.Scan()
            scan.recovery_stagings = step.recovery_stagings
            if step.recovery_stagings:
                recovery_reads.append(step.name)
            elif not a.exists() and not b.exists():  # the read after the moves: B's replacement is held
                b.mkdir()
                (b / "replacement").touch()
                scan.add(str(b / "replacement"), "the replacement's process")
            scan.finish()
            return scan

        def popen(args: Any, *extra: Any, **kwargs: Any) -> Any:
            if args[1:3] == ["-I", "-c"] and "remove_guarded_bazel" in args[3]:
                wait = f"import time\nfrom pathlib import Path\nwhile not Path({str(gate)!r}).exists(): time.sleep(0.01)\n"
                args = [*args[:3], wait + args[3], *args[4:]]
            return original_popen(args, *extra, **kwargs)

        def reap(workers: Any, step: Any) -> Any:
            reaped.append(len(workers.active))
            gate.touch()
            return original_reap(workers, step)

        step = self.m.Step("bazel-orphans", True)
        with open(self.root / "lock", "ab") as lock, mock.patch.object(self.m, "live_read", side_effect=read), \
                mock.patch.object(self.m.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(self.m.BazelRemovals, "reap", reap), contextlib.redirect_stdout(io.StringIO()) as out:
            step.lock_fd = lock.fileno()
            step.bazel_removals = self.m.BazelRemovals(2, lock.fileno())
            for candidate in (a, b):
                self.assertTrue(step.take(str(candidate), str(root), writable=True, also=lambda _: None))
            step.flush()
        said = out.getvalue()
        self.assertEqual(recovery_reads, [], said)
        self.assertEqual(reaped[:1], [1], said)
        self.assertFalse(a.exists(), said)
        self.assertEqual(sorted(p.name for p in b.iterdir()), ["replacement"], said)
        copies = [q for q in self.staged() if self.m.quarantined_from(str(q)) == str(b)]
        self.assertEqual(len(copies), 1, said)
        self.assertEqual((step.removed, step.ok), (1, True), said)
        self.assertIn(f"keep {b} staged at {copies[0]}: the original name was taken; recovery will check it", said)

    def test_an_rm_whose_guard_runs_out_as_it_starts_does_not_start(self) -> None:
        # Sol's review of f9f7ab7a (PR #941): the last guard check came before remove() made the rm's
        # environment and started it, so a stall there started the rm past its guard, and the step passed.
        # The rm's child checks the guard right before exec now (run's START_BY): past it, the rm does not
        # start, the directory goes back (a bazel-orphans mark is taken off first), and the step fails.
        # The control: a start with no stall, and the rm goes on.
        for name in ("session-tmp", "bazel-orphans"):
            for stall in (0, 3600):
                with self.subTest(name=name, stall=stall):
                    root = self.root / f"{name}-stall-{stall}"
                    candidate = root / "candidate"
                    (candidate / "sub").mkdir(parents=True)
                    clock = SkewedClock()
                    real_run = self.m.run

                    def run(args: list[str], **kwargs: Any) -> Any:
                        if args[:1] == ["rm"]:  # after the last check in the parent, before the fork
                            clock.skew += stall
                        return real_run(args, **kwargs)

                    step = self.m.Step(name, True)
                    with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "run", side_effect=run), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertTrue(step.take(str(candidate), str(root), writable=True, also=lambda _: None))
                        step.flush()
                    said = out.getvalue()
                    if stall:
                        self.assertEqual((step.removed, step.ok), (0, False), said)
                        self.assertTrue((candidate / "sub").is_dir(), said)
                        self.assertEqual(self.staged(), [], said)
                        self.assertIn(f"the removal guard of {candidate} expired before its rm began", said)
                    else:
                        self.assertEqual((step.removed, step.ok), (1, True), said)
                        self.assertFalse(candidate.exists(), said)

    def test_a_bazel_worker_whose_guard_runs_out_as_its_rm_starts_puts_it_back(self) -> None:
        # Sol's review of f9f7ab7a (PR #941): a removal worker's last guard check came before remove()
        # started the rm, so a stall there started it past the guard. Its rm's child checks the guard
        # right before exec now: past it, the rm does not start, the mark comes off, and the worker
        # refuses (GUARD_EXPIRED), so the parent moves it back and fails the step. UNMARK_FAILS: a mark
        # that cannot be taken off refuses as "mark", which fails the step, and it stays marked. The
        # control: a start with no stall, and the rm goes on. Sol's review of ccdba588: the worker said
        # it was past its last check (BAZEL_WORKER_BEGAN) before the rm's child checked the deadline, so
        # a worker stopped in between read as an rm under way; only the rm's child, past that check,
        # says it now, so a refused start reports no BAZEL_WORKER_BEGAN.
        for stall, unmark_fails in ((0, False), (3600, False), (3600, True)):
            with self.subTest(stall=stall, unmark_fails=unmark_fails):
                clock = SkewedClock()
                staged = self.root / f"{os.getpid()}-abcdef.{stall}{unmark_fails}~bazel-orphans~out"
                (staged / "execroot").mkdir(parents=True)
                _ = (staged / "execroot" / "payload").write_bytes(b"whole")
                marked = Path(self.m.removing_name(str(staged)))
                expires = clock.monotonic() + 60
                real_run, real_rename = self.m.run, self.m.rename_noreplace

                def run(args: list[str], **kwargs: Any) -> Any:
                    if args[:1] == ["rm"]:
                        clock.skew += stall
                    return real_run(args, **kwargs)

                def rename(src: str, dst: str) -> None:
                    if unmark_fails and src == str(marked):
                        raise OSError(errno.EIO, "injected")
                    real_rename(src, dst)

                reader, writer = os.pipe()
                lock = os.open(self.root / "worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "run", side_effect=run), \
                            mock.patch.object(self.m, "rename_noreplace", side_effect=rename), \
                            mock.patch.object(self.m, "bazel_removal_hold", return_value=None), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        code = self.m.remove_guarded_bazel("inf", repr(expires), str(staged), "fixture", "1", str(lock),
                                                           str(writer), "1")  # it closes WRITER
                    report = os.read(reader, 4096)
                finally:
                    os.close(reader)
                    os.close(lock)
                said = out.getvalue()
                if not stall:
                    self.assertEqual((code, report), (0, self.m.BAZEL_WORKER_BEGAN), said)
                    self.assertFalse(staged.exists() or marked.exists(), said)
                elif unmark_fails:
                    self.assertEqual(code, self.m.BAZEL_WORKER_KEPT, said)
                    self.assertTrue(report.startswith(b"mark\n"), report)
                    self.assertEqual((marked / "execroot" / "payload").read_bytes(), b"whole", said)
                else:
                    self.assertEqual((code, report), (self.m.BAZEL_WORKER_KEPT, b"unknown\nthe removal guard expired"), said)
                    self.assertFalse(marked.exists(), said)
                    self.assertEqual((staged / "execroot" / "payload").read_bytes(), b"whole", said)

    def test_a_workspace_check_its_own_timeout_cut_fails_past_the_budget_too(self) -> None:
        # Sol's review of 763f41b0 (PR #941): bazel_workspace_hold took a check that timed out for the
        # budget's stop when the budget was spent as the parent handled the timeout, also when the
        # check's own 2 s cut it first (3 s of budget left, the parent resumed at 3.125 s): a marked
        # orphan stayed and recovery passed. Which deadline limited the call decides now. The control:
        # with 1 s left, the budget cut it, and that is the budget's.
        for left, expected in ((3.0, ("unknown", "its workspace check timed out")), (1.0, self.m.BUDGET_KEEP)):
            with self.subTest(left=left):
                clock = SkewedClock()
                budget = self.m.Budget()
                budget.ends = clock.base + left
                base = self.root / f"timeout-{left}"
                base.mkdir()
                _ = (base / "DO_NOT_BUILD_HERE").write_text(str(self.root))
                real_popen = subprocess.Popen
                asked: list[float] = []

                class Hung(real_popen):  # pyright: ignore[reportUntypedBaseClass, reportMissingTypeArgument]
                    def communicate(self, *args: Any, **kwargs: Any) -> Any:
                        asked.append(kwargs.get("timeout", -1.0))
                        clock.skew = 3.125  # the parent resumes past both deadlines
                        raise subprocess.TimeoutExpired(self.args, kwargs.get("timeout") or 0.0)

                with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m.subprocess, "Popen", Hung), contextlib.redirect_stdout(io.StringIO()) as out:
                    why = self.m.bazel_workspace_hold(str(base), marked=True)
                self.assertEqual(asked, [min(2.0, left)], out.getvalue())
                self.assertEqual(why, expected, out.getvalue())

    def test_a_workspace_probe_that_failed_fails_past_the_budget_too(self) -> None:
        # Sol's review of ccdba588 (PR #941): bazel_workspace_hold took the run's time budget for its
        # answer before it looked at what the probe found, so a probe that failed (a marked orphan's
        # marker a symlink: ELOOP) and came back past the budget was the budget's stop, and recovery
        # passed. A probe that failed fails for itself now, budget or not, as a read of /proc does; and a
        # probe that found the workspace (BACK) keeps the base for it, named, budget or not (Sol's review of
        # ccdba588: the budget dropped the name). The control: a marker naming a workspace that is gone,
        # past the budget, is the budget's, since only that answer would let the base go.
        for case in ("symlink", "back", "gone"):
            with self.subTest(case=case):
                clock = SkewedClock()
                budget = self.m.Budget()
                budget.ends = clock.base + 10
                base = self.root / f"probe-{case}"
                base.mkdir()
                if case == "symlink":
                    _ = (base / "named").write_text(str(self.root))
                    (base / "DO_NOT_BUILD_HERE").symlink_to("named")
                else:
                    _ = (base / "DO_NOT_BUILD_HERE").write_text(str(self.root if case == "back" else self.root / "gone-workspace"))
                real_popen = subprocess.Popen

                class Late(real_popen):  # pyright: ignore[reportUntypedBaseClass, reportMissingTypeArgument]
                    def communicate(self, *args: Any, **kwargs: Any) -> Any:
                        result = super().communicate(*args, **kwargs)
                        clock.skew = 11.0  # it comes back past the budget
                        return result

                with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m.subprocess, "Popen", Late), contextlib.redirect_stdout(io.StringIO()) as out:
                    why = self.m.bazel_workspace_hold(str(base), marked=True)
                if case == "symlink":
                    self.assertEqual(why[0] if why else None, "unknown", (why, out.getvalue()))
                    self.assertIn("cannot read DO_NOT_BUILD_HERE", why[1] if why else "")
                elif case == "back":
                    self.assertEqual(why[0] if why else None, "workspace", (why, out.getvalue()))
                    self.assertIn(f"its workspace {self.root} exists", why[1] if why else "")
                else:
                    self.assertEqual(why, self.m.BUDGET_KEEP, out.getvalue())

    def test_recovery_keeps_a_marked_orphan_whose_workspace_exists(self) -> None:
        # Sol's review of f9f7ab7a (PR #941): a bazel-orphans directory whose guard refused after its
        # mark, and whose mark could not be taken off (mark_orphan_removal), stays marked though no rm
        # began; the next run's recovery took it for an rm begun in an earlier run and removed it, though
        # its workspace had come back. Recovery keeps a marked bazel-orphans directory whose
        # DO_NOT_BUILD_HERE names a workspace that exists now (BACK); one whose marker names a workspace
        # that is gone (GONE), or whose marker is gone, which its rm took (NO-MARKER), is removed.
        for case in ("back", "gone", "no-marker"):
            with self.subTest(case=case):
                base = self.root / "bazel" / f"orphan-{case}"
                workspace = self.root / f"workspace-{case}"
                base.mkdir(parents=True)
                step = self.m.Step("bazel-orphans", True)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertTrue(step.take(str(base), str(base.parent)), out.getvalue())
                [item] = step.pending
                staged = Path(item.q)
                (staged / "execroot").mkdir()
                _ = (staged / "execroot" / "payload").write_bytes(b"whole")
                if case != "no-marker":
                    _ = (staged / "DO_NOT_BUILD_HERE").write_text(str(workspace))
                if case == "back":
                    workspace.mkdir()
                marked = Path(self.m.mark_removal(str(staged)))
                recovery = self.m.Step("staging recovery", True)
                recovery.recovery_stagings = (str(self.staging),)
                with mock.patch.object(self.m, "live_read", side_effect=self.scoped_recovery_scan), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    ok = self.m.recover_removal(recovery, str(marked), str(base), None)
                said = out.getvalue()
                self.assertTrue(ok, said)
                if case == "back":
                    self.assertEqual((marked / "execroot" / "payload").read_bytes(), b"whole", said)
                    self.assertIn(f"keep {base} staged at {marked}: its workspace {workspace} exists", said)
                else:
                    self.assertFalse(marked.exists(), said)
                    self.assertIn(f"removed {base} (its rm began in an earlier run)", said)

    def test_an_rm_does_not_start_past_the_run_s_budget_either(self) -> None:
        # Sol's review of 985c2e85 (PR #941): the rm's child checked only the guard before exec, so with
        # the run's time budget ending first, a stall in setup past the budget started the rm. The child
        # checks the earlier of the two now. BUDGET: budget 59 s, guard 60 s, setup done at 59.5 s;
        # RESUMED: no guard (a resumed removal), budget 59 s; GUARD: the control, the guard first.
        for case, guard, budget_seconds, stall, why in (("budget", 60.0, 59.0, 59.5, self.m.BUDGET_KEEP),
                                                        ("resumed", None, 59.0, 59.5, self.m.BUDGET_KEEP),
                                                        ("guard", 60.0, 61.0, 60.5, self.m.GUARD_EXPIRED)):
            with self.subTest(case=case):
                clock = SkewedClock()
                budget = self.m.Budget()
                budget.ends = clock.monotonic() + budget_seconds
                expires = None if guard is None else clock.monotonic() + guard
                target = self.root / f"start-by-{case}"
                (target / "sub").mkdir(parents=True)
                real_run = self.m.run

                def run(args: list[str], **kwargs: Any) -> Any:
                    if args[:1] == ["rm"]:  # after every check in the parent, before the fork
                        clock.skew += stall
                    return real_run(args, **kwargs)

                with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()) as out:
                    with self.assertRaises(self.m.RemovalRefused) as refused:
                        _ = self.m.remove(str(target), True, name="fixture", expires=expires)
                self.assertEqual(refused.exception.why, why, out.getvalue())
                self.assertTrue((target / "sub").is_dir(), out.getvalue())

    def test_a_check_s_budget_stop_after_its_guard_ran_out_fails_for_the_guard(self) -> None:
        # Sol's review of 985c2e85 (PR #941): check_removal_guard took a server or workspace check's
        # budget stop as it came, though the guard had run out first; and guard_refusal read the clock
        # once for the guard and again for the budget, so a guard read at 59 s and a budget read at 62 s
        # was the budget's. CHECK: the check comes back at 62 s, the guard at 60 s, the budget at 61 s;
        # SAMPLE: the clock moves from 59 s to 62 s between two readings. Each control has the budget
        # end first, at 59 s, and is the budget's.
        for case in ("check", "sample"):
            for budget_seconds in (61.0, 59.0):
                with self.subTest(case=case, budget=budget_seconds):
                    clock = SkewedClock()
                    budget = self.m.Budget()
                    budget.ends = clock.base + budget_seconds
                    expires = clock.base + 60
                    readings = [59.0, 62.0] if case == "sample" else []

                    def monotonic() -> float:
                        if readings:
                            clock.skew = readings.pop(0) if len(readings) > 1 else readings[0]
                        return clock.base + clock.skew

                    def server_check() -> Any:
                        if case == "check":
                            clock.skew = 62.0
                        return self.m.BUDGET_KEEP if budget.spent() else None

                    with mock.patch.object(clock, "monotonic", side_effect=monotonic), mock.patch.object(self.m, "time", clock), \
                            mock.patch.object(self.m, "BUDGET", budget), contextlib.redirect_stdout(io.StringIO()) as out:
                        with self.assertRaises(self.m.RemovalRefused) as refused:
                            self.m.check_removal_guard(expires, server_check)
                    want = self.m.GUARD_EXPIRED if budget_seconds > 60 else self.m.BUDGET_KEEP
                    self.assertEqual(refused.exception.why, want, out.getvalue())

    def test_recovery_keeps_a_marked_orphan_whose_marker_lookup_fails(self) -> None:
        # Sol's review of 985c2e85 (PR #941): marked_orphan_hold looked the marker up with
        # os.path.lexists, which says "not there" for any error (EIO), so recovery removed a whole marked
        # base whose workspace existed. The workspace probe alone decides the marker is gone, on ENOENT.
        # EIO: the parent's lookups of the marker fail, and the base stays for its workspace; SYMLINK
        # (the control): the probe's own open fails (ELOOP), which keeps the base and fails recovery.
        for case in ("eio", "symlink"):
            with self.subTest(case=case):
                base = self.root / "bazel" / f"lookup-{case}"
                workspace = self.root / f"workspace-lookup-{case}"
                workspace.mkdir()
                base.mkdir(parents=True)
                step = self.m.Step("bazel-orphans", True)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertTrue(step.take(str(base), str(base.parent)), out.getvalue())
                [item] = step.pending
                staged = Path(item.q)
                (staged / "execroot").mkdir()
                _ = (staged / "execroot" / "payload").write_bytes(b"whole")
                if case == "symlink":
                    _ = (staged / "named").write_text(str(workspace))
                    (staged / "DO_NOT_BUILD_HERE").symlink_to("named")
                else:
                    _ = (staged / "DO_NOT_BUILD_HERE").write_text(str(workspace))
                marked = Path(self.m.mark_removal(str(staged)))
                marker = str(marked / "DO_NOT_BUILD_HERE")
                real_lstat = os.lstat

                def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
                    if case == "eio" and os.fspath(path) == marker:
                        raise OSError(errno.EIO, "injected", marker)
                    return real_lstat(path, *args, **kwargs)

                recovery = self.m.Step("staging recovery", True)
                recovery.recovery_stagings = (str(self.staging),)
                with mock.patch.object(self.m, "live_read", side_effect=self.scoped_recovery_scan), \
                        mock.patch.object(self.m.os, "lstat", side_effect=lstat), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    ok = self.m.recover_removal(recovery, str(marked), str(base), None)
                said = out.getvalue()
                self.assertEqual((marked / "execroot" / "payload").read_bytes(), b"whole", said)
                if case == "eio":
                    self.assertTrue(ok, said)
                    self.assertIn(f"keep {base} staged at {marked}: its workspace {workspace} exists", said)
                else:
                    self.assertFalse(ok, said)
                    self.assertIn("cannot read DO_NOT_BUILD_HERE", said)

    def test_a_worker_stopped_at_the_budget_after_its_guard_ran_out_fails_its_step(self) -> None:
        # Sol's review of 985c2e85 (PR #941): the parent killed a removal worker at the run's time budget
        # while it was still in its chmod, its guard already run out, and failed nothing; a worker given
        # longer came back from the chmod, refused for its guard, and failed the step. A worker now says
        # when it is past its last check, right before its rm (BAZEL_WORKER_BEGAN); one stopped at the
        # budget before that, whose guard ran out before the budget, fails the step. Controls: a guard
        # that runs out after the budget, and a worker past its last check (its rm under way).
        for case, guard_after_budget, began in (("guard-first", -1.0, False), ("budget-first", 60.0, False),
                                                ("rm-begun", -1.0, True)):
            with self.subTest(case=case):
                step = self.m.Step("bazel-orphans", True)
                workers = self.m.BazelRemovals(2, -1)
                base = self.root / f"worker-{case}"
                with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"], start_new_session=True) as child:
                    fd = os.pidfd_open(child.pid)
                    reader, writer = os.pipe()
                    _ = os.write(writer, b"\n" + (b"began\n" if began else b""))  # its priorities, then BAZEL_WORKER_BEGAN
                    os.close(writer)
                    ends = time.monotonic() + 0.1
                    workers.active[fd] = (child, mock.Mock(path=str(base), q=str(self.quarantined(base)),
                                                           staging=str(self.staging)), reader)
                    workers.expires = {fd: ends + guard_after_budget}
                    with mock.patch.object(self.m.BUDGET, "ends", ends), mock.patch.object(self.m.BUDGET, "reached", False), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        workers.reap(step)
                    self.assertEqual(child.returncode, -signal.SIGKILL)
                said = out.getvalue()
                self.assertFalse(workers.active, said)
                self.assertEqual(step.ok, case != "guard-first", said)
                if case == "guard-first":
                    self.assertIn(f"the removal guard of {base} expired before its rm began", said)

    def test_bazel_worker_spawn_failure_restores_the_base_immediately(self) -> None:
        base = self.root / "bazel" / "out"
        (base / "execroot").mkdir(parents=True)
        payload = base / "execroot" / "payload"
        _ = payload.write_bytes(b"whole")

        def fail(_: Path) -> None:
            raise OSError(errno.EAGAIN, "could not spawn test worker")

        code, said = self.run_bazel_with_worker_start(base, fail)
        self.assertEqual(code, 1, said)
        self.assertIn("could not spawn test worker", said)
        self.assertTrue(payload.is_file(), said)
        self.assertEqual(self.staged(), [], said)

    def is_directory_chmod(self, args: list[str]) -> bool:
        return args[:4] == [sys.executable, "-I", "-c", self.m.WRITABLE_DIRECTORIES]

    def recover_after_slow_chmod(self) -> tuple[bool, str]:
        """Run staging recovery with a chmod that takes longer than the scan's guard window."""
        recovery = self.m.Step("staging recovery", True)
        recovery.recheck = 1
        now = time.monotonic()
        self.guard.taken = now
        real_run = self.m.run

        def run(args: list[str], **kwargs: Any) -> Any:
            nonlocal now
            result = real_run(args, **kwargs)
            if self.is_directory_chmod(args):
                now += 2
            return result

        with mock.patch.object(self.m.time, "monotonic", lambda: now), \
                mock.patch.object(self.m, "run", side_effect=run), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            ok = self.m.restore_leftovers(recovery=recovery)
        return ok, out.getvalue()

    def test_bazel_recovery_resumes_removal_after_the_scan_would_expire(self) -> None:
        base = self.root / "bazel" / "out"
        staged = Path(self.m.removing_name(str(self.quarantined(base))))
        (staged / "execroot").mkdir(parents=True)
        _ = (staged / "execroot" / "payload").write_bytes(b"unheld")

        ok, said = self.recover_after_slow_chmod()
        self.assertTrue(ok, said)
        self.assertEqual(self.staged(), [], said)
        self.assertFalse(base.exists(), said)
        self.assertIn(f"removed {base} (its rm began in an earlier run)", said)

    def test_bazel_recovery_checks_new_holds_before_resuming_removal(self) -> None:
        base = self.root / "bazel" / "out"
        staged = Path(self.m.removing_name(str(self.quarantined(base))))
        payload = staged / "execroot" / "payload"
        payload.parent.mkdir(parents=True)
        _ = payload.write_bytes(b"held")
        with payload.open("rb") as f:
            st = os.fstat(f.fileno())
            holder = f"pid {os.getpid()} holds the staged payload open"
            self.guard.inodes[(st.st_dev, st.st_ino)] = holder
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertTrue(self.m.restore_leftovers(), out.getvalue())
            self.assertEqual(payload.read_bytes(), b"held", out.getvalue())
            self.assertFalse(base.exists(), out.getvalue())
            self.assertIn(f"keep {base} staged at {staged}: a process holds", out.getvalue())
            self.assertIn(holder, out.getvalue())
        self.guard.inodes.clear()
        self.assertTrue(self.m.restore_leftovers())
        self.assertEqual(self.staged(), [])

    def test_bazel_registration_failure_stops_later_cleanup_steps(self) -> None:
        base = self.root / "bazel" / "out"
        q = self.quarantined(base)
        staged = Path(self.m.removing_name(str(q)))
        staged.mkdir()
        payload = staged / "payload"
        payload.touch()
        steps_run: list[str] = []
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True) as child:
            def bazel(step: Any) -> None:
                steps_run.append("bazel")
                step.bazel_removals.start(step, str(staged), mock.Mock(path=str(base), q=str(q), writable=False),
                                          time.monotonic() + 60)

            def stale_tmp(_: Any) -> None:
                steps_run.append("stale-tmp")

            try:
                with open(os.devnull, "rb") as lock, \
                        mock.patch.dict(self.m.STEPS, {"bazel": bazel, "stale-tmp": stale_tmp}), \
                        mock.patch.object(self.m.subprocess, "Popen", return_value=child), \
                        mock.patch.object(self.m.os, "pidfd_open", side_effect=OSError(errno.EMFILE, "PID fd exhausted")), \
                        mock.patch.object(self.m.os, "killpg") as kill, \
                        contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                    code = self.m.run_steps(["bazel", "stale-tmp"], True, [], True, time.time(), {},
                                            bazel_workers=2, lock_fd=lock.fileno())
                kill.assert_called_once_with(child.pid, signal.SIGKILL)
                self.assertIsNone(child.poll(), "the fixture did not simulate an unreapable worker")
                self.assertEqual(code, 1, out.getvalue())
                self.assertEqual(steps_run, ["bazel"], out.getvalue())
                self.assertTrue(payload.is_file(), out.getvalue())
                self.assertFalse(base.exists(), out.getvalue())
                self.assertIn(f"cannot reap Bazel removal worker pid {child.pid}", out.getvalue())
            finally:
                child.kill()

    def mark_bazel_recovery_fixture(self, base: Path, step_name: str) -> Path:
        base.mkdir()
        step = self.m.Step(step_name, True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(step.take(str(base), str(base.parent)), out.getvalue())
        [item] = step.pending
        marked = Path(self.m.removing_name(item.q))
        os.rename(item.q, marked)
        return marked

    def test_bazel_orphans_collision_checks_the_staged_copy_not_the_replacement(self) -> None:
        for staged_hold in ("none", "inode", "unreadable"):
            with self.subTest(staged_hold=staged_hold):
                root = self.root / f"bazel-{staged_hold}"
                base = root / "output"
                (base / "execroot").mkdir(parents=True)
                (base / "execroot" / "old").touch()
                workspace = self.root / f"workspace-{staged_hold}"
                _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(workspace))
                original_inode = base.stat().st_ino
                replacement_inode = None
                self.guard = self.m.Scan()
                self.guard.finish()

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    nonlocal replacement_inode
                    if not base.exists():
                        [staged] = [q for q in self.staged() if self.m.quarantined_from(str(q)) == str(base)]
                        self.assertEqual(staged.stat().st_ino, original_inode)
                        workspace.mkdir()
                        (base / "server").mkdir(parents=True)
                        _ = (base / "server" / "server.pid.txt").write_text(str(os.getpid()))
                        replacement_inode = base.stat().st_ino
                        self.guard = self.m.Scan()
                        self.guard.add(str(base / "server"), "the replacement's server")
                        self.guard.finish()
                        if staged_hold == "inode":
                            old = (staged / "execroot" / "old").stat()
                            self.guard.inodes[(old.st_dev, old.st_ino)] = "the old output's open file"
                    if step.recovery_stagings and staged_hold != "none":
                        if staged_hold == "unreadable":  # as live_read leaves a read that fails its checks
                            self.failed_recovery_read(step, refused=False)
                            return None
                        # A newer scan may no longer see an object held by inode in a batch read.
                        return self.scoped_recovery_scan(step)
                    return self.guard

                step = self.m.Step("bazel-orphans", True)
                with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}), \
                        mock.patch.object(self.m, "live_read", side_effect=read), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.m.step_bazel(step)
                said = out.getvalue()
                self.assertIsNotNone(replacement_inode, said)
                self.assertEqual(base.stat().st_ino, replacement_inode, said)
                self.assertEqual(sorted(p.name for p in base.iterdir()), ["server"], said)
                self.assertEqual((base / "server" / "server.pid.txt").read_text(), str(os.getpid()), said)
                # A held staged copy stays without failing the step; a read of /proc that failed fails it
                # (test_a_failed_read_in_collision_recovery_fails_its_step_and_the_step_removes_nothing_more).
                self.assertEqual(step.ok, staged_hold != "unreadable", said)
                if staged_hold == "none":
                    self.assertEqual(self.staged(), [], said)
                    self.assertEqual(step.removed, 1, said)
                else:
                    [staged] = [q for q in self.staged() if self.m.quarantined_from(str(q)) == str(base)]
                    self.assertTrue((staged / "execroot" / "old").is_file(), said)
                    self.assertEqual(step.removed, 0, said)
                    self.assertIn(f"keep {base} staged at {staged}", said)
                    reason = "the old output's open file" if staged_hold == "inode" else "the new process scan failed"
                    self.assertIn(reason, said)

    def test_bazel_orphans_recovery_checks_the_staged_copy_not_the_replacement(self) -> None:
        for staged_held in (False, True):
            with self.subTest(staged_held=staged_held):
                base, staged = self.staged_bazel_duplicate(name=f"out-{staged_held}", step_name="bazel-orphans")
                workspace = self.root / f"workspace-{staged_held}"
                workspace.mkdir()
                _ = (staged / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(workspace))
                replacement = (base / "new").stat()
                self.guard = self.m.Scan()
                self.guard.add(str(base / "new"), "a hold on the replacement")
                self.guard.finish()
                if staged_held:
                    old = (staged / "execroot" / "old").stat()
                    self.guard.inodes[(old.st_dev, old.st_ino)] = "a hold on the staged output"
                with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)}), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertTrue(self.m.restore_leftovers(), out.getvalue())
                said = out.getvalue()
                self.assertEqual(sorted(p.name for p in base.iterdir()), ["new"], said)
                self.assertEqual((base / "new").stat().st_ino, replacement.st_ino, said)
                self.assertEqual(staged.exists(), staged_held, said)
                if staged_held:
                    self.assertTrue((staged / "execroot" / "old").is_file(), said)
                    self.assertIn(f"keep {base} staged at {staged}", said)
                    self.assertIn("a hold on the staged output", said)

    def staged_bazel_duplicate(self, *, name: str = "out", legacy: bool = False, dangling: bool = False,
                               step_name: str = "bazel") -> tuple[Path, Path]:
        base = self.root / "bazel" / name
        base.parent.mkdir(exist_ok=True)
        if legacy:
            staged = self.quarantined(base)
            staged.mkdir()
        else:
            base.mkdir()
            step = self.m.Step(step_name, True)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertTrue(step.take(str(base), str(base.parent)), out.getvalue())
            [item] = step.pending
            staged = Path(item.q)
        (staged / "execroot").mkdir()
        _ = (staged / "execroot" / "old").write_bytes(b"x" * 8192)
        if dangling:
            base.symlink_to("missing")
        else:
            base.mkdir()
            (base / "new").touch()
        return base, staged

    def test_bazel_recovery_keeps_a_staged_duplicate_when_its_scan_expires(self) -> None:
        base, staged = self.staged_bazel_duplicate()
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)}):
            ok, said = self.recover_after_slow_chmod()

        self.assertFalse(ok, said)
        discarded = Path(self.m.removing_name(str(staged), self.m.DISCARDING))
        self.assertEqual(self.staged(), [discarded], said)
        self.assertTrue((discarded / "execroot" / "old").is_file(), said)
        self.assertTrue((base / "new").is_file(), said)
        self.assertIn("the removal guard expired", said)

    def test_bazel_recovery_removes_only_the_unheld_staged_duplicate_and_logs_its_size(self) -> None:
        base, staged = self.staged_bazel_duplicate()
        size = sum(p.lstat().st_blocks * 512 for p in (staged, *staged.rglob("*")))
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertFalse(staged.exists(), out.getvalue())
        self.assertTrue((base / "new").is_file(), out.getvalue())
        self.assertIn("removed staged duplicate", out.getvalue())
        self.assertIn(f"{size} allocated bytes", out.getvalue())

    def test_a_duplicate_s_read_stale_as_it_came_fails_recovery_when_its_walk_meets_the_budget(self) -> None:
        # Sol's review of e39fc86b (PR #941): recovery's re-read of a staged duplicate came back 61 s old
        # against a 60 s guard, the budget ending at 60.5 s (live_read gives such a read back: its guard
        # ran out first); the walk stopped at the spent budget, and that was a budget keep, the run exiting
        # 0. A read past its guard age as it came, whose guard ran out first, is the guard's, as too_slow is
        # in judge. The controls: the budget first; a hold; a read in time as it came whose walk used the
        # budget (the walk, not the read, is slow) stay deferrals.
        original = load_agent_clean().live_read
        real_read = types.FunctionType(original.__code__, self.m.__dict__, "live_read", original.__defaults__)
        for case, budget_at, code_wanted in (("stale", 60.5, 1), ("budget-first", 59.5, 0), ("held", 60.5, 0),
                                             ("slow-walk", 60.5, 0)):
            with self.subTest(case=case):
                _, staged = self.staged_bazel_duplicate(name=f"dup-{case}")
                clock = SkewedClock()
                budget = self.m.Budget()
                recovery = self.m.Step("staging recovery", True)
                recovery.recovery_stagings = (str(self.staging),)
                running: list[Any] = []
                original_go = self.m.TreeWalk.go

                def walk(tree: Any, held: Any, ends: float) -> Any:
                    if case == "slow-walk":
                        clock.skew += 61
                    return original_go(tree, held, ends)

                def processes(**kwargs: Any) -> Any:
                    running.append(kwargs)
                    scan = self.scoped_recovery_scan(recovery)
                    if case == "held":
                        st = staged.stat()
                        scan.inodes[(st.st_dev, st.st_ino)] = "a fixture process, by its inode"
                    if case != "slow-walk":
                        clock.skew += 61
                    return scan

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    self.assertTrue(quiet)  # recovery reads again a scan it had
                    budget.ends = clock.monotonic() + budget_at  # pyright: ignore[reportAttributeAccessIssue]
                    return real_read(step, quiet=quiet, dry_as_user=dry_as_user)

                with mock.patch.object(self.m, "time", clock), mock.patch.object(self.m, "BUDGET", budget), \
                        mock.patch.object(self.m, "ROOT", True), mock.patch.object(self.m, "box_uid", return_value=1000), \
                        mock.patch.object(self.m, "MIN_PROCESSES", 0), mock.patch.object(self.m, "MIN_FDS", 0), \
                        mock.patch.object(self.m, "RECHECK_SET", True), mock.patch.object(self.m, "scan_processes", side_effect=processes), \
                        mock.patch.object(self.m, "live_read", side_effect=read), mock.patch.object(self.m, "PACER", self.m.Pacer()), \
                        mock.patch.object(self.m, "stagings", return_value=([str(self.staging)], [])), \
                        mock.patch.object(self.m, "owner_running", return_value=False), mock.patch.object(self.m, "disks"), \
                        mock.patch.object(self.m.TreeWalk, "go", walk), mock.patch.object(self.m, "under_a_root", return_value=True), \
                        mock.patch.object(self.m, "record"), contextlib.redirect_stdout(io.StringIO()) as out:
                    recovery.recheck = 60
                    recovery.scan = self.scoped_recovery_scan(recovery)
                    clock.skew += 61  # the scan recovery had is too old: it reads again
                    ok = self.m.restore_leftovers(recovery=recovery)
                    code = self.m.run_steps([], True, [], ok, clock.time(), {})
                said = out.getvalue()
                self.assertEqual(len(running), 1, said)
                self.assertTrue((staged / "execroot" / "old").is_file(), said)
                self.assertEqual(code, code_wanted, said)
                if code_wanted:
                    self.assertIn("the removal guard expired", said)
                for left in self.staging.iterdir():  # out of the way of the next case's recovery
                    left.rename(self.root / f"done-{case}-{left.name}")

    def scoped_recovery_scan(self, step: Any, quiet: bool = False) -> Any:
        scan = self.m.Scan()
        scan.recovery_stagings = step.recovery_stagings
        scan.finish()
        return scan

    def test_bazel_recovery_shared_scan_removes_two_duplicates_with_one_read(self) -> None:
        for initial_scan in (False, True):
            with self.subTest(unscoped_initial_scan=initial_scan):
                duplicates = [self.staged_bazel_duplicate(name=f"out-{initial_scan}-{i}") for i in range(2)]
                step = self.m.Step("staging recovery", True)
                step.recovery_stagings = (str(self.staging),)
                if initial_scan:
                    step.scan = self.m.Scan()  # fresh, but taken without staging in scope
                with mock.patch.object(self.m, "live_read", side_effect=self.scoped_recovery_scan) as read, \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    for base, staged in duplicates:
                        self.assertTrue(self.m.recover_removal(step, str(staged), str(base), None, duplicate=True), out.getvalue())
                        self.assertTrue((base / "new").is_file(), out.getvalue())
                self.assertEqual(self.staged(), [], out.getvalue())
                self.assertEqual(read.call_count, 1)

    def failed_recovery_read(self, step: Any, refused: bool) -> None:
        """What live_read does to STEP when its read of /proc fails: it says so and fails the step, and
        unless the read was REFUSED (not root, or the box user is root), it stops the step too."""
        cause = "refused: the box user is root" if refused else "the read of /proc is blind: under 1000 processes or 10000 open files"
        self.m.say(f"{step.name}: {cause}")
        step.fail(cause)
        if not refused:
            step.stopped = True

    def test_a_failed_read_in_duplicate_recovery_fails_recovery_and_it_removes_nothing_more(self) -> None:
        # INFRA-586 (PR #941's review): a read of /proc that failed while staging recovery checked a
        # staged duplicate was taken for a deferral ("scan"), so the run reported success with the
        # recovery step failed; and recovery read again for the next duplicate and removed it. A failed
        # read now fails recovery, so the run fails, and recovery removes nothing more after it.
        for refused in (False, True):
            with self.subTest(refused=refused), contextlib.ExitStack() as patches:
                _ = patches.enter_context(mock.patch.object(self, "staging", self.root / f"staging-{refused}"))
                _ = patches.enter_context(mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": str(self.staging),
                                                                       "AGENT_CLEAN_BAZEL_ROOTS": str(self.root / "bazel")}))
                duplicates = [self.staged_bazel_duplicate(name=f"out-{refused}-{i}") for i in range(2)]
                reads: list[str] = []

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    reads.append(step.name)
                    if len(reads) == 1:
                        self.failed_recovery_read(step, refused)
                        return None
                    return self.scoped_recovery_scan(step)

                recovery = self.m.Step("staging recovery", True)
                with mock.patch.object(self.m, "live_read", side_effect=read), contextlib.redirect_stdout(io.StringIO()) as out:
                    ok = self.m.restore_leftovers(recovery=recovery)
                said = out.getvalue()
                self.assertFalse(ok, said)
                self.assertEqual(reads, ["staging recovery"], said)
                for base, staged in duplicates:
                    self.assertTrue((staged / "execroot" / "old").is_file(), said)
                    self.assertEqual(sorted(p.name for p in base.iterdir()), ["new"], said)
                self.assertIn("the new process scan failed", said)
                self.assertEqual(recovery.error, "refused: the box user is root" if refused else
                                 "the read of /proc is blind: under 1000 processes or 10000 open files")

    def test_a_failed_read_in_collision_recovery_fails_its_step_and_the_step_removes_nothing_more(self) -> None:
        # INFRA-586 (PR #941's review): the recovery of a staged copy whose name a replacement took
        # (Step.restore_staged) took a read of /proc that failed for a deferral, so the step that staged
        # it did not fail; the next collision read again and discarded its staged copy. A failed read
        # now fails the step and stops it: what it has not decided goes back, and no collision is
        # recovered in it. HELD: the replacement is held, so its candidate is kept (Step.judge);
        # WORKSPACE: the first candidate's guard refuses at its rm (remove_judged), and the second, which
        # nothing keeps, is not removed.
        for via in ("held", "workspace"):
            with self.subTest(via=via), contextlib.ExitStack() as patches:
                _ = patches.enter_context(mock.patch.object(self, "staging", self.root / f"staging-{via}"))
                _ = patches.enter_context(mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": str(self.staging)}))
                root = self.root / f"bazel-{via}"
                bases = [root / f"out-{i}" for i in range(2)]
                for base in bases:
                    (base / "execroot").mkdir(parents=True)
                    _ = (base / "execroot" / "old").write_bytes(b"x")
                recovery_reads: list[Any] = []
                checked: list[str] = []

                def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                    if step.recovery_stagings:
                        recovery_reads.append(step)
                        if len(recovery_reads) == 1:
                            self.failed_recovery_read(step, refused=False)
                            return None
                        return self.scoped_recovery_scan(step)
                    if not any(base.exists() for base in bases):  # the read after the batch's moves
                        self.guard = self.m.Scan()
                        for base in bases:
                            (base / "new").mkdir(parents=True)
                            if via == "held":
                                self.guard.add(str(base / "new"), "the replacement's process")
                        self.guard.finish()
                    return self.guard

                def also(path: str) -> Any:
                    # In WORKSPACE, the first candidate's guard at its rm (its second check) finds its workspace back.
                    if via != "workspace" or self.staging not in Path(path).parents:
                        return None
                    checked.append(path)
                    return ("workspace", "its workspace is back") if checked.count(path) == 2 and checked[0] == path else None

                step = self.m.Step("bazel-orphans", True)
                with mock.patch.object(self.m, "live_read", side_effect=read), contextlib.redirect_stdout(io.StringIO()) as out:
                    for base in bases:
                        self.assertTrue(step.take(str(base), str(root), also=also))
                    step.flush()
                said = out.getvalue()
                self.assertEqual(len(recovery_reads), 1, said)
                for base in bases:
                    self.assertEqual(sorted(p.name for p in base.iterdir()), ["new"], said)
                    copies = [q for q in self.staged() if self.m.quarantined_from(str(q)) == str(base)]
                    self.assertEqual(len(copies), 1, said)
                    self.assertTrue((copies[0] / "execroot" / "old").is_file(), said)
                self.assertEqual((step.removed, step.ok, step.stopped), (0, False, True), said)
                self.assertIn("the new process scan failed", said)

    def read_past_the_budget(self, broken: bool) -> Callable[..., Any]:
        """live_read itself, as root, over an empty read of /proc during which the run's time budget
        runs out: whole (the budget stops the step, and nothing fails), or BROKEN, with a problem of
        its own (the read fails, and fails its step, budget or not)."""
        loaded = load_agent_clean()
        real = types.FunctionType(loaded.live_read.__code__, self.m.__dict__, "live_read", loaded.live_read.__defaults__)

        def processes(**_: Any) -> Any:
            scan = self.m.Scan()
            if broken:
                scan.problems.append("a reader child exited 1")
            scan.finish()
            self.m.BUDGET.ends = time.monotonic() - 1  # it ran out while the read went on
            return scan

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            with mock.patch.object(self.m, "ROOT", True), mock.patch.object(self.m, "box_uid", return_value=os.getuid() or 1000), \
                    mock.patch.object(self.m, "MIN_PROCESSES", 0), mock.patch.object(self.m, "MIN_FDS", 0), \
                    mock.patch.object(self.m, "scan_processes", side_effect=processes):
                return real(step, quiet, dry_as_user)

        return read

    def test_a_failed_read_as_the_budget_runs_out_still_fails_recovery(self) -> None:
        # Sol's review of d4b6d2bb (PR #941): recovery took any read of /proc that came back None once
        # the run's time budget had run out for the budget's stop, a deferral, though live_read had
        # failed the read for a problem of its own; so restore_leftovers passed, and a collision's step
        # neither failed nor stopped. A read live_read failed fails recovery, budget or not; a whole read
        # the budget stopped is still a deferral. LEFTOVERS: the recovery at the run's start
        # (restore_leftovers); COLLISION: a staged copy whose name a replacement took (Step.restore_staged).
        for via in ("leftovers", "collision"):
            for broken in (False, True):
                with self.subTest(via=via, broken=broken), contextlib.ExitStack() as patches:
                    _ = patches.enter_context(mock.patch.object(self, "staging", self.root / f"staging-{via}-{broken}"))
                    _ = patches.enter_context(mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": str(self.staging),
                                                                           "AGENT_CLEAN_BAZEL_ROOTS": str(self.root / "bazel")}))
                    _ = patches.enter_context(mock.patch.object(self.m, "BUDGET", self.m.Budget()))
                    recovery_read = self.read_past_the_budget(broken)
                    out = patches.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    if via == "leftovers":
                        duplicates = [self.staged_bazel_duplicate(name=f"out-{broken}-{i}") for i in range(2)]
                        recovery = self.m.Step("staging recovery", True)
                        with mock.patch.object(self.m, "live_read", side_effect=recovery_read):
                            ok = self.m.restore_leftovers(recovery=recovery)
                        said = out.getvalue()
                        self.assertEqual((ok, recovery.ok), (not broken, not broken), said)
                    else:
                        root = self.root / f"bazel-collision-{broken}"
                        base = root / "out"
                        (base / "execroot").mkdir(parents=True)
                        _ = (base / "execroot" / "old").write_bytes(b"x")
                        duplicates: list[tuple[Path, Path]] = []

                        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
                            if step.recovery_stagings:
                                return recovery_read(step, quiet, dry_as_user)
                            if not base.exists():  # the read after its move: the replacement is held
                                self.guard = self.m.Scan()
                                (base / "new").mkdir(parents=True)
                                self.guard.add(str(base / "new"), "the replacement's process")
                                self.guard.finish()
                            return self.guard

                        step = self.m.Step("bazel-orphans", True)
                        with mock.patch.object(self.m, "live_read", side_effect=read):
                            self.assertTrue(step.take(str(base), str(root), also=lambda _: None))
                            step.flush()
                        said = out.getvalue()
                        self.assertEqual((step.removed, step.ok, step.stopped), (0, not broken, broken), said)
                        copies = [q for q in self.staged() if self.m.quarantined_from(str(q)) == str(base)]
                        self.assertEqual(len(copies), 1, said)
                        duplicates.append((base, copies[0]))
                    for base, staged in duplicates:
                        self.assertTrue((staged / "execroot" / "old").is_file(), said)
                        self.assertEqual(sorted(p.name for p in base.iterdir()), ["new"], said)
                    self.assertIn("the new process scan failed" if broken else "the run's time budget is spent; left for the next run", said)

    def test_bazel_recovery_keeps_a_layer_named_by_an_overlay_before_staging(self) -> None:
        base, staged = self.staged_bazel_duplicate()
        self.guard.backing.add(str(base / "execroot"))
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertTrue((staged / "execroot" / "old").is_file(), out.getvalue())
        self.assertTrue((base / "new").is_file(), out.getvalue())
        self.assertIn("overlay", out.getvalue())

    def test_bazel_recovery_keeps_a_tree_bound_outside_staging(self) -> None:
        base, staged = self.staged_bazel_duplicate()
        payload = staged / "execroot"
        mounts = self.m.mountinfo("/proc/self/mountinfo")
        host = max((m for m in mounts if payload.is_relative_to(m.point)), key=lambda m: len(m.point))
        source = str(Path(host.root) / payload.relative_to(host.point))
        bind = self.m.Mount("99999999", host.id, str(self.root / "elsewhere"), host.dev, source, [])
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)}), \
                mock.patch.object(self.m, "mountinfo", return_value=[*mounts, bind]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertTrue((payload / "old").is_file(), out.getvalue())
        self.assertTrue((base / "new").is_file(), out.getvalue())
        self.assertIn(str(self.root / "elsewhere"), out.getvalue())

    def test_bazel_recovery_shared_scan_still_checks_a_server_that_opens_the_second_copy(self) -> None:
        first, staged_first = self.staged_bazel_duplicate(name="first")
        second, staged_second = self.staged_bazel_duplicate(name="second")
        step = self.m.Step("staging recovery", True)
        step.recovery_stagings = (str(self.staging),)
        with mock.patch.object(self.m, "live_read", side_effect=self.scoped_recovery_scan) as read, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(self.m.recover_removal(step, str(staged_first), str(first), None, duplicate=True), out.getvalue())
            # The server opens the staged data after the scan and publishes its PID.
            with (staged_second / "execroot" / "old").open("rb"):
                (staged_second / "server").mkdir()
                _ = (staged_second / "server" / "server.pid.txt").write_text(str(os.getpid()), encoding="utf-8")
                self.assertTrue(self.m.recover_removal(step, str(staged_second), str(second), None, duplicate=True), out.getvalue())
        self.assertEqual(self.staged(), [staged_second], out.getvalue())
        self.assertTrue((staged_second / "execroot" / "old").is_file(), out.getvalue())
        self.assertIn(f"its server, pid {os.getpid()}, runs", out.getvalue())
        self.assertEqual(read.call_count, 1)

    def test_bazel_recovery_shared_scan_reads_again_at_expiry(self) -> None:
        duplicates = [self.staged_bazel_duplicate(name=f"out-{i}") for i in range(3)]
        step = self.m.Step("staging recovery", True)
        step.recovery_stagings = (str(self.staging),)
        step.recheck = 10
        now = time.monotonic()
        reads = []

        def read(recovery: Any, quiet: bool = False) -> Any:
            reads.append(now)
            return self.scoped_recovery_scan(recovery, quiet)

        with mock.patch.object(self.m.time, "monotonic", lambda: now), \
                mock.patch.object(self.m, "live_read", side_effect=read), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            started = now
            for elapsed, (base, staged) in zip((0, 9, 10), duplicates, strict=True):
                now = started + elapsed
                self.assertTrue(self.m.recover_removal(step, str(staged), str(base), None, duplicate=True), out.getvalue())
        self.assertEqual(self.staged(), [], out.getvalue())
        self.assertEqual([taken - started for taken in reads], [0, 10])

    def test_bazel_recovery_keeps_a_staged_duplicate_with_a_live_hold(self) -> None:
        base, staged = self.staged_bazel_duplicate()
        with (staged / "execroot" / "old").open("rb") as f:
            opened = os.fstat(f.fileno())
            self.guard.inodes[(opened.st_dev, opened.st_ino)] = "a live open file"
            said = self.recover({"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)})
        self.assertTrue(staged.is_dir(), said)
        self.assertTrue((base / "new").is_file(), said)
        self.assertIn("a process holds", said)

    def test_bazel_recovery_keeps_a_staged_duplicate_without_provenance(self) -> None:
        base, staged = self.staged_bazel_duplicate(legacy=True)
        said = self.recover({"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)})
        self.assertTrue(staged.is_dir(), said)
        self.assertTrue((base / "new").is_file(), said)
        self.assertIn("FAILED to rename", said)

    def test_bazel_recovery_keeps_a_staged_duplicate_when_only_a_dangling_link_exists(self) -> None:
        base, staged = self.staged_bazel_duplicate(dangling=True)
        said = self.recover({"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)})
        self.assertTrue(staged.is_dir(), said)
        self.assertTrue(base.is_symlink(), said)
        self.assertIn("FAILED to rename", said)

    def test_bazel_removal_does_not_chmod_files_linked_outside_the_staged_copy(self) -> None:
        for recovery in (False, True):
            with self.subTest(recovery=recovery):
                if recovery:
                    base, staged = self.staged_bazel_duplicate()
                    (base / "new").unlink()
                    old = staged / "execroot" / "old"
                    surviving_file = base / "new"
                else:
                    base = self.root / "bazel" / "ordinary"
                    (base / "execroot").mkdir(parents=True)
                    old = base / "execroot" / "old"
                    _ = old.write_bytes(b"shared data")
                    surviving_file = self.root / "other-base-file"
                old.chmod(0o444)
                os.link(old, surviving_file)
                old.parent.chmod(0o555)
                original = surviving_file.stat()
                with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)}), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    if recovery:
                        self.assertTrue(self.m.restore_leftovers(), out.getvalue())
                    else:
                        step = self.m.Step("bazel", True)
                        self.m.step_bazel(step)
                        self.assertTrue(step.ok, out.getvalue())
                        self.assertFalse(base.exists(), out.getvalue())
                self.assertEqual(self.staged(), [], out.getvalue())
                remaining = surviving_file.stat()
                self.assertEqual((remaining.st_ino, remaining.st_mode), (original.st_ino, original.st_mode), out.getvalue())

    def test_bazel_recovery_keeps_a_staged_duplicate_with_its_own_running_server(self) -> None:
        base, staged = self.staged_bazel_duplicate()
        (staged / "server").mkdir()
        _ = (staged / "server" / "server.pid.txt").write_text(str(os.getpid()), encoding="utf-8")
        said = self.recover({"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)})
        self.assertTrue(staged.is_dir(), said)
        self.assertIn(f"its server, pid {os.getpid()}, runs", said)

    def test_bazel_orphans_recovery_finishes_a_partial_removal_without_its_marker(self) -> None:
        root = self.root / "bazel"
        base = root / "output"
        (base / "execroot").mkdir(parents=True)
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(self.root / "missing"))
        original_run = self.m.run

        def stop(args: list[str], **kwargs: Any) -> Any:
            if args[0] == "rm":
                staged = Path(args[-1])
                self.assertTrue(self.m.removal_began(str(staged)))
                (staged / "DO_NOT_BUILD_HERE").unlink()
                raise InterruptedError("stopped after the first unlink")
            return original_run(args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}), contextlib.redirect_stdout(io.StringIO()) as out:
            with mock.patch.object(self.m, "run", side_effect=stop), self.assertRaises(InterruptedError):
                self.m.step_bazel(self.m.Step("bazel-orphans", True))
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertFalse(base.exists(), out.getvalue())
        self.assertEqual(self.staged(), [])

    def test_bazel_orphans_restores_a_base_interrupted_during_chmod(self) -> None:
        root = self.root / "bazel"
        base = root / "output"
        (base / "execroot").mkdir(parents=True)
        workspace = self.root / "workspace"
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(workspace))
        original_run = self.m.run

        def stop(args: list[str], **kwargs: Any) -> Any:
            if self.is_directory_chmod(args):
                workspace.mkdir()
                raise InterruptedError("stopped before the final workspace check")
            return original_run(args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}), contextlib.redirect_stdout(io.StringIO()) as out:
            with mock.patch.object(self.m, "run", side_effect=stop), self.assertRaises(InterruptedError):
                self.m.step_bazel(self.m.Step("bazel-orphans", True))
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertTrue(base.is_dir(), out.getvalue())
        self.assertEqual(self.staged(), [])

    def test_bazel_orphans_restores_a_base_when_chmod_spends_the_budget(self) -> None:
        root = self.root / "bazel"
        base = root / "output"
        (base / "execroot").mkdir(parents=True)
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(self.root / "missing"))
        original_run = self.m.run

        def run(args: list[str], **kwargs: Any) -> Any:
            if self.is_directory_chmod(args):
                self.m.BUDGET.ends = time.monotonic()
                return subprocess.CompletedProcess(args, 0, "", "")
            return original_run(args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}), \
                mock.patch.object(self.m, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.m.Step("bazel-orphans", True)
            self.m.step_bazel(step)
        self.assertTrue(base.is_dir(), out.getvalue())
        self.assertEqual(self.staged(), [])
        self.assertTrue(step.ok, out.getvalue())
        self.assertEqual(step.kept["budget"], 1, out.getvalue())

    def test_bazel_orphans_restores_a_base_if_marking_its_removal_fails(self) -> None:
        root = self.root / "bazel"
        base = root / "output"
        (base / "execroot").mkdir(parents=True)
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(self.root / "missing"))
        original_rename = self.m.rename_noreplace

        def rename(source: str, destination: str, dst_dir: int = -100, src_dir: int = -100) -> None:
            if self.m.removal_began(destination):
                raise OSError(errno.EIO, "mark failed")
            original_rename(source, destination, dst_dir=dst_dir, src_dir=src_dir)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}), \
                mock.patch.object(self.m, "rename_noreplace", side_effect=rename), \
                mock.patch.object(self.m, "run", wraps=self.m.run) as commands, contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.m.Step("bazel-orphans", True)
            self.m.step_bazel(step)
        self.assertTrue(base.is_dir(), out.getvalue())
        self.assertEqual(self.staged(), [])
        self.assertFalse(step.ok, out.getvalue())
        self.assertIn("mark failed", step.error)
        self.assertTrue(any(self.is_directory_chmod(call.args[0]) for call in commands.call_args_list), out.getvalue())

    def test_bazel_recovery_rechecks_the_live_original_before_removing_a_staged_duplicate(self) -> None:
        base, staged = self.staged_bazel_duplicate()
        real_run = self.m.run

        def run(args: list[str], **kwargs: Any) -> Any:
            result = real_run(args, **kwargs)
            if self.is_directory_chmod(args):
                shutil.rmtree(base)
            return result

        roots = {"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)}
        said = self.recover(roots, mock.patch.object(self.m, "run", side_effect=run))
        self.assertFalse(base.exists(), said)
        remaining, = self.staged()
        self.assertTrue((remaining / "execroot" / "old").is_file(), said)
        said = self.recover(roots)
        self.assertFalse(base.exists(), said)
        self.assertTrue(remaining.is_dir(), said)
        base.mkdir()
        said = self.recover(roots)
        self.assertFalse(remaining.exists(), said)
        self.assertTrue(base.is_dir(), said)

    def check_staged_duplicate_late_bind(self, *, after_mark: bool) -> None:
        base, staged = self.staged_bazel_duplicate()
        device = staged.stat().st_dev
        mounted: Path | None = None
        commands: list[str] = []
        real_rename = self.m.rename_noreplace

        def rename(source: str, destination: str, **kwargs: Any) -> None:
            nonlocal mounted
            real_rename(source, destination, **kwargs)
            if after_mark and source == str(staged):
                mounted = Path(destination) / "execroot"

        def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            nonlocal mounted
            chmod = self.is_directory_chmod(args)
            commands.append("chmod" if chmod else args[0])
            if not after_mark and chmod:
                mounted = Path(args[-1]) / "execroot"
            return subprocess.CompletedProcess(args, 0, "", "")

        def open_with_bind(path: str, *args: Any, **kwargs: Any) -> Any:
            if path == "/proc/self/mountinfo" and mounted is not None:
                return io.BytesIO(f"99 1 {os.major(device)}:{os.minor(device)} /other {mounted} rw - xfs /dev/test rw\n".encode())
            return open(path, *args, **kwargs)

        said = self.recover({"AGENT_CLEAN_BAZEL_ROOTS": str(base.parent)},
                            mock.patch.object(self.m, "rename_noreplace", side_effect=rename),
                            mock.patch.object(self.m, "run", side_effect=run),
                            mock.patch.object(self.m, "open", side_effect=open_with_bind, create=True))
        self.assertEqual(commands, [] if after_mark else ["chmod"], said)
        self.assertIn(f"a filesystem is mounted at {mounted}", said)
        self.assertTrue((base / "new").is_file(), said)
        [quarantined] = self.staged()
        self.assertTrue((quarantined / "execroot" / "old").is_file(), said)

    def test_bazel_recovery_refuses_a_bind_added_after_marking_a_staged_duplicate(self) -> None:
        self.check_staged_duplicate_late_bind(after_mark=True)

    def test_bazel_recovery_refuses_a_bind_added_during_staged_duplicate_chmod(self) -> None:
        self.check_staged_duplicate_late_bind(after_mark=False)

    def test_bazel_recovery_server_checks_follow_staging_step_not_current_roots(self) -> None:
        sessions, bazel = self.root / "sessions", self.root / "bazel"
        for root in (sessions, bazel):
            root.mkdir()
        session_cache = Path(self.m.removing_name(str(self.quarantined(sessions / "cache"))))
        session_cache.mkdir()
        session_with_pid = self.mark_bazel_recovery_fixture(sessions / "session-1", "session-tmp")
        bazel_cache = self.mark_bazel_recovery_fixture(bazel / "cache", "bazel")
        (session_with_pid / "server").mkdir()
        _ = (session_with_pid / "server" / "server.pid.txt").write_text("not a PID", encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(sessions), "AGENT_CLEAN_BAZEL_ROOTS": str(sessions)}), \
                mock.patch.object(self.m, "running", return_value=(["live-bazel-server"], [])), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            ok = self.m.restore_leftovers()
        self.assertFalse(session_cache.exists(), out.getvalue())
        self.assertFalse(session_with_pid.exists(), out.getvalue())
        self.assertTrue(bazel_cache.is_dir(), out.getvalue())
        self.assertTrue(ok, out.getvalue())
        self.assertIn("a Bazel server runs (live-bazel-server)", out.getvalue())

    def test_bazel_recovery_keeps_live_server_after_roots_change_with_or_without_provenance(self) -> None:
        original = self.root / "old-bazel"
        original.mkdir()
        tagged = self.mark_bazel_recovery_fixture(original / "tagged", "bazel")
        legacy = Path(self.m.removing_name(str(self.quarantined(original / "legacy"))))
        for staged in (tagged, legacy):
            (staged / "server").mkdir(parents=True)
            _ = (staged / "server" / "server.pid.txt").write_text(str(os.getpid()), encoding="utf-8")
        for configured in ("", str(self.root / "new-bazel")):
            with self.subTest(configured=configured), mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": configured}), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertTrue(self.m.restore_leftovers(), out.getvalue())
            self.assertTrue(tagged.is_dir(), out.getvalue())
            self.assertTrue(legacy.is_dir(), out.getvalue())
            self.assertEqual(out.getvalue().count(f"its server, pid {os.getpid()}, runs"), 2, out.getvalue())

    def test_bazel_recovery_keeps_an_invalid_server_pid_without_failing(self) -> None:
        root = self.root / "bazel"
        root.mkdir()
        for name, contents in (("bad-text", b"not a PID"), ("bad-encoding", b"\xff")):
            staged = Path(self.m.removing_name(str(self.quarantined(root / name))))
            (staged / "server").mkdir(parents=True)
            _ = (staged / "server" / "server.pid.txt").write_bytes(contents)
        staged_link = Path(self.m.removing_name(str(self.quarantined(root / "broken-link"))))
        (staged_link / "server").mkdir(parents=True)
        (staged_link / "server" / "server.pid.txt").symlink_to("missing")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertEqual(len(self.staged()), 3, out.getvalue())
        self.assertIn("holds no pid", out.getvalue())
        self.assertIn("server's pid cannot be read", out.getvalue())
        self.assertIn("pid file is not a regular file", out.getvalue())

    def test_bazel_parent_kills_stalled_workers_at_the_run_deadline(self) -> None:
        step = self.m.Step("bazel", True)
        workers = self.m.BazelRemovals(2, -1)
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"], start_new_session=True) as child:
            fd = os.pidfd_open(child.pid)
            report = os.open(os.devnull, os.O_RDONLY)
            base = self.root / "stalled-output-base"
            workers.active[fd] = (child, mock.Mock(path=str(base), q=str(self.quarantined(base))), report)
            with mock.patch.object(self.m.BUDGET, "ends", time.monotonic() + 0.1), contextlib.redirect_stdout(io.StringIO()):
                workers.reap(step)
            self.assertEqual(child.returncode, -signal.SIGKILL)
        self.assertFalse(workers.active)
        self.assertTrue(step.ok)

    def test_bazel_parent_leaves_an_unreapable_worker_quarantined_and_logs_it(self) -> None:
        step = self.m.Step("bazel", True)
        workers = self.m.BazelRemovals(2, -1)
        base = self.root / "bazel" / "out"
        staged = Path(self.m.removing_name(str(self.quarantined(base))))
        staged.mkdir()
        (staged / "partial").touch()
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2.5)"], start_new_session=True) as child:
            fd = os.pidfd_open(child.pid)
            report = os.open(os.devnull, os.O_RDONLY)
            workers.active[fd] = (child, mock.Mock(path=str(base), q=str(self.quarantined(base))), report)
            try:
                # A task in uninterruptible I/O does not exit as soon as SIGKILL is sent.
                with mock.patch.object(workers, "kill"), mock.patch.object(self.m.BUDGET, "ends", time.monotonic() + 0.1), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    workers.reap(step)
                self.assertIsNone(child.poll(), out.getvalue())
                self.assertIn(f"pid {child.pid}", out.getvalue())
                self.assertIn(str(base), out.getvalue())
                self.assertFalse(step.ok)
            finally:
                child.kill()
        self.assertFalse(workers.active)
        self.assertTrue((staged / "partial").is_file())
        self.assertFalse(base.exists())

    def test_a_failed_bazel_worker_is_not_hidden_by_the_parents_expired_budget(self) -> None:
        step = self.m.Step("bazel", True)
        workers = self.m.BazelRemovals(2, -1)
        with subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"], start_new_session=True) as child:
            fd = os.pidfd_open(child.pid)
            with selectors.DefaultSelector() as selector:
                _ = selector.register(fd, selectors.EVENT_READ)
                self.assertTrue(selector.select(CHILD_SECONDS), "the test worker did not exit")
            base = self.root / "failed-output-base"
            workers.active[fd] = (child, mock.Mock(path=str(base), q=str(self.quarantined(base))), os.open(os.devnull, os.O_RDONLY))
            with mock.patch.object(self.m.BUDGET, "ends", time.monotonic() - 1), contextlib.redirect_stdout(io.StringIO()):
                workers.finish(step, fd)
        self.assertFalse(step.ok)
        self.assertIn("failed-output-base", step.error)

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

    def live_run(self, lock: Path, staging: Path, *items: tuple[str, Path, bool]) -> tuple[subprocess.Popen[str], list[Path]]:
        """A removing run still going, in a process of its own (LIVE_RUN): it holds an flock on LOCK and
        has staged each (STEP, PATH, MARKED) of ITEMS into STAGING with the script's own names, marked
        for removal when MARKED, until its stdin closes. The process and the staged names."""
        staging.mkdir(mode=0o700, exist_ok=True)
        lock.parent.mkdir(mode=0o755, exist_ok=True)
        p = subprocess.Popen([sys.executable, "-I", "-c", LIVE_RUN, str(SCRIPT), str(lock), str(staging),
                              json.dumps([[step, str(path), marked] for step, path, marked in items])],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert p.stdin is not None
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.stdin.close)
        return p, [Path(q) for q in json.loads(child_ready(self, p))]

    def test_recovery_leaves_what_a_live_run_staged_whatever_lock_it_holds(self) -> None:
        # 2026-12-25 on sami-devbox: a fixture run with a lock of its own (AGENT_CLEAN_LOCK) moved back
        # four Bazel output bases that a live `bazel-orphans --apply` run, under /run/agent-clean/run.lock,
        # had staged and was deciding. Recovery passes over every entry of a run still going, one marked
        # for removal too, whatever lock that run holds; once the run is gone, the next one moves back
        # what it left and finishes the removal it began.
        bazel, sessions = self.root / "bazel", self.root / "session-tmp"
        base, folder = bazel / "base", sessions / "folder"
        for d in (base / "execroot", folder / "work"):
            d.mkdir(parents=True)
        live, (q_base, q_folder) = self.live_run(self.root / "live" / "run.lock", self.staging,
                                                 ("bazel-orphans", base, False), ("session-tmp", folder, True))
        roots = {"AGENT_CLEAN_BAZEL_ROOTS": str(bazel)}
        code, said = self.run_main(["go-caches", "--apply"], mock.patch.dict(os.environ, roots))
        self.assertFalse(base.exists(), said)
        self.assertTrue((q_base / "execroot").is_dir() and (q_folder / "work").is_dir(), said)
        for q in (q_base, q_folder):
            self.assertIn(f"keep {q} staged: the run that staged it, pid {live.pid}, is still running", said)
        self.assertEqual(code, 0, said)
        assert live.stdin is not None
        live.stdin.close()
        _ = live.wait(CHILD_SECONDS)
        code, said = self.run_main(["go-caches", "--apply"], mock.patch.dict(os.environ, roots),
                                   LOCK=str(self.root / "next.lock"))
        self.assertTrue((base / "execroot").is_dir(), said)
        self.assertFalse(q_base.exists() or q_folder.exists() or folder.exists(), said)
        self.assertEqual(code, 0, said)

    def test_a_run_with_a_lock_of_its_own_takes_the_shared_lock_too_while_it_uses_the_shared_staging(self) -> None:
        # The run of 2026-12-25 above had its own AGENT_CLEAN_LOCK and the shared staging directories (no
        # AGENT_CLEAN_STAGING), so no lock kept it from the live run's work there, its children's
        # included. Such a run takes the shared lock as well: while another run holds that, it walks
        # nothing, moves nothing back, and exits 0.
        point = self.root / "mnt"
        bazel = point / "bazel"
        base = bazel / "base"
        (base / "execroot").mkdir(parents=True)
        shared = self.root / "shared" / "run.lock"
        _, (q,) = self.live_run(shared, point / ".agent-clean-staging", ("bazel-orphans", base, False))
        table = self.root / "mountinfo"
        _ = table.write_text(f"3 1 0:1 / {point} rw - ext4 /dev/a rw\n", encoding="utf-8")
        code, said = self.run_main(["go-caches", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": "", "AGENT_CLEAN_BAZEL_ROOTS": str(bazel)}),
                                   mock.patch.object(self.m, "mountinfo", return_value=self.m.mountinfo(str(table))),
                                   SHARED_LOCK=str(shared))
        self.assertFalse(base.exists(), said)
        self.assertTrue((q / "execroot").is_dir(), said)
        self.assertIn(f"another agent-clean run holds {shared}, so this one walks nothing", said)
        self.assertIn("AGENT_CLEAN_STAGING gives a run a staging directory of its own", said)
        self.assertEqual(code, 0, said)

    def test_recovery_tells_a_gone_run_from_a_later_process_with_its_pid(self) -> None:
        # The kernel gives a gone run's pid to later processes: the start time its staged name carries
        # tells them apart, so what it left goes back. A process whose state cannot be read might be
        # the run: what it staged stays, said, and recovery fails.
        sessions = self.root / "session-tmp"
        sessions.mkdir()
        later = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        assert later.stdin is not None
        self.addCleanup(later.wait, CHILD_SECONDS)
        self.addCleanup(later.stdin.close)
        self.staging.mkdir(mode=0o700)
        encoded = base64.urlsafe_b64encode(str(sessions / "folder").encode()).decode().rstrip("=")
        q = self.staging / f"{later.pid}-1.0123456789~session-tmp~.{encoded}"
        (q / "work").mkdir(parents=True)
        roots = {"AGENT_CLEAN_SESSION_ROOTS": str(sessions)}
        real_start_time = self.m.start_time

        def unreadable(task_dir: str) -> str:
            if task_dir == f"/proc/{later.pid}":
                raise PermissionError(errno.EACCES, "Permission denied", task_dir)
            return real_start_time(task_dir)

        with mock.patch.dict(os.environ, roots), mock.patch.object(self.m, "start_time", side_effect=unreadable), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertFalse(self.m.restore_leftovers(), out.getvalue())
        self.assertTrue((q / "work").is_dir(), out.getvalue())
        self.assertIn(f"FAILED: cannot tell whether the run that staged {q}, pid {later.pid}, still runs", out.getvalue())
        with mock.patch.dict(os.environ, roots), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertTrue((sessions / "folder" / "work").is_dir(), out.getvalue())
        self.assertFalse(q.exists(), out.getvalue())

    def shared_staging(self) -> tuple[Path, Path, Any]:
        """A filesystem root in this test's tree, as the mount table recovery reads (stagings) shows it:
        its staging directory, a session root on it, and the patch that makes the table."""
        point = self.root / "mnt"
        (point / "sessions").mkdir(parents=True)
        table = self.root / "mountinfo"
        _ = table.write_text(f"3 1 0:1 / {point} rw - ext4 /dev/a rw\n", encoding="utf-8")
        return point / ".agent-clean-staging", point / "sessions", mock.patch.object(self.m, "mountinfo",
                                                                                      return_value=self.m.mountinfo(str(table)))

    def leftover(self, staging: Path, path: Path, owner: str, token: str = "0123456789ab") -> Path:
        """A session-tmp entry for PATH that the process OWNER (the first part of a staged name) left in
        STAGING, with TOKEN for its random part; one with a pid alone is a version's before names
        carried a start time."""
        staging.mkdir(mode=0o700, exist_ok=True)
        encoded = base64.urlsafe_b64encode(str(path).encode()).decode().rstrip("=")
        q = staging / f"{owner}.{token}~session-tmp~.{encoded}"
        (q / "work").mkdir(parents=True)
        return q

    def test_recovery_validates_the_step_in_marked_staging_names(self) -> None:
        # Recovery used to accept any name in STEPS as provenance, even for steps that never stage.
        staging_steps = {"go-caches", "bazel", "bazel-orphans", "buck2", "worktrees", "session-tmp", "scratch-mktemp"}
        encoded = base64.urlsafe_b64encode(str(self.root / "folder").encode()).decode().rstrip("=")
        invalid = ("unknown", "the staged name has invalid cleanup provenance")
        # A Bazel output base records its server PID file, which is absent in this fixture.
        bazel_pid_tag = base64.urlsafe_b64encode(b"server/server.pid.txt").decode().rstrip("=")
        for step in cast(dict[str, object], self.m.STEPS):
            stages = step in staging_steps
            pid_tag = bazel_pid_tag if step in ("bazel", "bazel-orphans") else ""
            for owner, token in (("1", "0123456789ab"), ("1-a", "0123456789")):
                with self.subTest(step=step, owner=owner):
                    q = str(self.staging / f"{owner}.removing-{token}~{step}~{pid_tag}.{encoded}")
                    self.assertEqual(self.m.known_staging_entry(q), stages)
                    self.assertEqual(self.m.recovery_removal_hold(q), None if stages else invalid)

    def test_a_lock_spelled_like_the_shared_one_that_opens_another_file_still_takes_the_shared_one(self) -> None:
        # Review of d6f88d3b: run_lock compared the two lock paths as normalised text. nominal/middle/../run.lock,
        # with middle a symlink to another directory, reads as nominal/run.lock and opens actual/run.lock: the run
        # skipped the shared lock while an older run still going held it, and moved back what that run staged.
        staging, sessions, mounts = self.shared_staging()
        shared = self.root / "nominal" / "run.lock"
        (self.root / "actual" / "inner").mkdir(parents=True)
        shared.parent.mkdir()
        for d in (shared.parent, self.root / "actual"):
            d.chmod(0o755)
        (shared.parent / "middle").symlink_to(self.root / "actual" / "inner", target_is_directory=True)
        spelled = f"{shared.parent}/middle/../run.lock"
        self.assertEqual(os.path.normpath(spelled), str(shared))
        live, _ = self.live_run(shared, staging)
        q = self.leftover(staging, sessions / "payload", str(live.pid))
        code, said = self.run_main(["go-caches", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": "", "AGENT_CLEAN_SESSION_ROOTS": str(sessions)}),
                                   mounts, SHARED_LOCK=str(shared), LOCK=spelled)
        self.assertTrue((q / "work").is_dir(), said)
        self.assertFalse((sessions / "payload").exists(), said)
        self.assertIn(f"another agent-clean run holds {shared}, so this one walks nothing", said)
        self.assertEqual(code, 0, said)

    def test_a_lock_that_is_the_shared_one_by_another_spelling_is_taken_once(self) -> None:
        # Review of d6f88d3b: var/run/agent-clean/run.lock, with var/run a symlink to run, is the shared lock
        # file by another spelling; compared as text it was taken twice, and the second flock, on another
        # open file of the same file, said another run held it. With no other run, this one goes on.
        staging, sessions, mounts = self.shared_staging()
        shared = self.root / "run" / "agent-clean" / "run.lock"
        shared.parent.mkdir(parents=True)
        shared.parent.chmod(0o755)
        (self.root / "var").mkdir()
        (self.root / "var" / "run").symlink_to("../run", target_is_directory=True)
        spelled = self.root / "var" / "run" / "agent-clean" / "run.lock"
        q = self.leftover(staging, sessions / "payload", str(os.getpid()))
        code, said = self.run_main(["go-caches", "--apply"],
                                   mock.patch.dict(os.environ, {"AGENT_CLEAN_STAGING": "", "AGENT_CLEAN_SESSION_ROOTS": str(sessions)}),
                                   mounts, SHARED_LOCK=str(shared), LOCK=str(spelled))
        self.assertNotIn("another agent-clean run holds", said)
        self.assertTrue((sessions / "payload" / "work").is_dir(), said)
        self.assertFalse(q.exists(), said)
        self.assertEqual(code, 0, said)

    def rm_recorder(self, lock: str) -> tuple[Path, dict[str, str]]:
        """An `rm` first on PATH that notes, for each call, whether it holds an fd of LOCK (held or free)
        and whether it removes a git worktree record (record) or a staged tree (staged), then runs the real
        one: the file of those notes, one line a call, and the environment that puts it first."""
        stub = self.root / "stub"
        stub.mkdir()
        seen = self.root / "seen"
        _ = (stub / "rm").write_text("\n".join(("#!/bin/sh", "held=free", "for fd in /proc/$$/fd/*; do",
                                                '  [ "$(readlink "$fd")" = "$TEST_LOCK" ] && held=held', "done",
                                                'case "$*" in */.git/worktrees/*) kind=record ;; *) kind=staged ;; esac',
                                                'echo "$held $kind" >>"$TEST_SEEN"', 'exec /bin/rm "$@"', "")), encoding="utf-8")
        (stub / "rm").chmod(0o755)
        path = f"{stub}:{os.environ['PATH']}"
        return seen, {"PATH": path, "AGENT_CLEAN_PATH": path, "TEST_LOCK": lock, "TEST_SEEN": str(seen)}

    def test_a_process_of_uid_0_never_takes_its_commands_path_from_agent_clean_path(self) -> None:
        # Review of 02762557: AGENT_CLEAN_PATH named root's PATH whoever set it, so `sudo
        # --preserve-env=AGENT_CLEAN_PATH` ran a user's rm as uid 0, with the run's lock. Only a process that
        # is not root (a test that sets ROOT) reads it; one of uid 0 finds its commands in SYSTEM_PATH alone.
        fakes, ran = self.root / "user-bin", self.root / "ran"
        fakes.mkdir()
        _ = (fakes / "rm").write_text(f'#!/bin/sh\necho rm >>"{ran}"\n', encoding="utf-8")
        (fakes / "rm").chmod(0o755)
        target = self.root / "target"
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_PATH": f"{fakes}:/usr/bin:/bin"}), mock.patch.object(self.m, "ROOT", True):
            for uid in (os.geteuid(), 0):
                with self.subTest(uid=uid):
                    target.mkdir(exist_ok=True)
                    ran.unlink(missing_ok=True)
                    with mock.patch.object(self.m.os, "geteuid", return_value=uid):
                        r = self.m.run(["rm", "-rf", "--", str(target)])
                    self.assertFalse(isinstance(r, str), r)
                    # The control: a process that is not root still takes it, as the tests that set ROOT need.
                    self.assertEqual((ran.exists(), target.exists()), (True, True) if uid else (False, False))

    def test_a_run_as_root_finds_its_commands_in_the_system_directories_alone(self) -> None:
        # Review of cef2d5cd: rm, which gets the run's lock, and every other command a run starts were found on
        # the PATH the run inherited, in the Bazel workers too (their ionice). A root run by hand can inherit a
        # PATH with a directory another user writes. A run as root finds its programs in SYSTEM_PATH alone.
        fakes, ran = self.root / "user-bin", self.root / "ran"
        fakes.mkdir()
        for name in ("rm", "ionice"):
            _ = (fakes / name).write_text(f'#!/bin/sh\necho {name} >>"{ran}"\n', encoding="utf-8")
            (fakes / name).chmod(0o755)
        bazel = self.root / "bazel"
        base = bazel / "output"
        (base / "execroot").mkdir(parents=True)
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(self.root / "missing"))
        sessions, (folder,) = self.session_folders("x")
        env = {"PATH": f"{fakes}:{os.environ['PATH']}", "AGENT_CLEAN_PATH": "",
               "AGENT_CLEAN_BAZEL_ROOTS": str(bazel), "AGENT_CLEAN_SESSION_ROOTS": str(sessions)}
        code, said = self.run_main(["bazel-orphans", "session-tmp", "--apply", "--bazel-workers=2"], mock.patch.dict(os.environ, env))
        self.assertFalse(ran.exists(), f"{ran.read_text(encoding='utf-8') if ran.exists() else ''}\n{said}")
        self.assertFalse(base.exists() or folder.exists(), said)
        self.assertEqual(code, 0, said)

    def test_every_rm_a_run_starts_keeps_the_runs_lock(self) -> None:
        # RecProof of d6f88d3b: the rm that bazel-orphans, and every other step, runs itself had no fd of the
        # run's lock, unlike a removal worker's or recovery's. A run killed during that rm left it running in
        # staging with the lock free for the next run. Each rm now holds the run's lock until it exits.
        seen, env = self.rm_recorder(self.m.LOCK)
        bazel = self.root / "bazel"
        base = bazel / "output"
        (base / "execroot").mkdir(parents=True)
        _ = (base / "DO_NOT_BUILD_HERE").write_bytes(os.fsencode(self.root / "missing"))
        sessions, (folder,) = self.session_folders("x")
        env |= {"AGENT_CLEAN_BAZEL_ROOTS": str(bazel), "AGENT_CLEAN_SESSION_ROOTS": str(sessions)}
        code, said = self.run_main(["bazel-orphans", "session-tmp", "--apply"], mock.patch.dict(os.environ, env))
        self.assertFalse(base.exists() or folder.exists(), said)
        self.assertEqual(seen.read_text(encoding="utf-8").splitlines(), ["held staged", "held staged"], said)
        self.assertEqual(code, 0, said)

    def test_a_command_run_as_a_repositorys_owner_gets_no_fd_of_the_runs_lock(self) -> None:
        # Review of 9b48be9a: the rm of a git worktree record runs as the repository's owner (as_owner), found
        # on a PATH that user controls. Given the run's lock, that program could release the run's flock on
        # the open file they share (LOCK_UN) while the run still held it. as_owner passes it no fd.
        main = self.pushed_clone(self.root / "src" / "repo")
        sessions = self.root / "session-tmp"
        self.locked_worktree(main, sessions / "s1" / "tmp.Xy3abc" / "sw")
        lock = self.root / "run.lock"
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
        self.addCleanup(os.close, fd)
        seen, env = self.rm_recorder(str(lock))
        self.fresh_guard()
        with mock.patch.dict(os.environ, env | {"AGENT_CLEAN_SESSION_ROOTS": str(sessions)}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.m.Step("session-tmp", True)
            step.lock_fd = fd
            self.m.step_session_tmp(step)
        self.assertFalse((sessions / "s1").exists(), out.getvalue())
        self.assertNotIn("sw", self.records(main), out.getvalue())
        self.assertEqual(seen.read_text(encoding="utf-8").splitlines(), ["held staged", "free record"], out.getvalue())
        self.assertTrue(step.ok, out.getvalue())

    def test_recovery_moves_back_what_a_run_staged_once_it_has_exited_though_nothing_reaped_it(self) -> None:
        # Review of d6f88d3b: an exited run whose parent has not reaped it (a zombie, state Z) has its pid
        # and start time still, and recovery took it for a run still going.
        sessions = self.root / "session-tmp"
        (sessions / "folder" / "work").mkdir(parents=True)
        live, (q,) = self.live_run(self.root / "live" / "run.lock", self.staging, ("session-tmp", sessions / "folder", False))
        assert live.stdin is not None
        live.stdin.close()
        _ = os.waitid(os.P_PID, live.pid, os.WEXITED | os.WNOWAIT)
        self.assertEqual(Path(f"/proc/{live.pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0], "Z")
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SESSION_ROOTS": str(sessions)}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(self.m.restore_leftovers(), out.getvalue())
        self.assertTrue((sessions / "folder" / "work").is_dir(), out.getvalue())
        self.assertFalse(q.exists(), out.getvalue())

    def test_a_staged_name_carries_its_run_and_takes_every_path_a_name_without_it_took(self) -> None:
        # Review of d6f88d3b: the run's start time, in decimal, made each name up to 11 bytes longer, so
        # paths that fit the 255-byte name before were kept and failed their step. A name is no longer now
        # than it was without the start time, for every path, and still says which process staged it.
        self.staging.mkdir(mode=0o700)
        start = self.m.start_time(f"/proc/{os.getpid()}")
        for step, tag in (("session-tmp", ""), ("bazel-orphans", self.m.BAZEL_PID_TAG)):
            taken: list[bool] = []
            for length in range(100, 201):
                path = "/" + "p" * (length - 1)
                encoded = base64.urlsafe_b64encode(path.encode()).decode().rstrip("=")
                before = len(f"{os.getpid()}.{'0' * 12}~{step}~{tag}.{encoded}") + len(self.m.REMOVING) <= 255
                name = self.m.quarantine_name(path, str(self.staging), step, tag)
                self.assertEqual(name is not None, before, (step, length))
                if name is not None:
                    self.assertEqual(self.m.staging_owner(name), (os.getpid(), start), name)
                    self.assertTrue(self.m.known_staging_entry(name), name)
                taken.append(before)
            self.assertEqual(set(taken), {True, False}, step)

    def unreadable_owner(self, path: Path) -> tuple[subprocess.Popen[bytes], Any]:
        """A live process, an entry in this test's staging for PATH that names it as its run (pid, start
        time 1), and the patch that makes that process's state unreadable (EACCES from start_time)."""
        later = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        assert later.stdin is not None
        self.addCleanup(later.wait, CHILD_SECONDS)
        self.addCleanup(later.stdin.close)
        _ = self.leftover(self.staging, path, f"{later.pid}-1", "0123456789")
        real_start_time = self.m.start_time

        def unreadable(task_dir: str) -> str:
            if task_dir == f"/proc/{later.pid}":
                raise PermissionError(errno.EACCES, "Permission denied", task_dir)
            return real_start_time(task_dir)

        return later, mock.patch.object(self.m, "start_time", side_effect=unreadable)

    def notice_of(self, steps: dict[str, Callable[[object], None]], *patches: Any) -> str:
        """The summary of the notice of a run of STEPS, each replaced by its function, under PATCHES; the
        run must fail."""
        lock = self.root / f"run-{len(list(self.root.glob('run-*.lock')))}.lock"
        with contextlib.ExitStack() as stack:
            for patch in (mock.patch.dict(os.environ, {"AGENT_CLEAN_NOTIFY": "1"}), mock.patch.dict(self.m.STEPS, steps),
                          self.posting(), mock.patch.object(self.m, "ROOT", True), mock.patch.object(self.m, "LOCK", str(lock)),
                          *patches):
                _ = stack.enter_context(patch)
            out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            _ = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            code = self.m.main([*steps, "--apply"])
        self.assertEqual(code, 1, out.getvalue())
        summary: str = published(self.root / "gcloud")[-1]["notification"]["summary"]
        self.assertLessEqual(len(summary), 600, summary)
        return summary

    def test_a_run_whose_recovery_could_not_read_an_owner_posts_its_pid_and_the_error(self) -> None:
        # Review of d6f88d3b: the notice said only "moving back what earlier runs left staged failed", and
        # nothing of it when a step failed too. It names the process and the error now.
        folder = self.root / "session-tmp" / "folder"
        later, unreadable = self.unreadable_owner(folder)

        def quiet(_step: object) -> None:
            return None

        def crashing(_step: object) -> None:
            raise OSError("a live process's stat failed")

        for case, step in (("recovery alone", quiet), ("a step too", crashing)):
            with self.subTest(case=case):
                summary = self.notice_of({"session-tmp": step}, unreadable)
                self.assertIn("moving back what earlier runs left staged failed (cannot tell whether the run that staged "
                              + f"{folder}, pid {later.pid}, still runs: Permission denied)", summary)

    def test_a_notice_shortens_the_path_of_a_long_recovery_cause_and_keeps_its_pid_and_error_whole(self) -> None:
        # Re-proof of 722da0b8: with a 159-byte path, which a staged name carries, the recovery cause passed
        # its 240 characters and the notice ended in "Permission de…". The path gives way in its middle.
        sessions = self.root / "session-tmp"
        folder = sessions / ("p" * (159 - len(str(sessions)) - 1))
        self.assertEqual(len(str(folder)), 159)
        later, unreadable = self.unreadable_owner(folder)

        def quiet(_step: object) -> None:
            return None

        summary = self.notice_of({"session-tmp": quiet}, unreadable)
        start = re.escape(f"moving back what earlier runs left staged failed (cannot tell whether the run that staged {str(folder)[:20]}")
        end = re.escape(f"{str(folder)[-20:]}, pid {later.pid}, still runs: Permission denied)")
        self.assertRegex(summary, f"{start}[^,]*…[^,]*{end}")

    EIGHT_STEPS = ("go-caches", "bazel", "buck2", "worktrees", "session-tmp", "scratch-mktemp", "stale-tmp", "docker")
    TEN_STEPS = (*EIGHT_STEPS, "docker-volumes", "bazel-orphans")

    def failing_steps(self, names: tuple[str, ...], times: int) -> dict[str, Callable[[Any], None]]:
        """Steps NAMES, each failing TIMES times with a cause of its own."""
        def failing(name: str) -> Callable[[Any], None]:
            def step(s: Any) -> None:
                for _ in range(times - 1):
                    s.fail(f"{name} could not read what it needed to decide its folders")
                raise OSError(f"{name} could not read what it needed to decide its folders")
            return step
        return {name: failing(name) for name in names}

    def crowded(self, host: str, disks: str) -> tuple[Any, Any]:
        """The patches for a notice crowded by HOST, a host name, and DISKS, the disks under their floor."""
        return (mock.patch.object(self.m.socket, "gethostname", return_value=host),
                mock.patch.dict(os.environ, {"AGENT_CLEAN_DISKS": disks, "AGENT_CLEAN_FREE_GIB": "1000000000"}))

    def test_a_notice_cut_short_for_many_failed_steps_keeps_the_pid_and_error_of_a_failed_recovery(self) -> None:
        # Review of 722da0b8: with many failed steps the notice shortens its framing, and the recovery fact
        # lost its cause. Review of 9b48be9a: with ten failed steps and a long host name, half the room left
        # still cut its error ("Permiss…"). The fact takes what its pid and error need; the path gives way.
        sessions = self.root / "session-tmp"
        later, unreadable = self.unreadable_owner(sessions / ("p" * (159 - len(str(sessions)) - 1)))
        # The reviewer's case: every step failing, each 1,000 times or more, a 63-character host name and two
        # disks under their floor, which all take room from the notice.
        for names, times, host, disks in ((self.EIGHT_STEPS, 1, HOST, ""), (self.TEN_STEPS, 1234, "h" * 63, f"{self.root} /")):
            with self.subTest(steps=len(names), host=len(host)):
                summary = self.notice_of(self.failing_steps(names, times), unreadable, *self.crowded(host, disks))
                self.assertTrue(summary.startswith(f"FAILED on {host}: "), summary)  # the short framing
                self.assertIn(f", pid {later.pid}, still runs: Permission denied)", summary)
                for name in names:
                    self.assertIn(f"{name} (", summary)
                if disks:
                    self.assertIn("2 disks under 1000000000 GiB", summary)

    def test_a_crowded_notice_cuts_the_end_of_a_long_recovery_cause_with_no_path_to_shorten(self) -> None:
        # Review of cef2d5cd: a recovery cause with no path to shorten took all it needed, every failed step's
        # cause became "…", and the notice passed 600 characters, so its end (the journal) was cut off. The
        # recovery fact takes no more than leaves each step some of its cause; its own end gives way.
        refused = PermissionError(errno.EACCES, "Permission denied", "/" + "q" * 200)
        summary = self.notice_of(self.failing_steps(self.TEN_STEPS, 1234), mock.patch.object(self.m, "stagings", side_effect=refused),
                                 *self.crowded("h" * 63, f"{self.root} /"))
        self.assertTrue(summary.endswith(" `journalctl -u agent-clean`."), summary)
        self.assertIn("moving back what earlier runs left staged failed (cannot find it: [Errno 13] Permission denied: '/qq", summary)
        self.assertIn("…)", summary)
        for name in self.TEN_STEPS:
            self.assertIn(f"{name} ({name[:7]}", summary)  # each step keeps the start of its cause (it begins with its name)

    def test_a_cut_path_keeps_both_its_ends_while_two_characters_fit(self) -> None:
        # Review of 9b48be9a: with two of the path's characters left beside its "…", fit_cause kept the end
        # alone. It keeps one of each end down to two, and the "…" alone below that.
        path = "/abcdefghij"
        cause = f"in {path}: error"
        for room, want in ((len(cause) - len(path) + 3, "in /…j: error"), (len(cause) - len(path) + 4, "in /…ij: error"),
                           (len(cause) - len(path) + 2, "in …: error"), (len(cause), cause)):
            with self.subTest(room=room):
                self.assertEqual(self.m.fit_cause(cause, path, room), want)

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
            return "test rm failed" if kwargs.get("name") == str(trees / "b") else real_remove(path, *args, **kwargs)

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
                return "test rm failed"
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
            return "test rm failed" if kwargs.get("name") == str(b) else real_remove(path, *args, **kwargs)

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
            return "test rm failed" if kwargs.get("name") == str(trees / "a-swap") else real_remove(path, *args, **kwargs)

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

        def name(source: str, staging: str, step: str, pid_tag: str) -> Any:
            return real_name(source.replace(str(top), str(alias), 1), staging, step, pid_tag)

        step, out = self.worktree_rm_fails(trees, False, mock.patch.object(self.m, "quarantine_name", side_effect=name))
        self.assertFalse((trees / "a").exists())
        self.assertFalse(step.ok)
        self.assertEqual(self.records(main), ["b"], out)

    def test_bazel_orphans_keeps_a_base_when_the_workspace_probe_stalls(self) -> None:
        root = self.root / "bazel"
        base = root / "stalled"
        (base / "execroot").mkdir(parents=True)
        marker = base / "DO_NOT_BUILD_HERE"
        _ = marker.write_bytes(os.fsencode(self.root / "gone"))
        popen = subprocess.Popen

        def launch(args: list[str], *, stdin: int, stdout: int, stderr: int,
                   env: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
            if args[-1] == str(marker):
                # Answer "gone" only after the cleaner should already have refused the lookup.
                args = [sys.executable, "-c", "import time; time.sleep(4)"]
            return popen(args, stdin=stdin, stdout=stdout, stderr=stderr, env=env)

        out = io.StringIO()
        step = self.m.Step("bazel-orphans", True)
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}), \
                mock.patch.object(subprocess, "Popen", side_effect=launch), contextlib.redirect_stdout(out):
            self.m.STEPS["bazel-orphans"](step)
        self.assertIn(f"keep {base}: its workspace check timed out", out.getvalue())
        self.assertTrue(base.is_dir(), out.getvalue())
        self.assertEqual(self.staged(), [])
        self.assertFalse(step.ok, out.getvalue())  # a lookup that hung: a person must see it (Sol, a21bd725)

    def test_a_workspace_check_its_own_timeout_cut_fails_the_run_at_each_check(self) -> None:
        # Sol's review of a21bd725 (PR #941): a workspace check cut by its own 2 s timeout kept the orphan
        # and the run exited 0, at the check before staging (take), after it (judge), before chmod and
        # after it (remove_judged, serial: the service runs no --bazel-workers). Such a lookup hung, and
        # the next run's would too: the step fails, and the orphan stays whole. The control: no stall,
        # and it goes.
        probe = self.m.BAZEL_WORKSPACE_PROBE
        real_popen = subprocess.Popen
        for stall_at in (None, 1, 2, 3, 4):
            with self.subTest(stall_at=stall_at):
                root = self.root / f"bazel-{stall_at}"
                orphan = root / "orphan"
                payload = orphan / "execroot" / "payload"
                payload.parent.mkdir(parents=True)
                _ = payload.write_text("whole")
                _ = (orphan / "DO_NOT_BUILD_HERE").write_text(str(self.root / "absent-workspace"))
                checks: list[str] = []
                stalled: list[Any] = []

                class StallAt(real_popen):  # pyright: ignore[reportUntypedBaseClass, reportMissingTypeArgument]
                    def __init__(self, args: Any, *other: Any, **kwargs: Any) -> None:
                        stall = False
                        if probe in args:
                            checks.append(args[4])
                            stall = len(checks) == stall_at
                            if stall:
                                args = [*args[:3], "import time; time.sleep(30)\n" + args[3], *args[4:]]
                        super().__init__(args, *other, **kwargs)
                        if stall:
                            stalled.append(self)

                with mock.patch.object(self.m, "time", SkewedClock()), mock.patch.object(self.m.subprocess, "Popen", StallAt):
                    code, said = self.run_main(["bazel-orphans", "--apply"],
                                               mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}),
                                               mock.patch.object(self.m, "stagings", return_value=([], [])), BAZEL_WORKERS=1,
                                               LOCK=str(self.root / f"lock-{stall_at}"))  # each run a lock of its own
                for child in stalled:
                    _ = child.wait(timeout=5)
                self.assertEqual(len(checks), 4 if stall_at is None else stall_at, (checks, said))
                if stall_at is None:
                    self.assertEqual(code, 0, said)
                    self.assertFalse(orphan.exists(), said)
                    continue
                self.assertEqual(len(stalled), 1, said)
                self.assertEqual(code, 1, said)
                self.assertIn(f"keep {orphan}: its workspace check timed out", said)
                self.assertEqual(payload.read_text(), "whole", said)
                self.assertEqual(self.staged(), [], said)

    def test_a_worker_s_workspace_check_timeout_fails_the_step(self) -> None:
        # The worker path (--bazel-workers; Sol's review of e39fc86b, PR #941): a real removal worker,
        # whose own workspace check (before its chmod, or after it) is stalled past its 2 s, writes its
        # refusal to the parent, BazelRemovals.forget decodes it, and the parent restores the directory
        # (restore_refused): the step fails, the run exits 1, the payload whole. The control: no stall,
        # and the worker removes it.
        point = 'sys.exit(runpy.run_path(sys.argv[1])["remove_guarded_bazel"](*sys.argv[2:]))'
        self.assertIn(point, self.m.BAZEL_WORKER_START)
        timeout = ("unknown", "its workspace check timed out")
        for stall_at in (0, 1, 2):
            with self.subTest(stall_at=stall_at):
                root = self.root / f"bazel-worker-{stall_at}"
                orphan = root / "orphan"
                payload = orphan / "execroot" / "payload"
                payload.parent.mkdir(parents=True)
                _ = payload.write_text("whole")
                _ = (orphan / "DO_NOT_BUILD_HERE").write_text(str(self.root / "absent-workspace"))
                visits = self.root / f"worker-checks-{stall_at}"
                stalled = (point.replace("sys.exit(", "worker = ", 1).removesuffix("(*sys.argv[2:]))") + "\n"
                           + "import subprocess\n"
                           + "probe = worker.__globals__['BAZEL_WORKSPACE_PROBE']\n"
                           + "real_popen = subprocess.Popen\n"
                           + "class StallAt(real_popen):\n"
                           + "    count = 0\n"
                           + "    def __init__(self, args, *other, **kwargs):\n"
                           + "        if probe in args:\n"
                           + "            type(self).count += 1\n"
                           + f"            with open({str(visits)!r}, 'a') as log:\n"
                           + "                print(type(self).count, file=log)\n"
                           + f"            if type(self).count == {stall_at}:\n"
                           + "                args = [*args[:3], 'import time; time.sleep(30)\\n' + args[3], *args[4:]]\n"
                           + "        super().__init__(args, *other, **kwargs)\n"
                           + "subprocess.Popen = StallAt\n"
                           + "sys.exit(worker(*sys.argv[2:]))")
                reports: list[Any] = []
                real_forget = self.m.BazelRemovals.forget

                def forget(workers: Any, fd: int) -> Any:
                    answer = real_forget(workers, fd)
                    reports.append(answer)
                    return answer

                with mock.patch.object(self.m, "BAZEL_WORKER_START", self.m.BAZEL_WORKER_START.replace(point, stalled)), \
                        mock.patch.object(self.m.BazelRemovals, "forget", forget):
                    code, said = self.run_main(["bazel-orphans", "--apply", "--bazel-workers=2"],
                                               mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}),
                                               mock.patch.object(self.m, "stagings", return_value=([], [])),
                                               LOCK=str(self.root / f"lock-worker-{stall_at}"))
                checks = visits.read_text().splitlines()
                self.assertEqual(self.staged(), [], said)
                if stall_at == 0:
                    self.assertEqual((code, len(checks), reports), (0, 2, [(None, True)]), said)
                    self.assertFalse(orphan.exists(), said)
                    continue
                self.assertEqual((code, len(checks), reports), (1, stall_at, [(timeout, False)]), said)
                self.assertEqual(payload.read_text(), "whole", said)
                self.assertEqual(said.count(timeout[1]), 1, said)

    def test_bazel_shared_cache_fails_closed_when_the_mount_table_cannot_be_read(self) -> None:
        root = self.root / "bazel"
        cache = root / "cache"
        cache.mkdir(parents=True)
        step = self.m.Step("bazel", True)
        why = ("unknown", "the mount table cannot be read: input/output error")
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}), \
                mock.patch.object(self.m, "bazel_running", return_value=None), \
                mock.patch.object(self.m, "mounts_inside", return_value=why), contextlib.redirect_stdout(io.StringIO()):
            self.m.step_bazel(step)
        self.assertTrue(cache.is_dir())
        self.assertFalse(step.ok)
        self.assertEqual(step.failures, 1)
        self.assertIn(why[1], step.error)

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

    def test_a_larger_bazel_batch_shares_a_census_and_restores_its_held_base(self) -> None:
        root = self.root / "bazel"
        bases = [root / f"base-{n:02d}" for n in range(23)]
        for base in bases:
            (base / "execroot").mkdir(parents=True)
            (base / "execroot" / "file").touch()
        kept = bases[-1]
        st = (kept / "execroot" / "file").stat()
        staged_counts: list[int] = []

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            staged_counts.append(len(self.staged()))
            scan = self.m.Scan()
            if staged_counts[-1]:
                scan.inodes[(st.st_dev, st.st_ino)] = "held through a file descriptor after staging"
            scan.finish()
            return scan

        code, said = self.run_main(
            ["--apply", "bazel", "--bazel-batch=23"],
            mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}),
            mock.patch.object(self.m, "live_read", side_effect=read),
        )
        self.assertEqual(code, 0, said)
        self.assertEqual(staged_counts, [0, 23], said)
        self.assertIn("bazel: batch complete: 23 staged, 22 removed", said)
        self.assertTrue((kept / "execroot" / "file").exists(), said)
        self.assertTrue(all(not base.exists() for base in bases[:-1]), said)

    def bazel_with_changing_worker_view(self, change: str) -> tuple[int, str, list[list[str]], Path]:
        root = self.root / "bazel"
        names = ["old", "new", "free", "leader"]
        if change == "last":
            names.append("last")
        for name in names:
            (root / name / "execroot").mkdir(parents=True)
        proc = self.root / "proc"
        proc.mkdir()
        overlay = "10 9 0:77 / / rw - overlay overlay rw,lowerdir=/d/l,upperdir=/d/u,workdir=/d/w\n"
        old = overlay + "11 10 259:3 /old /workspace rw - ext4 /dev/nvme0n3 rw\n"
        new_root = "10 9 0:78 / / rw - overlay overlay rw\n" if change == "unknown" else overlay
        new = new_root + "12 10 259:3 /new /workspace rw - ext4 /dev/nvme0n3 rw\n"
        last = overlay + "13 10 259:3 /last /workspace rw - ext4 /dev/nvme0n3 rw\n"
        HostScan.fake_view_process(proc, overlay, old, "/")
        with (proc / "self" / "mountinfo").open("a", encoding="utf-8") as f:
            _ = f.write(f"4 1 259:3 / {root} rw - ext4 /dev/nvme0n3 rw\n")
        # The later leader fd read still has to protect what it sees, outside the worker's reach.
        (proc / "4242" / "fd" / "3").symlink_to(root / "leader" / "execroot")
        worker = proc / "4242" / "task" / "4243"
        namespace, table = worker / "ns" / "mnt", worker / "mountinfo"
        scans: list[list[str]] = []
        other = "mnt:[host]" if change == "own" else "mnt:[3]"
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_PROC": str(proc), "AGENT_CLEAN_PROC_LINKS": ""}):
            self.m = load_agent_clean()
        real_mountinfo, real_scan_mounts = self.m.mountinfo, self.m.scan_mounts
        real_link_name = self.m.link_name
        real_view_key = self.m.MountSpaces.key
        real_read_maps = self.m.read_maps
        denied = False
        map_raced = False
        views = {"mnt:[2]": old, other: new, "mnt:[4]": last}

        def switch(after: str) -> None:
            namespace.unlink()
            namespace.symlink_to(after)
            _ = table.write_text(views[after], encoding="utf-8")

        def mounts(path: str, **kwargs: Any) -> Any:
            if path == str(table) and change == "exit" and scans[-1]:
                _ = (worker / "stat").write_text("4243 (x) Z 1 1 1\n", encoding="utf-8")
                raise FileNotFoundError(errno.ENOENT, "thread exited", path)
            snapshot = real_mountinfo(path, **kwargs)
            if path == str(table) and change != "unread":
                before = os.readlink(namespace)
                scans[-1].append(before)
                if change == "last" and len(scans[-1]) >= 3:
                    switch("mnt:[4]")
                elif change != "unread_after" or len(scans[-1]) == 1:
                    switch(other if before == "mnt:[2]" else "mnt:[2]")
            return snapshot

        def link_name(scan: Any, path: str) -> Any:
            nonlocal denied
            if change in ("unread", "unread_after") and path == str(worker / "cwd"):
                denied = change == "unread"
                raise PermissionError(errno.EACCES, "worker cwd unreadable", path)
            return real_link_name(scan, path)

        def key(spaces: Any, through: str) -> Any:
            nonlocal denied
            before = real_view_key(spaces, through)
            if denied and through == str(worker):
                denied = False
                switch(other)
            return before

        def read_maps(*args: Any, **kwargs: Any) -> None:
            nonlocal map_raced
            real_read_maps(*args, **kwargs)
            if change == "map" and not map_raced:
                map_raced = True
                raise self.m.MapRace("maps changed")

        def scan_mounts(scan: Any) -> Any:
            spaces = real_scan_mounts(scan)
            spaces.own = "mnt:[host]"
            return spaces

        def scan_processes(*, bazel: bool) -> Any:
            nonlocal map_raced
            map_raced = False
            if change == "exit":
                _ = (worker / "stat").write_text("4243 (x) S 1 1 1\n", encoding="utf-8")
            scans.append([])
            switch("mnt:[2]")
            scan = self.m.Scan()
            scan.bazel = bazel
            self.m.scan_host(scan, workers=2)
            return self.m.report_read(scan)

        code, said = self.run_main(
            ["--apply", "bazel"], mock.patch.dict(os.environ, {"AGENT_CLEAN_BAZEL_ROOTS": str(root)}),
            mock.patch.object(self.m, "mountinfo", side_effect=mounts),
            mock.patch.object(self.m, "scan_mounts", side_effect=scan_mounts),
            mock.patch.object(self.m, "link_name", side_effect=link_name),
            mock.patch.object(self.m.MountSpaces, "key", autospec=True, side_effect=key),
            mock.patch.object(self.m, "read_maps", side_effect=read_maps),
            mock.patch.object(self.m, "scan_processes", side_effect=scan_processes),
            LOCK=str(self.root / "agent-clean.lock"), MIN_PROCESSES=0, MIN_FDS=0,
        )
        return code, said, scans, root

    def test_a_changing_worker_mount_view_holds_both_reaches_but_bazel_removes_an_unrelated_base(self) -> None:
        code, said, scans, root = self.bazel_with_changing_worker_view("known")
        self.assertFalse((root / "free").exists(), said)
        self.assertEqual(code, 0, said)
        self.assertEqual(scans, [["mnt:[2]", "mnt:[3]", "mnt:[2]"]] * 2, said)
        self.assertIn("cannot tell what holds what under", said)
        self.assertNotIn("the read of /proc is not complete", said)
        for name in ("old", "new"):
            self.assertTrue((root / name).is_dir(), said)
            self.assertIn(f"keep {root / name}: a process that may reach it could not be read: the mount view of", said)
        self.assertTrue((root / "leader").is_dir(), said)

    def test_a_changing_worker_mount_view_also_holds_a_new_view_at_the_retry_limit(self) -> None:
        code, said, scans, root = self.bazel_with_changing_worker_view("last")
        self.assertEqual(code, 0, said)
        self.assertFalse((root / "free").exists(), said)
        self.assertEqual(scans, [["mnt:[2]", "mnt:[3]", "mnt:[2]", "mnt:[4]"]] * 2, said)
        self.assertTrue((root / "last").is_dir(), said)
        self.assertIn(f"keep {root / 'last'}: a process that may reach it could not be read: the mount view of", said)

    def test_a_changing_worker_mount_view_in_the_own_namespace_still_fails_closed(self) -> None:
        code, said, _, root = self.bazel_with_changing_worker_view("own")
        self.assertEqual(code, 1, said)
        self.assertIn("the read of /proc is not complete", said)
        self.assertIn("changed while its mount table was read", said)
        self.assertTrue((root / "free").is_dir(), said)

    def test_a_changing_worker_mount_view_with_unknown_reach_still_fails_closed(self) -> None:
        code, said, _, root = self.bazel_with_changing_worker_view("unknown")
        self.assertEqual(code, 1, said)
        self.assertIn("the read of /proc is not complete", said)
        self.assertIn("changed while its mount table was read", said)
        self.assertTrue((root / "free").is_dir(), said)

    def test_a_changing_worker_mount_view_does_not_skip_a_map_retry(self) -> None:
        code, said, _, root = self.bazel_with_changing_worker_view("map")
        self.assertEqual(code, 0, said)
        self.assertFalse((root / "free").exists(), said)
        self.assertIn("map_files retries: 1 processes succeeded (second attempt: 1", said)

    def test_a_changing_worker_mount_view_fails_closed_if_a_separate_read_fails(self) -> None:
        for change in ("unread", "unread_after"):
            with self.subTest(change=change), tempfile.TemporaryDirectory(dir=self.root) as tmp, \
                    mock.patch.object(self, "root", Path(tmp)):
                code, said, _, root = self.bazel_with_changing_worker_view(change)
                self.assertEqual(code, 1, said)
                for name in ("old", "new", "free", "leader"):
                    self.assertTrue((root / name).is_dir(), said)
                self.assertIn("the read of /proc is not complete", said)
                self.assertIn("worker cwd unreadable", said)

    def test_a_changing_worker_mount_view_does_not_stop_cleanup_if_the_thread_exits(self) -> None:
        code, said, _, root = self.bazel_with_changing_worker_view("exit")
        self.assertEqual(code, 0, said)
        self.assertFalse((root / "free").exists(), said)
        self.assertTrue((root / "leader").is_dir(), said)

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
                                        lambda r: self.assertIn("cannot tell whether it is gone", r)),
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
        self.staging.mkdir(mode=0o700)
        with mock.patch.object(self.m.secrets, "token_hex", return_value="fixed"):
            q = Path(self.m.quarantine_name(str(candidate), str(self.staging), "session-tmp", ""))
        q.mkdir()
        p = subprocess.Popen(["sleep", "infinity"], cwd=q)
        self.addCleanup(p.wait, CHILD_SECONDS)
        self.addCleanup(p.kill)
        for _ in range(100):
            if os.readlink(f"/proc/{p.pid}/cwd") == str(q):
                break
            time.sleep(0.05)
        suffixes = iter(["fixed", "other", "third"])
        with mock.patch.object(self.m.secrets, "token_hex", side_effect=suffixes) as token:
            step = self.folders(candidate)
        self.assertEqual(token.call_count, 2)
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
        with mock.patch.object(self.m, "live_read",
                               side_effect=lambda step, quiet=False, dry_as_user=False: self.reads_before_rm(quiet, p.pid)), \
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

        with mock.patch.object(self.m, "live_read", side_effect=lambda step, quiet=False, dry_as_user=False:
                               self.reads_before_rm(quiet, *(p.pid for p in started))), \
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
                    return fixture_scan(self.m, *(p.pid for p in started))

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


    def test_a_worktree_that_goes_live_during_a_slow_removal_is_kept(self) -> None:
        # Sol's review of f3b13f75: the worktree step never read the processes again, so a worktree
        # that became active while the first one was being removed was removed too. The guard
        # rereads the fixture holder that appears after the initial empty read.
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
                                  scans.pop() if scans else fixture_scan(self.m, *(p.pid for p in started))), \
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

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            return fixture_scan(self.m, *(p.pid for p in started)) if quiet else self.guard

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees)}), \
                mock.patch.object(self.m, "live_read", side_effect=read), \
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

        def restore(q: str, name: str, on_collision: Any) -> str | None:
            return "test restore failed" if name == str(trees / "b") else real_restore(q, name, on_collision)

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

        def failing_remove(repo: str, args: list[str], timeout: int = 300, **_: object) -> Any:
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

        def comes_back(repo_dir: str, args: list[str], timeout: int = 300, **_: object) -> Any:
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
                 ("scratch-mktemp", self.m.step_scratch_mktemp, scratch / "rev.aB3dE9", scratch / "rev.aB3dE9" / "mw", "mw"))
        for _, _, _, tree, _ in cases:
            self.locked_worktree(main, tree)
        env = {"AGENT_CLEAN_WORKTREE_ROOTS": str(trees), "AGENT_CLEAN_SESSION_ROOTS": str(sessions),
               "AGENT_CLEAN_SCRATCH_ROOTS": str(scratch)}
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

    def test_scratch_mktemp_takes_only_names_that_look_random(self) -> None:
        scratch = self.root / "scratch"
        # Sol's review of 7792a501: project.backup2026 and project.Backup matched, so the suffix now
        # needs a lowercase letter, a capital and a digit, in 6 to 10 characters.
        named = ("project.backup", "name.old", "foo.config", "backup.20261216", "infra-6269-sweep",
                 "project.backup2026", "project.Backup", "fork-peer.qybgNC", "x.aB3dEfGhIjK")
        made = ("review18r3.wL54sS", "bet83-pass.zH9wJI", "ci5r15.azZ292")
        for name in (*named, *made):
            (scratch / name).mkdir(parents=True)
        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SCRATCH_ROOTS": str(scratch)}):
            step = self.m.Step("scratch-mktemp", True)
            self.m.step_scratch_mktemp(step)
        for name in named:
            self.assertTrue((scratch / name).exists(), name)
        for name in made:
            self.assertFalse((scratch / name).exists(), name)
        self.assertEqual(step.kept["named"], len(named))

    def test_scratch_mktemp_takes_a_go_cache_folder_only_while_no_go_build_runs(self) -> None:
        # Sol's review of 1f164cca: /mnt/nvme/sami/gocache-12666.2k2i5E is a Go build cache with a
        # mktemp name. A Go build can use it through Go's configuration file (go env -w GOCACHE), which
        # no process's arguments, environment or open files need show, so it goes only while no Go
        # build runs, as the go-caches step's caches do. A plain mktemp folder is not held back.
        scratch = self.root / "scratch"
        cache, plain = scratch / "gocache-12666.2k2i5E", scratch / "review18r3.wL54sS"

        def run(hold: Any) -> Any:
            for folder in (cache, plain):
                folder.mkdir(parents=True, exist_ok=True)
            _ = (cache / "trim.txt").write_text("1\n", encoding="utf-8")
            _ = (cache / "README").write_text(self.m.GO_README + "\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_CLEAN_SCRATCH_ROOTS": str(scratch)}), \
                    mock.patch.object(self.m, "go_build_hold", return_value=hold):
                step = self.m.Step("scratch-mktemp", True)
                self.m.step_scratch_mktemp(step)
            return step

        step = run(("running", "a Go build runs (4242 go1.27.3)"))
        self.assertTrue(cache.exists())
        self.assertFalse(plain.exists())
        self.assertEqual((step.ok, step.removed, step.kept["running"]), (True, 1, 1))
        step = run(("unknown", "cannot tell whether a Go build runs (4242: permission denied)"))
        self.assertTrue(cache.exists())
        self.assertFalse(step.ok)
        step = run(None)
        self.assertFalse(cache.exists())
        self.assertFalse(plain.exists())
        self.assertEqual((step.ok, step.removed), (True, 2))

    def scratch_go_cache(self, scratch: Path) -> Path:
        cache = scratch / "gocache-12666.2k2i5E"
        cache.mkdir(parents=True)
        _ = (cache / "trim.txt").write_text("1\n", encoding="utf-8")
        _ = (cache / "README").write_text(self.m.GO_README + "\n", encoding="utf-8")
        return cache

    def test_scratch_mktemp_keeps_a_go_cache_when_a_go_build_starts_after_its_staging(self) -> None:
        # Sol's review of 32b33edd: the last check must judge the staged copy, where the markers now are.
        # Here no Go build runs until the cache has left its path, so only the check after staging sees one.
        scratch = self.root / "scratch"
        cache = self.scratch_go_cache(scratch)

        def hold() -> Any:
            return None if cache.exists() else ("running", "a Go build runs (4242 go1.27.3)")

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SCRATCH_ROOTS": str(scratch)}), \
                mock.patch.object(self.m, "go_build_hold", side_effect=hold), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            step = self.m.Step("scratch-mktemp", True)
            self.m.step_scratch_mktemp(step)
        self.assertTrue((cache / "trim.txt").is_file(), out.getvalue())
        self.assertEqual((step.removed, step.kept["running"]), (0, 1), out.getvalue())

    def test_recovery_keeps_a_staged_scratch_go_cache_duplicate_while_a_go_build_runs(self) -> None:
        # Sol's review of 32b33edd: a scratch-mktemp Go cache left in staging, its path taken again since,
        # was discarded by the next run's recovery with no check for a Go build; a go-caches one had that
        # check. A staged scratch-mktemp copy that is a Go cache now waits for no Go build too.
        scratch = self.root / "scratch"
        cache = self.scratch_go_cache(scratch)
        step = self.m.Step("scratch-mktemp", True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(step.take(str(cache), str(scratch)), out.getvalue())
        [item] = step.pending
        staged = Path(item.q)
        cache.mkdir()  # a build made its cache again at the old path
        roots = {"AGENT_CLEAN_SCRATCH_ROOTS": str(scratch)}
        running = ("running", "a Go build runs (4242 go1.27.3)")
        said = self.recover(roots, mock.patch.object(self.m, "go_build_hold", return_value=running))
        self.assertTrue((staged / "trim.txt").is_file(), said)
        said = self.recover(roots, mock.patch.object(self.m, "go_build_hold", return_value=None))
        self.assertFalse(staged.exists(), said)
        self.assertTrue(cache.is_dir(), said)

    def scratch_mktemp_batch(self, read_staged: Callable[[Any, dict[str, Path]], Any]) -> tuple[Any, list[Path]]:
        scratch = self.root / "scratch"
        folders = [scratch / f"job.aB{n:04d}" for n in range(200)]
        for folder in folders:
            folder.mkdir(parents=True)
            _ = (folder / "payload").write_text(folder.name, encoding="utf-8")
        originals = {str(folder) for folder in folders}
        reads = 0

        def read(step: Any, quiet: bool = False, dry_as_user: bool = False) -> Any:
            nonlocal reads
            if not quiet:
                return self.guard
            staged = {self.m.quarantined_from(str(path)): path for path in self.staged()}
            self.assertEqual(len(staged), 200, "folders staged at the post-quarantine read")
            self.assertEqual(set(staged), originals)
            self.assertEqual(list(scratch.iterdir()), [])
            reads += 1
            return read_staged(step, staged)

        with mock.patch.dict(os.environ, {"AGENT_CLEAN_SCRATCH_ROOTS": str(scratch)}), \
                mock.patch.object(self.m, "live_read", side_effect=read), contextlib.redirect_stdout(io.StringIO()):
            step = self.m.Step("scratch-mktemp", True)
            # This fixture checks one complete batch; other tests exercise guard expiry.
            step.recheck = float("inf")
            self.m.step_scratch_mktemp(step)
        self.assertEqual(reads, 1)
        self.assertEqual(self.staged(), [])
        return step, folders

    def test_scratch_mktemp_batch_of_200_restores_only_the_held_folder(self) -> None:
        def hold_one(step: Any, staged: dict[str, Path]) -> Any:
            held = next(path for original, path in staged.items() if original.endswith("/job.aB0199"))
            pid = self.live_process(["import threading; print('in', flush=True); threading.Event().wait()"], held)
            return fixture_scan(self.m, pid)

        step, folders = self.scratch_mktemp_batch(hold_one)
        self.assertTrue(step.ok)
        self.assertEqual((step.removed, step.kept["held"]), (199, 1))
        self.assertEqual(list(folders[-1].parent.iterdir()), [folders[-1]])
        self.assertEqual((folders[-1] / "payload").read_text(encoding="utf-8"), folders[-1].name)

    def test_scratch_mktemp_batch_of_200_restores_every_folder_when_the_guard_fails(self) -> None:
        def fail_read(step: Any, staged: dict[str, Path]) -> None:
            step.fail("the read of /proc is not complete")
            step.stopped = True
            return None

        step, folders = self.scratch_mktemp_batch(fail_read)
        self.assertFalse(step.ok)
        self.assertEqual((step.removed, step.kept["unknown"]), (0, 200))
        for folder in folders:
            self.assertEqual((folder / "payload").read_text(encoding="utf-8"), folder.name)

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
                    mock.patch.object(loaded, "scan_processes", side_effect=lambda cleanup_root="": read_here(loaded)):
                return loaded.live_read(step, quiet=True)

        with mock.patch.object(self.m, "live_read", side_effect=reads), mock.patch.object(self.m, "RECHECK_SECONDS", 0):
            step = self.folders(folder)
        self.assertTrue(folder.exists())
        self.assertEqual((step.removed, step.kept["held"]), (0, 1))

    # --- a lookup openat2 answers with EAGAIN (INFRA-9309) -------------------------------------------
    # openat2(RESOLVE_IN_ROOT) answers EAGAIN when it cannot be sure a `..` on the way stayed in the
    # root (a rename or mount raced it), and says the caller may retry (openat2(2)). A container's npm
    # bin links are relative, with `..`: on sami-devbox on 2026-12-19, 103 of 2,000 lookups of one's
    # /usr/local/bin/azurite-blob answered EAGAIN, every retry passed, and session-tmp and
    # scratch-mktemp had stopped on the first.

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
                    mock.patch.object(loaded, "scan_processes", side_effect=lambda cleanup_root="": read_here(loaded)):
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
        stand_in = gcloud_env(self.root / "gcloud")
        # A removing run has ROOT set, and runs the helper on AGENT_CLEAN_PATH (command_env): the stand-in's.
        _ = stack.enter_context(mock.patch.dict(os.environ, {"AGENT_CLEAN_ALERT": str(FLEET_ALERT), **stand_in,
                                                             "AGENT_CLEAN_PATH": stand_in["PATH"]}))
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
        self.assertIn("session-tmp (paused out on memory pressure; 1 failure) failed", notification["summary"])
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
        self.assertEqual(child_ready(self, p), "in")
        line, scan = None, self.m.Scan()
        for _ in range(3):  # it churns far faster than a check of its table: unsettled, nearly always at once
            scan = fixture_scan(self.m, p.pid)
            self.assertEqual([q for q in scan.problems if str(p.pid) in q], [])
            line = next((u for u in scan.unsettled if u.startswith(f"{p.pid} (")), None)
            if line is not None:
                break
        self.assertIsNotNone(line, "it settled in each of 3 scans")
        self.assertRegex(line or "", r"; [1-9][0-9]* objects it showed are held by their inode")
        opened = os.stat(held / "work" / "open")
        self.assertIn((opened.st_dev, opened.st_ino), scan.inodes)
        with mock.patch.object(self.m, "live_read",
                               side_effect=lambda step, quiet=False, dry_as_user=False: fixture_scan(self.m, p.pid)), \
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
        self.assertEqual(line["passed_over_count"], 0)
        self.assertEqual(line["steps"][0]["error"], "OSError: a live process's stat failed")
        [post] = published(self.root / "gcloud")
        notification = post["notification"]
        self.assertEqual(notification["program"], "agent-clean")
        self.assertRegex(notification["key"], rf"^agent-clean/{re.escape(HOST)}/failed/[0-9a-f.]+$")
        self.assertIn("session-tmp (OSError: a live process's stat failed; 1 failure) failed", notification["summary"])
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


@final
class ParallelProcScan(unittest.TestCase):
    """Compare serial and bounded-parallel reads of the same synthetic process snapshot."""
    root: Path = Path()
    proc: Path = Path()
    candidate: Path = Path()
    mapped: Path = Path()
    m: Any = None

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.proc = self.root / "proc"
        (self.proc / "net").mkdir(parents=True)
        _ = (self.proc / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
        self.candidate = self.root / "candidate"
        self.candidate.mkdir()
        self.mapped = self.candidate / "mapped"
        _ = self.mapped.write_text("mapped", encoding="utf-8")
        for pid in ("10001", "20002", "30003", "40004"):
            d = self.proc / pid
            task = d / "task" / pid
            task.mkdir(parents=True)
            for at in (d, task):
                (at / "fd").mkdir()
                (at / "fdinfo").mkdir()
                _ = (at / "stat").write_text(f"{pid} (fixture) S 1 1 1\n", encoding="utf-8")
                (at / "cwd").symlink_to("/")
                (at / "root").symlink_to("/")
            (d / "exe").symlink_to("/")
            _ = (d / "comm").write_text("fixture\n", encoding="utf-8")
            _ = (d / "cmdline").write_bytes(b"worker\0")
            _ = (d / "environ").write_bytes(b"")
            _ = (d / "maps").write_text("", encoding="utf-8")
        first = self.proc / "10001"
        (first / "map_files").mkdir()
        (first / "map_files" / "1000-2000").symlink_to(self.mapped)
        _ = (first / "maps").write_text(mapped_line("00001000-00002000", self.mapped), encoding="utf-8")
        env = {**{name: "" for name in ROOT_SETTINGS}, "AGENT_CLEAN_PROC": str(self.proc),
               "AGENT_CLEAN_PROC_LINKS": "", "AGENT_CLEAN_DISKS": ""}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        self.m = load_agent_clean()

    def read_snapshot(self, workers: int, fault: str = "") -> Any:
        m = self.m
        pid = "30003"
        for at in (self.proc / pid, self.proc / pid / "task" / pid):
            _ = (at / "stat").write_text(f"{pid} (fixture) S 1 1 1\n", encoding="utf-8")
        original = m.read_whole

        def read(*args: Any, **kwargs: Any) -> Any:
            if fault == "gone" and args[3] == pid:
                for at in (self.proc / pid, self.proc / pid / "task" / pid):
                    _ = (at / "stat").write_text(f"{pid} (fixture) Z 1 1 1\n", encoding="utf-8")
                raise FileNotFoundError(errno.ENOENT, "process exited", str(args[1]))
            if fault == "unreadable" and args[3] == "40004":
                raise OSError(errno.EIO, "live process cannot be read")
            return original(*args, **kwargs)

        scan = m.Scan()
        with mock.patch.object(m, "read_whole", side_effect=read):
            m.scan_host(scan, workers=workers)
        scan.finish()
        return scan

    def thread_namespace_fault(self, error: int, state: str, *, namespace_pass: bool = False,
                               kind: str = "net", root: bool = True) -> tuple[Any, str]:
        m = self.m
        process = self.proc / "10001"
        worker = process / "task" / "10002"
        (worker / "fd").mkdir(parents=True)
        (worker / "fdinfo").mkdir()
        (worker / "cwd").symlink_to("/")
        (worker / "root").symlink_to("/")
        (worker / "fd" / "3").symlink_to(self.mapped)
        stat = worker / "stat"
        running = "10002 (fixture) R 1 1 1 0 0 0\n"
        _ = stat.write_text(running, encoding="utf-8")
        self_pid = str(os.getpid())
        self_dir = self.proc / "40004"
        if not (self.proc / self_pid).exists():
            (self_dir / "task" / "40004").rename(self_dir / "task" / self_pid)
            self_dir.rename(self.proc / self_pid)
        (self.proc / "self").symlink_to(self_pid)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        for d in self.proc.iterdir():
            if not d.name.isdigit():
                continue
            for task in (d, *(d / "task").iterdir()):
                (task / "ns").mkdir()
                (task / "ns" / "mnt").symlink_to("mnt:[1]")
                (task / "ns" / "pid").symlink_to("pid:[1]")
                (task / "ns" / "net").symlink_to("net:[1]")
        link = str(worker / "ns" / kind)
        real_readlink = os.readlink

        def readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
            if str(path) == link:
                if state == "gone":
                    shutil.rmtree(worker)
                elif state == "zombie":
                    _ = stat.write_text(running.replace(" R ", " Z "), encoding="utf-8")
                elif state == "exiting":
                    _ = stat.write_text("10002 (fixture) R 1 1 1 0 0 4\n", encoding="utf-8")
                raise OSError(error, os.strerror(error), link)
            return real_readlink(path, *args, **kwargs)

        scan = m.Scan()
        with mock.patch.object(m, "REAL_PROC", True), mock.patch.object(m, "ROOT", root), \
                mock.patch.object(m, "OWN_PIDNS", "pid:[1]"), mock.patch.object(m, "KCMP", None), \
                mock.patch.object(m.os, "readlink", side_effect=readlink):
            if namespace_pass:
                return m.threads_in({"net:[1]"}), link
            m.scan_host(scan, workers=1)
            scan.finish()
        return scan, link

    def test_a_gone_thread_with_a_denied_namespace_link_does_not_stop_the_scan(self) -> None:
        scan, _ = self.thread_namespace_fault(errno.EACCES, "gone")
        self.assertEqual(scan.problems, [])
        self.assertEqual(scan.scoped, [])
        self.assertIsNotNone(scan.user_of(str(self.mapped)))

    def test_a_gone_thread_with_a_denied_mount_namespace_link_does_not_stop_the_scan(self) -> None:
        scan, _ = self.thread_namespace_fault(errno.EACCES, "gone", kind="mnt")
        self.assertEqual(scan.problems, [])
        self.assertEqual(scan.scoped, [])
        self.assertIsNotNone(scan.user_of(str(self.mapped)))

    def test_an_exiting_thread_with_a_denied_namespace_link_does_not_stop_the_scan(self) -> None:
        for state in ("zombie", "exiting"):
            with self.subTest(state=state):
                fixture = ParallelProcScan()
                fixture.setUp()
                try:
                    scan, _ = fixture.thread_namespace_fault(errno.EACCES, state)
                    self.assertEqual(scan.problems, [])
                    self.assertEqual(scan.scoped, [])
                    self.assertIsNotNone(scan.user_of(str(fixture.mapped)))
                finally:
                    _ = fixture.doCleanups()

    def test_a_live_thread_with_a_denied_namespace_link_still_stops_the_scan(self) -> None:
        scan, net_link = self.thread_namespace_fault(errno.EACCES, "live")
        self.assertEqual(len(scan.problems), 1, scan.problems)
        self.assertIn("could not be read whole", scan.problems[0])
        self.assertIn(net_link, scan.problems[0])

    def test_a_namespace_pass_skips_a_zombie_with_a_denied_namespace_link(self) -> None:
        (members, problem), _ = self.thread_namespace_fault(errno.EACCES, "zombie", namespace_pass=True)
        self.assertEqual(problem, "")
        self.assertIn((str(self.proc / "10001/task/10001"), ""), members["net:[1]"])

    def test_a_namespace_pass_fails_closed_when_a_live_thread_has_no_namespace_link(self) -> None:
        (_, problem), net_link = self.thread_namespace_fault(errno.ENOENT, "live", namespace_pass=True)
        self.assertIn("cannot read the network namespace", problem)
        self.assertIn(net_link, problem)

    def test_a_namespace_pass_fails_closed_when_a_live_thread_denies_its_link(self) -> None:
        (_, problem), link = self.thread_namespace_fault(errno.EACCES, "live", namespace_pass=True)
        self.assertIn("cannot read the network namespace", problem)
        self.assertIn(link, problem)

    def test_an_unprivileged_namespace_pass_skips_a_denied_link(self) -> None:
        (members, problem), _ = self.thread_namespace_fault(errno.EACCES, "live", namespace_pass=True, root=False)
        self.assertEqual(problem, "")
        self.assertNotIn((str(self.proc / "10001/task/10002"), ""), members["net:[1]"])

    def test_finished_scan_releases_its_process_mount_snapshot(self) -> None:
        m = self.m
        real_spaces = m.MountSpaces
        refs: list[Any] = []

        def spaces(cleanup_root: str = "") -> Any:
            found = real_spaces(cleanup_root)
            refs.append(weakref.ref(found))
            return found

        scan = m.Scan()
        with mock.patch.object(m, "MountSpaces", side_effect=spaces):
            m.scan_host(scan, workers=1)
        _ = gc.collect()
        self.assertEqual(len(refs), 1)
        self.assertIsNone(refs[0](), "the completed scan retained its process mount snapshot")

    def transactional_map_case(self, workers: int, races: int, start: str = "12345",
                               *, fail_hold: bool = False, bookkeeping_fault: str = "") -> tuple[Any, int, Path, Path, list[str]]:
        m = self.m
        process = self.proc / "10001"
        task = process / "task" / "10001"
        directory, maps = process / "map_files", process / "maps"
        link = directory / "1000-2000"
        old, new, alias = self.root / "old-cwd", self.root / "new-cwd", self.root / "mapped-alias"
        old.mkdir(exist_ok=True)
        new.mkdir(exist_ok=True)
        _ = alias.write_text("another inode", encoding="utf-8")
        for at in (process, task):
            (at / "cwd").unlink()
            (at / "cwd").symlink_to(old)
            _ = (at / "stat").write_text("10001 (fixture-browser) S " + "0 " * 18 + start + "\n", encoding="utf-8")
        _ = (process / "comm").write_text("fixture-browser\n", encoding="utf-8")
        link.unlink(missing_ok=True)
        link.symlink_to(self.mapped)
        mapped = os.stat(self.mapped)
        _ = maps.write_text(f"00001000-00002000 r--p 0 {os.major(mapped.st_dev):02x}:"
                            f"{os.minor(mapped.st_dev):02x} {mapped.st_ino} {alias}\n", encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_stat, real_read, real_listdir = os.stat, m.read_whole, os.listdir
        attempts = [0]
        relists: list[str] = []
        process_scans: list[Any] = []

        class HoldFailure(dict[Any, Any]):
            failed = False

            def setdefault(self, key: Any, default: Any = None) -> Any:
                if not self.failed:
                    self.failed = True
                    raise OSError(errno.EIO, "inode hold unavailable")
                return super().setdefault(key, default)

        class BadCount:
            def __iadd__(self, _value: int) -> Any:
                raise ValueError("count unavailable")

        class BadList(list[Any]):
            def append(self, _value: Any) -> None:
                raise ValueError("list unavailable")

        class BadSet(set[Any]):
            def add(self, _value: Any) -> None:
                raise ValueError("set unavailable")

        class BadReason(str):
            def __format__(self, _spec: str) -> str:
                raise ValueError("reason formatting unavailable")

        def read(*args: Any, **kwargs: Any) -> Any:
            if args[3] == "10001":
                attempts[0] += 1
                if not process_scans:
                    process_scans.append(args[0])
                if not os.path.lexists(link):
                    link.symlink_to(self.mapped)
            return real_read(*args, **kwargs)

        def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
            if str(path) == str(link) and attempts[0] <= races:
                if fail_hold and attempts[0] == 3:
                    process_scans[0].inodes = HoldFailure(process_scans[0].inodes)
                if attempts[0] == 3:
                    if bookkeeping_fault == "union":
                        process_scans[0].union = BadCount()
                    elif bookkeeping_fault == "changing":
                        process_scans[0].changing = BadList(process_scans[0].changing)
                    elif bookkeeping_fault == "unsettled":
                        process_scans[0].unsettled = BadList(process_scans[0].unsettled)
                    elif bookkeeping_fault == "map_unsettled":
                        process_scans[0].map_unsettled = BadSet(process_scans[0].map_unsettled)
                    elif bookkeeping_fault == "reason":
                        process_scans[0].saw(os.makedev(7, 43), 987654, BadReason("unavailable"), True)
                link.unlink(missing_ok=True)
                for at in (process, task):
                    (at / "cwd").unlink()
                    (at / "cwd").symlink_to(new)
                raise ProcessLookupError(errno.ESRCH, "mapping changed", str(path))
            return real_stat(path, *args, **kwargs)

        def listdir(path: Any = ".") -> Any:
            if str(path) == str(directory):
                relists.append(str(path))
            return real_listdir(path)

        scan = m.Scan()
        with mock.patch.object(m, "read_whole", side_effect=read), \
                mock.patch.object(m.os, "stat", side_effect=stat_path), \
                mock.patch.object(m.os, "listdir", side_effect=listdir), \
                mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
            m.scan_host(scan, workers=workers)
        scan.finish()
        return scan, attempts[0], old, new, relists

    def test_a_clean_second_map_attempt_keeps_a_hold_seen_only_in_the_first(self) -> None:
        st = os.stat(self.mapped)
        outcomes = []
        for workers in (1, 4):
            with self.subTest(workers=workers):
                scan, attempts, old, new, relists = self.transactional_map_case(workers, 1)
                self.assertEqual(attempts, 2)
                self.assertEqual(relists, [])
                self.assertEqual(scan.problems, [])
                self.assertIn(str(old), scan.held)
                self.assertIn((os.stat(old).st_dev, os.stat(old).st_ino), scan.inodes)
                self.assertIsNotNone(scan.user_of(str(new)))
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)
                self.assertEqual(scan.map_retried.get(("10001", "12345")), 2)
                outcomes.append((scan.held, scan.inodes, scan.problems))
        if len(outcomes) == 2:
            self.assertEqual(outcomes[0], outcomes[1])

    def test_holds_from_three_map_attempts_all_survive(self) -> None:
        m = self.m
        process, task = self.proc / "10001", self.proc / "10001" / "task" / "10001"
        link = process / "map_files" / "1000-2000"
        directories = [self.root / f"cwd-{n}" for n in range(3)]
        for directory in directories:
            directory.mkdir()
        for at in (process, task):
            _ = (at / "stat").write_text("10001 (fixture) S " + "0 " * 18 + "12345\n", encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_read, real_stat = m.read_whole, os.stat
        for workers in (1, 4):
            for at in (process, task):
                (at / "cwd").unlink()
                (at / "cwd").symlink_to(directories[0])
            attempts: list[int] = []

            def read(*args: Any, **kwargs: Any) -> Any:
                if args[3] == "10001":
                    attempts.append(1)
                return real_read(*args, **kwargs)

            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(link) and len(attempts) <= 2:
                    for at in (process, task):
                        (at / "cwd").unlink()
                        (at / "cwd").symlink_to(directories[len(attempts)])
                    raise FileNotFoundError(errno.ENOENT, "mapping changed", str(path))
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m, "read_whole", side_effect=read), \
                    mock.patch.object(m.os, "stat", side_effect=stat_path), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(len(attempts), 3)
            self.assertEqual(scan.problems, [])
            self.assertEqual(scan.map_retried.get(("10001", "12345")), 3)
            for directory in directories:
                st = os.stat(directory)
                self.assertIn(str(directory), scan.trees)
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_a_verified_fd_handed_to_an_already_scanned_process_stays_held(self) -> None:
        for handoff, exits in ((False, False), (True, False), (True, True)):
            for thread_fd in (False, True):
                for workers in (1, 4):
                    with self.subTest(handoff=handoff, exits=exits, thread_fd=thread_fd, workers=workers):
                        f = ParallelProcScan()
                        f.setUp()
                        try:
                            m = f.m
                            receiver, sender = f.proc / "10001", f.proc / "20002"
                            owner = sender / "task" / "20003" if thread_fd else sender
                            if thread_fd:
                                (owner / "fd").mkdir(parents=True)
                                (owner / "fdinfo").mkdir()
                                _ = (owner / "stat").write_text("20003 (worker) S 1 1 1\n", encoding="utf-8")
                                (owner / "cwd").symlink_to("/")
                                (owner / "root").symlink_to("/")
                            _ = (receiver / "maps").write_text("", encoding="utf-8")
                            (receiver / "map_files" / "1000-2000").unlink()
                            (sender / "map_files").mkdir()
                            distraction = f.root / "unrelated-mapping"
                            _ = distraction.write_text("unrelated", encoding="utf-8")
                            maplink = sender / "map_files" / "1000-2000"
                            maplink.symlink_to(distraction)
                            _ = (sender / "maps").write_text(mapped_line("00001000-00002000", distraction), encoding="utf-8")
                            (f.proc / "self").mkdir()
                            _ = shutil.copyfile("/proc/self/mountinfo", f.proc / "self" / "mountinfo")
                            sfd, rfd = owner / "fd" / "7", receiver / "fd" / "8"
                            sfd.symlink_to(f.mapped)
                            mount = m.mount_id(str(f.mapped))
                            _ = (owner / "fdinfo" / "7").write_text(f"mnt_id:\t{mount}\n", encoding="utf-8")
                            _ = (receiver / "fdinfo" / "8").write_text(f"mnt_id:\t{mount}\n", encoding="utf-8")
                            real_read, real_stat, real_listdir = m.read_whole, os.stat, os.listdir
                            receiver_read = threading.Event()
                            fd_stats: list[str] = []
                            raced: list[bool] = []

                            def read(*args: Any, **kwargs: Any) -> Any:
                                result = real_read(*args, **kwargs)
                                if args[3] == "10001":
                                    receiver_read.set()
                                return result

                            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                                if str(path) == str(sfd):
                                    fd_stats.append("sender")
                                elif str(path) == str(rfd):
                                    fd_stats.append("receiver")
                                if str(path) == str(maplink) and not raced:
                                    self.assertTrue(receiver_read.wait(5), "receiver was not read before the handoff")
                                    self.assertEqual(fd_stats, ["sender", "sender"])
                                    raced.append(True)
                                    if handoff:
                                        rfd.symlink_to(f.mapped)  # SCM_RIGHTS completes before the sender closes
                                        sfd.unlink()
                                        if exits:
                                            for at in (sender, sender / "task" / "20002", owner):
                                                _ = (at / "stat").write_text("20002 (fixture) Z 1 1 1\n", encoding="utf-8")
                                    raise FileNotFoundError(errno.ENOENT, "unrelated mapping changed", str(path))
                                return real_stat(path, *args, **kwargs)

                            def listdir(path: Any = ".") -> Any:
                                entries = real_listdir(path)
                                return sorted(entries) if str(path) == str(f.proc) else entries

                            scan = m.Scan()
                            with mock.patch.object(m, "read_whole", side_effect=read), \
                                    mock.patch.object(m.os, "stat", side_effect=stat_path), \
                                    mock.patch.object(m.os, "listdir", side_effect=listdir), \
                                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(f.root)}):
                                m.scan_host(scan, workers=workers)
                            scan.finish()
                            self.assertEqual(raced, [True])
                            self.assertEqual(scan.problems, [])
                            self.assertEqual((rfd if handoff else sfd).resolve(), f.mapped)
                            st = os.stat(f.mapped)
                            self.assertIn((st.st_dev, st.st_ino), scan.inodes)
                            self.assertIsNotNone(scan.user_of(str(f.candidate)))
                            self.assertTrue(walk_held(m, f.candidate, scan))
                        finally:
                            _ = f.doCleanups()

    def test_mapped_inodes_from_each_snapshot_survive_handoff_and_exit(self) -> None:
        for case in ("control", "initial", "comparison", "unnamed"):
            for workers in (1, 4):
                with self.subTest(case=case, workers=workers):
                    f = ParallelProcScan()
                    f.setUp()
                    try:
                        m = f.m
                        receiver, sender = f.proc / "10001", f.proc / "20002"
                        _ = (receiver / "maps").write_text("", encoding="utf-8")
                        (receiver / "map_files" / "1000-2000").unlink()
                        (sender / "map_files").mkdir()
                        unrelated = f.root / "unrelated-mapping"
                        _ = unrelated.write_text("other", encoding="utf-8")
                        sender_link = sender / "map_files" / "1000-2000"
                        sender_link.symlink_to(unrelated if case == "comparison" else f.mapped)
                        first = mapped_line("00001000-00002000", unrelated if case == "comparison" else f.mapped, unrelated)
                        if case == "unnamed":
                            first = " ".join(first.split()[:5]) + "\n"
                        second = mapped_line("00003000-00004000", f.mapped, unrelated)
                        _ = (sender / "maps").write_text(first, encoding="utf-8")
                        (f.proc / "self").mkdir()
                        _ = shutil.copyfile("/proc/self/mountinfo", f.proc / "self" / "mountinfo")
                        receiver_read = threading.Event()
                        real_read, real_open, real_stat, real_listdir = m.read_whole, open, os.stat, os.listdir
                        maps_reads: list[int] = []
                        transferred: list[bool] = []

                        def read(*args: Any, **kwargs: Any) -> Any:
                            result = real_read(*args, **kwargs)
                            if args[3] == "10001":
                                receiver_read.set()
                            return result

                        def transfer() -> None:
                            self.assertTrue(receiver_read.wait(5), "receiver was not read before the transfer")
                            transferred.append(True)
                            (receiver / "map_files" / "3000-4000").symlink_to(f.mapped)
                            _ = (receiver / "maps").write_text(second, encoding="utf-8")
                            for at in (sender, sender / "task" / "20002"):
                                _ = (at / "stat").write_text("20002 (fixture) Z 1 1 1\n", encoding="utf-8")

                        def read_file(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
                            if str(path) == str(sender / "maps") and mode == "rb":
                                maps_reads.append(1)
                                if case == "comparison" and len(maps_reads) == 2:
                                    transfer()
                                    return io.BytesIO((first + second).encode())
                                if case == "unnamed":
                                    if len(maps_reads) == 1:
                                        transfer()
                                        return io.BytesIO(first.encode())
                                    raise FileNotFoundError(errno.ENOENT, "process exited", str(path))
                            return real_open(path, mode, *args, **kwargs)

                        def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                            if str(path) == str(sender_link) and case == "initial" and not transferred:
                                transfer()
                                sender_link.unlink()
                                raise FileNotFoundError(errno.ENOENT, "mapping changed", str(path))
                            return real_stat(path, *args, **kwargs)

                        def listdir(path: Any = ".") -> Any:
                            entries = real_listdir(path)
                            return sorted(entries) if str(path) == str(f.proc) else entries

                        scan = m.Scan()
                        with mock.patch.object(m, "read_whole", side_effect=read), \
                                mock.patch.object(m, "open", side_effect=read_file, create=True), \
                                mock.patch.object(m.os, "stat", side_effect=stat_path), \
                                mock.patch.object(m.os, "listdir", side_effect=listdir), \
                                mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                                mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(f.root)}):
                            m.scan_host(scan, workers=workers)
                        scan.finish()
                        self.assertEqual(bool(transferred), case != "control")
                        if transferred:
                            self.assertEqual((receiver / "map_files" / "3000-4000").resolve(), f.mapped)
                        self.assertEqual(scan.problems, [])
                        st = os.stat(f.mapped)
                        self.assertIn((st.st_dev, st.st_ino), scan.inodes)
                        self.assertTrue(walk_held(m, f.candidate, scan))
                    finally:
                        _ = f.doCleanups()

    def test_malformed_maps_rows_fail_closed_and_anonymous_rows_hold_no_inode(self) -> None:
        m = self.m
        maps = self.proc / "10001" / "maps"
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        cases = (("short", "bad row\n", True), ("blank", "\n", True),
                 ("device", "1000-2000 r--p 0 zz:01 4 /file\n", True),
                 ("inode", "1000-2000 r--p 0 00:01 -1 /file\n", True),
                 ("anonymous", "1000-2000 rw-p 0 00:00 0 [heap]\n", False))
        for name, row, invalid in cases:
            for workers in (1, 4):
                with self.subTest(name=name, workers=workers):
                    _ = maps.write_text(row, encoding="utf-8")
                    scan = m.Scan()
                    with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                            mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                        m.scan_host(scan, workers=workers)
                    scan.finish()
                    self.assertEqual(bool(scan.problems), invalid, scan.problems)
                    self.assertNotIn((0, 0), scan.inodes)

    def test_a_map_retry_proceeds_after_a_different_process_fails(self) -> None:
        m = self.m
        sender = self.proc / "20002"
        task = sender / "task" / "20002"
        (sender / "map_files").mkdir()
        link = sender / "map_files" / "1000-2000"
        link.symlink_to(self.mapped)
        _ = (sender / "maps").write_text(mapped_line("00001000-00002000", self.mapped), encoding="utf-8")
        for at in (sender, task):
            _ = (at / "stat").write_text("20002 (fixture) S " + "0 " * 18 + "67890\n", encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_read, real_stat, real_listdir = m.read_whole, os.stat, os.listdir
        for workers in (1, 4):
            attempts: list[int] = []
            raced: list[bool] = []

            def read(*args: Any, **kwargs: Any) -> Any:
                if args[3] == "10001":
                    raise OSError(errno.EIO, "first process unavailable")
                if args[3] == "20002":
                    attempts.append(1)
                return real_read(*args, **kwargs)

            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(link) and not raced:
                    raced.append(True)
                    raise FileNotFoundError(errno.ENOENT, "mapping changed", str(path))
                return real_stat(path, *args, **kwargs)

            def listdir(path: Any = ".") -> Any:
                entries = real_listdir(path)
                return sorted(entries) if str(path) == str(self.proc) else entries

            scan = m.Scan()
            with mock.patch.object(m, "read_whole", side_effect=read), \
                    mock.patch.object(m.os, "stat", side_effect=stat_path), \
                    mock.patch.object(m.os, "listdir", side_effect=listdir), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(len(attempts), 2)
            self.assertEqual(raced, [True])
            self.assertTrue(any("first process unavailable" in p for p in scan.problems), scan.problems)
            self.assertEqual(scan.map_retried.get(("20002", "67890")), 2)
            st = os.stat(self.mapped)
            self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_a_map_retry_rereads_process_and_thread_fd_tables(self) -> None:
        m = self.m
        process = self.proc / "10001"
        thread = process / "task" / "10002"
        (thread / "fd").mkdir(parents=True)
        (thread / "fdinfo").mkdir()
        (thread / "cwd").symlink_to("/")
        (thread / "root").symlink_to("/")
        _ = (thread / "stat").write_text("10002 (fixture) S 1 1 1\n", encoding="utf-8")
        before = [self.root / "old-process-fd", self.root / "old-thread-fd"]
        after = [self.candidate / "process-fd", self.candidate / "thread-fd"]
        mapped = self.root / "unrelated-mapping"
        for path in (*before, *after, mapped):
            _ = path.write_text("file", encoding="utf-8")
        links = [process / "fd" / "3", thread / "fd" / "4"]
        infos = [process / "fdinfo" / "3", thread / "fdinfo" / "4"]
        link, maps = process / "map_files" / "1000-2000", process / "maps"
        link.unlink()
        link.symlink_to(mapped)
        _ = maps.write_text(mapped_line("00001000-00002000", mapped), encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        mount, real_stat = m.mount_id(str(mapped)), os.stat
        for workers in (1, 4):
            for fd, info, target in zip(links, infos, before, strict=True):
                fd.unlink(missing_ok=True)
                fd.symlink_to(target)
                _ = info.write_text(f"mnt_id:\t{mount}\n", encoding="utf-8")
            moved: list[bool] = []

            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(link) and not moved:
                    moved.append(True)
                    for fd, target in zip(links, after, strict=True):
                        fd.unlink()
                        fd.symlink_to(target)
                    raise FileNotFoundError(errno.ENOENT, "mapping vanished", str(path))
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(moved, [True])
            self.assertEqual(scan.problems, [])
            for path in before:
                st = os.stat(path)
                self.assertIn(str(path), scan.held)
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)
            for path in after:
                st = os.stat(path)
                self.assertIn(str(path), scan.held)
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_executable_only_churn_keeps_its_existing_settling_behavior(self) -> None:
        m = self.m
        process = self.proc / "10001"
        exe = process / "exe"
        images = [self.root / "first-executable", self.root / "second-executable"]
        for image in images:
            _ = image.write_text("image", encoding="utf-8")
        _ = (process / "maps").write_text("", encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_readlink = os.readlink
        for workers in (1, 4):
            exe.unlink()
            exe.symlink_to(images[0])
            swaps: list[bool] = []

            def readlink(path: Any, *args: Any, **kwargs: Any) -> str:
                name = real_readlink(path, *args, **kwargs)
                if str(path) == str(exe) and len(swaps) < 4:
                    swaps.append(True)
                    exe.unlink()
                    exe.symlink_to(images[len(swaps) % 2])
                return name

            scan = m.Scan()
            with mock.patch.object(m.os, "readlink", side_effect=readlink), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(len(swaps), 4)
            self.assertEqual(scan.problems, [])
            self.assertTrue(scan.changing)
            self.assertEqual(scan.map_retried, {})
            for image in images:
                st = os.stat(image)
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_missing_retry_identity_does_not_fail_an_unchanged_process(self) -> None:
        m = self.m
        with mock.patch.object(m, "start_time", side_effect=OSError(errno.EIO, "stat unavailable")):
            scan = self.read_snapshot(1)
        self.assertEqual(scan.problems, [])
        self.assertIsNotNone(scan.user_of(str(self.candidate)))

    def exhausted_maps_case(self, workers: int, failure: str = "", *, isolate_maps: bool = False) -> tuple[Any, int, tuple[int, int]]:
        m = self.m
        process, task = self.proc / "10001", self.proc / "10001" / "task" / "10001"
        maps, link = process / "maps", process / "map_files" / "1000-2000"
        base, other, alias = self.root / "map-base", self.root / "map-other", self.root / "map-alias"
        for file in (base, other, alias):
            _ = file.write_text("outside", encoding="utf-8")
        link.unlink(missing_ok=True)
        link.symlink_to(base)
        _ = (process / "comm").write_text("fixture-browser\n", encoding="utf-8")
        for at in (process, task):
            _ = (at / "stat").write_text("10001 (fixture-browser) S " + "0 " * 18 + "12345\n", encoding="utf-8")
        fd = process / "fd" / "7"
        if failure == "thread":
            worker = process / "task" / "10002"
            (worker / "fd").mkdir(parents=True, exist_ok=True)
            (worker / "fdinfo").mkdir(exist_ok=True)
            for name in ("cwd", "root"):
                (worker / name).unlink(missing_ok=True)
                (worker / name).symlink_to("/")
            _ = (worker / "stat").write_text("10002 (worker) S 1 1 1\n", encoding="utf-8")
            fd = worker / "fd" / "7"
            info = worker / "fdinfo" / "7"
        else:
            info = process / "fdinfo" / "7"
        if failure in ("fd", "thread"):
            fd.unlink(missing_ok=True)
            fd.symlink_to(self.mapped)
            _ = info.write_text(f"mnt_id:\t{m.mount_id(str(self.mapped))}\n", encoding="utf-8")
        later = self.root / "later-process-only"
        later.mkdir(exist_ok=True)
        later_file = later / "open"
        _ = later_file.write_text("later", encoding="utf-8")
        later_fd = self.proc / "20002" / "fd" / "9"
        later_fd.unlink(missing_ok=True)
        later_fd.symlink_to(later_file)
        _ = (self.proc / "20002" / "fdinfo" / "9").write_text(
            f"mnt_id:\t{m.mount_id(str(later_file))}\n", encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        first = mapped_line("00001000-00002000", base)
        changed = mapped_line("00003000-00004000", other)
        second_only = mapped_line("00005000-00006000", self.mapped, alias)
        target = os.stat(self.mapped)
        outside_major, outside_minor = os.major(target.st_dev) + 1, os.minor(target.st_dev)
        outside = (os.makedev(outside_major, outside_minor), target.st_ino)
        outside_row = (f"00007000-00008000 r--p 0 {outside_major:02x}:{outside_minor:02x} "
                       f"{target.st_ino} [mapped-file]\n")
        real_open, real_read, real_stat, real_spaces, real_listdir = open, m.read_whole, os.stat, m.MountSpaces, os.listdir
        attempts, reads = [0], [0]
        later_reads: list[bool] = []

        def read(*args: Any, **kwargs: Any) -> Any:
            if args[3] == "10001":
                attempts[0] += 1
                reads[0] = 0
            elif args[3] == "20002":
                if workers == 1:
                    self.assertEqual(attempts[0], 3, "the later process was read before map exhaustion")
                later_reads.append(True)
            return real_read(*args, **kwargs)

        def read_file(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if str(path) == str(maps) and mode == "rb":
                reads[0] += 1
                if failure == "maps" and attempts[0] == 3:
                    raise OSError(errno.EIO, "third maps read unavailable", str(path))
                if reads[0] == 1:
                    return io.BytesIO(first.encode())
                return io.BytesIO((first + second_only + outside_row if attempts[0] == 2 else changed).encode())
            return real_open(path, mode, *args, **kwargs)

        def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
            if failure in ("fd", "thread") and str(path) == str(fd) and attempts[0] == 3:
                raise OSError(errno.EIO, f"third {failure} read unavailable", str(path))
            return real_stat(path, *args, **kwargs)

        def listdir(path: Any = ".") -> Any:
            entries = real_listdir(path)
            return sorted(entries) if str(path) == str(self.proc) else entries

        def spaces(cleanup_root: str = "") -> Any:
            found = real_spaces(cleanup_root)
            if isolate_maps:
                found.cleaned.clear()
            return found

        scan = m.Scan()
        with mock.patch.object(m, "read_whole", side_effect=read), \
                mock.patch.object(m, "open", side_effect=read_file, create=True), \
                mock.patch.object(m.os, "stat", side_effect=stat_path), \
                mock.patch.object(m.os, "listdir", side_effect=listdir), \
                mock.patch.object(m, "MountSpaces", side_effect=spaces), \
                mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
            m.scan_host(scan, workers=workers)
        self.assertEqual(later_reads, [True])
        scan.finish()
        return scan, attempts[0], outside

    def terminal_maps_case(self, workers: int, case: str) -> tuple[Any, bool, bool, bool, int, int, int]:
        f = ParallelProcScan()
        f.setUp()
        try:
            m = f.m
            process = f.proc / "10001"
            directory, maps = process / "map_files", process / "maps"
            first, second, replacement = (directory / name for name in ("1000-2000", "3000-4000", "5000-6000"))
            outside = f.root / "outside"
            _ = outside.write_text("outside candidate", encoding="utf-8")
            first.unlink()
            first.symlink_to(outside)
            initial = mapped_line("00001000-00002000", outside)
            protected = mapped_line("00003000-00004000", f.mapped)
            final = mapped_line("00005000-00006000", f.mapped)
            if case == "denied-duplicate":
                first.unlink()
                first.symlink_to(f.mapped)
                second.symlink_to(outside)
                replacement.symlink_to(f.mapped)
                rows = (mapped_line("00001000-00002000", f.mapped) +
                        mapped_line("00003000-00004000", outside) + final)
            elif case.startswith("denied"):
                second.symlink_to(f.mapped)
                rows = initial + protected
                if case == "denied-adders":
                    extra = f.root / "extra"
                    _ = extra.write_text("another mapping", encoding="utf-8")
                    replacement.symlink_to(extra)
                    rows += mapped_line("00005000-00006000", extra)
            else:
                rows = initial
            _ = maps.write_text(rows, encoding="utf-8")
            (f.proc / "self").mkdir()
            _ = shutil.copyfile("/proc/self/mountinfo", f.proc / "self" / "mountinfo")
            real_stat, real_open = os.stat, open
            races: list[bool] = []
            denied: list[bool] = []
            listings: list[bool] = []

            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                if case == "denied-duplicate" and str(path) == str(second):
                    races.append(True)
                    raise FileNotFoundError(errno.ENOENT, "mapping changed", str(path))
                if case == "denied-duplicate" and str(path) == str(replacement):
                    denied.append(True)
                    raise PermissionError(errno.EPERM, "still-listed mapping cannot be inspected", str(path))
                if case == "denied-duplicate":
                    return real_stat(path, *args, **kwargs)
                if str(path) == str(first) and case != "denied-control":
                    races.append(True)
                    if case == "replacement" and len(races) == 3:
                        replacement.symlink_to(f.mapped)
                        first.unlink()
                        _ = maps.write_text(final, encoding="utf-8")
                    raise FileNotFoundError(errno.ENOENT, "mapping changed", str(path))
                if str(path) == str(second) and case.startswith("denied") and case not in ("denied-adder", "denied-adders"):
                    denied.append(True)
                    raise PermissionError(errno.EPERM, "still-listed mapping cannot be inspected", str(path))
                return real_stat(path, *args, **kwargs)

            def read_file(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(maps) and mode == "rb":
                    listings.append(True)
                return real_open(path, mode, *args, **kwargs)

            real_add = m.Scan.add

            def add_path(scan: Any, path: str, *args: Any, **kwargs: Any) -> None:
                if ((case == "denied-adder" and kwargs.get("link") == str(second)) or
                        (case == "denied-adders" and kwargs.get("link") in (str(second), str(replacement)))):
                    denied.append(True)
                    raise OSError(errno.EIO, "still-listed mapping cannot be inspected", kwargs["link"])
                real_add(scan, path, *args, **kwargs)

            scan, step = m.Scan(), m.Step("session-tmp", False)
            with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                    mock.patch.object(m, "open", side_effect=read_file, create=True), \
                    mock.patch.object(m.Scan, "add", new=add_path), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.object(m, "box_uid", return_value=1000), \
                    mock.patch.object(m, "MIN_PROCESSES", 0), mock.patch.object(m, "MIN_FDS", 0), \
                    mock.patch.object(m, "scan_processes", return_value=scan), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(f.root)}), \
                    contextlib.redirect_stdout(io.StringIO()):
                m.scan_host(scan, workers=workers)
                scan.finish()
                accepted = m.live_read(step, quiet=True) is not None
            st = os.stat(f.mapped)
            held = (st.st_dev, st.st_ino) in scan.inodes
            walked = bool(walk_held(m, f.candidate, scan))
            if case == "replacement":
                self.assertTrue(replacement.is_symlink())
            return scan, accepted, held, walked, len(races), len(denied), len(listings)
        finally:
            _ = f.doCleanups()

    def test_map_exhaustion_holds_a_replacement_seen_in_the_final_listing(self) -> None:
        for workers in (1, 4):
            with self.subTest(workers=workers):
                scan, accepted, held, walked, races, _, listings = self.terminal_maps_case(workers, "replacement")
                self.assertTrue(held, "the last maps snapshot's inode was lost")
                self.assertTrue(walked, "the last maps snapshot must keep the candidate")
                self.assertEqual((races, listings), (3, 6))
                self.assertEqual(scan.problems, [])
                self.assertTrue(accepted)
                self.assertTrue(scan.map_unsettled)

    def test_a_raced_map_does_not_hide_a_later_permission_error(self) -> None:
        for case in ("denied-control", "denied-behind-race", "denied-duplicate", "denied-adder", "denied-adders"):
            for workers in (1, 4):
                with self.subTest(case=case, workers=workers):
                    scan, accepted, _, _, races, denied, listings = self.terminal_maps_case(workers, case)
                    self.assertFalse(accepted, "a later unreadable mapping must fail closed")
                    self.assertTrue(any("still-listed mapping cannot be inspected" in p for p in scan.problems), scan.problems)
                    self.assertEqual(races, 0 if case == "denied-control" else 1)
                    self.assertEqual((denied, listings), (2 if case == "denied-adders" else 1, 2))
                    if case == "denied-adders":
                        self.assertTrue(any("3000-4000" in p for p in scan.problems), scan.problems)
                        self.assertTrue(any("5000-6000" in p for p in scan.problems), scan.problems)

    def test_three_changed_maps_reads_keep_the_second_snapshot_and_continue(self) -> None:
        for workers in (1, 4):
            with self.subTest(workers=workers):
                scan, attempts, outside = self.exhausted_maps_case(workers)
                self.assertEqual(attempts, 3)
                self.assertEqual(scan.problems, [])
                self.assertEqual(scan.map_problems, [])
                self.assertEqual(scan.map_unsettled, {("10001", "12345")})
                self.assertTrue(any("10001" in line and "fixture-browser" in line and "3 attempts" in line
                                    and "objects" in line for line in scan.unsettled), scan.unsettled)
                self.assertNotIn(str(self.mapped), scan.held)
                st = os.stat(self.mapped)
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)
                self.assertIn(outside, scan.inodes)
                self.assertTrue(walk_held(self.m, self.candidate, scan))
                self.assertEqual(scan.processes, 4)
                self.assertIsNotNone(scan.user_of(str(self.root / "later-process-only")))
                step = self.m.Step("session-tmp", False)
                with mock.patch.object(self.m, "ROOT", True), mock.patch.object(self.m, "box_uid", return_value=1000), \
                        mock.patch.object(self.m, "MIN_PROCESSES", 0), mock.patch.object(self.m, "MIN_FDS", 0), \
                        mock.patch.object(self.m, "scan_processes", return_value=scan):
                    self.assertIs(self.m.live_read(step, quiet=True), scan)
                self.assertTrue(step.ok)

    def test_map_exhaustion_reads_environment_and_fails_closed_on_other_errors(self) -> None:
        for failure, extra_root_device in (("stable", False), ("", False), ("environ", False),
                                           ("cmdline", False), ("walk", False), ("walk", True)):
            for workers in (1, 4):
                with self.subTest(failure=failure, workers=workers, extra_root_device=extra_root_device):
                    f = ParallelProcScan()
                    f.setUp()
                    try:
                        m = f.m
                        process = f.proc / "10001"
                        link, maps = process / "map_files" / "1000-2000", process / "maps"
                        unrelated = f.root / "outside-map"
                        _ = unrelated.write_text("outside", encoding="utf-8")
                        link.unlink()
                        link.symlink_to(unrelated)
                        _ = maps.write_text(mapped_line("00001000-00002000", unrelated), encoding="utf-8")
                        _ = (process / "environ").write_bytes(b"TMPDIR=" + os.fsencode(f.candidate) + b"\0")
                        (f.proc / "self").mkdir()
                        _ = shutil.copyfile("/proc/self/mountinfo", f.proc / "self" / "mountinfo")
                        real_read, real_open, real_os_open, real_stat = m.read_whole, open, os.open, os.stat
                        real_spaces = m.MountSpaces
                        root_device = os.stat("/").st_dev
                        attempts, looks, faulted = [0], [], []
                        mount_before_walk: list[bool] = []

                        def spaces(cleanup_root: str = "") -> Any:
                            found = real_spaces(cleanup_root)
                            # A cleaned root can share the cwd's device, requiring a mount lookup.
                            if extra_root_device:
                                found.cleaned.add(f"{os.major(root_device)}:{os.minor(root_device)}")
                            return found

                        def read(*args: Any, **kwargs: Any) -> Any:
                            if args[3] == "10001":
                                attempts[0] += 1
                            return real_read(*args, **kwargs)

                        def read_file(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
                            if (failure in ("environ", "cmdline") and str(path) == str(process / failure)
                                    and mode == "rb" and attempts[0] == 3):
                                faulted.append(True)
                                raise OSError(errno.EIO, f"third {failure} read unavailable", str(path))
                            return real_open(path, mode, *args, **kwargs)

                        def open_path(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
                            if failure == "walk" and str(path) == str(process / "cwd") and attempts[0] == 3:
                                if flags == os.O_PATH:
                                    mount_before_walk.append(not faulted)
                                walk_flags = os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC
                                if flags & walk_flags == walk_flags:
                                    faulted.append(True)
                                    raise OSError(errno.EIO, "third path walk unavailable", str(path))
                            return real_os_open(path, flags, *args, **kwargs)

                        def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                            if str(path) == str(link):
                                looks.append(True)
                                if failure != "stable":
                                    raise FileNotFoundError(errno.ENOENT, "mapping changed", str(path))
                            return real_stat(path, *args, **kwargs)

                        scan = m.Scan()
                        with mock.patch.object(m, "read_whole", side_effect=read), \
                                mock.patch.object(m, "MountSpaces", side_effect=spaces), \
                                mock.patch.object(m, "open", side_effect=read_file, create=True), \
                                mock.patch.object(m.os, "open", side_effect=open_path), \
                                mock.patch.object(m.os, "stat", side_effect=stat_path), \
                                mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                                mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(f.root)}):
                            m.scan_host(scan, workers=workers)
                        scan.finish()
                        self.assertIsNotNone(scan.user_of(str(f.candidate)))
                        if failure == "stable":
                            self.assertEqual(attempts[0], 1)
                            self.assertEqual(scan.problems, [])
                            self.assertEqual(scan.unsettled, [])
                        elif not failure:
                            self.assertEqual(attempts[0], 3)
                            self.assertEqual(len(looks), 3)
                            self.assertEqual(scan.problems, [])
                            self.assertTrue(any("3 attempts" in line for line in scan.unsettled), scan.unsettled)
                        else:
                            self.assertEqual(attempts[0], 3)
                            self.assertEqual(faulted, [True])
                            self.assertEqual(len(looks), 3 if failure == "walk" else 2)
                            expected = "third path walk unavailable" if failure == "walk" else f"third {failure} read unavailable"
                            self.assertTrue(any(expected in problem for problem in scan.problems), scan.problems)
                            if failure == "walk":
                                self.assertTrue(any("cannot read where" in problem and expected in problem
                                                    for problem in scan.problems), scan.problems)
                                if extra_root_device:
                                    self.assertIn(True, mount_before_walk, "the mount lookup must precede the walk")
                            self.assertEqual(scan.unsettled, [])
                            self.assertEqual(scan.map_unsettled, set())
                    finally:
                        _ = f.doCleanups()

    def test_unsettled_map_object_count_deduplicates_device_inode_pairs(self) -> None:
        for workers in (1, 4):
            with self.subTest(workers=workers):
                scan, attempts, outside = self.exhausted_maps_case(workers, isolate_maps=True)
                self.assertEqual(attempts, 3)
                self.assertEqual(scan.problems, [])
                target = os.stat(self.mapped)
                self.assertEqual(outside[1], target.st_ino)
                self.assertNotEqual(outside[0], target.st_dev)
                self.assertIn((target.st_dev, target.st_ino), scan.inodes)
                self.assertIn(outside, scan.inodes)
                self.assertTrue(any("10001 (fixture-browser): 3 attempts; 4 objects" in line
                                    for line in scan.unsettled), scan.unsettled)

    def test_unreadable_third_maps_read_remains_incomplete(self) -> None:
        for workers in (1, 4):
            with self.subTest(workers=workers):
                scan, attempts, _ = self.exhausted_maps_case(workers, failure="maps")
                self.assertEqual(attempts, 3)
                self.assertTrue(any("third maps read unavailable" in p for p in scan.problems), scan.problems)
                self.assertEqual(scan.unsettled, [])
                step = self.m.Step("session-tmp", False)
                with mock.patch.object(self.m, "ROOT", True), mock.patch.object(self.m, "box_uid", return_value=1000), \
                        mock.patch.object(self.m, "MIN_PROCESSES", 0), mock.patch.object(self.m, "MIN_FDS", 0), \
                        mock.patch.object(self.m, "scan_processes", return_value=scan):
                    self.assertIsNone(self.m.live_read(step, quiet=True))
                self.assertFalse(step.ok)

    def test_unreadable_third_fd_or_thread_read_remains_incomplete(self) -> None:
        for failure in ("fd", "thread"):
            for workers in (1, 4):
                with self.subTest(failure=failure, workers=workers):
                    scan, attempts, _ = self.exhausted_maps_case(workers, failure=failure)
                    self.assertEqual(attempts, 3)
                    self.assertTrue(any(f"third {failure} read unavailable" in p for p in scan.problems),
                                    scan.problems)
                    self.assertEqual(scan.unsettled, [])
                    self.assertEqual(scan.map_unsettled, set())

    def test_three_map_races_report_unsettled_in_journal_and_log(self) -> None:
        m = self.m
        for workers in (1, 4):
            scan, attempts, _, _, relists = self.transactional_map_case(workers, 3)
            self.assertEqual(attempts, 3)
            self.assertEqual(relists, [])
            self.assertEqual(scan.problems, [])
            self.assertTrue(any("10001" in line and "fixture-browser" in line and "3 attempts" in line
                                for line in scan.unsettled), scan.unsettled)
            step, out = m.Step("session-tmp", False), io.StringIO()
            log = self.root / f"map-unsettled-{workers}.jsonl"
            with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "box_uid", return_value=1000), \
                    mock.patch.object(m, "MIN_PROCESSES", 0), mock.patch.object(m, "MIN_FDS", 0), \
                    mock.patch.object(m, "scan_processes", return_value=scan), contextlib.redirect_stdout(out):
                m.report_read(scan)
                self.assertIs(m.live_read(step, quiet=True), scan)
                m.record_line([step], True, time.time(), {}, {}, None, str(log))
            record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
            for text in (out.getvalue(), " ".join(scan.unsettled)):
                self.assertIn("10001", text)
                self.assertIn("fixture-browser", text)
                self.assertIn("3 attempts", text)
            self.assertEqual(record["map_retry_exhaustions"], 1)

    def test_third_map_race_reports_unsettled_before_any_retry_lookup(self) -> None:
        for fault in ("none", "view", "live", "identity", "comm"):
            for workers in (1, 4):
                with self.subTest(fault=fault, workers=workers):
                    f = ParallelProcScan()
                    f.setUp()
                    try:
                        m = f.m
                        process = f.proc / "10001"
                        _ = (process / "comm").write_text("fixture\n", encoding="utf-8")
                        link = process / "map_files" / "1000-2000"
                        unrelated = f.root / "unrelated-mapping"
                        _ = unrelated.write_text("unrelated", encoding="utf-8")
                        link.unlink()
                        link.symlink_to(unrelated)
                        _ = (process / "maps").write_text(mapped_line("00001000-00002000", unrelated), encoding="utf-8")
                        narrow = f.root / "narrow"
                        narrow.mkdir()
                        (process / "ns").mkdir()
                        (process / "ns" / "mnt").symlink_to("mnt:[7]")
                        _ = (process / "mountinfo").write_text("10 9 259:3 / / rw - ext4 /dev/other rw\n", encoding="utf-8")
                        (f.proc / "self").mkdir()
                        _ = (f.proc / "self" / "mountinfo").write_text(
                            "1 0 8:1 / / rw - ext4 /dev/root rw\n"
                            f"2 1 259:3 / {narrow} rw - ext4 /dev/other rw\n", encoding="utf-8")
                        fd = process / "fd" / "7"
                        _ = (process / "fdinfo" / "7").write_text("mnt_id:\t7\n", encoding="utf-8")
                        real_stat, real_key, real_live, real_start = os.stat, m.MountSpaces.key, m.live_dir, m.start_time
                        real_name, real_read = m.process_name, m.read_whole
                        races: list[bool] = []
                        lookups: list[str] = []
                        name_checked: list[bool] = []
                        process_scans: list[Any] = []

                        def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                            if str(path) == str(link):
                                races.append(True)
                                if len(races) == 3:
                                    fd.symlink_to(f.mapped)
                                raise FileNotFoundError(errno.ENOENT, "unrelated mapping changed", str(path))
                            return real_stat(path, *args, **kwargs)

                        def key(spaces: Any, path: str) -> Any:
                            if path == str(process) and len(races) == 3 and fault == "view" and not lookups:
                                lookups.append("view")
                                raise OSError(errno.EIO, "retry view unavailable", path)
                            return real_key(spaces, path)

                        def live(path: str) -> Any:
                            if path == str(process) and len(races) == 3 and fault == "live" and not lookups:
                                lookups.append("live")
                                raise OSError(errno.EIO, "live thread unavailable", path)
                            return real_live(path)

                        def start(path: str) -> str:
                            if path == str(process) and len(races) == 3 and fault == "identity" and not lookups:
                                lookups.append("identity")
                                raise OSError(errno.EIO, "identity unavailable", path)
                            return real_start(path)

                        def read(*args: Any, **kwargs: Any) -> Any:
                            if args[3] == "10001" and not process_scans:
                                process_scans.append(args[0])
                            return real_read(*args, **kwargs)

                        def name(path: str, *, strict: bool = False) -> str:
                            if path == str(process) and len(races) == 3 and fault == "comm":
                                name_checked.append(True)
                                for problems in (process_scans[0].problems, process_scans[0].map_problems):
                                    self.assertTrue(any("10001" in p and "3 attempts" in p for p in problems), problems)
                            return str(real_name(path, strict=strict))

                        scan, step = m.Scan(), m.Step("session-tmp", False)
                        with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                                mock.patch.object(m.MountSpaces, "key", new=key), \
                                mock.patch.object(m, "live_dir", side_effect=live), \
                                mock.patch.object(m, "start_time", side_effect=start), \
                                mock.patch.object(m, "process_name", side_effect=name), \
                                mock.patch.object(m, "read_whole", side_effect=read), \
                                mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                                mock.patch.object(m, "box_uid", return_value=1000), \
                                mock.patch.object(m, "MIN_PROCESSES", 0), mock.patch.object(m, "MIN_FDS", 0), \
                                mock.patch.object(m, "scan_processes", return_value=scan), \
                                mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(f.root)}):
                            m.scan_host(scan, workers=workers)
                            scan.finish()
                            accepted = m.live_read(step, quiet=True) is not None
                        self.assertEqual(len(races), 3)
                        self.assertEqual(len(process_scans), 1)
                        self.assertEqual(fd.resolve(), f.mapped)
                        self.assertTrue(accepted, (scan.problems, scan.scoped))
                        self.assertEqual(scan.problems, [])
                        self.assertEqual(scan.map_problems, [])
                        self.assertTrue(any("10001" in line and "fixture" in line and "3 attempts" in line
                                            for line in scan.unsettled), scan.unsettled)
                        self.assertEqual(lookups, [], "a retry lookup occurred after the third race")
                        self.assertEqual(bool(name_checked), fault == "comm")
                    finally:
                        _ = f.doCleanups()

    def test_map_exhaustion_ignores_comm_lookup_or_formatting_errors(self) -> None:
        m = self.m

        class BadComm:
            def __str__(self) -> str:
                raise ValueError("comm formatting unavailable")

        for case in ("lookup", "format"):
            for workers in (1, 4):
                with self.subTest(case=case, workers=workers):
                    patcher = (mock.patch.object(m, "process_name", side_effect=OSError(errno.EIO, "comm unavailable"))
                               if case == "lookup" else mock.patch.object(m, "process_name", return_value=BadComm()))
                    with patcher:
                        scan, attempts, old, _, _ = self.transactional_map_case(workers, 3)
                    self.assertEqual(attempts, 3)
                    self.assertEqual(scan.problems, [])
                    self.assertEqual(scan.map_problems, [])
                    self.assertEqual(scan.map_unsettled, {("10001", "12345")})
                    self.assertIsNotNone(scan.user_of(str(old)))
                    self.assertTrue(any("10001 (?)" in line and "comm=?" in line and "unavailable" in line
                                        for line in scan.unsettled), scan.unsettled)

    def test_map_exhaustion_bookkeeping_errors_do_not_block_cleanup(self) -> None:
        for fault in ("union", "changing", "unsettled", "map_unsettled", "reason"):
            for workers in (1, 4):
                with self.subTest(fault=fault, workers=workers):
                    scan, attempts, old, _, _ = self.transactional_map_case(workers, 3, bookkeeping_fault=fault)
                    self.assertEqual(attempts, 3)
                    self.assertEqual(scan.problems, [])
                    self.assertEqual(scan.map_problems, [])
                    self.assertEqual(scan.map_unsettled, {("10001", "12345")})
                    self.assertTrue(any("10001 (fixture-browser)" in line and "3 attempts" in line
                                        for line in scan.unsettled), scan.unsettled)
                    self.assertIsInstance(scan.union, int)
                    self.assertIsNotNone(scan.user_of(str(old)))
                    if fault == "reason":
                        self.assertIn("reason unavailable", scan.inodes[(os.makedev(7, 43), 987654)])

    def test_map_exhaustion_continues_when_comm_disappears(self) -> None:
        m = self.m
        comm, real_open = self.proc / "10001" / "comm", open

        def read_file(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if str(path) == str(comm) and mode == "rb":
                raise FileNotFoundError(errno.ENOENT, "comm vanished", str(path))
            return real_open(path, mode, *args, **kwargs)

        for workers in (1, 4):
            with self.subTest(workers=workers), mock.patch.object(m, "open", side_effect=read_file, create=True):
                scan, attempts, old, _, _ = self.transactional_map_case(workers, 3)
                self.assertEqual(attempts, 3)
                self.assertEqual(scan.problems, [])
                self.assertEqual(scan.map_problems, [])
                self.assertEqual(scan.map_unsettled, {("10001", "12345")})
                self.assertIsNotNone(scan.user_of(str(old)))
                st = os.stat(self.mapped)
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)
                self.assertTrue(any("10001 (?)" in line and "comm=?" in line and "comm vanished" in line
                                    for line in scan.unsettled), scan.unsettled)
                step = m.Step("session-tmp", False)
                with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "box_uid", return_value=1000), \
                        mock.patch.object(m, "MIN_PROCESSES", 0), mock.patch.object(m, "MIN_FDS", 0), \
                        mock.patch.object(m, "scan_processes", return_value=scan):
                    self.assertIs(m.live_read(step, quiet=True), scan)

    def test_map_retry_hold_failure_is_logged_even_after_another_scan_problem(self) -> None:
        m = self.m
        for workers in (1, 4):
            original, _, _, _, _ = self.transactional_map_case(workers, 3, fail_hold=True)
            self.assertEqual(original.unsettled, [])
            self.assertEqual(original.map_unsettled, set())
            original.problems.insert(0, "another process could not be read")
            scan = m.Scan()
            m.load_state(scan, json.loads(json.dumps(m.scan_state(original))))
            step, out = m.Step("session-tmp", False), io.StringIO()
            log = self.root / f"multiple-map-failures-{workers}.jsonl"
            with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "box_uid", return_value=1000), \
                    mock.patch.object(m, "MIN_PROCESSES", 0), mock.patch.object(m, "MIN_FDS", 0), \
                    mock.patch.object(m, "scan_processes", return_value=scan), contextlib.redirect_stdout(out):
                m.report_read(scan)
                self.assertIsNone(m.live_read(step, quiet=True))
                m.record_line([step], False, time.time(), {}, {}, None, str(log))
            record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
            for text in (out.getvalue(), " ".join(record["steps"][0]["map_problems"])):
                self.assertIn("10001", text)
                self.assertIn("3 attempts", text)

    def test_three_changed_map_comparisons_report_unsettled_and_keep_holds(self) -> None:
        m = self.m
        process, task = self.proc / "10001", self.proc / "10001" / "task" / "10001"
        maps, directory = process / "maps", process / "map_files"
        first, second = directory / "1000-2000", directory / "3000-4000"
        alias = self.root / "comparison-alias"
        _ = alias.write_text("different inode", encoding="utf-8")
        _ = (process / "comm").write_text("fixture-browser\n", encoding="utf-8")
        for at in (process, task):
            _ = (at / "stat").write_text("10001 (fixture-browser) S " + "0 " * 18 + "12345\n", encoding="utf-8")
        first.unlink(missing_ok=True)
        second.unlink(missing_ok=True)
        first.symlink_to(self.mapped)
        second.symlink_to(self.mapped)
        st = os.stat(self.mapped)
        dev = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}"
        line_a = f"00001000-00002000 r--p 0 {dev} {st.st_ino} {alias}\n"
        line_b = f"00003000-00004000 r--p 0 {dev} {st.st_ino} {alias}\n"
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_open, real_read = open, m.read_whole

        for workers in (1, 4):
            attempts, reads = [0], [0]

            def read(*args: Any, **kwargs: Any) -> Any:
                if args[3] == "10001":
                    attempts[0] += 1
                    reads[0] = 0
                return real_read(*args, **kwargs)

            def read_file(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(maps) and mode == "rb":
                    reads[0] += 1
                    return io.BytesIO((line_a if reads[0] == 1 else line_b).encode())
                return real_open(path, mode, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m, "read_whole", side_effect=read), \
                    mock.patch.object(m, "open", side_effect=read_file, create=True), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(attempts[0], 3)
            self.assertEqual(scan.problems, [])
            self.assertTrue(any("10001" in line and "fixture-browser" in line and "3 attempts" in line
                                for line in scan.unsettled), scan.unsettled)
            self.assertEqual(scan.map_unsettled, {("10001", "12345")})
            self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_vanished_links_inode_mismatch_and_changed_comparisons_share_three_attempts(self) -> None:
        m = self.m
        process = self.proc / "10001"
        link, maps = process / "map_files" / "1000-2000", process / "maps"
        _ = (process / "comm").write_text("fixture-browser\n", encoding="utf-8")
        line_a = mapped_line("00001000-00002000", self.mapped)
        line_b = mapped_line("00003000-00004000", self.mapped)
        other = self.root / "different-mapped-inode"
        _ = other.write_text("other", encoding="utf-8")
        _ = maps.write_text(line_a, encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_open, real_stat, real_read = open, os.stat, m.read_whole

        for workers in (1, 4):
            attempts, reads = [0], [0]

            def read(*args: Any, **kwargs: Any) -> Any:
                if args[3] == "10001":
                    attempts[0] += 1
                    reads[0] = 0
                return real_read(*args, **kwargs)

            def read_file(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(maps) and mode == "rb":
                    reads[0] += 1
                    return io.BytesIO((line_b if attempts[0] == 2 and reads[0] == 2 else line_a).encode())
                return real_open(path, mode, *args, **kwargs)

            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(link):
                    if attempts[0] == 1:
                        raise FileNotFoundError(errno.ENOENT, "mapping vanished", str(path))
                    if attempts[0] == 3:
                        return real_stat(other, *args, **kwargs)
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m, "read_whole", side_effect=read), \
                    mock.patch.object(m, "open", side_effect=read_file, create=True), \
                    mock.patch.object(m.os, "stat", side_effect=stat_path), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(attempts[0], 3)
            self.assertEqual(scan.problems, [])
            self.assertTrue(any("10001" in line and "3 attempts" in line for line in scan.unsettled), scan.unsettled)

    def test_successful_map_retries_are_reported_once_per_run(self) -> None:
        m = self.m
        second, _, _, _, _ = self.transactional_map_case(1, 1, "12345")
        third, _, _, _, _ = self.transactional_map_case(4, 2, "67890")

        def copy_scan(scan: Any) -> Any:
            copy = m.Scan()
            m.load_state(copy, m.scan_state(scan))
            copy.finish()
            return copy

        log, out = self.root / "map-retries.jsonl", io.StringIO()
        steps: list[Any] = []
        env = {"AGENT_CLEAN_LOG": str(log), "AGENT_CLEAN_NOTIFY": "0", "AGENT_CLEAN_DISKS": ""}
        with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "box_uid", return_value=1000), \
                mock.patch.object(m, "MIN_PROCESSES", 0), mock.patch.object(m, "MIN_FDS", 0), \
                mock.patch.object(m, "scan_processes", side_effect=[copy_scan(second), copy_scan(second), copy_scan(third)]), \
                mock.patch.object(m, "disks"), \
                mock.patch.dict(m.STEPS, {"session-tmp": lambda step: m.live_read(step, quiet=True)}), \
                mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            code = m.run_steps(["session-tmp", "session-tmp", "session-tmp"], False, steps, True, time.time(), {})
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().count("map_files retries:"), 1, out.getvalue())
        self.assertIn("2 processes", out.getvalue())
        record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record.get("map_retry_successes"), {"second": 1, "third": 1})

    def test_map_exhaustions_are_reported_once_per_process_per_run(self) -> None:
        m = self.m
        first, _, _, _, _ = self.transactional_map_case(1, 3, "12345")
        second, _, _, _, _ = self.transactional_map_case(4, 3, "67890")
        third, _, _, _, _ = self.transactional_map_case(1, 3, "90123")
        self.assertEqual(first.problems, [])
        self.assertEqual(second.problems, [])
        self.assertEqual(third.problems, [])

        def copy_scan(scan: Any) -> Any:
            copy = m.Scan()
            m.load_state(copy, json.loads(json.dumps(m.scan_state(scan))))
            copy.finish()
            return copy

        log, out = self.root / "map-exhaustions.jsonl", io.StringIO()
        steps: list[Any] = []
        env = {"AGENT_CLEAN_LOG": str(log), "AGENT_CLEAN_NOTIFY": "0", "AGENT_CLEAN_DISKS": ""}

        def twice(step: Any) -> None:
            self.assertIsNotNone(m.live_read(step, quiet=True))
            self.assertIsNotNone(m.live_read(step, quiet=True))

        with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "box_uid", return_value=1000), \
                mock.patch.object(m, "MIN_PROCESSES", 0), mock.patch.object(m, "MIN_FDS", 0), \
                mock.patch.object(m, "scan_processes", side_effect=[
                    copy_scan(first), copy_scan(second), copy_scan(first), copy_scan(third)]), \
                mock.patch.object(m, "disks"), \
                mock.patch.dict(m.STEPS, {"session-tmp": twice, "other": twice}), \
                mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            m.report_read(first)
            code = m.run_steps(["session-tmp", "other"], False, steps, True, time.time(), {})
        self.assertEqual(code, 0)
        self.assertEqual(steps[0].map_unsettled, {("10001", "12345"), ("10001", "67890")})
        self.assertEqual(steps[1].map_unsettled, {("10001", "12345"), ("10001", "90123")})
        self.assertEqual(out.getvalue().count("map_files retries:"), 1, out.getvalue())
        self.assertIn("unsettled: process 10001 (fixture-browser): 3 attempts", out.getvalue())
        self.assertIn("objects", out.getvalue())
        record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record.get("map_retry_successes"), {"second": 0, "third": 0})
        self.assertEqual(record.get("map_retry_exhaustions"), 3)

    def test_maps_rows_preserve_kernel_filename_bytes(self) -> None:
        m = self.m
        process = self.proc / "10001"
        maps, link = process / "maps", process / "map_files" / "1000-2000"
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        names = ("ordinary", "line\u2028separator", "carriage\rreturn", os.fsdecode(b"nonutf8-\xff"))
        for name in names:
            for workers in (1, 4):
                with self.subTest(name=repr(name), workers=workers):
                    file = self.candidate / name
                    _ = file.write_bytes(b"mapped content")
                    with file.open("rb") as fd, mmap.mmap(fd.fileno(), 0, access=mmap.ACCESS_READ):
                        with open("/proc/self/maps", "rb") as actual:
                            rows = [row for row in actual.read().split(b"\n") if row.endswith(os.fsencode(file))]
                        self.assertEqual(len(rows), 1, rows)
                        row = rows[0]
                        if name == "line\u2028separator":
                            self.assertIn(b"\xe2\x80\xa8", row)
                        if name == "carriage\rreturn":
                            self.assertIn(b"carriage\rreturn", row)
                        _ = maps.write_bytes(b"00001000-00002000 " + row.split(None, 1)[1] + b"\n")
                    link.unlink(missing_ok=True)
                    link.symlink_to(file)
                    scan = m.Scan()
                    with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                            mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                        m.scan_host(scan, workers=workers)
                    scan.finish()
                    self.assertEqual(scan.problems, [])
                    self.assertIn(str(file), scan.held)
                    st = os.stat(file)
                    self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_retry_failures_never_use_an_abandoned_mount_view(self) -> None:
        cases = (("same", False, ""), ("same-identity", False, "identity"),
                 ("moved", True, ""), ("moved-identity", True, "identity"),
                 ("moved-live-dir", True, "live-dir"), ("worker-live-dir", True, "worker-live-dir"),
                 ("worker-replacement", True, "worker-replacement"), ("moved-view", True, "view"),
                 ("moved-read", True, "read"))
        for label, switched, fault in cases:
            for workers in (1, 4):
                with self.subTest(case=label, workers=workers):
                    f = ParallelProcScan()
                    f.setUp()
                    try:
                        m = f.m
                        process = f.proc / "10001"
                        link, maps = process / "map_files" / "1000-2000", process / "maps"
                        unrelated = f.root / "unrelated"
                        _ = unrelated.write_text("non-candidate", encoding="utf-8")
                        link.unlink()
                        link.symlink_to(unrelated)
                        _ = maps.write_text(mapped_line("00001000-00002000", unrelated), encoding="utf-8")
                        (process / "ns").mkdir()
                        namespace = process / "ns" / "mnt"
                        namespace.symlink_to("mnt:[7]")
                        narrow = f.root / "narrow"
                        narrow.mkdir()
                        (f.proc / "self").mkdir()
                        host_root = "1 0 8:1 / / rw - ext4 /dev/root rw\n"
                        _ = (f.proc / "self" / "mountinfo").write_text(
                            host_root + f"2 1 259:3 / {narrow} rw - ext4 /dev/other rw\n", encoding="utf-8")
                        _ = (process / "mountinfo").write_text("10 9 259:3 / / rw - ext4 /dev/other rw\n", encoding="utf-8")
                        fd = process / "fd" / "7"
                        _ = (process / "fdinfo" / "7").write_text("mnt_id:\t1\n", encoding="utf-8")
                        target_namespace = namespace
                        target_mountinfo = process / "mountinfo"
                        if fault in ("worker-live-dir", "worker-replacement"):
                            worker = process / "task" / "10002"
                            (worker / "ns").mkdir(parents=True)
                            (worker / "ns" / "mnt").symlink_to("mnt:[7]")
                            (worker / "fd").mkdir()
                            (worker / "fdinfo").mkdir()
                            (worker / "cwd").symlink_to("/")
                            (worker / "root").symlink_to("/")
                            _ = (worker / "stat").write_text("10002 (worker) S 1 1 1\n", encoding="utf-8")
                            _ = (worker / "mountinfo").write_text("10 9 259:3 / / rw - ext4 /dev/other rw\n",
                                                                  encoding="utf-8")
                            target_namespace = worker / "ns" / "mnt"
                            target_mountinfo = worker / "mountinfo"
                            fd = worker / "fd" / "7"
                            _ = (worker / "fdinfo" / "7").write_text("mnt_id:\t1\n", encoding="utf-8")
                        real_stat, real_start, real_live, real_leave = os.stat, m.start_time, m.live_dir, m.leaving
                        real_key, real_read = m.MountSpaces.key, m.read_whole
                        raced: list[bool] = []
                        faulted: list[bool] = []
                        refreshed: list[str] = []
                        replacement_started: list[bool] = []

                        def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                            if str(path) == str(link) and not raced:
                                raced.append(True)
                                if switched:
                                    target_namespace.unlink()
                                    target_namespace.symlink_to("mnt:[8]")
                                    _ = target_mountinfo.write_text(host_root, encoding="utf-8")
                                    fd.symlink_to(f.mapped)
                                raise FileNotFoundError(errno.ENOENT, "mapping changed", str(path))
                            return real_stat(path, *args, **kwargs)

                        def start(path: str) -> str:
                            if path == str(process) and raced:
                                self.assertEqual(refreshed[-1] if refreshed else None, os.readlink(namespace),
                                                 "retry identity was read before the current mount view")
                            if path == str(process) and raced and fault == "identity":
                                faulted.append(True)
                                raise OSError(errno.EIO, "start time unavailable", path)
                            return real_start(path)

                        def live(path: str) -> Any:
                            if path == str(process) and raced and (fault in ("live-dir", "worker-live-dir")
                                    or (fault == "worker-replacement" and replacement_started)):
                                faulted.append(True)
                                raise OSError(errno.EIO, "live thread unavailable", path)
                            return real_live(path)

                        def leaving(path: str) -> bool:
                            if path == str(process) and replacement_started and fault == "worker-replacement":
                                return True
                            return bool(real_leave(path))

                        def key(spaces: Any, path: str) -> Any:
                            if path == str(process) and raced and fault == "view":
                                faulted.append(True)
                                raise OSError(errno.EIO, "mount view unavailable", path)
                            found = real_key(spaces, path)
                            if path == str(process) and raced:
                                refreshed.append(found[0])
                            return found

                        def read(*args: Any, **kwargs: Any) -> Any:
                            if args[3] == "10001" and raced and fault in ("read", "worker-replacement"):
                                faulted.append(True)
                                if fault == "worker-replacement":
                                    replacement_started.append(True)
                                raise OSError(errno.EIO, "fresh read unavailable")
                            return real_read(*args, **kwargs)

                        scan, step = m.Scan(), m.Step("session-tmp", False)
                        with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                                mock.patch.object(m, "start_time", side_effect=start), \
                                mock.patch.object(m, "live_dir", side_effect=live), \
                                mock.patch.object(m, "leaving", side_effect=leaving), \
                                mock.patch.object(m.MountSpaces, "key", new=key), \
                                mock.patch.object(m, "read_whole", side_effect=read), \
                                mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                                mock.patch.object(m, "box_uid", return_value=1000), \
                                mock.patch.object(m, "MIN_PROCESSES", 0), mock.patch.object(m, "MIN_FDS", 0), \
                                mock.patch.object(m, "scan_processes", return_value=scan), \
                                mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(f.root)}):
                            m.scan_host(scan, workers=workers)
                            scan.finish()
                            accepted = m.live_read(step, quiet=True) is not None
                        self.assertEqual(raced, [True])
                        self.assertEqual(bool(faulted), bool(fault))
                        if fault in ("live-dir", "worker-live-dir", "worker-replacement", "view", "read"):
                            self.assertTrue(fd.is_symlink())
                            if fault in ("live-dir", "worker-live-dir", "worker-replacement", "view"):
                                self.assertFalse(accepted)
                                self.assertTrue(scan.problems)
                            else:
                                self.assertTrue(accepted, scan.problems)
                                self.assertIsNotNone(scan.blocker(str(f.candidate)), scan.scoped)
                        else:
                            self.assertTrue(accepted, (scan.problems, scan.scoped))
                            self.assertEqual(scan.scoped, [])
                            if switched:
                                self.assertTrue(fd.is_symlink())
                                self.assertIsNotNone(scan.user_of(str(f.candidate)))
                            else:
                                self.assertIsNotNone(scan.user_of(str(narrow)))
                    finally:
                        _ = f.doCleanups()

    def test_a_map_retry_keeps_mounts_from_a_namespace_the_process_left(self) -> None:
        m = self.m
        process = self.proc / "10001"
        maps = process / "maps"
        link = process / "map_files" / "1000-2000"
        alias = self.root / "mapped-outside-candidate"
        _ = alias.write_text("unrelated", encoding="utf-8")
        link.unlink()
        link.symlink_to(alias)
        _ = maps.write_text(mapped_line("00001000-00002000", alias), encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        (process / "ns").mkdir(exist_ok=True)
        namespace = process / "ns" / "mnt"
        mountfd = process / "fd" / "42"
        info = process / "fdinfo" / "42"
        _ = info.write_text("mnt_id:\t0\n", encoding="utf-8")
        host_mountinfo = self.proc / "self" / "mountinfo"
        overlay = self.root / "overlay-layer"
        workspace = self.root / "namespace-workspace"
        overlay_mount = self.root / "namespace-overlay"
        (overlay / "child").mkdir(parents=True)
        workspace.mkdir()
        overlay_mount.mkdir()
        old_mountinfo = ("10 9 8:1 / / rw - ext4 fixture rw\n"
                         f"11 10 259:3 /candidate {workspace} rw - ext4 fixture rw\n"
                         f"12 10 0:77 / {overlay_mount} rw - overlay overlay rw,lowerdir={overlay}\n")
        new_mountinfo = "10 9 8:1 / / rw - ext4 fixture rw\n"
        real_stat = os.stat
        for switched in (False, True):
            for workers in (1, 4):
                with self.subTest(switched=switched, workers=workers):
                    _ = host_mountinfo.write_text(f"90001 1 259:3 / {self.root} rw - ext4 fixture rw\n", encoding="utf-8")
                    namespace.unlink(missing_ok=True)
                    namespace.symlink_to("mnt:[7]")
                    mountfd.unlink(missing_ok=True)
                    mountfd.symlink_to("mnt:[7]")  # pins the previous namespace independently
                    _ = (process / "mountinfo").write_text(old_mountinfo, encoding="utf-8")
                    triggered: list[bool] = []

                    def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                        if str(path) == str(link) and not triggered:
                            triggered.append(True)
                            if switched:
                                namespace.unlink()
                                namespace.symlink_to("mnt:[8]")
                                _ = (process / "mountinfo").write_text(new_mountinfo, encoding="utf-8")
                            raise FileNotFoundError(errno.ENOENT, "mapping changed", str(path))
                        if str(path) == str(mountfd):
                            return real_stat("/proc/self/ns/mnt")
                        return real_stat(path, *args, **kwargs)

                    scan = m.Scan()
                    with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                            mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                            mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                        m.scan_host(scan, workers=workers)
                    scan.finish()
                    self.assertEqual(triggered, [True])
                    self.assertEqual(scan.problems, [])
                    self.assertIsNotNone(scan.user_of(str(self.candidate)), scan.held)
                    self.assertIsNotNone(scan.backing_over(str(overlay / "child")), scan.backing)

    def test_map_retry_retains_network_namespace_socket_obligations(self) -> None:
        m = self.m
        process = self.proc / "10001"
        task = process / "task" / "10001"
        (task / "net").mkdir(exist_ok=True)
        _ = (task / "net" / "unix").write_text("Num RefCount Protocol Flags Type St Inode Path\n", encoding="utf-8")
        socket_path = self.candidate / "listener.sock"
        table = (f"Num RefCount Protocol Flags Type St Inode Path\n"
                 f"1: 0 0 0 1 1 99 {socket_path}\n").encode()
        real_listdir = os.listdir
        for case in ("moved", "exited"):
            for workers in (1, 4):
                with self.subTest(case=case, workers=workers):
                    for at in (process, task):
                        _ = (at / "stat").write_text("10001 (fixture) S " + "0 " * 18 + "12345\n", encoding="utf-8")
                    namespace = ["net:[old]"]
                    attempts: list[int] = []
                    held: dict[str, int] = {}
                    tables: list[int] = []

                    def read(*args: Any, **_kwargs: Any) -> None:
                        attempts.append(1)
                        with mock.patch.object(m, "REAL_PROC", True):
                            args[5](str(task))
                        if len(attempts) == 1:
                            namespace[0] = "net:[new]"
                            if case == "exited":
                                for at in (process, task):
                                    _ = (at / "stat").write_text("10001 (fixture) Z 1 1 1\n", encoding="utf-8")
                            raise m.MapRace("mapping vanished")

                    def hold(scan: Any, _task: str, name: str) -> None:
                        fd = os.open(os.devnull, os.O_RDONLY)
                        held[name] = fd
                        scan.netns_handles[name] = fd

                    def netns_table(fd: int, _seconds: float = 60.0) -> bytes:
                        tables.append(fd)
                        return table

                    def listdir(path: Any = ".") -> Any:
                        return ["10001"] if str(path) == str(self.proc) else real_listdir(path)

                    scan = m.Scan()
                    with mock.patch.object(m, "read_whole", side_effect=read), \
                            mock.patch.object(m, "net_namespace", side_effect=lambda _src: namespace[0]), \
                            mock.patch.object(m, "hold_netns", side_effect=hold), \
                            mock.patch.object(m, "netns_table", side_effect=netns_table), \
                            mock.patch.object(m, "threads_in", return_value=({}, "")), \
                            mock.patch.object(m.os, "listdir", side_effect=listdir), \
                            mock.patch.object(m, "ROOT", True):
                        m.scan_host(scan, workers=workers)
                    scan.finish()
                    self.assertEqual(scan.problems, [])
                    self.assertIn(held["net:[old]"], tables)
                    self.assertIsNotNone(scan.user_of(str(self.candidate)))

    def test_map_retry_success_is_counted_when_fd_churn_is_unsettled(self) -> None:
        m = self.m
        process, task = self.proc / "10001", self.proc / "10001" / "task" / "10001"
        fd_dir, info_dir = process / "fd", process / "fdinfo"
        link = process / "map_files" / "1000-2000"
        for at in (process, task):
            _ = (at / "stat").write_text("10001 (fixture) S " + "0 " * 18 + "12345\n", encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_stat, real_listdir, real_read = os.stat, os.listdir, m.read_whole
        mount = m.mount_id(str(self.mapped))
        for workers in (1, 4):
            for directory in (fd_dir, info_dir):
                for path in directory.iterdir():
                    path.unlink()
            attempts, numbers = [0], [0]

            def read(*args: Any, **kwargs: Any) -> Any:
                if args[3] == "10001":
                    attempts[0] += 1
                return real_read(*args, **kwargs)

            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(link) and attempts[0] == 1:
                    raise FileNotFoundError(errno.ENOENT, "mapping vanished", str(path))
                return real_stat(path, *args, **kwargs)

            def listdir(path: Any = ".") -> Any:
                if str(path) == str(fd_dir) and attempts[0] >= 2:
                    numbers[0] += 1
                    name = str(numbers[0] + 2)
                    (fd_dir / name).symlink_to(self.mapped)
                    _ = (info_dir / name).write_text(f"mnt_id:\t{mount}\n", encoding="utf-8")
                return real_listdir(path)

            scan = m.Scan()
            with mock.patch.object(m, "read_whole", side_effect=read), \
                    mock.patch.object(m.os, "stat", side_effect=stat_path), \
                    mock.patch.object(m.os, "listdir", side_effect=listdir), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertTrue(scan.unsettled, "the fd table did not reach its settling bound")
            self.assertEqual(scan.map_retried.get(("10001", "12345")), 2)


    def reviewer_map_case(self, workers: int, case: str) -> tuple[Any, bool, Path, int]:
        m = self.m
        process = self.proc / "10001"
        maps, directory = process / "maps", process / "map_files"
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        alias, stable = self.root / "review-alias", self.root / "review-stable"
        _ = alias.write_text("different inode", encoding="utf-8")
        _ = stable.write_text("stable", encoding="utf-8")
        source, other, stable_st = os.stat(self.mapped), os.stat(alias), os.stat(stable)
        for child in directory.iterdir():
            child.unlink()

        def link(name: str) -> Path:
            return directory / name

        def line(name: str, st: os.stat_result, path: Path) -> str:
            left, right = name.split("-")
            return (f"{int(left, 16):08x}-{int(right, 16):08x} r--p 0 "
                    f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x} {st.st_ino} {path}\n")

        def change(name: str, target: Path) -> None:
            link(name).unlink(missing_ok=True)
            link(name).symlink_to(target)

        a, b, c, d = "1000-2000", "3000-4000", "5000-6000", "7000-8000"
        change(a, self.mapped)
        change(c, stable)
        change(d, stable)
        stable_text = line(c, stable_st, stable) + line(d, stable_st, stable)
        current = [a]
        if case == "equivalent-reused":
            change(b, self.mapped)
            stable_text = line(b, source, alias) + stable_text
        first = line(a, source, alias) + stable_text
        _ = maps.write_text(first, encoding="utf-8")
        real_stat = os.stat
        moved: list[str] = []

        def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
            name = os.path.basename(str(path))
            if os.path.dirname(str(path)) == str(directory):
                if case == "equivalent-reused":
                    if name == a and not moved:
                        moved.append(a)
                        link(a).unlink()
                        change(b, alias)
                        _ = maps.write_text(line(b, other, alias) + line(c, stable_st, stable) +
                                            line(d, stable_st, stable), encoding="utf-8")
                        raise FileNotFoundError(errno.ENOENT, "unmapped", str(path))
                    if name == b and not os.path.lexists(link(a)):
                        found = real_stat(path, *args, **kwargs)
                        change(a, self.mapped)
                        change(b, self.mapped)
                        _ = maps.write_text(first, encoding="utf-8")
                        return found
                elif name == current[0] and len(moved) < m.READS + m.CHECKS + 1:
                    moved.append(name)
                    number = len(moved)
                    start = 0x10000 + 0x2000 * number
                    next_range = (a if number == m.READS + m.CHECKS + 1 and case == "cap-return"
                                  else f"{start:x}-{start + 0x1000:x}")
                    change(next_range, self.mapped)
                    link(name).unlink()
                    current[0] = next_range
                    _ = maps.write_text(line(next_range, source, alias) + stable_text, encoding="utf-8")
                    raise FileNotFoundError(errno.ENOENT, "unmapped", str(path))
            return real_stat(path, *args, **kwargs)

        scan = m.Scan()
        with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
            m.scan_host(scan, workers=workers)
        scan.finish()
        held = (source.st_dev, source.st_ino) in scan.inodes
        return scan, held, link(current[0]), len(moved)

    def test_cross_retry_remaps_never_lose_the_mapping_only_hold(self) -> None:
        for case in ("cap-return", "cap-new-range"):
            outcomes = []
            for workers in (1, 4):
                with self.subTest(case=case, workers=workers):
                    scan, held, link, moves = self.reviewer_map_case(workers, case)
                    self.assertEqual(moves, 3)
                    self.assertEqual(link.resolve(), self.mapped)
                    outcomes.append((held, bool(scan.problems)))
                    self.assertEqual(scan.problems, [])
                    self.assertTrue(held, scan.inodes)
                    self.assertTrue(any("3 attempts" in line for line in scan.unsettled), scan.unsettled)
            if len(outcomes) == 2:
                self.assertEqual(outcomes[0], outcomes[1])

    def test_a_reused_map_address_cannot_replace_a_mapping_only_hold(self) -> None:
        outcomes = []
        for workers in (1, 4):
            with self.subTest(workers=workers):
                scan, held, _, moves = self.reviewer_map_case(workers, "equivalent-reused")
                self.assertEqual(moves, 1)
                outcomes.append((held, bool(scan.problems)))
                self.assertEqual(scan.problems, [])
                self.assertTrue(held, scan.inodes)
        if len(outcomes) == 2:
            self.assertEqual(outcomes[0], outcomes[1])

    def test_a_mismatched_map_link_keeps_the_transient_inode(self) -> None:
        m = self.m
        process = self.proc / "10001"
        link, maps = process / "map_files" / "1000-2000", process / "maps"
        transient = self.root / "transient-map"
        _ = transient.write_text("transient", encoding="utf-8")
        _ = maps.write_text(mapped_line("00001000-00002000", self.mapped), encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_stat = os.stat
        for workers in (1, 4):
            swapped: list[bool] = []

            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(link) and not swapped:
                    swapped.append(True)
                    return real_stat(transient, *args, **kwargs)
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(swapped, [True])
            self.assertEqual(scan.problems, [])
            self.assertNotIn(str(transient), scan.held)
            for path in (self.mapped, transient):
                st = os.stat(path)
                self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_an_unsettled_mismatched_map_link_keeps_its_other_device_inode(self) -> None:
        m = self.m
        process = self.proc / "10001"
        link = process / "map_files" / "1000-2000"
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_stat = os.stat
        target = real_stat(self.mapped)
        other_dev = os.makedev(7, 42)
        for workers in (1, 4):
            looks: list[bool] = []

            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(link):
                    looks.append(True)
                    fields = list(real_stat(path, *args, **kwargs))
                    fields[2] = other_dev
                    return os.stat_result(fields)
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(len(looks), 3)
            self.assertEqual(scan.problems, [])
            self.assertTrue(any("3 attempts" in line for line in scan.unsettled), scan.unsettled)
            self.assertIn((target.st_dev, target.st_ino), scan.inodes)
            self.assertIn((other_dev, target.st_ino), scan.inodes)

    def test_a_map_link_that_briefly_names_another_inode_retries(self) -> None:
        m = self.m
        process = self.proc / "10001"
        link, maps = process / "map_files" / "1000-2000", process / "maps"
        alias = self.root / "temporary-other"
        _ = alias.write_text("different", encoding="utf-8")
        _ = maps.write_text(mapped_line("00001000-00002000", self.mapped, alias), encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_stat, target = os.stat, os.stat(self.mapped)
        for case in ("inode", "device"):
            for workers in (1, 4):
                with self.subTest(case=case, workers=workers):
                    swaps: list[bool] = []

                    def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                        if str(path) == str(link) and not swaps:
                            swaps.append(True)
                            if case == "inode":
                                return real_stat(alias, *args, **kwargs)
                            fields = list(real_stat(path, *args, **kwargs))
                            fields[2] = os.makedev(os.major(target.st_dev) + 1, os.minor(target.st_dev))
                            return os.stat_result(fields)
                        return real_stat(path, *args, **kwargs)

                    scan = m.Scan()
                    with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                            mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                            mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                        m.scan_host(scan, workers=workers)
                    scan.finish()
                    self.assertEqual(swaps, [True])
                    self.assertEqual(scan.problems, [])
                    self.assertEqual(scan.map_retried.get(("10001", "")), 2)
                    self.assertIn((target.st_dev, target.st_ino), scan.inodes)

    def test_a_deleted_map_name_is_held_by_its_inode(self) -> None:
        m = self.m
        process = self.proc / "10001"
        alias = str(self.root / "old-name") + " (deleted)"
        _ = (process / "maps").write_text(mapped_line("00001000-00002000", self.mapped, alias), encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        target = os.stat(self.mapped)
        for workers in (1, 4):
            scan = m.Scan()
            with mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(scan.problems, [])
            self.assertIn((target.st_dev, target.st_ino), scan.inodes)

    def test_a_map_race_does_not_discard_an_earlier_permission_error(self) -> None:
        m = self.m
        process = self.proc / "10001"
        directory, maps = process / "map_files", process / "maps"
        first, second = directory / "1000-2000", directory / "3000-4000"
        stable = self.root / "second-mapped"
        _ = stable.write_text("stable", encoding="utf-8")
        second.symlink_to(stable)
        _ = maps.write_text(mapped_line("00001000-00002000", self.mapped) +
                            mapped_line("00003000-00004000", stable), encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_stat = os.stat
        for workers in (1, 4):
            denied: list[bool] = []
            vanished: list[bool] = []

            def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                if str(path) == str(first) and not denied:
                    denied.append(True)
                    raise PermissionError(errno.EPERM, "unreadable mapping", str(path))
                if str(path) == str(second) and not vanished:
                    vanished.append(True)
                    raise FileNotFoundError(errno.ENOENT, "mapping vanished", str(path))
                return real_stat(path, *args, **kwargs)

            scan = m.Scan()
            with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                    mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                    mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                m.scan_host(scan, workers=workers)
            scan.finish()
            self.assertEqual(denied, [True])
            self.assertTrue(any("unreadable mapping" in problem for problem in scan.problems), scan.problems)

    def map_file_case(self, workers: int, case: str, error: int) -> tuple[Any, list[str], list[str]]:
        m = self.m
        process = self.proc / "10001"
        maps, directory = process / "maps", process / "map_files"
        link, stable_link = directory / "1000-2000", directory / "3000-4000"
        stable, alias = self.root / "stable-map", self.root / "map-alias"
        _ = stable.write_text("stable", encoding="utf-8")
        _ = alias.write_text("other", encoding="utf-8")
        link.unlink(missing_ok=True)
        stable_link.unlink(missing_ok=True)
        link.symlink_to(self.mapped)
        stable_link.symlink_to(stable)
        for at in (process, process / "task" / "10001"):
            _ = (at / "stat").write_text("10001 (fixture) S 1 1 1\n", encoding="utf-8")
        mapped_stat = os.stat(self.mapped)
        first = (f"00001000-00002000 r--p 0 {os.major(mapped_stat.st_dev):02x}:"
                 f"{os.minor(mapped_stat.st_dev):02x} {mapped_stat.st_ino} {alias}\n")
        second = mapped_line("00003000-00004000", stable)
        _ = maps.write_text(first + second, encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        real_stat, real_listdir, real_mount_id, real_live_dir = os.stat, os.listdir, m.mount_id, m.live_dir
        errors: list[str] = []
        relists: list[str] = []

        def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
            if case != "gone-mount" and str(path) == str(link) and (
                    not errors or case in ("listed", "denied", "reappeared-many", "listed-then-exited")):
                errors.append(str(path))
                if case in ("gone", "relist-error", "exited", "exited-relist"):
                    link.unlink()
                    _ = maps.write_text(second, encoding="utf-8")
                if case == "exited" or (case == "listed-then-exited" and len(errors) == 3):
                    for at in (process, process / "task" / "10001"):
                        _ = (at / "stat").write_text("10001 (fixture) Z 1 1 1\n", encoding="utf-8")
                raise OSError(error, os.strerror(error), str(path))
            return real_stat(path, *args, **kwargs)

        def mount_id(path: str, info: str | None = None) -> Any:
            if case == "gone-mount" and path == str(link) and not errors:
                errors.append(path)
                link.unlink()
                _ = maps.write_text(second, encoding="utf-8")
                raise OSError(error, os.strerror(error), path)
            return real_mount_id(path, info)

        def listdir(path: Any = ".") -> Any:
            if str(path) == str(directory):
                relists.append(str(path))
                if case == "relist-error":
                    raise OSError(errno.EIO, "cannot list map_files", str(path))
            return real_listdir(path)

        def live_dir(path: str) -> Any:
            if case == "exited-relist" and path == str(process) and errors:
                for at in (process, process / "task" / "10001"):
                    _ = (at / "stat").write_text("10001 (fixture) Z 1 1 1\n", encoding="utf-8")
            return real_live_dir(path)

        scan = m.Scan()
        with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                mock.patch.object(m.os, "listdir", side_effect=listdir), \
                mock.patch.object(m, "mount_id", side_effect=mount_id), \
                mock.patch.object(m, "live_dir", side_effect=live_dir), \
                mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
            m.scan_host(scan, workers=workers)
        scan.finish()
        return scan, errors, relists

    def test_a_vanished_map_file_retries_the_whole_process(self) -> None:
        for error in (errno.ENOENT, errno.ESRCH):
            results = []
            for workers in (1, 4):
                with self.subTest(error=error, workers=workers):
                    scan, errors, relists = self.map_file_case(workers, "gone", error)
                    self.assertEqual(len(errors), 1)
                    self.assertEqual(relists, [])
                    self.assertEqual((scan.problems, scan.unsettled), ([], []))
                    self.assertIsNotNone(scan.user_of(str(self.root / "stable-map")))
                    results.append((scan.held, scan.inodes, scan.problems, scan.unsettled))
            if len(results) == 2:
                self.assertEqual(results[0], results[1])

    def test_a_map_that_vanishes_during_mount_lookup_retries(self) -> None:
        for error in (errno.ENOENT, errno.ESRCH):
            for workers in (1, 4):
                scan, errors, relists = self.map_file_case(workers, "gone-mount", error)
                self.assertEqual(len(errors), 1)
                self.assertEqual(relists, [])
                self.assertEqual((scan.problems, scan.unsettled), ([], []))
                self.assertIsNotNone(scan.user_of(str(self.root / "stable-map")))

    def test_a_listed_map_link_that_keeps_vanishing_reports_unsettled(self) -> None:
        for error in (errno.ENOENT, errno.ESRCH):
            results = []
            for workers in (1, 4):
                with self.subTest(error=error, workers=workers):
                    scan, errors, relists = self.map_file_case(workers, "listed", error)
                    self.assertEqual(len(errors), 3)
                    self.assertEqual(relists, [])
                    self.assertEqual(scan.problems, [])
                    self.assertTrue(any("10001" in line and "3 attempts" in line for line in scan.unsettled),
                                    scan.unsettled)
                    st = os.stat(self.mapped)
                    self.assertIn((st.st_dev, st.st_ino), scan.inodes)
                    results.append((scan.held, scan.inodes, scan.unsettled))
            if len(results) == 2:
                self.assertEqual(results[0], results[1])

    def test_a_listed_map_file_that_becomes_readable_is_held(self) -> None:
        st = os.stat(self.mapped)
        for workers in (1, 4):
            scan, errors, relists = self.map_file_case(workers, "listed-once", errno.ESRCH)
            self.assertEqual(len(errors), 1)
            self.assertEqual(relists, [])
            self.assertEqual(scan.problems, [])
            self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_a_map_file_permission_error_remains_fail_closed(self) -> None:
        for error in (errno.EPERM, errno.EIO):
            results = []
            for workers in (1, 4):
                scan, errors, relists = self.map_file_case(workers, "denied", error)
                self.assertTrue(errors)
                self.assertEqual(relists, [])
                self.assertTrue(any("1000-2000" in problem for problem in scan.problems), scan.problems)
                results.append((scan.held, scan.inodes, scan.problems))
            self.assertEqual(results[0], results[1])

    def test_bazel_map_pass_over_uses_the_live_threads_mount_view(self) -> None:
        m = self.m
        process = self.proc / "10001"
        task = process / "task" / "10001"
        link = process / "map_files" / "1000-2000"
        _ = (task / "maps").write_text(mapped_line("00001000-00002000", self.mapped), encoding="utf-8")
        real_stat = os.stat
        for error in (errno.EACCES, errno.EIO):
            for bazel, unrelated in ((True, True), (True, False), (False, True)):
                with self.subTest(error=error, bazel=bazel, unrelated=unrelated):
                    calls: list[tuple[str, str, str | None, str, int | None]] = []
                    scan = m.Scan()
                    scan.bazel = bazel

                    def outside(through: str, found: str, info: str | None, path: str, why: OSError) -> bool:
                        calls.append((through, found, info, path, why.errno))
                        return unrelated

                    def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                        if str(path) == str(link):
                            raise OSError(error, "unreadable mapped link", str(path))
                        return real_stat(path, *args, **kwargs)

                    scan.unrelated = outside
                    with mock.patch.object(m.os, "stat", side_effect=stat_path), \
                            mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True):
                        m.read_maps(scan, lambda *_args: None, str(process), str(task))
                    if bazel and unrelated:
                        self.assertEqual(scan.problems, [])
                    else:
                        self.assertTrue(any("unreadable mapped link" in p for p in scan.problems), scan.problems)
                    self.assertEqual(calls, [(str(task), str(link), None, str(self.mapped), error)] if bazel else [])

    def test_a_map_retry_does_not_relist_the_map_files_directory(self) -> None:
        for workers in (1, 4):
            scan, errors, relists = self.map_file_case(workers, "relist-error", errno.ESRCH)
            self.assertEqual(len(errors), 1)
            self.assertEqual(relists, [])
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.user_of(str(self.root / "stable-map")))

    def test_a_vanished_map_file_of_an_exited_process_is_skipped(self) -> None:
        for workers in (1, 4):
            scan, errors, relists = self.map_file_case(workers, "exited", errno.ESRCH)
            self.assertEqual(scan.problems, [])
            self.assertEqual(len(errors), 1)
            self.assertEqual(relists, [])

    def test_a_process_that_exits_before_its_map_retry_is_skipped(self) -> None:
        for error in (errno.ENOENT, errno.ESRCH):
            for workers in (1, 4):
                scan, errors, relists = self.map_file_case(workers, "exited-relist", error)
                self.assertEqual(scan.problems, [])
                self.assertEqual(len(errors), 1)
                self.assertEqual(relists, [])

    def test_a_third_map_race_reports_unsettled_even_if_the_process_just_exited(self) -> None:
        for workers in (1, 4):
            scan, errors, relists = self.map_file_case(workers, "listed-then-exited", errno.ESRCH)
            self.assertEqual(len(errors), 3)
            self.assertEqual(relists, [])
            self.assertEqual(scan.problems, [])
            self.assertTrue(any("10001" in line and "3 attempts" in line for line in scan.unsettled), scan.unsettled)

    def test_a_map_that_reappears_at_the_same_range_is_read_again(self) -> None:
        st = os.stat(self.mapped)
        for workers in (1, 4):
            scan, errors, relists = self.map_file_case(workers, "reappeared", errno.ENOENT)
            self.assertEqual(len(errors), 1)
            self.assertEqual(relists, [])
            self.assertEqual(scan.problems, [])
            self.assertIn((st.st_dev, st.st_ino), scan.inodes)

    def test_a_map_that_keeps_disappearing_reports_unsettled(self) -> None:
        for workers in (1, 4):
            scan, errors, relists = self.map_file_case(workers, "reappeared-many", errno.ESRCH)
            self.assertEqual(len(errors), 3)
            self.assertEqual(relists, [])
            self.assertEqual(scan.problems, [])
            self.assertTrue(any("3 attempts" in line for line in scan.unsettled), scan.unsettled)

    def test_a_returned_map_after_an_intervening_absence_is_held(self) -> None:
        m = self.m
        process = self.proc / "10001"
        maps, directory = process / "maps", process / "map_files"
        link_a, link_b = directory / "1000-2000", directory / "3000-4000"
        target_b = self.root / "mapped-b"
        alias_a, alias_b = self.root / "alias-a", self.root / "alias-b"
        for path in (target_b, alias_a, alias_b):
            _ = path.write_text("other", encoding="utf-8")
        (self.proc / "self").mkdir(exist_ok=True)
        _ = shutil.copyfile("/proc/self/mountinfo", self.proc / "self" / "mountinfo")
        target_a_stat = os.stat(self.mapped)
        line_a = mapped_line("00001000-00002000", self.mapped, alias_a)
        line_b = mapped_line("00003000-00004000", target_b, alias_b)
        real_open, real_stat = open, os.stat
        outcomes = []
        for workers in (1, 4):
            with self.subTest(workers=workers):
                for link, target in ((link_a, self.mapped), (link_b, target_b)):
                    link.unlink(missing_ok=True)
                    link.symlink_to(target)
                observed: list[tuple[str, ...]] = []

                def read_file(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
                    if str(path) == str(maps) and mode == "rb":
                        n = len(observed)
                        if n == 0:
                            observed.append(("A", "B"))
                            text = line_a + line_b
                        elif n == 1:
                            observed.append(("B",))
                            if not os.path.lexists(link_b):
                                link_b.symlink_to(target_b)
                            text = line_b
                        else:
                            observed.append(("A",))
                            if not os.path.lexists(link_a):
                                link_a.symlink_to(self.mapped)
                            text = line_a
                        return io.BytesIO(text.encode())
                    return real_open(path, mode, *args, **kwargs)

                def stat_path(path: Any, *args: Any, **kwargs: Any) -> Any:
                    if (str(path) == str(link_a) and len(observed) == 1) or (
                            str(path) == str(link_b) and len(observed) <= 2):
                        Path(str(path)).unlink(missing_ok=True)
                        raise FileNotFoundError(errno.ENOENT, "mapping disappeared", str(path))
                    return real_stat(path, *args, **kwargs)

                scan = m.Scan()
                with mock.patch.object(m, "open", side_effect=read_file, create=True), \
                        mock.patch.object(m.os, "stat", side_effect=stat_path), \
                        mock.patch.object(m, "ROOT", True), mock.patch.object(m, "CHECK_LINKS", True), \
                        mock.patch.dict(os.environ, {"AGENT_CLEAN_STALE_ROOTS": str(self.root)}):
                    m.scan_host(scan, workers=workers)
                scan.finish()
                self.assertEqual(observed[:3], [("A", "B"), ("B",), ("A",)])
                self.assertEqual(scan.problems, [])
                held = (target_a_stat.st_dev, target_a_stat.st_ino) in scan.inodes
                self.assertTrue(held, scan.inodes)
                outcomes.append(held)
        self.assertEqual(outcomes, [True, True])

    def test_a_vanished_own_map_also_retries(self) -> None:
        for workers in (1, 4):
            with mock.patch.object(self.m, "own_fd", return_value=True):
                scan, errors, relists = self.map_file_case(workers, "gone", errno.ENOENT)
            self.assertEqual(len(errors), 1)
            self.assertEqual(relists, [])
            self.assertEqual(scan.problems, [])
            self.assertIsNotNone(scan.user_of(str(self.root / "stable-map")))

    def test_parallel_process_results_match_serial_including_exit_and_errors(self) -> None:
        for fault in ("", "gone", "unreadable"):
            with self.subTest(fault=fault):
                serial, parallel = self.read_snapshot(1, fault), self.read_snapshot(4, fault)
                for field in ("held", "trees", "named", "files", "backing", "inodes", "entries", "problems",
                              "scoped", "unread", "unsettled", "changing", "union", "processes", "fds", "overran"):
                    self.assertEqual(getattr(parallel, field), getattr(serial, field), (fault, field))
                if fault == "unreadable":
                    self.assertTrue(parallel.problems)
                else:
                    self.assertEqual(parallel.problems, [])
                self.assertIsNotNone(parallel.user_of(str(self.candidate)))

    def test_default_worker_count_is_bounded_by_cpu_and_32(self) -> None:
        for cpus, expected in ((None, 1), (1, 1), (8, 1), (16, 2), (64, 8), (288, 32), (1024, 32)):
            with self.subTest(cpus=cpus), mock.patch.object(self.m.os, "cpu_count", return_value=cpus), \
                    mock.patch.object(self.m.os, "sched_getaffinity", side_effect=OSError("unavailable")):
                self.assertEqual(self.m.proc_workers(), expected)
        with mock.patch.object(self.m.os, "cpu_count", return_value=288), \
                mock.patch.object(self.m.os, "sched_getaffinity", return_value=set(range(16))):
            self.assertEqual(self.m.proc_workers(), 2)

    def test_a_mount_view_that_changes_once_keeps_verified_mounts_and_refuses_unknown_reach(self) -> None:
        m = self.m
        process = self.proc / "10001"
        namespace = process / "ns" / "mnt"
        namespace.parent.mkdir()
        namespace.symlink_to("mnt:[first]")
        # An open namespace descriptor keeps the original view alive after the thread leaves it.
        mount_fd = process / "fd" / "42"
        mount_fd.symlink_to("mnt:[first]")
        _ = (process / "fdinfo" / "42").write_text("mnt_id:\t0\n", encoding="utf-8")
        real_stat = os.stat

        def stat_path(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            return real_stat("/proc/self/ns/mnt" if str(path) == str(mount_fd) else path, *args, **kwargs)
        old_mount = self.root / "old-view-mount"
        new_mount = self.root / "new-view-mount"
        (self.proc / "self").mkdir()
        _ = (self.proc / "self" / "mountinfo").write_text(
            f"1 0 8:1 / / rw - ext4 /dev/sda1 rw\n2 1 8:2 / {old_mount} rw - ext4 /dev/sda2 rw\n"
            f"3 1 8:3 / {new_mount} rw - ext4 /dev/sda3 rw\n", encoding="utf-8")
        bind = "11 10 8:2 / /workspace rw - ext4 /dev/sda2 rw\n"
        private = "10 9 0:77 / / rw - tmpfs tmpfs rw\n"
        overlay = "10 9 0:77 / / rw - overlay overlay rw"
        lower = self.root / "overlay-lower"
        old = private + bind
        variants = {"opaque": overlay + "\n" + bind,
                    "overlay": f"{overlay},lowerdir={lower}\n" + bind, "empty": private}
        new = "10 9 0:78 / / rw - tmpfs tmpfs rw\n12 10 8:3 / /workspace rw - ext4 /dev/sda3 rw\n"
        task = process / "task" / "10001"
        mount_table = process / "mountinfo"
        original = m.mountinfo

        cases = ("none", "namespace", "root", "open", "opaque", "overlay", "empty")
        for workers, change in ((n, c) for n in (1, 4) for c in cases):
            with self.subTest(workers=workers, change=change):
                namespace.unlink()
                namespace.symlink_to("mnt:[first]")
                for link in (process / "root", process / "cwd", process / "exe", task / "root", task / "cwd"):
                    link.unlink()
                    link.symlink_to("/")
                _ = mount_table.write_text(new if change == "open" else variants.get(change, old), encoding="utf-8")
                switched: list[bool] = []

                def at_open(path: str, *args: Any, **kwargs: Any) -> Any:
                    if path == str(mount_table) and change == "open" and not switched:
                        namespace.unlink()
                        namespace.symlink_to("mnt:[second]")
                        _ = mount_table.write_text(old, encoding="utf-8")
                        switched.append(True)
                    return open(path, *args, **kwargs)

                def mounts(path: str, **kwargs: Any) -> Any:
                    table = original(path, **kwargs)
                    if path != str(mount_table) or change == "none":
                        return table
                    if change == "open" and os.readlink(namespace) == "mnt:[second]":
                        # The table opened in the second view, but the closing view matches the first.
                        namespace.unlink()
                        namespace.symlink_to("mnt:[first]")
                        _ = mount_table.write_text(new, encoding="utf-8")
                    elif not switched:
                        if change != "root":
                            namespace.unlink()
                            namespace.symlink_to("mnt:[second]")
                        else:
                            for link in (process / "root", process / "cwd", process / "exe", task / "root", task / "cwd"):
                                link.unlink()
                                link.symlink_to(self.root)
                        _ = mount_table.write_text(new, encoding="utf-8")
                        switched.append(True)
                    return table

                scan = m.Scan()
                with mock.patch.object(m, "mountinfo", side_effect=mounts), \
                        mock.patch.object(m, "open", side_effect=at_open, create=True), \
                        mock.patch.object(m.os, "stat", side_effect=stat_path):
                    m.scan_host(scan, workers=workers)
                self.assertEqual(scan.scoped, [])
                if change in ("open", "opaque"):
                    self.assertEqual(len(scan.problems), 1, scan.problems)
                    self.assertIn("an earlier view's reach cannot be established", scan.problems[0])
                else:
                    self.assertEqual(scan.problems, [])
                self.assertEqual(switched, [] if change == "none" else [True])
                self.assertEqual(str(old_mount) in scan.held, change not in ("open", "empty"))
                self.assertEqual(str(new_mount) in scan.held, change != "none")
                self.assertIsNone(scan.user_of(str(self.root / "unrelated")))
                self.assertEqual(str(lower) in scan.backing, change == "overlay")

    def test_a_short_process_batch_makes_the_guard_refuse_the_read(self) -> None:
        m = self.m
        original = m._scan_host_serial

        def read(scan: Any, *, pids: Any = None, shared: Any = None, namespaces: Any = None) -> None:
            if pids is not None and "30003" in pids:
                return  # A worker returned without visiting its assigned process.
            original(scan, pids=pids, shared=shared, namespaces=namespaces)

        scan = m.Scan()
        with mock.patch.object(m, "_scan_host_serial", side_effect=read):
            m.scan_host(scan, workers=2)
        self.assertEqual(scan.processes, 3)
        step = m.Step("session-tmp", False)
        with mock.patch.object(m, "scan_processes", return_value=scan), \
                mock.patch.object(m, "containers_running", return_value=None):
            self.assertIsNone(m.live_read(step, quiet=True, dry_as_user=True))
        self.assertFalse(step.ok)
        self.assertTrue(scan.problems, scan.problems)

    def test_eagain_lookup_times_out_while_the_shared_retry_lock_is_held(self) -> None:
        m = self.m
        attempted, done = threading.Event(), threading.Event()
        outcomes: list[Any] = []

        def call(dirfd: int, path: str, resolve: int) -> int:
            attempted.set()
            raise OSError(errno.EAGAIN, "busy", path)

        def lookup() -> None:
            try:
                outcomes.append(m.openat2(-1, "held", m.RESOLVE_BENEATH))
            except OSError as e:
                outcomes.append(e)
            finally:
                done.set()

        m.EAGAIN.reset()
        with mock.patch.object(m, "OPENAT2_EAGAIN_SECONDS", 0.1), \
                mock.patch.object(m, "openat2_call", side_effect=call):
            m.EAGAIN.lock.acquire()
            worker = threading.Thread(target=lookup)
            try:
                worker.start()
                started = attempted.wait(2)
                completed_while_locked = done.wait(0.5)
            finally:
                m.EAGAIN.lock.release()
                worker.join(3)
        self.assertTrue(started)
        self.assertFalse(worker.is_alive())
        self.assertTrue(completed_while_locked, "a lookup must not wait beyond its timeout for the retry lock")
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], OSError)
        self.assertEqual(outcomes[0].errno, errno.EAGAIN)


    def test_parallel_eagain_retries_share_one_read_budget(self) -> None:
        m = self.m
        clock = [0.0]
        barrier = threading.Barrier(2)
        calls: list[str] = []

        def call(dirfd: int, path: str, resolve: int) -> int:
            calls.append(path)
            if path in ("first", "second") and calls.count(path) == 1:
                barrier.wait(2)
            clock[0] += 0.4
            raise OSError(errno.EAGAIN, "busy", path)

        m.EAGAIN.reset()
        results: list[str] = []

        def lookup(path: str) -> None:
            try:
                m.openat2(-1, path, m.RESOLVE_BENEATH)
            except OSError as e:
                results.append(str(e))

        with mock.patch.object(m, "OPENAT2_EAGAIN_SCAN_SECONDS", 1.0), \
                mock.patch.object(m, "OPENAT2_EAGAIN_SECONDS", 10.0), \
                mock.patch.object(m.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(m.time, "sleep"), mock.patch.object(m, "openat2_call", side_effect=call):
            threads = [threading.Thread(target=lookup, args=(path,)) for path in ("first", "second")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(3)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(results), 2, results)
        self.assertTrue(all("this read of /proc has spent its 1 s on EAGAIN" in result for result in results), results)
        self.assertLessEqual(len(calls), 6, calls)

    def test_parallel_process_pool_reads_multiple_processes_at_once(self) -> None:
        m = self.m
        original = m.read_whole
        gate = threading.Event()
        lock = threading.Lock()
        active, peak = [0], [0]

        def read(*args: Any, **kwargs: Any) -> Any:
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                if active[0] >= 2:
                    gate.set()
            try:
                if not gate.wait(3):
                    raise AssertionError("the pool did not overlap two process reads")
                return original(*args, **kwargs)
            finally:
                with lock:
                    active[0] -= 1

        scan = m.Scan()
        with mock.patch.object(m, "read_whole", side_effect=read):
            m.scan_host(scan, workers=2)
        self.assertGreaterEqual(peak[0], 2)
        self.assertLessEqual(peak[0], 2)
        self.assertEqual(scan.problems, [])

    def test_mapping_only_hold_is_not_skipped_after_other_process_paths(self) -> None:
        m = self.m
        with mock.patch.object(m, "read_maps", return_value=None):
            blind = self.read_snapshot(4)
        self.assertIsNone(blind.user_of(str(self.candidate)), "control: without maps this candidate is not held")
        scan = self.read_snapshot(4)
        self.assertEqual(scan.problems, [])
        self.assertIsNotNone(scan.user_of(str(self.candidate)))

    def test_equal_argument_names_in_distinct_roots_do_not_share_a_resolution(self) -> None:
        targets = []
        for pid, label in (("10001", "a"), ("20002", "b")):
            view = self.root / f"root-{label}"
            target = view / "data" / "held"
            target.parent.mkdir(parents=True)
            _ = target.write_text(label, encoding="utf-8")
            d = self.proc / pid
            for at in (d, d / "task" / pid):
                (at / "root").unlink()
                (at / "root").symlink_to(view)
            _ = (d / "cmdline").write_bytes(b"/data/held\0")
            targets.append(target)
        scan = self.read_snapshot(4)
        self.assertEqual(scan.problems, [])
        for target in targets:
            self.assertIsNotNone(scan.user_of(str(target)), str(target))

    def test_retargeted_argument_symlink_holds_both_resolutions(self) -> None:
        first, second = self.root / "first", self.root / "second"
        first.mkdir()
        second.mkdir()
        link = self.root / "link"
        link.symlink_to(first)
        d = self.proc / "10001"
        task = d / "task" / "10002"
        (task / "fd").mkdir(parents=True)
        (task / "fdinfo").mkdir()
        _ = (task / "stat").write_text("10002 (fixture) S 1 1 1\n", encoding="utf-8")
        (task / "cwd").symlink_to("/")
        (task / "root").symlink_to("/")
        _ = (d / "cmdline").write_bytes(os.fsencode(str(link)) + b"\0")
        original = self.m.Scan.hold_walked
        changed: list[bool] = []

        def resolve(scan: Any, cwd: int, root: int, text: str, thread: str,
                    hosts_of: Any = None, foreign: bool = False) -> None:
            original(scan, cwd, root, text, thread, hosts_of, foreign)
            if text == str(link) and not changed:
                link.unlink()
                link.symlink_to(second)
                changed.append(True)

        scan = self.m.Scan()
        with mock.patch.object(self.m.Scan, "hold_walked", autospec=True, side_effect=resolve):
            self.m.scan_host(scan, workers=4)
        scan.finish()
        self.assertTrue(changed)
        self.assertEqual(scan.problems, [])
        self.assertIsNotNone(scan.user_of(str(first)))
        self.assertIsNotNone(scan.user_of(str(second)))

    def test_retargeted_hardlink_alias_holds_both_parent_names(self) -> None:
        first, second = self.root / "first", self.root / "second"
        first.mkdir()
        second.mkdir()
        _ = (first / "held").write_text("x", encoding="utf-8")
        os.link(first / "held", second / "held")
        self.assertEqual(os.stat(first / "held").st_ino, os.stat(second / "held").st_ino)
        link = self.root / "link"
        link.symlink_to(first / "held")
        d = self.proc / "10001"
        task = d / "task" / "10002"
        (task / "fd").mkdir(parents=True)
        (task / "fdinfo").mkdir()
        _ = (task / "stat").write_text("10002 (fixture) S 1 1 1\n", encoding="utf-8")
        (task / "cwd").symlink_to("/")
        (task / "root").symlink_to("/")
        _ = (d / "cmdline").write_bytes(os.fsencode(str(link)) + b"\0")
        original = self.m.Scan.hold_walked
        changed: list[bool] = []

        def resolve(scan: Any, cwd: int, root: int, text: str, thread: str,
                    hosts_of: Any = None, foreign: bool = False) -> None:
            original(scan, cwd, root, text, thread, hosts_of, foreign)
            if text == str(link) and not changed:
                link.unlink()
                link.symlink_to(second / "held")
                changed.append(True)

        scan = self.m.Scan()
        with mock.patch.object(self.m.Scan, "hold_walked", autospec=True, side_effect=resolve):
            self.m.scan_host(scan, workers=4)
        scan.finish()
        self.assertTrue(changed)
        self.assertEqual(scan.problems, [])
        self.assertIsNotNone(scan.user_of(str(first)))
        self.assertIsNotNone(scan.user_of(str(second)))

    def test_deadline_with_process_reads_in_flight_makes_scan_incomplete(self) -> None:
        m = self.m
        clock = [100.0]
        entered, release = threading.Event(), threading.Event()
        original = m.read_whole
        lock = threading.Lock()
        started = [0]
        failures: list[str] = []

        def read(*args: Any, **kwargs: Any) -> Any:
            with lock:
                started[0] += 1
                if started[0] >= 2:
                    entered.set()
            if not release.wait(3):
                raise AssertionError("deadline control did not release a process read")
            return original(*args, **kwargs)

        def expire() -> None:
            if not entered.wait(3):
                failures.append("no process read started")
            clock[0] = 102.0
            release.set()

        scan = m.Scan()
        scan.ends = 101.0
        supervisor = threading.Thread(target=expire)
        with mock.patch.object(m.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(m, "read_whole", side_effect=read):
            supervisor.start()
            try:
                m.scan_host(scan, workers=2)
            finally:
                release.set()
                supervisor.join(4)
        self.assertFalse(supervisor.is_alive())
        self.assertEqual(failures, [])
        self.assertGreaterEqual(started[0], 2)
        self.assertTrue(scan.overran)
        self.assertEqual(scan.problems.count(m.SCAN_LATE), 1)


if __name__ == "__main__":
    _ = unittest.main()
