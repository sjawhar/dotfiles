#!/usr/bin/env python3
"""Host-side recovery for a Sysbox container that cannot exec."""

import argparse
import ctypes
import fcntl
import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast


BOX = re.compile(r"agentbox-[0-9a-f]{12}")
SID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
REPORT = re.compile(rf"version=1\npid=([1-9][0-9]*)\nsession=({SID})\nfile=(/[^\r\n\0]+)\n")
INCIDENT = re.compile(
    r"OCI runtime exec failed:[^\n]*get handle to /proc/thread-self/fd: " +
    r"unsafe procfs detected: openat2 fsmount:fscontext:proc/thread-self/fd/: operation not permitted"
)
PENDING = "exec-recovery.json"
HANDOFF = "agentbox-exec-recovery"
DOCKER_TIMEOUT = 20
STOP_TIMEOUT = 120
MAIN_GONE_TIMEOUT = 5
REPORT_TIMEOUT = 120
SIGNAL_REFUSED = 4


Storage = Literal["sql", "file"]
SignalRefusalReason = Literal["not-signalled", "session-changed", "main-gone"]
ProcessIdentity = list[int]


class Report(TypedDict):
    pid: int
    session: str
    file: str
    inode: list[int]


class Snapshot(TypedDict):
    init: ProcessIdentity
    runner: ProcessIdentity
    main: ProcessIdentity
    report: Report


class RecoveryRecord(TypedDict):
    cid: str
    boot: str
    storage: Storage
    client: ProcessIdentity | None
    exact: Snapshot
    started: str
    shutdown: NotRequired[bool]
    drained: NotRequired[bool]


class ProcessRequest(TypedDict):
    box: str
    pids: list[int]
    init: int
    cid: str
    runner_path: str
    run_user: str
    storage: Storage
    proc: str
    expected: Snapshot | None


class DockerState(TypedDict):
    Status: str
    Pid: int
    ExitCode: int
    StartedAt: str


class RestartPolicy(TypedDict):
    Name: str


class DockerHostConfig(TypedDict):
    Runtime: str
    AutoRemove: bool
    Init: bool | None
    PidMode: str
    RestartPolicy: RestartPolicy


class DockerConfig(TypedDict):
    Hostname: str
    WorkingDir: str
    Cmd: list[str]
    Env: list[str]


class DockerMount(TypedDict):
    Type: str
    Destination: str
    Source: str
    RW: bool


class DockerContainer(TypedDict):
    Id: str
    Name: str
    State: DockerState
    HostConfig: DockerHostConfig
    Config: DockerConfig
    Mounts: list[DockerMount]


@dataclass(frozen=True)
class RecoveryArgs:
    dotfiles: Path
    run_base: Path
    records: Path
    proc: Path
    collector: Path
    target: str
    resume: bool


Matcher = Callable[[Report], bool]


class Refusal(Exception):
    pass


class StoppedSessionRefusal(Refusal):
    def __init__(self, saved: RecoveryRecord, pending: Path, detail: str) -> None:
        report = saved["exact"]["report"]
        message = (
            f"Docker container {saved['cid']} is stopped and preserved. {detail} " +
            f"The saved session is {report['session']} at {report['file']}. " +
            f"Named resume is blocked by the recovery record at {pending}."
        )
        if saved["client"] is not None:
            pid, start = saved["client"]
            message += (
                f" The recorded Docker waiter is PID {pid} (start {start}). " +
                "Leaving it paused preserves the box. Continuing or ending it lets the old launcher " +
                "close the box and delete its private files."
            )
        super().__init__(message)


class SignalRejected(Refusal):
    def __init__(self, reason: SignalRefusalReason, message: str) -> None:
        super().__init__(message)
        self.reason: SignalRefusalReason = reason


def require(condition: object, message: str) -> None:
    if not condition:
        raise Refusal(message)


def read_regular(path: Path, *, dir_fd: int | None = None) -> tuple[str, os.stat_result]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= 8192, f"invalid file at {path}")
        return stream.read(8193).decode(), info


def parse_report(path: Path) -> Report:
    text, info = read_regular(path)
    match = REPORT.fullmatch(text)
    if match is None or not match[3].endswith(f"_{match[2]}.jsonl"):
        raise Refusal("invalid session report")
    return {"pid": int(match[1]), "session": match[2], "file": match[3],
            "inode": [info.st_dev, info.st_ino, info.st_ctime_ns]}


def write_record(path: Path, record: Mapping[str, object], mode: int = 0o600) -> None:
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), mode)
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def command(
    *argv: str, timeout: float = DOCKER_TIMEOUT, env: Mapping[str, str] | None = None, input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False,
                          env=env, input=input_text)


