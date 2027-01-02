#!/usr/bin/env python3
"""Host tmux relaunch queue. The existing attention hook wakes it between turns."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast
from urllib.parse import unquote, urlsplit

ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
FILE_ID = re.compile(r"_(" + ID.pattern + r")\.jsonl$")
PROC = Path("/proc")
PODS = "01a27c74-ab7d-718f-b08c-01a5d5e21ec2"
LIMIT = 50_000_000
SCRIPTS = Path(__file__).resolve().parent
CONFIG_CONTEXT = re.compile(r"(?:^|/)(?:omp/config|agent/config\.scopes)\.([A-Za-z0-9_-]+)\.yml(?=$|:)")
NOT_CONTEXTS = frozenset({"local", "probe"})
JOBS = re.compile(rb"Backgrounded as job (bg_\d+)|Spawned agent `[^`]+` \(job `([^`]+)`\)")
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
VACATE_WAIT = 30.0


@dataclass(frozen=True)
class Process:
    pid: int
    name: str
    parent: int
    start: int


def process(pid: int) -> Process:
    raw = (PROC / str(pid) / "stat").read_text(errors="surrogateescape")
    name, tail = raw.split("(", 1)[1].rsplit(") ", 1)
    fields = tail.split()
    return Process(pid, name, int(fields[1]), int(fields[19]))


def processes() -> dict[int, Process]:
    result: dict[int, Process] = {}
    for path in PROC.iterdir():
        if path.name.isdecimal():
            try:
                proc = process(int(path.name))
                result[proc.pid] = proc
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
    return result


def ancestors(pid: int, procs: dict[int, Process]) -> list[int]:
    chain: list[int] = []
    while pid in procs and pid not in chain:
        chain.append(pid)
        pid = procs[pid].parent
    return chain


def environment(root: Path) -> dict[str, str]:
    return dict(item.split("=", 1) for item in os.fsdecode((root / "environ").read_bytes()).split("\0") if "=" in item)


def known_context(word: str) -> bool:
    """WORD names an omp context: a config.WORD.yml in the checkout's omp/ or in the private overlay's,
    which scripts/overlay-env.sh finds (shims/omp reads the same two places). config.local.yml and
    config.probe.yml are overlays of another kind."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", word) or word in NOT_CONTEXTS:
        return False
    dotfiles = os.environ.get("DOTFILES_DIR") or str(SCRIPTS.parent)
    name = f"omp/config.{word}.yml"
    if Path(dotfiles, name).is_file():
        return True
    found = subprocess.run(["sh", "-c", '. "$0"; dotfiles_overlay_file "$1"', str(SCRIPTS / "overlay-env.sh"), name],
                           env={**os.environ, "DOTFILES_DIR": dotfiles}, capture_output=True, check=False, timeout=10)
    return found.returncode == 0


def transcript(root: Path) -> tuple[str, Path | None]:
    writers: set[tuple[str, Path]] = set()
    for fd in (root / "fd").iterdir():
        try:
            path = fd.readlink()
            found = FILE_ID.search(path.name)
            if not found or not path.is_absolute():
                continue
            flags = re.search(r"^flags:\s*([0-7]+)", (root / "fdinfo" / fd.name).read_text(), re.M)
            if flags and int(flags[1], 8) & os.O_ACCMODE:
                fd_stat, path_stat = fd.stat(), path.stat()
                if (fd_stat.st_dev, fd_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino):
                    writers.add((found[1], path))
        except OSError:
            continue
    if len(writers) == 1:
        return next(iter(writers))
    return "-", None


@dataclass(frozen=True)
class Session:
    proc: Process
    sid: str
    path: Path | None
    home: str
    pane: str
    server: int
    socket: str
    context: str
    storage: str
    box: bool
    cwd: str

    def tmux(self, *args: str) -> str:
        binary = str(PROC / str(self.server) / "exe")
        return subprocess.run([binary, "-S", self.socket, *args], text=True, capture_output=True,
                              check=True, timeout=5).stdout


def identify(proc: Process) -> Session:
    root = PROC / str(proc.pid)
    env = environment(root)
    argv = os.fsdecode((root / "cmdline").read_bytes()).split("\0")
    if proc.name != "omp" or any(arg.startswith("__omp_worker_") for arg in argv):
        raise ValueError("not a root omp")
    if any(arg in {"--print", "-p", "--no-session"} or arg.startswith("--mode=") and arg != "--mode=tui"
           or arg == "--mode" and argv[index + 1] != "tui" for index, arg in enumerate(argv[:-1])):
        raise ValueError("not a persistent TUI")
    box = bool(env.get("AGENTBOX_RUNNER_PID") or env.get("AGENTBOX_BOX") or "docker-" in (root / "cgroup").read_text())
    sid, path = ("-", None) if box else transcript(root)
    if sid == "-":
        for index, arg in enumerate(argv):
            value = argv[index + 1] if arg in {"--resume", "-r", "--restore", "--session-id", "--session"} and index + 1 < len(argv) else arg.partition("=")[2]
            found = FILE_ID.search(value)
            if ID.fullmatch(value) or found:
                sid = found[1] if found else value
                break
    tmux = env.get("TMUX", "").rsplit(",", 2)
    server = int(tmux[1]) if len(tmux) == 3 and tmux[1].isdecimal() else 0
    named = cast(list[str], CONFIG_CONTEXT.findall(env.get("PI_CONFIG_FILES", "")))
    loaded = {word for word in named if word not in NOT_CONTEXTS}
    context = loaded.pop() if len(loaded) == 1 else env.get("OMP_CONTEXT", "")
    return Session(proc, sid, path, env.get("HOME", ""), env.get("TMUX_PANE", ""), server,
                   tmux[0] if server else "", context, env.get("OMP_SESSION_STORAGE", ""), box, os.readlink(root / "cwd"))


