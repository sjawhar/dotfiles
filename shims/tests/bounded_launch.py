#!/usr/bin/env python3
"""BoundedTestCase.launch: how a shim test that runs a shim, jj or a caller's bash line starts a command bounded, in a
cgroup of its own under a task limit, a memory limit and a timeout, with exactly the environment the test gives it."""
from __future__ import annotations

import itertools
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AGENT_MARKERS = (
    "OMP_SESSION_ID", "PI_SESSION_FILE", "PI_TOOL_BRIDGE_URL", "AGENTBOX_SESSION", "CLAUDECODE",
    "ENVOY_SESSION_ID", "AGENT_SHIM_AGENT", "LEGION_ROLE", "LEGION_TREE", "LEGION_CONTROLLER",
    "LEGION_DAEMON_URL", "SSH_CONNECTION", "SSH_TTY", "TMUX", "AGENT_SHIM_PERSON",
)
TASK_LIMIT = 1024 + 4 * (os.cpu_count() or 1)
MEMORY_LIMIT = "4G"
BOX_SCOPE_RUNNER = str(ROOT / "shims" / "systemd-run")
BOX_OOM_REPORT = re.compile(r"^shims/systemd-run: oom_kill=[1-9][0-9]* in ", re.MULTILINE)
SCOPE_NUMBERS = itertools.count()
LAUNCH_TIMEOUT = 120
SCOPE_RESULT_DEADLINE = 30


def base_environment(*dropped: str) -> dict[str, str]:
    """os.environ without the agent markers, the PI_/LEGION_/GIT_CONFIG_ variables, shims/git's DOTFILES_GIT_SHIM (a
    suite run under a git, from a hook or `git rebase -x`, would start each case with that git's hop count), and
    DROPPED."""
    return {
        name: value
        for name, value in os.environ.items()
        if name not in AGENT_MARKERS and name not in dropped and name != "DOTFILES_GIT_SHIM"
        and not name.startswith(("PI_", "LEGION_", "GIT_CONFIG_"))
    }


def write_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


@lru_cache(maxsize=1)
def scope_runner() -> str:
    """The systemd-run that puts a command in a transient cgroup of its own: the first one past shims/ on PATH, except
    in an agent box, where the host's user manager cannot adopt a box's process and shims/systemd-run makes the cgroup
    under the box's delegated root instead. The shim's own lookup costs about 0.3 s a call on the host, the real one
    0.015 s."""
    if os.environ.get("AGENTBOX_BOX") or Path("/etc/agentbox-identity").exists():
        return BOX_SCOPE_RUNNER
    shims = (ROOT / "shims").resolve()
    entries = [entry for entry in os.environ.get("PATH", os.defpath).split(os.pathsep) if entry]
    found = shutil.which("systemd-run", path=os.pathsep.join(entry for entry in entries if Path(entry).resolve() != shims))
    if found is None:
        raise RuntimeError("no systemd-run past shims/ on PATH, so no command can run under a task limit of its own")
    return found


def command_cgroup(pid: int) -> Path | None:
    """The cgroup v2 directory PID is in, unless it is this process's own cgroup or one that holds it: the one cgroup
    launch may kill whole."""
    def cgroup_of(name: str) -> Path | None:
        try:
            lines = Path(f"/proc/{name}/cgroup").read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        unified = [line.removeprefix("0::") for line in lines if line.startswith("0::")]
        return Path("/sys/fs/cgroup" + unified[0]) if unified else None

    target, own = cgroup_of(str(pid)), cgroup_of("self")
    if target is None or own is None or target == own or target in own.parents:
        return None
    return target