def docker_timeout(deadline: float | None, limit: float = DOCKER_TIMEOUT) -> float:
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("Docker observation", 0)
    return min(limit, remaining)


def docker_json(target: str, *, deadline: float | None = None) -> DockerContainer | None:
    result = command("docker", "inspect", "--type", "container", target, timeout=docker_timeout(deadline))
    if result.returncode != 0:
        error = result.stderr.strip()
        missing = {f"Error: No such container: {target}", f"Error: No such object: {target}",
                   f"Error response from daemon: No such container: {target}"}
        if result.returncode == 1 and result.stdout.strip() in {"", "[]"} and error in missing:
            return None
        raise Refusal(f"Docker inspect failed for {target}: {error}")
    entries = cast(list[DockerContainer], json.loads(result.stdout))
    require(len(entries) == 1, f"Docker did not identify one container for {target}")
    return entries[0]


def inspect_until_deadline(cid: str, deadline: float) -> DockerContainer | None:
    while True:
        try:
            return docker_json(cid, deadline=deadline)
        except subprocess.TimeoutExpired:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.25, remaining))


def docker_probe(cid: str, *, deadline: float | None = None) -> Literal["healthy", "broken", "unknown"]:
    # Sysbox can still start the unprivileged variant while root exec is broken.
    result = command("docker", "exec", cid, "/bin/true", timeout=docker_timeout(deadline))
    if result.returncode == 0:
        return "healthy"
    return "broken" if any(INCIDENT.search(stream) for stream in (result.stdout, result.stderr)) else "unknown"


def proc_stat(proc: Path, pid: int) -> tuple[str, int, int]:
    fields = (proc / str(pid) / "stat").read_text().rsplit(") ", 1)[1].split()
    return fields[0], int(fields[1]), int(fields[19])


def argv_of(proc: Path, pid: int) -> list[str]:
    return (proc / str(pid) / "cmdline").read_bytes().decode().rstrip("\0").split("\0")


def pidfd(proc: Path, pid: int, start: int) -> int:
    fd = os.pidfd_open(pid)
    try:
        require(proc_stat(proc, pid)[2] == start, f"process {pid} changed identity")
        return fd
    except BaseException:
        os.close(fd)
        raise


def vanished(fd: int) -> bool:
    poll = select.poll()
    poll.register(fd, select.POLLIN)
    return bool(poll.poll(0))


def namespace_pid(proc: Path, pid: int) -> int:
    status = (proc / str(pid) / "status").read_text()
    entry = next((line.split()[1:] for line in status.splitlines() if line.startswith("NSpid:")), None)
    if entry is None or len(entry) < 2 or int(entry[0]) != pid:
        raise Refusal(f"cannot identify the namespace PID of {pid}")
    return int(entry[-1])


def transcript_header(root: Path, file: str) -> str | None:
    # Absolute links in a box resolve from its root. Host-side Path.resolve would
    # follow them into the host's filesystem instead.
    root_fd = os.open(root, os.O_PATH | os.O_DIRECTORY)
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC
        how = (ctypes.c_uint64 * 3)(flags, 0, 0x10 | 0x02)  # RESOLVE_IN_ROOT | RESOLVE_NO_MAGICLINKS
        libc = ctypes.CDLL(None, use_errno=True)
        syscall = cast(Callable[..., int], libc.syscall)
        fd = syscall(437, root_fd, os.fsencode(file), ctypes.byref(how), ctypes.sizeof(how))  # openat2
        if fd < 0:
            raise OSError(ctypes.get_errno(), "could not open the transcript within the box")
        with os.fdopen(fd, "rb") as stream:
            require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "the transcript is not a regular file")
            for line in stream.read(65536).split(b"\n")[:-1]:
                entry = cast(dict[str, object], json.loads(line))
                if entry.get("type") == "session":
                    session = entry.get("id")
                    return session if isinstance(session, str) else None
    finally:
        os.close(root_fd)
    return None


def candidates(proc: Path, ppid: int) -> set[int]:
    children: set[int] = set()
    for task in (proc / str(ppid) / "task").iterdir():
        try:
            children.update(map(int, (task / "children").read_text().split()))
        except FileNotFoundError:
            continue
    return children


