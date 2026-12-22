#!/usr/bin/env python3
"""Host tmux relaunch queue. The existing attention hook wakes it between turns."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import select
import signal
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
FILE_ID = re.compile(r"_(" + ID.pattern + r")\.jsonl$")
PROC = Path("/proc")
PODS = "01a27c74-ab7d-718f-b08c-01a5d5e21ec2"
LIMIT = 50_000_000
SCRIPTS = Path(__file__).resolve().parent
JOBS = re.compile(rb"Backgrounded as job (bg_\d+)|Spawned agent `[^`]+` \(job `([^`]+)`\)")
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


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
        # SQL and boxed processes may not expose a writable transcript on the host.
        for index, arg in enumerate(argv):
            value = argv[index + 1] if arg in {"--resume", "-r", "--restore", "--session-id", "--session"} and index + 1 < len(argv) else arg.partition("=")[2]
            found = FILE_ID.search(value)
            if ID.fullmatch(value) or found:
                sid = found[1] if found else value
                break
    tmux = env.get("TMUX", "").rsplit(",", 2)
    server = int(tmux[1]) if len(tmux) == 3 and tmux[1].isdecimal() else 0
    context = env.get("OMP_CONTEXT", "")
    if not context:
        scopes = re.findall(r"(?:^|/)config\.scopes\.(theorem|personal)\.yml(?:$|:)", env.get("PI_CONFIG_FILES", ""))
        if len(set(scopes)) == 1:
            context = cast(str, scopes[0])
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


def too_big(path: Path, limit: int) -> bool:
    size = path.stat().st_size
    tree = path.with_suffix("")
    if tree.is_symlink():
        raise ValueError("subagent directory is a symlink")
    for directory, dirs, names in os.walk(tree, onerror=walk_error) if tree.exists() else ():
        if any((Path(directory) / name).is_symlink() for name in dirs):
            raise ValueError("subagent directory contains a symlink")
        for name in names:
            size += (Path(directory) / name).stat().st_size
            if size > limit:
                return True
    return size > limit


def entry(raw: bytes) -> dict[str, object]:
    data = cast(object, json.loads(raw))
    if not isinstance(data, dict):
        raise ValueError("invalid transcript entry")
    return cast(dict[str, object], data)


def message(e: object) -> dict[str, object]:
    return cast(dict[str, object], e) if isinstance(e, dict) else {}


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


def ledger_pending(path: Path, start: int) -> bool:
    boot = next(int(line.split()[1]) for line in (PROC / "stat").read_text().splitlines() if line.startswith("btime "))
    since = boot + start / os.sysconf("SC_CLK_TCK") - 1  # btime has only whole seconds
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
            elif b'"async"' in raw or JOBS.search(raw):
                e = entry(raw)
                m = message(e.get("message"))
                if e.get("type") != "message" or m.get("role") != "toolResult":
                    continue
                ts = e.get("timestamp")
                if isinstance(ts, str) and datetime.fromisoformat(ts).timestamp() < since:
                    continue
                job = message(message(m.get("details")).get("async"))
                key = job.get("jobId")
                if job.get("state") == "running" and isinstance(key, str):
                    pending.add(key)
                else:
                    pending.update(os.fsdecode(match[1] or match[2]) for match in JOBS.finditer(raw))
    return bool(pending)


def owned_service(s: Session) -> bool:
    # The same registry that agentbox move reads. Broker-managed services can
    # already be reparented outside the pane even though they belong to this session.
    env = environment(PROC / str(s.proc.pid))
    run = Path(env.get("OMP_RUN_DIR") or Path(s.home) / ".omp/run")
    for meta in run.glob("daemons/*/daemons/*/meta.json"):
        try:
            daemon = message(entry(meta.read_bytes()).get("daemon"))
        except FileNotFoundError:
            continue
        if daemon.get("owner") == s.sid and daemon.get("state") not in (None, "", "exited", "stopped", "failed"):
            return True
    return False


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


def children(s: Session, pane: int) -> str:
    node, child = s.proc.pid, None
    while node > 0:
        state = process(node)
        if node == s.proc.pid and state != s.proc:
            break
        # Linux puts the children of each thread in that thread's own file.
        # Any branch off the path from pane to omp refuses, not just known tools.
        for task in (PROC / str(node) / "task").iterdir():
            try:
                ids = (task / "children").read_text().split()
            except FileNotFoundError:
                if task.exists():
                    raise
                continue
            if any(int(pid) != child for pid in ids):
                return "children in pane process tree"
        if node == pane:
            return ""
        child, node = node, state.parent
    return "tmux pane no longer owns omp"


def eligible(s: Session, limit: int) -> str:
    if s.box:
        return "box session"
    if s.storage == "sql":
        return "already SQL"
    if s.path is None:
        return "unknown writable transcript"
    if not s.server or not s.socket or not re.fullmatch(r"%\d+", s.pane):
        return "not in a tmux pane"
    if s.context not in ("theorem", "personal"):
        return "unknown omp context"
    if too_big(s.path, limit):
        return f"over {limit / 1_000_000:g} MB (transcript and subagents)"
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
    if not reason and ledger_pending(s.path, s.proc.start):
        reason = "jobs in transcript without a completion"
    if not reason and owned_service(s):
        reason = "jobs (owned service)"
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


def replace(s: Session, guard: Guard, pidfd: int) -> str:
    assert s.path is not None
    # The final reads run under the global relaunch lock. Keep everything that
    # doesn't establish that omp is still idle out of the check-to-signal path.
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
    if snapshot(s.path) != guard.snap:
        return "changed transcript during final checks"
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
            # A boxed process can have a user namespace that hides its environment.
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
    note(s.sid, "waiting for relaunch lock")
    with (requests() / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if read_request(requests() / s.sid) != (pid, start, limit):
            return
        if s.sid == PODS and any(ID.fullmatch(p.name) and p.name != PODS for p in requests().iterdir()):
            note(s.sid, "skip: ordered after other requested sessions")
            return
        if reason := eligible(s, limit):
            note(s.sid, f"skip: {reason}")
            (requests() / s.sid).unlink(missing_ok=True)
            return
        fd = open_pid(s)
        try:
            # The fuller background-job read is not repeated in the final check:
            # any write since this reading invalidates its transcript snapshot.
            if ledger_pending(s.path, s.proc.start):
                note(s.sid, "skip: jobs in transcript without a completion")
                return
            if owned_service(s):
                note(s.sid, "skip: jobs (owned service)")
                return
            if reason := replace(s, Guard(snap, pane), fd):
                note(s.sid, f"skip: {reason}")
                return
        finally:
            os.close(fd)
        _ = subprocess.run(["bash", str(SCRIPTS / "agentbox"), "relaunch", "--host-respawn", s.sid,
                            s.socket, str(s.server), s.pane, str(pane), s.cwd, s.context, str(s.path)], check=True)
        (requests() / s.sid).unlink(missing_ok=True)
        note(s.sid, "relaunched")
    if s.sid != PODS and (requests() / PODS).is_file():
        for last in sessions():
            request = read_request(requests() / PODS)
            if last.sid == PODS and request and request[:2] == (last.proc.pid, last.proc.start) and not eligible(last, request[2]):
                guard, _ = probe(last)
                if guard is not None:
                    detach(last, guard, 0, request[2])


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
    # The hook itself is a child of omp. Do not exempt it from the tree check;
    # wait for the whole hook branch to exit before any final checks or signal.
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
        # Read idle only after requests are visible; an agent_end racing the
        # command either sees the request itself or is visible to this check.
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
        if len(sys.argv) == 3 and sys.argv[1] == "--attention":
            try:
                attention(sys.argv[2])
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                print(f"attention relaunch skipped: {exc}", file=sys.stderr)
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