class BoundedTestCase(unittest.TestCase):
    """A private scratch root per test, and the one bounded way a test starts a command."""

    def setUp(self) -> None:
        super().setUp()
        self.task_limit = TASK_LIMIT
        self.memory_limit = MEMORY_LIMIT
        self.scope_result_deadline: float = SCOPE_RESULT_DEADLINE
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def private_home(self) -> None:
        """self.home, self.xdg and self.tmpdir: a HOME, XDG_CONFIG_HOME and TMPDIR of the test's own."""
        self.home, self.xdg, self.tmpdir = (self.root / name for name in ("home", "xdg", "tmp"))
        for directory in (self.home, self.xdg, self.tmpdir):
            directory.mkdir()

    def launch(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        input: str | bytes | None = None,
        text: bool = True,
        timeout: float = LAUNCH_TIMEOUT,
    ) -> subprocess.CompletedProcess:
        """ARGV with exactly the environment ENV (this process's when None), in a session and process group of its own
        and in a cgroup of its own whose task limit is self.task_limit and whose memory limit is self.memory_limit
        (MEMORY_LIMIT unless a test sets it), with OOMPolicy=kill, stdin /dev/null unless INPUT is given. A command
        that outlives TIMEOUT fails the test after its whole cgroup and process group are killed, descendants holding
        its pipes included. A command a signal ended fails the test as past the memory limit when its cgroup recorded
        an OOM kill: on the host the scope's Result=oom-kill, which the user manager may record only after the command
        ended (scope_result waits for the scope's end), in a box the shim's
        BOX_OOM_REPORT line. Any signal, not only SIGKILL: on the host an OOM kill ends the command by the kernel's
        group kill (memory.oom.group, SIGKILL) or by the user manager's stop of the unit (OOMPolicy=kill, SIGTERM),
        whichever reaches it first. Under 8 parallel runs on sami-devbox on 2026-11-25 the SIGTERM came first in 6 of
        80, and such a run, read as no kill at all, passed as a normal end. A command killed by SIGKILL with no OOM
        kill fails the test too. In a box shims/systemd-run ends by SIGKILL only after such an OOM kill and passes
        every other status through, so a SIGKILL with no OOM kill reads as 137 there, the same as an exit of 137:
        launch fails a box run that returns 137 too, naming both."""
        if "=" in os.fspath(argv[0]):
            raise ValueError(f"env would read {argv[0]!r} as a variable, not a command")
        environment = os.environ if env is None else env
        environment = {"KNIVES_GH_CALL_LOG_DIR": str(self.root / "gh-call-records"), **environment}
        runner = scope_runner()
        unit = None if runner == BOX_SCOPE_RUNNER else f"test-shims-{os.getpid()}-{next(SCOPE_NUMBERS)}"
        command = [
            runner, "--user", "--scope", "--quiet", *(["--collect"] if unit is None else [f"--unit={unit}"]),
            f"--description=shims test {Path(os.fspath(argv[0])).name}", "-p", f"TasksMax={self.task_limit}",
            "-p", f"MemoryMax={self.memory_limit}", "-p", "MemorySwapMax=0", "-p", "OOMPolicy=kill", "--",
            "/usr/bin/env", "-i", *(f"{name}={value}" for name, value in environment.items()), *argv,
        ]
        process = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=text,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            cgroup = command_cgroup(process.pid)
            if cgroup is not None and (cgroup / "cgroup.kill").exists():
                (cgroup / "cgroup.kill").write_text("1", encoding="ascii")
            os.killpg(process.pid, signal.SIGKILL)
            _, stderr = process.communicate(timeout=30)
            self.scope_result(unit)
            self.fail(f"{argv[0]} ran past {timeout} s; its cgroup and process group were killed: {stderr!r}")
        if process.returncode < 0:
            said = stderr if isinstance(stderr, str) else (stderr or b"").decode("utf-8", errors="replace")
            if self.scope_result(unit) == "oom-kill" or BOX_OOM_REPORT.search(said):
                self.fail(f"{argv[0]} ran past MemoryMax={self.memory_limit}, and its cgroup's OOM policy killed the "
                          f"whole command (signal {-process.returncode}): {stderr!r}")
            if process.returncode == -signal.SIGKILL:
                self.fail(f"{argv[0]} was killed by SIGKILL, and its cgroup recorded no OOM kill: {stderr!r}")
        if runner == BOX_SCOPE_RUNNER and process.returncode == 137:
            self.fail(f"{argv[0]} exited 137 (SIGKILL, or the command exited 137), and its cgroup recorded no OOM "
                      f"kill: {stderr!r}")
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)

    def scope_result(self, unit: str | None) -> str | None:
        """The Result systemd recorded for launch's host scope UNIT (`oom-kill` after an OOM kill), its failed state then
        reset so the unit does not stay loaded; None in a box, where launch names no unit. It reads until a read shows
        the scope ended (inactive or failed), when its Result is final and a reset clears it for good, or until
        self.scope_result_deadline s (SCOPE_RESULT_DEADLINE) have passed, and gives the Result of its last read."""
        if unit is None:
            return None
        deadline = time.monotonic() + self.scope_result_deadline
        while True:
            shown = subprocess.run(["systemctl", "--user", "show", f"{unit}.scope", "--property=ActiveState,Result"],
                                   capture_output=True, text=True, timeout=60, check=False)
            state = {name: value for name, _, value in (line.partition("=") for line in shown.stdout.splitlines())}
            if state.get("ActiveState") in ("inactive", "failed") or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        subprocess.run(["systemctl", "--user", "reset-failed", f"{unit}.scope"], capture_output=True, timeout=60,
                       check=False)
        return state.get("Result") or None