def verified_session(
    proc: Path, box: str, pids: set[int], init: int, cid: str, runner_path: str, run_user: Path, storage: Storage,
) -> Snapshot:
    report = parse_report(run_user / "agentbox-session")
    text, runner_report = read_regular(run_user / "agentbox-runner")
    marker = re.fullmatch(r"version=1\npid=([1-9][0-9]*)\n", text)
    if marker is None:
        raise Refusal("invalid runner report")
    require(init in pids and namespace_pid(proc, init) == 1, "Docker did not identify the box's init process")
    init_state, _, init_start = proc_stat(proc, init)
    require(init_state != "Z" and Path(argv_of(proc, init)[0]).name == "docker-init",
            "the Docker init process changed")
    require(
        any(part in (f"docker-{cid}.scope", cid) for part in
            re.split(r"[/\n]", (proc / str(init) / "cgroup").read_text())),
        "the Docker init process is outside the expected container cgroup",
    )
    roots: list[tuple[int, int, int]] = []
    runners: list[tuple[int, int]] = []
    for pid in pids - {init}:
        try:
            state, parent, start = proc_stat(proc, pid)
            if state == "Z":
                continue
            comm = (proc / str(pid) / "comm").read_text().strip()
            argv = argv_of(proc, pid)
            if parent == init and argv[1:3] == [runner_path, "omp"]:
                runners.append((pid, start))
            if comm != "omp" and Path(argv[0]).name != "omp":
                continue
            if argv[1:2] and argv[1].startswith("__omp_worker_"):
                continue
            roots.append((pid, parent, start))
        except FileNotFoundError:
            continue
    require(len(runners) == 1, "Docker did not identify one agentbox runner")
    runner, runner_start = runners[0]
    require(namespace_pid(proc, runner) == int(marker[1]), "stale agentbox runner report")
    require(len(roots) == 1, f"cannot recover {box}: found {len(roots)} root omp processes")
    main, parent, main_start = roots[0]
    require(parent == runner and namespace_pid(proc, main) == report["pid"], "stale agentbox session report")
    # The runner replaces its marker before every container generation's first omp. A
    # namespace PID can repeat on the next start, or be reused by a later child.
    tick_ns = 1_000_000_000 // os.sysconf("SC_CLK_TCK")
    boot = time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    require(report["inode"][2] > max(runner_report.st_ctime_ns, boot + (main_start + 1) * tick_ns),
            "the session report predates the current omp process")
    root = proc / str(main) / "root"
    if storage == "file":
        require(transcript_header(root, report["file"]) == report["session"],
                "the file transcript does not identify the reported session")
    for pid, start in ((main, main_start), (runner, runner_start), (init, init_start)):
        require(proc_stat(proc, pid)[2] == start, "the box changed while its processes were read")
    return {"init": [init, init_start], "runner": [runner, runner_start], "main": [main, main_start],
            "report": report}


def same_session(current: Report, original: Report) -> bool:
    return (current["session"], current["file"]) == (original["session"], original["file"])


def same_runner(current: Snapshot, original: Snapshot) -> bool:
    return current["init"] == original["init"] and current["runner"] == original["runner"]


def same_main(current: Snapshot, original: Snapshot) -> bool:
    return same_runner(current, original) and current["main"] == original["main"]