@dataclass(frozen=True)
class Snapshot:
    dev: int
    ino: int
    size: int
    mtime: int
    ctime: int


def snapshot(path: Path) -> Snapshot:
    st = path.stat()
    return Snapshot(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def walk_error(error: OSError) -> None:
    raise error


def tree_files(path: Path) -> Iterator[Path]:
    yield path
    tree = path.with_suffix("")
    if tree.is_symlink():
        raise ValueError("subagent directory is a symlink")
    for directory, dirs, names in os.walk(tree, onerror=walk_error) if tree.exists() else ():
        base = Path(directory)
        if any((base / name).is_symlink() for name in dirs):
            raise ValueError("subagent directory contains a symlink")
        for name in names:
            child = base / name
            if not stat.S_ISREG(child.lstat().st_mode):
                raise ValueError("subagent directory contains a non-regular file")
            yield child


def too_big(path: Path, limit: int) -> bool:
    size = 0
    for file in tree_files(path):
        size += file.stat().st_size
        if size > limit:
            return True
    return False


def tree_snapshot(path: Path) -> dict[Path, Snapshot]:
    return {file: snapshot(file) for file in tree_files(path) if file.suffix == ".jsonl"}


def entry(raw: bytes) -> dict[str, object]:
    data = cast(object, json.loads(raw))
    if not isinstance(data, dict):
        raise ValueError("invalid transcript entry")
    return cast(dict[str, object], data)


def message(e: object) -> dict[str, object]:
    return cast(dict[str, object], e) if isinstance(e, dict) else {}


def items(value: object) -> list[object]:
    if not isinstance(value, list):
        raise TypeError("not a JSON list")
    return cast(list[object], value)


def turn(path: Path) -> str:
    with path.open("rb") as stream:
        end = stream.seek(0, os.SEEK_END)
        start = max(0, end - 4_000_000)
        _ = stream.seek(start)
        if start:
            _ = stream.readline()
        tail = stream.read(end - stream.tell())
    if not tail.endswith(b"\n"):
        return "busy (incomplete transcript write)"
    for raw in reversed(tail.splitlines()):
        e = entry(raw)
        if e.get("type") == "custom_message" and e.get("startedTurn"):
            return "busy (turn starting)"
        if e.get("type") == "custom" and e.get("customType") == "tool_execution_start":
            return "tool call has not reached a finished turn"
        if e.get("type") == "message":
            m = message(e.get("message"))
            content = m.get("content")
            if isinstance(content, list) and any(message(item).get("type") == "toolCall" for item in cast(list[object], content)):
                return "tool call has not reached a finished turn"
            if m.get("role") == "assistant" and m.get("stopReason") in ("stop", "length", "error", "aborted"):
                return ""
            if m.get("stopReason") == "toolUse" or m.get("role") == "toolResult":
                return "tool call has not reached a finished turn"
            return "busy (turn has not ended)"
    return "unknown turn state"


def reported_ended(m: dict[str, object]) -> set[str] | None:
    """The jobs an omp 19 `wait` or `write proc://<id>/kill` result reports ended: the report takes each one's result
    (job-control.ts buildJobResult), so no async-result follows for it. None when M is no such report."""
    details = message(m.get("details"))
    report = details if m.get("toolName") == "wait" else message(details.get("proc"))
    if report.get("op") not in ("wait", "cancel") or not isinstance(report.get("jobs"), list):
        return None
    rows = {key: message(row).get("status") for row in items(report["jobs"]) if isinstance(key := message(row).get("id"), str)}
    ended = {key for key, status in rows.items() if status in ("completed", "failed", "cancelled")}
    # A kill of a job omp has already evicted reports no row for it, only "already_completed" (proc-protocol.ts).
    cancelled = report.get("cancelled")
    ended.update(key for row in (cast(list[object], cancelled) if isinstance(cancelled, list) else [])
                 if isinstance(key := message(row).get("id"), str) and key not in rows and message(row).get("status") == "already_completed")
    return ended


def ledger_pending(path: Path, start: int) -> bool:
    boot = next(int(line.split()[1]) for line in (PROC / "stat").read_text().splitlines() if line.startswith("btime "))
    since = boot + start / os.sysconf("SC_CLK_TCK") - 1
    pending: set[str] = set()
    with path.open("rb") as stream:
        for raw in stream:
            if b"async-result" in raw:
                e = entry(raw)
                if e.get("type") == "custom_message" and e.get("customType") == "async-result":
                    jobs = message(e.get("details")).get("jobs")
                    if isinstance(jobs, list):
                        for job in cast(list[object], jobs):
                            key = message(job).get("jobId")
                            if isinstance(key, str):
                                pending.discard(key)
                    continue
            if b'"async"' in raw or b'"op"' in raw or JOBS.search(raw):
                e = entry(raw)
                m = message(e.get("message"))
                if e.get("type") != "message" or m.get("role") != "toolResult":
                    continue
                ts = e.get("timestamp")
                if isinstance(ts, str) and datetime.fromisoformat(ts).timestamp() < since:
                    continue
                if (ended := reported_ended(m)) is not None:
                    # A report holds its jobs' output, which can quote any launch line: it starts no job.
                    pending -= ended
                    continue
                job = message(message(m.get("details")).get("async"))
                key = job.get("jobId")
                if job.get("state") == "running" and isinstance(key, str):
                    # omp 19's task call names its first job in jobId and, when it starts more, every job in jobIds.
                    more = job.get("jobIds")
                    pending.update(k for k in [key, *(cast(list[object], more) if isinstance(more, list) else [])] if isinstance(k, str))
                else:
                    pending.update(os.fsdecode(match[1] or match[2]) for match in JOBS.finditer(raw))
    return bool(pending)


def omp_join(*parts: str) -> Path:
    return Path(os.path.normpath("/".join(parts)))


def omp_root(env: dict[str, str], home: str) -> Path:
    value = env.get("OMP_CONFIG_ROOT", "").strip()
    if value == "~" or value.startswith(("~/", "~\\")):
        value = home + value[1:]
    return Path(os.path.normpath(value)) if os.path.isabs(value) else omp_join(home, env.get("PI_CONFIG_DIR") or ".omp")


def omp_xdg_state(env: dict[str, str], cwd: str) -> Path | None:
    value = env.get("XDG_STATE_HOME", "")
    path = Path(cwd, omp_join(value, "omp")) if value else None
    return path if path and os.path.exists(path) else None


def omp_19_daemon(env: dict[str, str], home: str, cwd: str) -> Path:
    if env.get("OMP_DAEMON_DIR"):
        return Path(os.path.normpath(os.path.join(cwd, env["OMP_DAEMON_DIR"])))
    return (omp_xdg_state(env, cwd) or omp_root(env, home)) / "run/daemon"


def owned_service(s: Session) -> str:
    """A live service the session owns dies with its omp when it lives on the session's lease, so a relaunch waits."""
    env = environment(PROC / str(s.proc.pid))
    daemon = str(omp_19_daemon(env, s.home, s.cwd))
    if not (Path(daemon) / "daemon.db").exists():
        return ""
    try:
        board = entry(subprocess.run(["omp", "ps", "--all", "--json"], capture_output=True, timeout=30, check=True,
                                     env={**os.environ, "OMP_DAEMON_DIR": daemon}).stdout)
        units = [message(u) for r in items(board["reports"]) for u in items(message(r)["units"])]
        owned = [u for u in units if u["kind"] == "proc" and u.get("owner") == s.sid]
        live = any(u["state"] not in ("exited", "failed") for u in owned)
        # With no daemon answering, omp ps reads the store and shows each live unit as exited by "daemon exited".
        unread = "daemon" not in board and any(u.get("exitReason") == "daemon exited" for u in owned)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return "jobs (owned service UNKNOWN: omp ps --all --json could not be read)"
    if unread and not live:
        return "jobs (owned service UNKNOWN: no omp daemon answered omp ps)"
    return "jobs (owned service)" if live else ""


def pane_pid(s: Session) -> int:
    raw = s.tmux("display-message", "-p", "-t", s.pane, "#{pid} #{pane_id} #{pane_pid} #{pane_dead}").split()
    if len(raw) != 4 or raw[:2] != [str(s.server), s.pane] or raw[3] != "0":
        raise ValueError("tmux pane identity changed")
    return int(raw[2])


def screen(s: Session) -> str:
    lines = s.tmux("capture-pane", "-p", "-t", s.pane).splitlines()
    bar = next((line.split("╭──", 1)[1].strip() for line in reversed(lines) if "╭──" in line), "")
    if re.search(r"⚙\s*[1-9]\d*", bar):
        return "jobs in omp status bar"
    if bar[:1] in tuple(SPINNER) or any(line.strip().startswith("Waiting for ") for line in lines):
        return "busy (omp status bar)"
    return "" if bar.startswith("π") else "unknown omp status bar"


def ancestors_live(pid: int) -> list[Process]:
    chain: list[Process] = []
    while pid > 0:
        node = process(pid)
        chain.append(node)
        pid = node.parent
    return chain


def child_pids(pid: int) -> set[int]:
    result: set[int] = set()
    for task in (PROC / str(pid) / "task").iterdir():
        try:
            result.update(map(int, (task / "children").read_text().split()))
        except (FileNotFoundError, ProcessLookupError):
            if task.exists():
                raise
    return result


def pane_chain(s: Session, pane: int) -> list[Process]:
    chain: list[Process] = []
    node = s.proc.pid
    while node > 0:
        state = process(node)
        if not chain and state != s.proc:
            break
        chain.append(state)
        if node == pane:
            return chain
        node = state.parent
    raise ValueError("tmux pane no longer owns omp")


def children(s: Session, pane: int) -> str:
    chain = pane_chain(s, pane)
    for index, node in enumerate(chain):
        expected: set[int] = {chain[index - 1].pid} if index else set()
        if child_pids(node.pid) - expected:
            return "children in pane process tree"
    return ""


def parse_process_identity(pair: str) -> tuple[int, int]:
    pid, start = pair.split(":")
    return int(pid), int(start)


def executable_identity(pid: int) -> tuple[int, int]:
    st = (PROC / str(pid) / "exe").stat()
    return st.st_dev, st.st_ino


def encode_chain(chain: list[Process]) -> str:
    """Each process of the pane chain, omp first: pid:start:dev:ino, its executable last."""
    return ",".join(f"{node.pid}:{node.start}:{dev}:{ino}" for node in chain
                    for dev, ino in [executable_identity(node.pid)])


def parse_chain_node(item: str) -> tuple[int, int, tuple[int, int] | None]:
    """pid:start:dev:ino, or pid:start from a worker started before 2026-12-24 09:00Z (dotfiles#833),
    which waits for its session to be idle and so can still run: that one gets no executable check."""
    pid, start, *exe = (int(field) for field in item.split(":"))
    if len(exe) == 2:
        return pid, start, (exe[0], exe[1])
    if exe:
        raise ValueError(f"bad pane chain entry {item!r}")
    return pid, start, None


VACANCY_STATUS = {"vacated": 0, "refused": 1, "changed": 3, "error": 4, "final": 5}


def check_vacated(encoded: str, wait: float = VACATE_WAIT) -> str:
    """Whether the host relaunch may respawn the pane of the omp it hung up.
    - "vacated": an empty read of the pane shell's children file, with its recorded start time and
      executable, and no job seen holding the terminal;
    - "refused", which scripts/agentbox looks at again for ~2.5 s: every child of the shell seen is a
      recorded launcher or runs in the shell's own process group, as a new interactive shell's
      startup children do (Ubuntu's /etc/bash.bashrc runs `$(groups)`: 5 of 32 relaunches under load
      were refused for it on 2026-12-24), or ended before it could be read; and the shell is an
      interactive bash with no command string, on the pane's terminal (interactive_shell);
    - "final", refused and not to be looked at again: a child in a process group of its own (as a
      command a person types under job control is), a job seen holding the terminal, a launcher
      that now runs another program, or a shell that is not such a bash;
    - "changed": the pane's shell is gone, exited, or another process.
    WAIT 0 is one look. A look observes processes at instants: a command that starts and ends
    between two observations is not seen, and a typed command seen in the shell's group before
    bash moves it to its own (at both reads, or at the first with none left at the second) is taken
    for a startup child."""
    exe, _, encoded_chain = encoded.partition(",")
    expected_exe = parse_process_identity(exe)
    old, *launchers = [parse_chain_node(item) for item in encoded_chain.split(",")]
    if not launchers:
        raise ValueError("the pane chain has no record of the pane")
    if (PROC / str(old[0])).exists():
        return "final"
    pane, start, _ = launchers[-1]
    try:
        return wait_vacated(pane, start, expected_exe, old, launchers, wait)
    except PaneChanged:
        return "changed"
    except (FileNotFoundError, ProcessLookupError):
        fields = stat_fields(pane)
        if fields is not None and fields[0] != "Z" and int(fields[19]) == start:
            raise
        return "changed"


class PaneChanged(Exception):
    pass


ENDED = (errno.ENOENT, errno.ESRCH)


def stat_fields(pid: int) -> list[str] | None:
    """The fields of /proc/PID/stat after the command name (state, ppid, process group, session,
    controlling terminal, the terminal's foreground process group, ..., start time at index 19), or
    None when the process has ended (ENOENT, ESRCH, or state X, whose process group reads as -1).
    Any other failure to read it fails the check."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as stream:
            raw = stream.read()
    except OSError as exc:
        if exc.errno in ENDED:
            return None
        raise
    fields = os.fsdecode(raw[raw.rfind(b") ") + 2:]).split()
    return None if fields[0] == "X" else fields


def shell_fields(pane: int, start: int) -> list[str]:
    """The pane's shell's stat fields, or PaneChanged when it is gone, exited, or another process."""
    fields = stat_fields(pane)
    if fields is None or fields[0] == "Z" or int(fields[19]) != start:
        raise PaneChanged
    return fields


def launcher_executable(pid: int, start: int, exe: tuple[int, int] | None) -> bool | None:
    """Whether the recorded launcher PID still runs its recorded executable; None when it has ended,
    or is ending: the kernel drops a process's executable (exit_mm) before it becomes a zombie
    (exit_notify), so /proc/PID/exe gives ENOENT while its stat still shows it running. Its stat is
    read after the executable, and another start time there means the pid now belongs to another
    process: ended, never "another program". EACCES, EPERM or any other error fails the check."""
    if exe is None:
        return True
    try:
        same: bool | None = executable_identity(pid) == exe
    except OSError as exc:
        if exc.errno not in ENDED:
            raise
        same = None
    fields = stat_fields(pid)
    if fields is None or fields[0] == "Z" or int(fields[19]) != start:
        return None
    return same


def interactive_shell(pane: int, fields: list[str]) -> bool:
    """Whether the pane's shell is an interactive bash with no command string, on the pane's terminal:
    bash with options only (no cluster containing c or s, no script operand; --rcfile and
    --init-file take a value), whose standard input and standard error are its controlling terminal.
    agent-new's `bash -ic '...; exec bash'`, the host respawn's `bash -i -c '...; exec bash -i'` and a
    login pane's `bash -lc '...; exec bash -l'` each exec one when omp's launcher returns, and none
    runs anything between. Only such a shell gives a command a person types a process group of
    its own; any other pane shell gets no second look. FIELDS: the shell's stat fields."""
    argv = os.fsdecode((PROC / str(pane) / "cmdline").read_bytes()).split("\0")[:-1]
    if not argv or argv[0] not in ("bash", "-bash"):
        return False
    rest = iter(argv[1:])
    for arg in rest:
        if arg in ("--rcfile", "--init-file"):
            _ = next(rest, None)
        elif not arg.startswith("-") or arg in ("-", "--") or not arg.startswith("--") and ("c" in arg[1:] or "s" in arg[1:]):
            return False
    terminal = int(fields[4])
    if terminal == 0:
        return False
    try:
        return all(os.stat(PROC / str(pane) / "fd" / fd).st_rdev == terminal for fd in ("0", "2"))
    except OSError:
        return False


def wait_vacated(pane: int, start: int, expected_exe: tuple[int, int], old: tuple[int, int, tuple[int, int] | None],
                 launchers: list[tuple[int, int, tuple[int, int] | None]], wait: float) -> str:
    known = {pid: (pid_start, pid_exe) for pid, pid_start, pid_exe in launchers[:-1]}
    recorded = {old[0]: old[1], **{pid: pid_start for pid, (pid_start, _) in known.items()}}
    ours: dict[str, str | None] = {}
    held = False
    deadline = time.monotonic() + wait

    def taken(tty: str, group: str) -> bool:
        """Whether the terminal's foreground group TTY is a job's: not the shell's, not omp's chain's, and
        not -1 (no terminal, or no foreground group on it: nothing holds it). One of omp's chain's
        groups counts as ours only while its leader is the process remembered for it, or while the
        group is empty: its number is given out again once its last member is gone, and a reused
        group can outlive its own leader."""
        if tty == group or not tty.isdecimal():
            return False
        starts: list[str | None] = [str(recorded[int(tty)])] if int(tty) in recorded else []
        if tty in ours:
            starts.append(ours[tty])
        if not starts:
            return True
        leader = stat_fields(int(tty))
        if leader is not None:
            return leader[19] not in starts
        try:
            os.killpg(int(tty), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True

    def refuse(group: str) -> str:
        """A refusal, looked at again only for an interactive bash on its terminal. The shell's stat,
        read for that, is one more foreground sample."""
        fields = shell_fields(pane, start)
        if taken(fields[5], group):
            return "final"
        return "refused" if interactive_shell(pane, fields) else "final"

    while True:
        first = shell_fields(pane, start)
        group = first[2]
        listed = child_pids(pane)
        foreign = final = False
        alive: list[int] = []
        shared: dict[int, str] = {}
        for pid in listed:
            fields = stat_fields(pid)
            if pid in known and (fields is None or fields[1] != str(pane)):
                continue
            if fields is None or fields[1] != str(pane):
                foreign = True
                continue
            if pid in known and int(fields[19]) == known[pid][0]:
                if fields[2] not in ours:
                    leader = fields if fields[2] == str(pid) else stat_fields(int(fields[2]))
                    ours[fields[2]] = leader[19] if leader is not None else None
                if fields[0] == "Z":
                    continue
                same = launcher_executable(pid, *known[pid])
                if same is None:
                    continue
                if same:
                    alive.append(pid)
                    continue
            foreign = True
            if fields[2] != group:
                final = True
            else:
                shared[pid] = fields[19]
        samples = [first[5], shell_fields(pane, start)[5]]
        if shared and not final:
            time.sleep(0.05)
            samples.append(shell_fields(pane, start)[5])
            for pid, pid_start in shared.items():
                fields = stat_fields(pid)
                if fields is not None and fields[19] == pid_start and fields[1] == str(pane) and fields[2] != group:
                    final = True
            samples.append(shell_fields(pane, start)[5])
        held = held or any(taken(tty, group) for tty in samples)
        if final or held:
            return "final"
        if foreign:
            return refuse(group)
        if not listed:
            return "vacated" if executable_identity(pane) == expected_exe else refuse(group)
        pending = set(alive)
        while pending:
            pid = pending.pop()
            if pid in known and pid not in alive:
                fields = stat_fields(pid)
                if fields is not None and fields[0] != "Z" and int(fields[19]) == known[pid][0]:
                    if launcher_executable(pid, *known[pid]) is False:
                        return "final"
            try:
                pending.update(child_pids(pid))
            except (FileNotFoundError, ProcessLookupError):
                continue
        if time.monotonic() >= deadline:
            return refuse(group)
        time.sleep(0.02)


def eligible(s: Session, limit: int) -> str:
    if s.box:
        return "box session"
    if s.storage == "sql":
        return "already SQL"
    if s.path is None:
        return "unknown writable transcript"
    if not s.server or not s.socket or not re.fullmatch(r"%\d+", s.pane):
        return "not in a tmux pane"
    if not known_context(s.context):
        return "unknown omp context"
    if too_big(s.path, limit):
        return f"over {limit / 1_000_000:g} MB (transcript and subagents)"
    return ""


def tree_work(s: Session, paths: dict[Path, Snapshot]) -> str:
    for path in paths:
        if path != s.path:
            reason = turn(path)
            if reason:
                return f"subagent {reason} ({path.name})"
        if ledger_pending(path, s.proc.start):
            return ("" if path == s.path else "subagent ") + "jobs in transcript without a completion"
    return ""


@dataclass(frozen=True)
class Guard:
    snap: Snapshot
    pane: int


def probe(s: Session) -> tuple[Guard | None, str]:
    assert s.path is not None
    snap = snapshot(s.path)
    pane = pane_pid(s)
    reason = turn(s.path) or screen(s) or children(s, pane)
    if not reason:
        tree = tree_snapshot(s.path)
        reason = tree_work(s, tree)
        if not reason and tree_snapshot(s.path) != tree:
            reason = "changed subagent transcript while checking idle"
    reason = reason or owned_service(s)
    if not reason and snapshot(s.path) != snap:
        reason = "changed transcript while checking idle"
    return (None, reason) if reason else (Guard(snap, pane), "")


def requests() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "omp-relaunch"


def read_request(path: Path) -> tuple[int, int, int] | None:
    try:
        pid, start, limit = map(int, path.read_text().split())
    except FileNotFoundError:
        return None
    return pid, start, limit


def note(sid: str, text: str) -> None:
    print(f"{datetime.now().astimezone().isoformat()} {sid} {text}", flush=True)


def open_pid(s: Session) -> int:
    pidfd = os.pidfd_open(s.proc.pid)
    try:
        if process(s.proc.pid) == s.proc:
            return pidfd
    except OSError:
        os.close(pidfd)
        raise
    os.close(pidfd)
    raise ValueError("omp PID was reused")


def wait_pid(pidfd: int, milliseconds: int) -> bool:
    poll = select.poll()
    poll.register(pidfd, select.POLLIN)
    return bool(poll.poll(milliseconds))


def replace(s: Session, guard: Guard, pidfd: int, tree: dict[Path, Snapshot]) -> str:
    assert s.path is not None
    reason = turn(s.path)
    if reason.startswith("tool call"):
        return reason
    if transcript(PROC / str(s.proc.pid)) != (s.sid, s.path):
        return "omp switched sessions since idle observation"
    if snapshot(s.path) != guard.snap:
        return "changed transcript since idle observation"
    if reason:
        return reason
    if pane_pid(s) != guard.pane:
        return "pane changed since idle observation"
    reason = screen(s) or children(s, guard.pane)
    if reason:
        return reason
    if tree_snapshot(s.path) != tree or snapshot(s.path) != guard.snap:
        return "changed transcript tree during final checks"
    signal.pidfd_send_signal(pidfd, signal.SIGHUP)
    if not wait_pid(pidfd, 180_000):
        raise ValueError("omp did not exit after SIGHUP; did not respawn the pane")
    return ""


def sessions(*, all_homes: bool = False) -> list[Session]:
    procs = processes()
    result: list[Session] = []
    for p in procs.values():
        if p.name != "omp" or any(procs[pid].name == "omp" for pid in ancestors(p.parent, procs)):
            continue
        try:
            s = identify(p)
        except PermissionError:
            root = PROC / str(p.pid)
            try:
                box = "docker-" in (root / "cgroup").read_text()
            except OSError:
                box = False
            if all_homes and box:
                result.append(Session(p, "-", None, "", "", 0, "", "", "", True, ""))
            continue
        except (OSError, ValueError):
            continue
        if all_homes or s.home == os.environ.get("HOME"):
            result.append(s)
    return sorted(result, key=lambda s: (s.sid == PODS, s.sid, s.proc.pid))


@contextmanager
def host_lock() -> Generator[None]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as lock:
        while True:
            try:
                lock.bind(f"\0omp-host-relaunch-{os.getuid()}")
                break
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise
                time.sleep(0.1)
        yield


LEASE_QUERY = """
BEGIN READ ONLY;
SELECT 1 FROM public.omp_session_leases
WHERE session_id = :'sid' AND host = :'host' AND pid = :'pid'::integer
  AND acquired_at >= :'not_before'::bigint
  AND abs(heartbeat_at - extract(epoch FROM clock_timestamp()) * 1000) < 30000;
COMMIT;
"""


def lease_connection(route: str) -> dict[str, str]:
    url = urlsplit(Path(route).read_text().strip())
    if (url.scheme != "postgres" or url.hostname != "127.0.0.1" or url.port != 5432
            or not url.username or url.password is not None or url.path != "/omp_sessions"
            or url.query != "sslmode=disable" or url.fragment):
        raise ValueError("replacement does not use the passwordless host session database")
    return {
        "PATH": os.environ.get("PATH", os.defpath), "HOME": os.environ["HOME"],
        "PGHOST": "127.0.0.1", "PGPORT": "5432", "PGDATABASE": "omp_sessions",
        "PGUSER": unquote(url.username), "PGSSLMODE": "disable",
        "PGCONNECT_TIMEOUT": "3", "PGPASSFILE": "/dev/null",
    }


def sql_lease(sid: str, proc: Process, timeout: float) -> bool:
    env = environment(PROC / str(proc.pid))
    route = env.get("OMP_SESSION_SQL_DSN_FILE")
    if env.get("OMP_SESSION_STORAGE") != "sql" or not route:
        return False
    boot = next(int(line.split()[1]) for line in (PROC / "stat").read_text().splitlines() if line.startswith("btime "))
    not_before = int((boot + proc.start / os.sysconf("SC_CLK_TCK")) * 1000)
    result = subprocess.run(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", f"sid={sid}",
         "-v", f"host={socket.gethostname()}", "-v", f"pid={proc.pid}", "-v", f"not_before={not_before}"],
        input=LEASE_QUERY, env=lease_connection(route),
        text=True, capture_output=True, timeout=timeout,
    )
    return result.returncode == 0 and result.stdout.strip() == "1" and process(proc.pid) == proc


def replacement_state(s: Session, pane: int, seen: set[tuple[int, int]]) -> str:
    pending = [pane]
    while pending:
        pid = pending.pop()
        try:
            candidate = process(pid)
            if candidate.name == "omp" and candidate.start >= s.proc.start:
                seen.add((pid, candidate.start))
                current = identify(candidate)
                if (current.sid, current.server, current.pane) == (s.sid, s.server, s.pane) and sql_lease(s.sid, candidate, 4):
                    return "holds SQL lease"
            pending.extend(child_pids(pid))
        except (FileNotFoundError, ProcessLookupError, subprocess.TimeoutExpired):
            continue
    argv = (PROC / str(pane) / "cmdline").read_bytes().split(b"\0")
    if argv == [b"bash", b"-i", b""] and not child_pids(pane) and all_exited(seen):
        return "exited"
    return ""


def all_exited(seen: set[tuple[int, int]]) -> bool:
    for pid, start in seen:
        try:
            if process(pid).start == start:
                return False
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return False
    return True


def pane_gone(s: Session) -> bool:
    try:
        _ = (PROC / str(s.server) / "exe").readlink()
    except (FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return False
    try:
        panes = [line.split() for line in s.tmux("list-panes", "-a", "-F", "#{pid} #{pane_id} #{pane_dead}").splitlines()]
    except (OSError, subprocess.SubprocessError):
        return False
    return (bool(panes) and all(len(row) == 3 and row[0] == str(s.server) for row in panes)
            and not any(row[1] == s.pane and row[2] != "1" for row in panes))


def wait_replacement(s: Session, old_pane: int) -> bool:
    deadline = time.monotonic() + 120
    timed_out = False
    seen: set[tuple[int, int]] = set()
    while True:
        if not timed_out and time.monotonic() >= deadline:
            note(s.sid, f"failed: pane {s.pane} replacement did not confirm its SQL lease; holding the relaunch lock")
            timed_out = True
        try:
            pane = pane_pid(s)
            state = replacement_state(s, pane, seen) if pane != old_pane else ""
        except (OSError, ValueError, subprocess.SubprocessError):
            state = "exited" if pane_gone(s) and all_exited(seen) else ""
        if state:
            if timed_out:
                note(s.sid, f"pane {s.pane} replacement {state}; releasing relaunch lock")
            elif state == "exited":
                note(s.sid, f"failed: pane {s.pane} replacement exited without confirming its SQL lease")
            return not timed_out and state == "holds SQL lease"
        time.sleep(0.25)


def worker(pid: int, start: int, snap: Snapshot, pane: int, hook: int, limit: int) -> None:
    if hook:
        try:
            hook_fd = os.pidfd_open(hook)
        except ProcessLookupError:
            pass
        else:
            try:
                _ = wait_pid(hook_fd, 2_000)
            finally:
                os.close(hook_fd)
    s = identify(process(pid))
    if s.proc.start != start or read_request(requests() / s.sid) != (pid, start, limit) or s.path is None:
        return
    if s.home != os.environ.get("HOME"):
        return
    initial_tree = tree_snapshot(s.path)
    note(s.sid, "waiting for relaunch lock")
    with (requests() / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with host_lock():
            if not perform_relaunch(s, Guard(snap, pane), initial_tree, limit):
                return
    if s.sid != PODS and (requests() / PODS).is_file():
        for last in sessions():
            request = read_request(requests() / PODS)
            if last.sid == PODS and request and request[:2] == (last.proc.pid, last.proc.start) and not eligible(last, request[2]):
                guard, _ = probe(last)
                if guard is not None:
                    detach(last, guard, 0, request[2])


def perform_relaunch(s: Session, guard: Guard, tree: dict[Path, Snapshot], limit: int) -> bool:
    assert s.path is not None
    request = requests() / s.sid
    if read_request(request) != (s.proc.pid, s.proc.start, limit):
        return False
    if s.sid == PODS and any(ID.fullmatch(p.name) and p.name != PODS for p in requests().iterdir()):
        note(s.sid, "skip: ordered after other requested sessions")
        return False
    if reason := eligible(s, limit):
        note(s.sid, f"skip: {reason}")
        request.unlink(missing_ok=True)
        return True
    fd = open_pid(s)
    try:
        if reason := tree_work(s, tree):
            note(s.sid, f"skip: {reason}")
            return False
        if reason := owned_service(s):
            note(s.sid, f"skip: {reason}")
            return False
        chain = encode_chain(pane_chain(s, guard.pane))
        pane_dev, pane_inode = executable_identity(guard.pane)
        if reason := replace(s, guard, fd, tree):
            note(s.sid, f"skip: {reason}")
            return False
        request.unlink(missing_ok=True)
        encoded = f"{pane_dev}:{pane_inode},{chain}"
        try:
            _ = subprocess.run(["bash", str(SCRIPTS / "agentbox"), "relaunch", "--host-respawn", s.sid,
                                s.socket, str(s.server), s.pane, str(guard.pane), s.cwd, s.context,
                                str(s.path), encoded], check=True, timeout=120)
            confirmed = wait_replacement(s, guard.pane)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            note(s.sid, f"failed: {exc}")
        else:
            if confirmed:
                note(s.sid, "relaunched")
        return True
    finally:
        os.close(fd)


def detach(s: Session, guard: Guard, hook: int, limit: int) -> None:
    snap = guard.snap
    args = [sys.executable, str(Path(__file__).resolve()), "--worker", *map(str, (
        s.proc.pid, s.proc.start, snap.dev, snap.ino, snap.size, snap.mtime, snap.ctime, guard.pane, hook, limit))]
    with (requests() / "relaunch.log").open("a") as log:
        _ = subprocess.run(["setsid", "--fork", *args], stdin=subprocess.DEVNULL, stdout=log, stderr=log, check=True)


def attention(line: str) -> None:
    e = entry(os.fsencode(line))
    sid, pane, server, stamp = (e.get(key) for key in ("session", "pane", "server", "stamp"))
    if not isinstance(sid, str) or not ID.fullmatch(sid) or not isinstance(stamp, int):
        return
    request = read_request(requests() / sid)
    if request is None:
        return
    pid, start, limit = request
    s = identify(process(pid))
    if s.proc.start != start or (s.sid, s.pane, str(s.server)) != (sid, pane, server) or not s.path:
        return
    snap = snapshot(s.path)
    if reason := turn(s.path):
        note(sid, f"skip: {reason}")
        return
    if snap.mtime >= (stamp + 1) * 1_000_000:
        note(sid, "skip: changed transcript after attention event")
        return
    chain = [node.pid for node in ancestors_live(os.getpid())]
    hook = chain[chain.index(pid) - 1] if pid in chain[1:] else 0
    detach(s, Guard(snap, pane_pid(s)), hook, limit)


def command(sid: str | None, *, all_sessions: bool, dry_run: bool) -> int:
    limit = int(os.environ.get("OMP_RELAUNCH_MAX_BYTES", LIMIT))
    if limit < 1:
        raise ValueError("OMP_RELAUNCH_MAX_BYTES must be positive")
    selected = [s for s in sessions(all_homes=dry_run) if all_sessions or s.sid == sid]
    if not selected:
        print("unknown: no matching omp sessions", file=sys.stderr)
        return 1
    counts = Counter(s.sid for s in selected)
    results: dict[Session, str] = {}
    queued: list[Session] = []
    for s in selected:
        try:
            reason = eligible(s, limit)
            if not reason and counts[s.sid] != 1:
                reason = "duplicate session ID"
            if reason:
                results[s] = f"skip: {reason}"
            elif dry_run:
                _, why = probe(s)
                results[s] = f"skip: {why}" if why else "would relaunch"
            else:
                queued.append(s)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            results[s] = f"skip: could not verify ({exc})"
    if queued:
        requests().mkdir(mode=0o700, exist_ok=True)
        with (requests() / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for s in queued:
                path = requests() / s.sid
                tmp = requests() / f".{s.sid}.{os.getpid()}"
                _ = tmp.write_text(f"{s.proc.pid} {s.proc.start} {limit}\n")
                _ = tmp.replace(path)
        for s in queued:
            try:
                guard, why = probe(s)
                if guard is not None:
                    detach(s, guard, 0, limit)
                results[s] = f"queued: {why or 'idle'}"
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                results[s] = f"queued: could not verify ({exc})"
    print("SESSION\tPID\tPANE\tRELAUNCH")
    for s in selected:
        print(f"{s.sid}\t{s.proc.pid}\t{s.pane or '-'}\t{results[s]}")
    return 0


def vacancy(args: list[str]) -> str:
    """--check-vacated CHAIN [WAIT]: any failure is "error", which scripts/agentbox refuses at once:
    a check that failed is never looked at again (a one-time /proc read error, a malformed chain)."""
    try:
        if len(args) not in (1, 2) or len(args) == 2 and not re.fullmatch(r"\d{1,3}(\.\d{1,3})?", args[1]):
            raise ValueError(f"usage: --check-vacated CHAIN [WAIT], WAIT in seconds: {args!r}")
        return check_vacated(args[0], *(float(wait) for wait in args[1:]))
    except Exception as exc:  # noqa: BLE001
        print(f"agentbox relaunch: vacancy check failed: {exc!r}", file=sys.stderr)
        return "error"


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="agentbox relaunch",
        description=__doc__,
        epilog=(
            "Set OMP_RELAUNCH_MAX_BYTES to override the 50,000,000-byte limit "
            "on the transcript and its subagents. Requests and the relaunch log live "
            "in $XDG_RUNTIME_DIR/omp-relaunch. In --all, the PODS session goes last. "
            "The final idle check and SIGHUP cannot be atomic. The launcher uses "
            "--restore to recover a newly interrupted turn; it cannot guarantee "
            "exactly-once execution of a tool interrupted by the signal."
        ),
    )
    targets = parser.add_mutually_exclusive_group(required=True)
    _ = targets.add_argument("session", nargs="?", help="full session UUID")
    _ = targets.add_argument("--all", action="store_true", help="consider every local omp session")
    _ = parser.add_argument("--dry-run", action="store_true", help="report eligibility without writing or signaling")
    try:
        if sys.argv[1:2] == ["--check-vacated"]:
            return VACANCY_STATUS[vacancy(sys.argv[2:])]
        if len(sys.argv) == 3 and sys.argv[1] == "--attention":
            try:
                attention(sys.argv[2])
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                print(f"attention relaunch skipped: {exc}", file=sys.stderr)
            return 0
        if len(sys.argv) == 3 and sys.argv[1] == "--omp-daemon":
            env = environment(Path(sys.argv[2]))
            print(omp_19_daemon(env, env.get("HOME") or str(Path.home()), os.readlink(Path(sys.argv[2]) / "cwd")))
            return 0
        if len(sys.argv) == 12 and sys.argv[1] == "--worker":
            pid, start, dev, ino, size, mtime, ctime, pane, hook, limit = map(int, sys.argv[2:])
            worker(pid, start, Snapshot(dev, ino, size, mtime, ctime), pane, hook, limit)
            return 0
        args = parser.parse_args()
        sid = cast(str | None, args.session)
        if sid and not ID.fullmatch(sid):
            parser.error("session must be a full UUID")
        return command(sid, all_sessions=cast(bool, args.all), dry_run=cast(bool, args.dry_run))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"agentbox relaunch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