def process_probe(
    args: RecoveryArgs, container: DockerContainer, box: str, run_user: Path, storage: Storage,
    expected: Snapshot | None = None, *, deadline: float | None = None,
) -> Snapshot:
    try:
        cid, init = container["Id"], container["State"]["Pid"]
        top = command("docker", "top", cid, "-eo", "pid", timeout=docker_timeout(deadline))
        lines = top.stdout.splitlines()
        require(top.returncode == 0 and lines and lines[0].strip() == "PID" and
                all(line.strip().isdecimal() for line in lines[1:]), f"Docker could not list processes in {box}")
        request: ProcessRequest = {
            "box": box, "pids": list(map(int, lines[1:])), "init": init, "cid": cid,
            "runner_path": str(args.dotfiles / "scripts/agentbox-run.ts"), "run_user": str(run_user),
            "storage": storage, "proc": str(args.proc), "expected": expected,
        }
        payload = json.dumps(request)
    except (Refusal, OSError, ValueError, KeyError, subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        if expected is not None:
            raise SignalRejected("not-signalled", str(error)) from error
        raise
    reply = command("sudo", "-n", "/usr/bin/python3", str(Path(__file__)), "--processes",
                    input_text=payload, timeout=docker_timeout(deadline))
    if expected is not None and reply.returncode == SIGNAL_REFUSED:
        match reply.stdout.strip():
            case "not-signalled" | "session-changed" | "main-gone" as reason:
                raise SignalRejected(reason, reply.stderr.strip())
            case _:
                pass
    require(reply.returncode == 0, reply.stderr.strip() or "the box's processes could not be verified")
    return cast(Snapshot, json.loads(reply.stdout))


def refuse_signal(reason: SignalRefusalReason, message: str) -> int:
    print(message, file=sys.stderr)
    print(reason)
    return SIGNAL_REFUSED


def root_process_probe() -> int:
    request = cast(ProcessRequest, json.load(sys.stdin))
    proc = Path(request["proc"])
    expected = request["expected"]
    run_user = Path(request["run_user"])
    def snapshot() -> Snapshot:
        return verified_session(proc, request["box"], set(request["pids"]), request["init"], request["cid"],
                                request["runner_path"], run_user, request["storage"])
    if expected is None:
        print(json.dumps(snapshot()))
        return 0
    pid, start = expected["main"]
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return refuse_signal("main-gone", "the original omp has exited")
    try:
        if vanished(fd):
            return refuse_signal("main-gone", "the original omp has exited")
        try:
            if proc_stat(proc, pid)[2] != start:
                return refuse_signal("main-gone", "the original omp PID has been reused")
            current = snapshot()
        except (Refusal, FileNotFoundError, ProcessLookupError) as error:
            if vanished(fd):
                return refuse_signal("main-gone", "the original omp has exited")
            return refuse_signal("not-signalled", str(error))
        if vanished(fd):
            return refuse_signal("main-gone", "the original omp has exited")
        if not same_main(current, expected):
            return refuse_signal("not-signalled", "the box's processes changed before shutdown")
        if not same_session(current["report"], expected["report"]):
            return refuse_signal("session-changed", "the original omp now reports a different session or transcript")
        try:
            signal.pidfd_send_signal(fd, signal.SIGHUP)
        except ProcessLookupError:
            return refuse_signal("main-gone", "the original omp has exited")
    finally:
        os.close(fd)
    print(json.dumps(current))
    return 0


def launcher_client(args: RecoveryArgs, box: str) -> ProcessIdentity | None:
    path = args.records / f"{box}.info"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode), "the box's launcher record is not a regular file")
        # The command between these fields can contain the user's whole prompt.
        name = os.pread(fd, 512, 0).split(b"\n", 1)[0]
        end = os.pread(fd, 512, max(0, info.st_size - 512)).splitlines()[-2:]
    finally:
        os.close(fd)
    require(name == f"box={box}".encode(), "the box's launcher record is invalid")
    record = dict(line.decode("ascii").split("=", 1) for line in end)
    launcher = int(record["launcher"])
    require(launcher > 1 and record.get("launcher_start", "").isdecimal(), "invalid launcher identity")
    proc = args.proc
    try:
        state, _, start = proc_stat(proc, launcher)
    except FileNotFoundError:
        return None
    if state == "Z" or start != int(record["launcher_start"]):
        return None
    argv = argv_of(proc, launcher)
    require(len(argv) >= 3 and Path(argv[0]).name == "bash" and
            re.fullmatch(r"agentbox(?:-self-[A-Za-z0-9]+)?", Path(argv[1]).name) and argv[2] in {"new", "adopt"},
            "cannot identify the box's host launcher")
    matched: list[ProcessIdentity] = []
    for child in candidates(proc, launcher):
        try:
            if argv_of(proc, child) != argv:
                continue
            _, parent, child_start = proc_stat(proc, child)
            if parent != launcher:
                continue
            for client in candidates(proc, child):
                client_argv = argv_of(proc, client)
                if Path(client_argv[0]).name != "docker":
                    continue
                if client_argv[1:] == ["attach", box] or (client_argv[1:2] == ["run"] and
                    (f"--name={box}" in client_argv or any(pair == ("--name", box)
                                                          for pair in zip(client_argv, client_argv[1:])))):
                    matched.append([child, child_start])
        except FileNotFoundError:
            continue
    require(len(matched) == 1, "cannot identify the host launcher waiting for this box's Docker client")
    return matched[0]


def hold_launcher(proc: Path, identity: ProcessIdentity | None) -> None:
    if identity is None:
        return
    fd = pidfd(proc, *identity)
    try:
        require(not vanished(fd), "the box's Docker waiter exited")
        signal.pidfd_send_signal(fd, signal.SIGSTOP)
        pid, start = identity
        for _ in range(100):
            state, _, current = proc_stat(proc, pid)
            require(not vanished(fd) and current == start, "the box's Docker waiter exited")
            if state == "T":
                return
            time.sleep(0.02)
        raise Refusal("the box's Docker waiter could not be paused")
    finally:
        os.close(fd)


def release_launcher(proc: Path, identity: ProcessIdentity | None) -> None:
    if identity is None:
        return
    try:
        fd = pidfd(proc, *identity)
    except ProcessLookupError:
        return
    try:
        if not vanished(fd):
            signal.pidfd_send_signal(fd, signal.SIGCONT)
    finally:
        os.close(fd)


def launch_parameters(args: RecoveryArgs, box: str, container: DockerContainer) -> tuple[Path, Storage, Path | None]:
    config, host = container["Config"], container["HostConfig"]
    cid = container["Id"]
    require(re.fullmatch(r"[0-9a-f]{64}", cid) and container["Name"] == f"/{box}" and
            config["Hostname"] == box and config["WorkingDir"].startswith("/"),
            "Docker did not confirm the box's identity")
    require(host["Runtime"] == "sysbox-runc" and host["AutoRemove"] is False and host["Init"] is True and
            host["PidMode"] in {"", "private"}, "the box does not have a restartable private Sysbox container")
    require(host["RestartPolicy"]["Name"] in {"", "no"}, "Docker may restart the box before the session handoff")
    runner_path = str(args.dotfiles / "scripts/agentbox-run.ts")
    require(Path(config["Cmd"][0]).name == "bun" and config["Cmd"][1:3] == [runner_path, "omp"],
            "the box does not start the omp runner from this checkout")
    env = dict(line.split("=", 1) for line in config["Env"] if "=" in line)
    runtime = env.get("XDG_RUNTIME_DIR", "")
    run_user = args.run_base / box / "run-user"
    mounts = {mount["Destination"]: mount for mount in container["Mounts"] if mount["Type"] == "bind"}
    bind = mounts.get(runtime)
    require(re.fullmatch(r"/run/user/[0-9]+", runtime) and bind is not None and bind["RW"] is True and
            Path(bind["Source"]).samefile(run_user) and not run_user.is_symlink(),
            "Docker did not confirm the box's writable runtime bind")
    storage: Storage = "sql" if env.get("OMP_SESSION_STORAGE") == "sql" else "file"
    if storage == "file":
        return run_user, storage, None
    dsn = env.get("OMP_SESSION_SQL_DSN_FILE", "")
    require(dsn == f"{runtime}/omp-session-sql/dsn" and f"{runtime}/omp-session-sql" in mounts,
            "Docker did not confirm the box's database route")
    return run_user, storage, Path(mounts[f"{runtime}/omp-session-sql"]["Source"]) / "dsn"


def check_store(args: RecoveryArgs, dsn: Path | None, report: Report) -> None:
    if dsn is None:
        return
    env = {**os.environ, "OMP_SESSION_SQL_DSN_FILE": str(dsn)}
    result = command("/usr/bin/python3", str(args.dotfiles / "scripts/omp-session-adopt.py"),
                     "stored", "--", report["file"], timeout=60, env=env)
    require(result.returncode == 0, "the box's database could not verify the reported transcript")


def check_dead(args: RecoveryArgs, dsn: Path | None, report: Report) -> None:
    env = {**os.environ, "AGENTBOX_RUN_BASE": str(args.run_base)}
    if args.proc != Path("/proc"):
        env["OMP_SESSION_LIVE_PROC"] = str(args.proc)
    if dsn is not None:
        env["OMP_SESSION_SQL_DSN_FILE"] = str(dsn)
    for target in (report["session"], report["file"]):
        result = command(str(args.dotfiles / "scripts/omp-session-live"), "--wait", "45", target,
                         timeout=100, env=env)
        require(result.returncode == 1,
                f"could not prove session {target} stopped (omp-session-live exit {result.returncode})")


def read_pending(path: Path) -> RecoveryRecord | None:
    try:
        text, _ = read_regular(path)
    except FileNotFoundError:
        return None
    return cast(RecoveryRecord, json.loads(text))


def has_incident(box: str) -> bool:
    container = docker_json(box)
    return bool(container and container["State"]["Status"] == "running" and
                docker_probe(container["Id"]) == "broken")


def original_running(container: DockerContainer | None, saved: RecoveryRecord) -> bool:
    return (container is not None and container["Id"] == saved["cid"] and
            container["State"]["Status"] == "running" and
            container["State"]["Pid"] == saved["exact"]["init"][0] and
            container["State"]["StartedAt"] == saved["started"])


def handoff_record(saved: RecoveryRecord) -> dict[str, str | int]:
    report = saved["exact"]["report"]
    return {"version": 1, "session": report["session"], "file": report["file"], "storage": saved["storage"]}


def clear_retired_handoff(run_user: Path, saved: RecoveryRecord) -> None:
    if not saved.get("drained"):
        return
    try:
        directory = os.open(run_user, os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        try:
            text, _ = read_regular(Path(HANDOFF), dir_fd=directory)
            contents = cast(object, json.loads(text))
        except (Refusal, OSError, ValueError):
            return
        if contents == handoff_record(saved):
            try:
                os.unlink(HANDOFF, dir_fd=directory)
            except FileNotFoundError:
                pass
    finally:
        os.close(directory)


def settle_missing_container_waiter(args: RecoveryArgs, box: str, saved: RecoveryRecord, boot: str) -> None:
    client = saved["client"]
    if client is None or saved["boot"] != boot:
        return
    pid, start = client
    # The old launcher still attaches and cleans up by name.
    try:
        state, _, waiter_start = proc_stat(args.proc, pid)
    except FileNotFoundError:
        return
    if state != "T" or waiter_start != start:
        return
    identity = f"{box}'s paused Docker waiter (PID {pid}, start {start})"
    try:
        named = docker_json(box)
    except (Refusal, OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise Refusal(f"could not check the name for {identity}: {error}") from error
    if named is None:
        release_launcher(args.proc, client)
    else:
        print(f"agentbox: kept {identity} paused because the name identifies another container", file=sys.stderr)


def retire_missing_container(args: RecoveryArgs, pending: Path, saved: RecoveryRecord, boot: str) -> int:
    clear_retired_handoff(pending.parent / "run-user", saved)
    settle_missing_container_waiter(args, pending.parent.name, saved, boot)
    pending.unlink(missing_ok=True)
    return 1


def preserve_for_recovery(args: RecoveryArgs, pending: Path, saved: RecoveryRecord) -> None:
    # The collector has no reason to keep a stopped container until this receipt is visible.
    args.collector.mkdir(parents=True, exist_ok=True)
    with (args.collector / "collect.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fresh = docker_json(saved["cid"])
        require(original_running(fresh, saved), "the box changed before recovery was recorded")
        write_record(pending, saved)


def original_exited(container: DockerContainer, saved: RecoveryRecord) -> bool:
    state = container["State"]
    return (container["Id"] == saved["cid"] and state["StartedAt"] == saved["started"] and
            state["Status"] == "exited" and state["Pid"] == 0)


def observe_shutdown(
    args: RecoveryArgs, pending: Path, saved: RecoveryRecord, run_user: Path, timeout: int,
) -> DockerContainer | None:
    deadline = time.monotonic() + timeout
    cid = saved["cid"]
    box = pending.parent.name
    original = saved["exact"]
    pid, start = original["main"]
    no_outcome = f"omp PID {pid}, start {start}: no container exit or verified replacement before timeout"

    while time.monotonic() < deadline:
        try:
            container = inspect_until_deadline(cid, deadline)
        except subprocess.TimeoutExpired as error:
            raise Refusal(no_outcome) from error
        if container is None or original_exited(container, saved):
            return container
        require(original_running(container, saved), "the container generation changed while observing shutdown")
        try:
            current = process_probe(args, container, box, run_user, saved["storage"], deadline=deadline)
        except (Refusal, OSError, ValueError, subprocess.TimeoutExpired):
            current = None
        # The runner can have a relaunch queued before its main receives the hang-up.
        if current is not None and same_runner(current, original) and current["main"] != original["main"]:
            try:
                rechecked = docker_json(cid, deadline=deadline)
            except subprocess.TimeoutExpired:
                # A later inspect must confirm a fresh process census before release.
                pass
            else:
                if rechecked is None or original_exited(rechecked, saved):
                    return rechecked
                require(original_running(rechecked, saved), "the container generation changed before releasing the launcher")
                release_launcher(args.proc, saved["client"])
                pending.unlink()
                raise Refusal("the original runner started a replacement omp in the same box")
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    raise Refusal(no_outcome)


def recover(args: RecoveryArgs, box: str, match: Matcher) -> int:
    box_runtime = args.run_base / box
    require(box_runtime.is_dir() and not box_runtime.is_symlink(), "the box's runtime directory is unavailable")
    pending = box_runtime / PENDING
    lock = os.open(box_runtime / "exec-recovery.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved: RecoveryRecord | None = read_pending(pending)
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        container = docker_json(saved["cid"] if saved else box)
        if container is None:
            if saved is not None:
                return retire_missing_container(args, pending, saved, boot)
            return 1
        require(saved is None or container["Id"] == saved["cid"], "Docker returned a different container for recovery")
        cid = container["Id"]
        state = container["State"]
        if saved is None:
            if state["Status"] != "running" or docker_probe(cid) != "broken":
                return 1
        run_user, storage, dsn = launch_parameters(args, box, container)
        if saved is None:
            exact = process_probe(args, container, box, run_user, storage)
            report = exact["report"]
            require(match(report), "the box switched sessions during recovery")
            check_store(args, dsn, report)
            client = launcher_client(args, box)
            saved = {"cid": cid, "boot": boot, "storage": storage, "client": client, "exact": exact,
                     "started": state["StartedAt"]}
            preserve_for_recovery(args, pending, saved)
        else:
            require(saved["boot"] == boot and saved["storage"] == storage and match(saved["exact"]["report"]),
                    "the saved recovery belongs to a different boot, store or session")
        report = saved["exact"]["report"]
        client = saved["client"]
        if state["Status"] == "running" and state["StartedAt"] == saved["started"]:
            if docker_probe(cid) != "broken":
                if not saved.get("shutdown"):
                    release_launcher(args.proc, client)
                    pending.unlink()
                    return 1
                raise Refusal("the pending recovery's original container no longer has the incident error")
            previous_shutdown = saved.get("shutdown", False)
            if not previous_shutdown:
                try:
                    hold_launcher(args.proc, client)
                    fresh = docker_json(cid)
                    if fresh is None or not original_running(fresh, saved):
                        raise Refusal("the box changed before shutdown")
                    current = process_probe(args, fresh, box, run_user, storage)
                    require(same_main(current, saved["exact"]) and same_session(current["report"], report),
                            "the box's session changed before shutdown")
                except BaseException:
                    if original_running(docker_json(cid), saved):
                        release_launcher(args.proc, client)
                        pending.unlink()
                    raise
                saved["shutdown"] = True
                write_record(pending, saved)
            print(f"agentbox: {box}: Docker exec is broken, hanging up session {report['session']}", flush=True)
            shutdown_timeout = STOP_TIMEOUT
            try:
                _ = process_probe(args, container, box, run_user, storage, expected=saved["exact"])
            except SignalRejected as error:
                if error.reason == "main-gone":
                    shutdown_timeout = MAIN_GONE_TIMEOUT
                else:
                    current_container = docker_json(cid)
                    if current_container is None:
                        return retire_missing_container(args, pending, saved, boot)
                    # A retry can only clear earlier intent with proof the original omp has switched sessions.
                    if original_running(current_container, saved) and (
                        not previous_shutdown or error.reason == "session-changed"
                    ):
                        release_launcher(args.proc, client)
                        pending.unlink()
                    raise
            container = observe_shutdown(args, pending, saved, run_user, shutdown_timeout)
            if container is None:
                return retire_missing_container(args, pending, saved, boot)
            state = container["State"]
        if state["Status"] == "exited":
            require(state["Pid"] == 0, "the box still has an init process")
            if not saved.get("drained"):
                require(original_exited(container, saved), "Docker did not confirm the original generation exited")
                try:
                    stopped_report = parse_report(run_user / "agentbox-session")
                except (Refusal, OSError, ValueError) as error:
                    raise StoppedSessionRefusal(saved, pending, f"The box has no verifiable final report ({error}).") from error
                if not same_session(stopped_report, report):
                    raise StoppedSessionRefusal(
                        saved, pending,
                        f"The box last reported session {stopped_report['session']} at {stopped_report['file']}. " +
                        "Recovery cannot substitute that session or transcript for the saved one."
                    )
            check_dead(args, dsn, report)
            check_store(args, dsn, report)
            saved["drained"] = True
            write_record(pending, saved)
            write_record(run_user / HANDOFF, handoff_record(saved), mode=0o644)
            start = command("docker", "start", cid, timeout=STOP_TIMEOUT)
            if start.returncode != 0 and docker_json(cid) is None:
                return retire_missing_container(args, pending, saved, boot)
            require(start.returncode == 0, f"Docker could not start the preserved container: {start.stderr.strip()}")
        else:
            require(state["Status"] == "running" and state["StartedAt"] != saved["started"],
                    "Docker did not confirm the old box stopped or the replacement started")
        # A reused namespace PID is normal after docker start. Success needs a new report
        # and a new Docker generation before the original launcher can attach again.
        deadline = time.monotonic() + REPORT_TIMEOUT
        while time.monotonic() < deadline:
            container = inspect_until_deadline(cid, deadline)
            if container is None:
                return retire_missing_container(args, pending, saved, boot)
            if (container["Id"] != cid or container["State"]["Status"] != "running" or
                    container["State"]["StartedAt"] == saved["started"]):
                raise Refusal("the replacement box did not stay running")
            try:
                verified = process_probe(args, container, box, run_user, storage, deadline=deadline)
            except (Refusal, OSError, ValueError, subprocess.TimeoutExpired):
                # The entrypoint starts services before the runner replaces the previous report.
                time.sleep(min(0.25, max(0, deadline - time.monotonic())))
                continue
            require(same_session(verified["report"], report), "the replacement box reported a different session")
            require(docker_probe(cid, deadline=deadline) == "healthy", "Docker exec did not recover")
            require(not (run_user / HANDOFF).exists(), "the current runner did not consume the session handoff")
            renewal = command(str(args.dotfiles / "scripts/agentbox"), "recover-exec", "--restore-renewal",
                              box, cid, timeout=docker_timeout(deadline, 60))
            require(renewal.returncode == 0 and renewal.stdout.strip() == "renewal-checked",
                    renewal.stderr.strip() or "could not confirm the box's broker renewal")
            current = inspect_until_deadline(cid, deadline)
            if current is None:
                return retire_missing_container(args, pending, saved, boot)
            require(current["Id"] == cid and current["State"]["Status"] == "running" and
                    current["State"]["StartedAt"] == container["State"]["StartedAt"] and
                    current["State"]["Pid"] == container["State"]["Pid"],
                    "the box changed while confirming broker renewal")
            release_launcher(args.proc, client)
            pending.unlink()
            print(f"agentbox: {box}: restored Docker exec and resumed session {report['session']}")
            return 0
        raise Refusal("the replacement runner did not report the resumed session")
    finally:
        os.close(lock)


def matching_box(args: RecoveryArgs) -> tuple[str | None, Matcher | None]:
    target = args.target
    if not args.resume and BOX.fullmatch(target):
        pending = (args.run_base / target / PENDING).exists()
        return (target, lambda _report: True) if pending or has_incident(target) else (None, None)
    path = None
    if target.endswith(".jsonl"):
        found = re.search(rf"_({SID})\.jsonl$", target)
        if not found:
            return None, None
        path = os.path.realpath(target)
        target = found[1]
    if not re.fullmatch(r"[0-9a-f-]+", target):
        return None, None
    if args.resume and not re.fullmatch(SID, target):
        return None, None
    def match(report: Report) -> bool:
        return report["session"].startswith(target) and (path is None or report["file"] == path)
    matches: list[str] = []
    for runtime in args.run_base.glob("agentbox-*"):
        if not BOX.fullmatch(runtime.name) or runtime.is_symlink():
            continue
        try:
            pending = read_pending(runtime / PENDING)
            report = pending["exact"]["report"] if pending else parse_report(runtime / "run-user/agentbox-session")
            relevant = match(report)
        except (OSError, ValueError, Refusal, TypeError, KeyError, AttributeError):
            continue
        if not relevant:
            continue
        try:
            if pending or has_incident(runtime.name):
                matches.append(runtime.name)
        except (Refusal, OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
            if not args.resume:
                raise
    require(len(matches) <= 1, "more than one box reports this session")
    return (matches[0], match) if matches else (None, None)


def main() -> int:
    if sys.argv[1:] == ["--processes"]:
        return root_process_probe()
    parser = argparse.ArgumentParser()
    _ = parser.add_argument("--resume", action="store_true")
    for flag in ("dotfiles", "run-base", "records", "proc", "collector"):
        _ = parser.add_argument(f"--{flag}", required=True, type=Path)
    _ = parser.add_argument("target")
    options = parser.parse_args()
    args = RecoveryArgs(
        dotfiles=cast(Path, options.dotfiles), run_base=cast(Path, options.run_base),
        records=cast(Path, options.records), proc=cast(Path, options.proc), collector=cast(Path, options.collector),
        target=cast(str, options.target), resume=cast(bool, options.resume),
    )
    box, match = matching_box(args)
    if box is None or match is None:
        return 1
    try:
        return recover(args, box, match)
    except (Refusal, OSError, ValueError, IndexError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        print(f"agentbox: {box}: recovery stopped: {error}", file=sys.stderr)
        if not isinstance(error, StoppedSessionRefusal) and (args.run_base / box / PENDING).is_file():
            print(f"agentbox: the recovery record is preserved. Retry with `agentbox recover-exec {box}`.",
                  file=sys.stderr)
        return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Refusal, OSError, ValueError, IndexError, KeyError, subprocess.TimeoutExpired) as error:
        print(f"agentbox: recovery stopped: {error}", file=sys.stderr)
        sys.exit(2)
