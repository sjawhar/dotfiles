from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from runpy import run_path
from typing import cast

import pytest

from scripts.tests.test_agentbox_reattach import write_stub


DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts/agentbox"
AGENT_SESSION = DOTFILES / "scripts/agent-session"
BOX = "agentbox-0123456789ab"
SID = "01a19336-7537-7291-98db-3b4c6de1d7de"
OTHER = "01a19336-7537-7291-98db-3b4c6de1d7df"
CID = "af" * 32
INIT = 595400
RUNNER = 595401
NEW_INIT = 595402
NEW_RUNNER = 595403
NEW_MAIN = 595404
OCI_FAILURE = (
    "Error response from daemon: OCI runtime exec failed: exec failed: unable to start container process: "
    "error during container init: get handle to /proc/thread-self/fd: unsafe procfs detected: "
    "openat2 fsmount:fscontext:proc/thread-self/fd/: operation not permitted"
)

# The first `docker inspect` of the kill regression hangs this long, past every budget below, so
# that only a kill ends it. The test gives one inspect call INSPECT_LIMIT, through docker_timeout's
# own `limit`, and the whole observation INSPECT_DEADLINE.
INSPECT_HANG = 120
INSPECT_LIMIT = 2.0
INSPECT_DEADLINE = 30.0
# That `docker inspect`: a disposable process that sleeps while the test keeps the `hang-inspect`
# marker, and answers from `inspect-answer` after the test takes it away. Bash with no import and
# no fork, so an answer costs about 4 ms, and `exec` leaves one process for the kill to end.
HANGING_INSPECT = """\
[[ ! -e "$FIXTURE_ROOT/hang-inspect" ]] || exec sleep "$FIXTURE_HANG"
exec cat "$FIXTURE_ROOT/inspect-answer"
"""


def fake_process(proc: Path, pid: int, parent: int, namespace: int, argv: list[str], start: int = 1) -> None:
    node = proc / str(pid)
    (node / "fd").mkdir(parents=True)
    (node / "fdinfo").mkdir()
    (node / "root").symlink_to("/")
    comm = Path(argv[0]).name
    (node / "comm").write_text(f"{comm}\n")
    (node / "stat").write_text(f"{pid} ({comm}) S {parent} " + "0 " * 17 + f"{start} 0\n")
    (node / "status").write_text(f"NSpid:\t{pid}\t{namespace}\n")
    (node / "cmdline").write_text("\0".join(argv) + "\0")
    (node / "cgroup").write_text(f"0::/system.slice/docker-{CID}.scope\n")


def write_report(path: Path, pid: int, sid: str, file: str) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(f"version=1\npid={pid}\nsession={sid}\nfile={file}\n")
    tmp.replace(path)


def box_omp(root: Path, argv: list[str]) -> int:
    (root / "box-omp-argv").write_text(json.dumps(argv))
    (root / "box-omp-storage").write_text(os.environ.get("OMP_SESSION_STORAGE", ""))
    (root / "box-omp-cwd").write_text(os.getcwd())
    file = Path(argv[-1])
    if argv[-2] != "--resume" or not file.is_absolute():
        return 3
    sid = file.stem.rsplit("_", 1)[-1]
    write_report(Path(os.environ["XDG_RUNTIME_DIR"]) / "agentbox-session", os.getpid(), sid, str(file))
    return 0


def observe_container(root: Path, container: dict[str, object]) -> None:
    state = container["State"]
    assert isinstance(state, dict)
    if state["StartedAt"] != "old" or state["Status"] != "running":
        return
    if not ((root / "shutdown.complete").is_file() or (root / "main-exited").is_file()):
        return
    scheduled = root / "replacement-on-hup"
    if scheduled.is_file():
        pids = [INIT, RUNNER, int(scheduled.read_text())]
        if container["pids"] == pids:
            return
        container["pids"] = pids
    else:
        pids = container["pids"]
        assert isinstance(pids, list)
        for pid in pids:
            (root / "proc" / str(pid) / "comm").write_text("gone\n")
        state.update(Status="exited", Pid=0, ExitCode=129)
        container["pids"] = []
    tmp = root / f"container.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(container))
    tmp.replace(root / "container.json")


def start_box_runner(root: Path, runtime: Path, container: dict[str, object]) -> int:
    config = container["Config"]
    assert isinstance(config, dict)
    env = dict(item.split("=", 1) for item in config["Env"])
    env.update(HOME=str(root / "home"), XDG_RUNTIME_DIR=str(runtime), AGENTBOX_BOX=BOX,
               PATH=f"{root}/box-bin:/usr/bin:/bin", FIXTURE_ROOT=str(root), PYTHONPATH=str(DOTFILES))
    run = config["Cmd"]
    result = subprocess.run([os.environ["FIXTURE_BUN"], *run[1:]], cwd=config["WorkingDir"],
                            env=env, capture_output=True, text=True, check=False, timeout=10)
    if result.returncode:
        print(result.stderr, file=sys.stderr)
        return result.returncode
    runner_pid = int((runtime / "agentbox-runner").read_text().splitlines()[-1].split("=", 1)[1])
    omp_pid = int((runtime / "agentbox-session").read_text().splitlines()[1].split("=", 1)[1])
    omp_argv = json.loads((root / "box-omp-argv").read_text())
    container["pids"] = [NEW_INIT, NEW_RUNNER, NEW_MAIN]
    fake_process(root / "proc", NEW_RUNNER, NEW_INIT, runner_pid, run)
    fake_process(root / "proc", NEW_MAIN, NEW_RUNNER, omp_pid, ["omp", *omp_argv])
    (root / "container.json").write_text(json.dumps(container))
    return 0


def docker_double(root: Path, argv: list[str]) -> int:
    state_file = root / "container.json"
    container = json.loads(state_file.read_text())
    state = container["State"]
    runtime = root / "run" / BOX / "run-user"
    keydir = runtime.parent / "agent-secrets"
    renew_env = {**os.environ, "AGENT_SECRETS_KEY_DIR": str(keydir)}
    with (root / "docker.log").open("a") as stream:
        print(json.dumps(argv), file=stream)
    pending = runtime.parent / "exec-recovery.json"
    if argv[0] == "inspect":
        observe_container(root, container)
    if argv[0] == "inspect" and "--type" in argv:
        reply = root / "saved-id-error"
        if argv[-1] == CID and reply.exists():
            print("[]")
            print(reply.read_text(), file=sys.stderr)
            return 1
        if argv[-1] == CID and pending.exists():
            delayed = root / "inspect-interruption"
            if delayed.exists():
                interruption = json.loads(delayed.read_text())
                phase = interruption["phase"]
                saved = json.loads(pending.read_text())
                if (
                    (phase == "shutdown" and saved.get("shutdown") and not saved.get("drained"))
                    or (phase == "shutdown-recheck" and (root / "replacement-censuses").exists()
                        and not (root / "delayed-replacement-report").exists())
                    or (phase == "startup" and state["StartedAt"] == "new")
                    or (phase == "renewal-recheck" and (root / "renewed").exists())
                ):
                    with (root / "interrupted-inspects").open("a") as stream:
                        print(phase, file=stream)
                    if not interruption.get("repeat"):
                        delayed.unlink()
                    if interruption.get("generation") == "foreign":
                        container["Id"] = "ba" * 32
                        state_file.write_text(json.dumps(container))
                    elif interruption.get("generation") == "new":
                        state["StartedAt"] = "replacement"
                        state_file.write_text(json.dumps(container))
                    if interruption.get("error"):
                        print("test Docker inspect failure", file=sys.stderr)
                        return 125
                    return 124
        if argv[-1] == BOX and (root / "name-lookup-fails").exists():
            if pending.is_file():
                (root / "name-read-before-retirement").touch()
            return 125
        if argv[-1] == CID and (container["Id"] != CID or state["StartedAt"] == "replacement"):
            (root / "changed-inspect-response").write_text(json.dumps([container["Id"], state["StartedAt"]]))
        print(json.dumps([container]))
    elif argv[0] == "inspect" and "{{.Id}}" in argv:
        print(CID)
    elif argv[0] == "inspect" and "{{.State.Status}}" in argv:
        print(state["Status"])
    elif argv[0] == "inspect" and "{{.State.ExitCode}}" in argv:
        print(state["ExitCode"])
    elif argv == ["rm", "-v", BOX]:
        (root / "container-removed").touch()
    elif argv[:5] == ["exec", "-d", "--user", "ubuntu", CID]:
        if (root / "fail-renew-launch").exists():
            return 1
        lock = None
        if (root / "probe-holds-renew-lock").exists():
            lock = os.open(keydir, os.O_DIRECTORY)
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            proc = subprocess.Popen(argv[5:], env=renew_env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            fields = Path(f"/proc/{proc.pid}/stat").read_text().rsplit(") ", 1)[1].split()
            with (root / "renew-shells").open("a") as stream:
                print(proc.pid, fields[19], file=stream)
            if lock is not None:
                try:
                    _ = proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if lock is not None:
                os.close(lock)
    elif argv[:4] == ["exec", "--user", "ubuntu", CID]:
        result = subprocess.run(argv[4:], env=renew_env, check=False, timeout=5)
        lost_reply = root / "lose-renew-confirmation"
        if result.returncode == 75 and lost_reply.exists():
            lost_reply.unlink()
            return 125
        return result.returncode
    elif argv[0] == "exec":
        if state["StartedAt"] == "old" and "--user" not in argv:
            error_file = root / "exec-error"
            if error_file.exists():
                print(error_file.read_text())
                return 128
        return 0
    elif argv == ["top", CID, "-eo", "pid"]:
        if pending.is_file() and json.loads(pending.read_text()).get("shutdown"):
            if (root / "fail-final-census").exists():
                (root / "final-census-failed").touch()
                return 125
        if state["StartedAt"] == "new" and (root / "defer-runner").is_file():
            observed = root / "report-before-runner"
            if not observed.exists():
                observed.write_bytes((runtime / "agentbox-session").read_bytes())
            else:
                rc = start_box_runner(root, runtime, container)
                if rc:
                    return rc
                (root / "defer-runner").unlink()
        print("PID")
        for pid in container["pids"]:
            print(pid)
        top_count = sum(json.loads(line)[0] == "top" for line in (root / "docker.log").read_text().splitlines())
        if top_count == 3 and (root / "switch-before-signal").exists():
            write_report(runtime / "agentbox-session", 3, OTHER,
                         str(root / f"2026-12-24T12-00-00-000Z_{OTHER}.jsonl"))
        if top_count == 3 and (root / "lose-signal-response").exists():
            (root / "fail-next-sudo").touch()
        delayed_report = root / "delayed-replacement-report"
        if delayed_report.exists() and json.loads(delayed_report.read_text())[0] in container["pids"]:
            observations = root / "replacement-censuses"
            with observations.open("a") as stream:
                print("census", file=stream)
            if len(observations.read_text().splitlines()) == 3:
                _, namespace_pid, sid, file = json.loads(delayed_report.read_text())
                write_report(runtime / "agentbox-session", namespace_pid, sid, file)
                delayed_report.unlink()
    elif argv == ["wait", CID]:
        for _ in range(100):
            observe_container(root, container)
            if state["Status"] == "exited":
                print(state["ExitCode"])
                return 0
            time.sleep(0.02)
        return 1
    elif argv == ["run", "--name", BOX]:
        attached = root / "attached-client"
        receipt = attached.with_suffix(".tmp")
        receipt.write_text(f"{os.getpid()} {os.getppid()}")
        receipt.replace(attached)
        for _ in range(300):
            if json.loads(state_file.read_text())["State"]["Status"] == "exited":
                return 129
            time.sleep(0.05)
        return 125
    elif argv == ["attach", BOX]:
        (root / "reattached").touch()
        for _ in range(300):
            if (root / "end-attach").exists():
                return 0
            time.sleep(0.05)
        return 125
    elif argv == ["start", CID]:
        if (root / "fail-start").exists():
            print("test Docker start failure", file=sys.stderr)
            return 1
        if (root / "attached-client").exists():
            time.sleep(0.4)
            _, waiter = (root / "attached-client").read_text().split()
            if waiter_state(int(waiter)) != "T":
                print("the original Docker waiter can reach cleanup", file=sys.stderr)
                return 1
        if (root / "mutate-handoff").exists():
            (runtime / "agentbox-exec-recovery").write_text("unfinished write")
        state.update(Status="running", Pid=NEW_INIT, StartedAt="new")
        container["pids"] = [NEW_INIT]
        fake_process(root / "proc", NEW_INIT, 1, 1, ["/sbin/docker-init"])
        if (root / "defer-runner").is_file():
            state_file.write_text(json.dumps(container))
        else:
            rc = start_box_runner(root, runtime, container)
            if rc:
                return rc
        print(CID)
    elif argv[0] == "ps":
        if "{{.Names}}\t{{.ID}}" in argv:
            print(f"{BOX}\t{CID}")
        elif "{{.State}}" in argv:
            print(state["Status"])
        else:
            print(BOX)
    else:
        print(f"unhandled Docker call {argv}", file=sys.stderr)
        return 1
    return 0


class RecoveryFixture:
    def __init__(self, root: Path, runner: subprocess.Popen[str], bun_path: str) -> None:
        self.root = root
        self.main = runner
        self.run_user = root / "run" / BOX / "run-user"
        self.run_user.mkdir(parents=True)
        self.proc = root / "proc"
        self.transcript = root / f"2026-12-24T12-00-00-000Z_{SID}.jsonl"
        entries = [{"type": "title", "v": 1, "title": "resume me"}, {"type": "session", "id": SID}]
        self.transcript.write_text("".join(json.dumps(item) + "\n" for item in entries))
        self.home = root / "home"
        self.home.mkdir()
        records = root / "records"
        records.mkdir()
        work = root / "original-work"
        work.mkdir()
        (work / "persisted").write_text("work that belongs to this box\n")
        # A former launcher has already left this box running. Its PID is absent from the test host proc.
        (records / f"{BOX}.info").write_text(f"box={BOX}\nlauncher=595409\nlauncher_start=42\n")
        self.env = {**os.environ, "HOME": str(self.home), "AGENTBOX_BOX": "", "DOTFILES_DIR": str(DOTFILES),
                    "PATH": f"{root}/bin:/usr/bin:/bin", "AGENTBOX_SELF_COPY": "",
                    "AGENTBOX_RUN_BASE": str(root / "run"), "AGENTBOX_RECORDS": str(records),
                    "AGENTBOX_DISKS": str(records), "AGENTBOX_BOXES": str(root / "boxes"),
                    "AGENTBOX_EXITS": str(root / "exits.tsv"), "AGENTBOX_CACHE_ROOT": str(root / "box-cache"),
                    "AGENTBOX_PROC": str(self.proc), "OMP_SESSION_LIVE_PROC": str(self.proc),
                    "AGENTBOX_IDENTITY_FILE": str(root / "never-box"), "OMP_SESSION_FILE_STORAGE": "1",
                    "OMP_SESSION_SQL_DSN_FILE": "",
                    "AGENT_SESSION_LIVE_WAIT": "0", "AGENTBOX_DISK": "0", "XDG_RUNTIME_DIR": str(root / "xdg"),
                    "AGENTBOX_COLLECT_LOG_DIR": str(root / "collector"), "FIXTURE_ROOT": str(root),
                    "PYTHONPATH": str(DOTFILES), "FIXTURE_BUN": bun_path}
        write_stub(root / "bin", "docker", f'exec "{sys.executable}" "{__file__}" "$@"')
        write_stub(root / "bin", "sudo", '[[ "$1" == -n ]] || exit 1; shift\n'
                   'if [[ -e "$FIXTURE_ROOT/fail-next-sudo" ]]; then\n'
                   '    rm "$FIXTURE_ROOT/fail-next-sudo"; exit 125\n'
                   'fi\nexec "$@"')
        write_stub(root / "bin", "omp", 'printf "%s\\n" "$@" >"$FIXTURE_ROOT/host-omp-argv"')
        write_stub(root / "bin", "agent-secrets", '[[ "$*" == renew ]] || exit 2\n'
                   'cat "$AGENT_SECRETS_KEY_DIR/enrollment" >>"$FIXTURE_ROOT/renewed"\n'
                   'for _ in $(seq 300); do [[ ! -e "$FIXTURE_ROOT/end-renew" ]] || exit 0; sleep 0.05; done')
        write_stub(root / "box-bin", "omp", f'exec "{sys.executable}" "{__file__}" --box-omp "$@"')
        write_stub(root / "box-bin", "agentbox", "exit 0")
        runtime = f"/run/user/{os.getuid()}"
        run = ["bun", str(DOTFILES / "scripts/agentbox-run.ts"), "omp", "--profile", "lane", "--resume", OTHER,
               "original launch prompt"]
        actual = Path(f"/proc/{runner.pid}/stat").read_text().rsplit(") ", 1)[1].split()
        fake_process(self.proc, INIT, 1, 1, ["/sbin/docker-init"])
        fake_process(self.proc, RUNNER, INIT, 2, run)
        fake_process(self.proc, runner.pid, RUNNER, 3, ["omp", "--resume", str(self.transcript)], int(actual[19]))
        (self.run_user / "agentbox-runner").write_text("version=1\npid=2\n")
        time.sleep(2 / os.sysconf("SC_CLK_TCK"))
        write_report(self.run_user / "agentbox-session", 3, SID, str(self.transcript))
        self.container = root / "container.json"
        self.container.write_text(json.dumps({
            "Id": CID, "Name": f"/{BOX}", "pids": [INIT, RUNNER, runner.pid],
            "State": {"Status": "running", "Pid": INIT, "ExitCode": 0, "StartedAt": "old"},
            "HostConfig": {"Runtime": "sysbox-runc", "Init": True, "AutoRemove": False, "PidMode": "",
                           "RestartPolicy": {"Name": "no"}},
            "Config": {"Hostname": BOX, "WorkingDir": str(work), "Cmd": run,
                       "Env": [f"XDG_RUNTIME_DIR={runtime}", "OMP_SESSION_STORAGE=file"]},
            "Mounts": [{"Type": "bind", "Destination": runtime, "Source": str(self.run_user), "RW": True}],
        }))
        self.error = root / "exec-error"
        self.error.write_text(OCI_FAILURE)
        self.pending = self.run_user.parent / "exec-recovery.json"

    def run(self, *args: str | Path, stdin: str | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        return subprocess.run(args, cwd=self.root, env=self.env, capture_output=True, text=True,
                              input=stdin, timeout=timeout, check=False)

    def recover_with_inspect_interruption(self) -> subprocess.CompletedProcess[str]:
        return self.run(
            sys.executable, Path(__file__), "--inject-inspect-timeout", "--resume",
            "--dotfiles", DOTFILES, "--run-base", self.root / "run",
            "--records", self.root / "records", "--proc", self.proc,
            "--collector", self.root / "collector", SID, timeout=75,
        )

    def calls(self, command: str) -> list[list[str]]:
        path = self.root / "docker.log"
        if not path.exists():
            return []
        return [argv for line in path.read_text().splitlines() if (argv := json.loads(line))[0] == command]


@pytest.fixture(scope="session")
def bun_path() -> str:
    return subprocess.check_output(["bun", "--print", "process.execPath"], cwd=DOTFILES, text=True).strip()


@contextmanager
def observing_hup(marker: Path) -> Iterator[subprocess.Popen[str]]:
    runner = subprocess.Popen(
        [sys.executable, "-c", "import signal, sys, time; from pathlib import Path\n"
         "marker = Path(sys.argv[1])\n"
         "def shutdown(*_):\n"
         "    marker.touch()\n"
         "    delay = marker.with_suffix('.delay')\n"
         "    if delay.is_file():\n"
         "        time.sleep(float(delay.read_text()))\n"
         "    marker.with_suffix('.complete').touch()\n"
         "    sys.exit(129)\n"
         "signal.signal(signal.SIGHUP, shutdown)\n"
         "print('ready', flush=True); signal.pause()", str(marker)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert runner.stdout is not None and runner.stdout.readline().strip() == "ready"
        yield runner
    finally:
        runner.terminate()
        runner.wait(timeout=5)
        if runner.stdout:
            runner.stdout.close()


@pytest.fixture
def recovery(tmp_path: Path, bun_path: str):
    try:
        with observing_hup(tmp_path / "shutdown") as runner:
            yield RecoveryFixture(tmp_path, runner, bun_path)
    finally:
        (tmp_path / "end-renew").touch()
        renew_shells = tmp_path / "renew-shells"
        if renew_shells.exists():
            for entry in renew_shells.read_text().splitlines():
                pid, start = entry.split()
                try:
                    fd = os.pidfd_open(int(pid))
                    try:
                        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
                        if fields[19] == start:
                            signal.pidfd_send_signal(fd, signal.SIGTERM)
                    finally:
                        os.close(fd)
                except (FileNotFoundError, ProcessLookupError):
                    pass


@pytest.mark.parametrize("surface", ["new", "omp", "transcript", "restart", "recover-prefix"])
def test_exact_exec_failure_recovers_through_resume(recovery: RecoveryFixture, surface: str) -> None:
    transcript = recovery.transcript.read_bytes()
    if surface == "new":
        result = recovery.run(AGENTBOX, "new", "-e", "OMP_SESSION_STORAGE=file", "--dir", DOTFILES,
                              "--", "omp", "--resume", SID)
    elif surface in {"omp", "transcript"}:
        result = recovery.run(AGENT_SESSION, "omp", "--resume", SID if surface == "omp" else recovery.transcript)
    elif surface == "restart":
        result = recovery.run(AGENTBOX, "restart", "--now", SID)
    else:
        result = recovery.run(AGENTBOX, "recover-exec", SID[:-1])
    assert result.returncode == 0, result.stdout + result.stderr
    assert (recovery.root / "shutdown").is_file()
    assert json.loads((recovery.root / "box-omp-argv").read_text()) == [
        "--profile", "lane", "--resume", str(recovery.transcript),
    ]
    assert (recovery.root / "box-omp-storage").read_text() == "file"
    assert (recovery.root / "box-omp-cwd").read_text() == str(recovery.root / "original-work")
    assert (recovery.root / "original-work" / "persisted").read_text() == "work that belongs to this box\n"
    assert recovery.transcript.read_bytes() == transcript
    assert not (recovery.run_user / "agentbox-exec-recovery").exists()
    assert recovery.calls("start") == [["start", CID]]
    assert recovery.calls("run") == recovery.calls("rm") == []
    assert not any(call[1:2] == ["-d"] for call in recovery.calls("exec"))
    assert not recovery.pending.exists()


def test_healthy_resume_keeps_the_existing_single_id_and_list_liveness(recovery: RecoveryFixture) -> None:
    recovery.error.unlink()
    live = DOTFILES / "scripts/omp-session-live"
    single = recovery.run(live, SID)
    listed = recovery.run(live, "--list", "--stdin", stdin=f"{SID}\n{OTHER}\n")
    assert single.returncode == 0 and SID in single.stdout, single.stderr
    assert listed.returncode == 0 and listed.stdout.splitlines() == [SID], listed.stderr
    duplicate = recovery.run(AGENT_SESSION, "omp", "--resume", SID)
    assert duplicate.returncode == 3
    assert not (recovery.root / "host-omp-argv").exists()
    assert not (recovery.root / "shutdown").exists()
    assert recovery.calls("start") == recovery.calls("wait") == []


def configure_sql_store(recovery: RecoveryFixture) -> None:
    container = json.loads(recovery.container.read_text())
    runtime = f"/run/user/{os.getuid()}"
    sql = recovery.root / "xdg" / "omp-session-sql"
    sql.mkdir(parents=True)
    (sql / "dsn").write_text("postgres://fixture@127.0.0.1:5432/omp_sessions?sslmode=disable")
    container["Config"]["Env"].extend(["OMP_SESSION_STORAGE=sql",
                                        f"OMP_SESSION_SQL_DSN_FILE={runtime}/omp-session-sql/dsn"])
    container["Mounts"].append({"Type": "bind", "Destination": f"{runtime}/omp-session-sql",
                                "Source": str(sql), "RW": False})
    recovery.container.write_text(json.dumps(container))
    recovery.transcript.unlink()
    row = json.dumps([str(recovery.transcript), 100, 12])
    write_stub(recovery.root / "bin", "psql", 'sql="$(cat)"\n'
               'case "$sql" in\n'
               '  *omp_session_leases*)\n'
               '    if [[ -e "$FIXTURE_ROOT/live-lease" ]]; then\n'
               '        now="$(date +%s%3N)"\n'
               f'        printf "L\\t%s\\tlease-holder\\t34\\t%s\\t%s\\n" "{SID}" "$now" "$now"\n'
               '        touch "$FIXTURE_ROOT/lease-read"\n'
               '    fi\n'
               '    printf "E\\n" ;;\n'
               f'  *omp_session_files*) [[ -e "$FIXTURE_ROOT/no-stored-row" ]] || printf \'%s\\n\' \'{row}\' ;;\n'
               '  *) exit 1 ;;\n'
               'esac')
    recovery.env.pop("OMP_SESSION_FILE_STORAGE")


def test_sql_resume_keeps_the_original_box_store(recovery: RecoveryFixture) -> None:
    configure_sql_store(recovery)
    resumed = recovery.run(AGENT_SESSION, "omp", "--resume", SID)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert not recovery.transcript.exists()
    assert json.loads((recovery.root / "box-omp-argv").read_text()) == [
        "--profile", "lane", "--resume", str(recovery.transcript),
    ]
    assert (recovery.root / "box-omp-storage").read_text() == "sql"


def wait_for(path: Path) -> None:
    deadline = time.monotonic() + 15
    while not path.is_file():
        assert time.monotonic() < deadline, path
        time.sleep(0.05)


def test_automatic_resume_does_not_recover_a_box_by_shared_prefix(recovery: RecoveryFixture) -> None:
    fake_process(recovery.proc, 595405, 1, 595405, ["omp", "--resume", OTHER])
    (recovery.proc / "595405" / "cgroup").write_text("0::/user.slice\n")
    duplicate = recovery.run(AGENT_SESSION, "omp", "--resume", SID[:-1])
    assert duplicate.returncode == 3
    assert not (recovery.root / "host-omp-argv").exists()
    assert not (recovery.root / "shutdown").exists()
    assert recovery.calls("wait") == recovery.calls("start") == []


@pytest.mark.parametrize("missing", [True, False])
def test_pending_recovery_distinguishes_missing_container_from_docker_failure(
    recovery: RecoveryFixture, missing: bool,
) -> None:
    (recovery.root / "fail-start").touch()
    first = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert first.returncode == 2 and recovery.pending.exists()
    (recovery.root / "saved-id-error").write_text(
        f"Error response from daemon: No such container: {CID}" if missing else "Cannot connect to the Docker daemon"
    )
    resumed = recovery.run(AGENT_SESSION, "omp", "--resume", SID)
    assert resumed.returncode == (0 if missing else 3), resumed.stdout + resumed.stderr
    assert recovery.pending.exists() is not missing
    if missing:
        assert (recovery.root / "host-omp-argv").read_text().splitlines() == ["--resume", SID]
    else:
        assert not (recovery.root / "host-omp-argv").exists()
    assert recovery.calls("start") == [["start", CID]]
    assert recovery.calls("rm") == []


def test_pending_recovery_collector_preserves_the_box(recovery: RecoveryFixture) -> None:
    (recovery.root / "fail-start").touch()
    assert recovery.run(AGENTBOX, "recover-exec", BOX).returncode == 2
    write_stub(recovery.root / "bin", "systemctl", "exit 0")
    old = time.time() - 7200
    runtime = recovery.run_user.parent
    records = recovery.root / "records"
    for path in (runtime, *runtime.rglob("*"), *records.iterdir()):
        os.utime(path, (old, old))
    collector = f'source "{AGENTBOX}"; collect_box "{BOX}"'
    result = recovery.run("bash", "-c", collector)
    assert result.returncode == 1 and recovery.pending.exists()
    assert recovery.calls("rm") == []
    assert not (recovery.root / "container-removed").exists()
    recovery.pending.unlink()
    os.utime(runtime, (old, old))
    removed = recovery.run("bash", "-c", collector)
    assert removed.returncode == 0, removed.stdout + removed.stderr
    assert recovery.calls("rm") == [["rm", "-v", BOX]]
    assert (recovery.root / "container-removed").is_file()


def test_pre_signal_identity_change_unwinds_pending_recovery(recovery: RecoveryFixture) -> None:
    with attached_launcher(recovery) as (host, waiter):
        (recovery.root / "switch-before-signal").touch()
        result = recovery.run(AGENTBOX, "recover-exec", BOX)
        assert result.returncode == 2
        assert not recovery.pending.exists()
        assert host.poll() is None
        assert waiter_state(waiter) != "T"
        assert not (recovery.root / "shutdown").exists()
        assert recovery.calls("start") == recovery.calls("wait") == []


def test_final_census_failure_releases_the_waiter_without_signalling(recovery: RecoveryFixture) -> None:
    with attached_launcher(recovery) as (host, waiter):
        (recovery.root / "fail-final-census").touch()
        failed = recovery.run(AGENTBOX, "recover-exec", BOX)
        assert failed.returncode == 2
        assert (recovery.root / "final-census-failed").is_file()
        assert not (recovery.root / "shutdown").exists()
        assert recovery.calls("start") == recovery.calls("wait") == []
        assert not recovery.pending.exists()
        assert host.poll() is None and waiter_state(waiter) != "T"


def test_retry_after_unknown_signal_releases_waiter_when_same_main_changed_session(
    recovery: RecoveryFixture,
) -> None:
    with attached_launcher(recovery) as (host, waiter):
        (recovery.root / "lose-signal-response").touch()
        first = recovery.run(AGENTBOX, "recover-exec", BOX)
        assert first.returncode == 2 and recovery.pending.exists()
        assert waiter_state(waiter) == "T"
        other_file = recovery.transcript.with_name(recovery.transcript.name.replace(SID, OTHER))
        other_file.write_text(json.dumps({"type": "session", "id": OTHER}) + "\n")
        write_report(recovery.run_user / "agentbox-session", 3, OTHER, str(other_file))
        second = recovery.run(AGENTBOX, "recover-exec", BOX)
        assert second.returncode == 2
        assert not (recovery.root / "shutdown").exists()
        assert recovery.calls("start") == recovery.calls("wait") == []
        assert not recovery.pending.exists()
        assert host.poll() is None and waiter_state(waiter) != "T"


def test_retry_waits_when_the_exact_original_main_already_exited(recovery: RecoveryFixture) -> None:
    (recovery.root / "lose-signal-response").touch()
    first = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert first.returncode == 2 and recovery.pending.exists()
    recovery.main.terminate()
    recovery.main.wait(timeout=5)
    (recovery.root / "main-exited").touch()
    resumed = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert not (recovery.root / "shutdown").exists()
    assert recovery.calls("wait") == []
    assert recovery.calls("start") == [["start", CID]]
    assert not recovery.pending.exists()


@pytest.mark.parametrize(("acknowledged", "report_arrives"), [(False, True), (True, True), (False, False)])
def test_replacement_main_is_never_signalled(
    recovery: RecoveryFixture, acknowledged: bool, report_arrives: bool,
) -> None:
    with attached_launcher(recovery) as (host, waiter):
        if not acknowledged:
            (recovery.root / "lose-signal-response").touch()
            first = recovery.run(AGENTBOX, "recover-exec", BOX)
            assert first.returncode == 2 and recovery.pending.exists()
            assert waiter_state(waiter) == "T"
            recovery.main.terminate()
            recovery.main.wait(timeout=5)
        old_report = (recovery.run_user / "agentbox-session").read_bytes()
        replacement_hup = recovery.root / "replacement-hup"
        with observing_hup(replacement_hup) as replacement:
            fields = Path(f"/proc/{replacement.pid}/stat").read_text().rsplit(") ", 1)[1].split()
            fake_process(recovery.proc, replacement.pid, RUNNER, 4, ["omp"], int(fields[19]))
            if acknowledged:
                (recovery.root / "replacement-on-hup").write_text(str(replacement.pid))
            else:
                container = json.loads(recovery.container.read_text())
                container["pids"] = [INIT, RUNNER, replacement.pid]
                recovery.container.write_text(json.dumps(container))
            if report_arrives:
                (recovery.root / "delayed-replacement-report").write_text(
                    json.dumps([replacement.pid, 4, SID, str(recovery.transcript)])
                )
            refused = recovery.run(AGENTBOX, "recover-exec", BOX)
            assert refused.returncode == 2, refused.stdout + refused.stderr
            assert replacement.poll() is None and not replacement_hup.exists()
            assert (recovery.root / "shutdown").is_file() is acknowledged
            assert recovery.calls("wait") == recovery.calls("start") == []
            refreshed = (recovery.run_user / "agentbox-session").read_bytes() != old_report
            assert refreshed is report_arrives
            assert recovery.pending.exists() is not report_arrives
            assert host.poll() is None
            if not report_arrives:
                assert str(recovery.main.pid) in refused.stderr
            assert (waiter_state(waiter) == "T") is not report_arrives


def test_acknowledged_hangup_can_finish_a_slow_graceful_shutdown(recovery: RecoveryFixture) -> None:
    settings = run_path(str(DOTFILES / "scripts/agentbox-exec-recovery.py"))
    short_timeout = cast(int, settings["MAIN_GONE_TIMEOUT"])
    (recovery.root / "shutdown.delay").write_text(str(short_timeout + 1))
    result = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert result.returncode == 0, result.stdout + result.stderr
    assert recovery.main.wait(timeout=5) == 129
    begun = (recovery.root / "shutdown").stat().st_mtime_ns
    saved = (recovery.root / "shutdown.complete").stat().st_mtime_ns
    assert saved - begun > short_timeout * 1_000_000_000
    assert recovery.calls("wait") == []
    assert recovery.calls("start") == [["start", CID]]
    assert not recovery.pending.exists()


@pytest.mark.parametrize("phase", ["shutdown", "startup", "renewal-recheck"])
def test_resume_survives_a_bounded_inspect_timeout(recovery: RecoveryFixture, phase: str) -> None:
    if phase == "renewal-recheck":
        add_enrollment(recovery)
    (recovery.root / "inspect-interruption").write_text(json.dumps({"phase": phase}))
    with attached_launcher(recovery):
        resumed = recovery.recover_with_inspect_interruption()
        assert resumed.returncode == 0, resumed.stdout + resumed.stderr
        assert recovery.main.wait(timeout=5) == 129
        assert (recovery.root / "interrupted-inspects").read_text().splitlines() == [phase]
        assert recovery.calls("start") == [["start", CID]]
        assert not recovery.pending.exists()
        wait_for(recovery.root / "reattached")


def test_shutdown_inspect_timeouts_keep_the_record_and_waiter(recovery: RecoveryFixture) -> None:
    (recovery.root / "inspect-interruption").write_text(json.dumps({"phase": "shutdown", "repeat": True}))
    with attached_launcher(recovery) as (host, waiter):
        refused = recovery.recover_with_inspect_interruption()
        assert refused.returncode == 2, refused.stdout + refused.stderr
        assert len((recovery.root / "interrupted-inspects").read_text().splitlines()) > 1
        assert recovery.main.wait(timeout=5) == 129
        assert json.loads(recovery.pending.read_text())["shutdown"]
        assert host.poll() is None and waiter_state(waiter) == "T"
        assert recovery.calls("start") == recovery.calls("attach") == recovery.calls("rm") == []


def test_shutdown_inspect_error_keeps_the_record_and_waiter(recovery: RecoveryFixture) -> None:
    (recovery.root / "inspect-interruption").write_text(json.dumps({"phase": "shutdown", "error": True}))
    with attached_launcher(recovery) as (host, waiter):
        refused = recovery.recover_with_inspect_interruption()
        assert refused.returncode == 2, refused.stdout + refused.stderr
        assert "test Docker inspect failure" in refused.stderr
        assert (recovery.root / "interrupted-inspects").read_text().splitlines() == ["shutdown"]
        assert recovery.main.wait(timeout=5) == 129
        assert json.loads(recovery.pending.read_text())["shutdown"]
        assert host.poll() is None and waiter_state(waiter) == "T"
        assert recovery.calls("start") == recovery.calls("attach") == recovery.calls("rm") == []


@pytest.mark.parametrize("generation", ["foreign", "new"])
def test_shutdown_recheck_timeout_keeps_the_waiter_for_a_changed_container(
    recovery: RecoveryFixture, generation: str,
) -> None:
    (recovery.root / "inspect-interruption").write_text(
        json.dumps({"phase": "shutdown-recheck", "generation": generation})
    )
    replacement_hup = recovery.root / "replacement-hup"
    with attached_launcher(recovery) as (host, waiter), observing_hup(replacement_hup) as replacement:
        fields = Path(f"/proc/{replacement.pid}/stat").read_text().rsplit(") ", 1)[1].split()
        fake_process(recovery.proc, replacement.pid, RUNNER, 4, ["omp"], int(fields[19]))
        (recovery.root / "replacement-on-hup").write_text(str(replacement.pid))
        (recovery.root / "delayed-replacement-report").write_text(
            json.dumps([replacement.pid, 4, SID, str(recovery.transcript)])
        )
        refused = recovery.recover_with_inspect_interruption()
        assert refused.returncode == 2, refused.stdout + refused.stderr
        expected = ["ba" * 32, "old"] if generation == "foreign" else [CID, "replacement"]
        assert json.loads((recovery.root / "changed-inspect-response").read_text()) == expected
        assert (recovery.root / "interrupted-inspects").read_text().splitlines() == ["shutdown-recheck"]
        assert recovery.main.wait(timeout=5) == 129
        assert replacement.poll() is None and not replacement_hup.exists()
        assert json.loads(recovery.pending.read_text())["shutdown"]
        assert host.poll() is None and waiter_state(waiter) == "T"
        assert recovery.calls("start") == recovery.calls("attach") == recovery.calls("rm") == []


def test_renewal_recheck_timeout_keeps_the_waiter_for_a_new_generation(recovery: RecoveryFixture) -> None:
    add_enrollment(recovery)
    (recovery.root / "inspect-interruption").write_text(
        json.dumps({"phase": "renewal-recheck", "generation": "new"})
    )
    with attached_launcher(recovery) as (host, waiter):
        refused = recovery.recover_with_inspect_interruption()
        assert refused.returncode == 2, refused.stdout + refused.stderr
        assert json.loads((recovery.root / "changed-inspect-response").read_text()) == [CID, "replacement"]
        assert (recovery.root / "interrupted-inspects").read_text().splitlines() == ["renewal-recheck"]
        assert json.loads(recovery.pending.read_text())["drained"]
        assert host.poll() is None and waiter_state(waiter) == "T"
        assert recovery.calls("start") == [["start", CID]]
        assert recovery.calls("attach") == recovery.calls("rm") == []


# The cases above raise TimeoutExpired from a wrapper around `command`, so the Docker double has
# always exited on its own and no test since has run a real `docker inspect` to its timeout. That
# the timed-out process is dead before the retry goes out was left unproven. Here the shipped
# `command` (subprocess.run with a timeout) starts a real process that hangs, and this process
# keeps every Popen the run started: `states[1]` is the exit status of the timed-out one at the
# moment the retry is about to start, so -SIGKILL there is the kill, and None is the regression.
# Reading it in the retry's own process instead would leave the kill a process start late.
def test_a_timed_out_inspect_kills_its_docker_before_the_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hang = tmp_path / "hang-inspect"
    hang.touch()
    (tmp_path / "inspect-answer").write_text(json.dumps([{"Id": CID, "State": {"Status": "running"}}]))
    write_stub(tmp_path / "bin", "docker", HANGING_INSPECT)
    monkeypatch.setenv("FIXTURE_ROOT", str(tmp_path))
    monkeypatch.setenv("FIXTURE_HANG", str(INSPECT_HANG))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    settings = run_path(str(DOTFILES / "scripts/agentbox-exec-recovery.py"))["main"].__globals__
    budget = cast("Callable[..., float]", settings["docker_timeout"])
    start_process = cast("Callable[..., subprocess.Popen[str]]", subprocess.Popen)
    started: list[subprocess.Popen[str]] = []
    states: list[list[int | None]] = []

    # Only the clock shrinks, through docker_timeout's own `limit`, as the renewal check passes 60.
    def one_inspect(deadline: float | None, limit: float = INSPECT_LIMIT) -> float:
        return budget(deadline, limit)

    # Reads the inspections started so far, then starts the real one: every kill, wait and timeout
    # here is the shipped code's. Only the first of them finds the marker and hangs.
    def watched(*args: object, **kwargs: object) -> subprocess.Popen[str]:
        if args[:1] != (("docker", "inspect", "--type", "container", CID),):
            return start_process(*args, **kwargs)
        states.append([process.poll() for process in started])
        if started:
            hang.unlink(missing_ok=True)
        process = start_process(*args, **kwargs)
        started.append(process)
        return process

    settings["docker_timeout"] = one_inspect
    monkeypatch.setattr(subprocess, "Popen", watched)
    retry_inspect = cast("Callable[[str, float], object]", settings["inspect_until_deadline"])
    try:
        container = retry_inspect(CID, time.monotonic() + INSPECT_DEADLINE)
    finally:
        for process in started:
            if process.poll() is None:
                process.kill()
            try:
                _ = process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    assert container == {"Id": CID, "State": {"Status": "running"}}
    assert len(started) >= 2 and states[0] == [], states
    assert states[1] == [-signal.SIGKILL], states
    assert [codes for codes in states if None in codes] == [], states


def leave_original_stopped_after_lost_reply(recovery: RecoveryFixture) -> dict[str, object]:
    (recovery.root / "lose-signal-response").touch()
    first = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert first.returncode == 2 and recovery.pending.exists()
    recovery.main.terminate()
    assert recovery.main.wait(timeout=5) == -signal.SIGTERM
    (recovery.proc / str(recovery.main.pid) / "comm").write_text("gone\n")
    container = json.loads(recovery.container.read_text())
    container["State"].update(Status="exited", Pid=0, ExitCode=128 + signal.SIGTERM)
    container["pids"] = []
    recovery.container.write_text(json.dumps(container))
    return container


@pytest.mark.parametrize("reported", [True, False])
def test_stopped_box_with_unusable_report_preserves_the_box_and_paused_waiter(
    recovery: RecoveryFixture, reported: bool,
) -> None:
    with attached_launcher(recovery) as (host, waiter):
        container = leave_original_stopped_after_lost_reply(recovery)
        start = Path(f"/proc/{waiter}/stat").read_text().rsplit(") ", 1)[1].split()[19]
        report = recovery.run_user / "agentbox-session"
        other_file = recovery.transcript.with_name(f"relocated_{OTHER}.jsonl")
        if reported:
            write_report(report, 3, OTHER, str(other_file))
        else:
            report.unlink()
        refused = recovery.run(AGENTBOX, "recover-exec", BOX)
        assert refused.returncode == 2
        assert recovery.pending.exists() and json.loads(recovery.container.read_text()) == container
        assert host.poll() is None and waiter_state(waiter) == "T"
        assert recovery.calls("start") == recovery.calls("rm") == []
        assert all(value in refused.stderr for value in (CID, SID, str(recovery.transcript), str(waiter), start))
        assert str(recovery.pending) in refused.stderr
        if reported:
            assert OTHER in refused.stderr and str(other_file) in refused.stderr


@pytest.mark.parametrize("evidence", ["valid", "changed-report", "missing-report", "missing-store", "live-lease"])
def test_retry_after_nonstandard_exit_depends_on_session_evidence(
    recovery: RecoveryFixture, evidence: str,
) -> None:
    configure_sql_store(recovery)
    container = leave_original_stopped_after_lost_reply(recovery)
    other_file = recovery.transcript.with_name(f"relocated_{SID}.jsonl")
    if evidence == "changed-report":
        write_report(recovery.run_user / "agentbox-session", 3, SID, str(other_file))
    elif evidence == "missing-report":
        (recovery.run_user / "agentbox-session").unlink()
    elif evidence == "missing-store":
        (recovery.root / "no-stored-row").touch()
    elif evidence == "live-lease":
        (recovery.root / "live-lease").touch()
    retried = recovery.run(AGENTBOX, "recover-exec", BOX, timeout=75 if evidence == "live-lease" else 30)
    if evidence == "live-lease":
        assert (recovery.root / "lease-read").is_file()
    assert not (recovery.root / "shutdown").exists()
    assert recovery.calls("wait") == []
    if evidence == "valid":
        assert retried.returncode == 0, retried.stdout + retried.stderr
        assert recovery.calls("start") == [["start", CID]]
        assert json.loads((recovery.root / "box-omp-argv").read_text())[-2:] == [
            "--resume", str(recovery.transcript),
        ]
        assert not recovery.transcript.exists()
        assert not recovery.pending.exists()
    else:
        assert retried.returncode == 2, retried.stdout + retried.stderr
        assert recovery.calls("start") == []
        assert not (recovery.root / "box-omp-argv").exists()
        if evidence in {"changed-report", "missing-report"}:
            assert recovery.pending.exists()
            assert json.loads(recovery.container.read_text()) == container
            assert CID in retried.stderr and SID in retried.stderr and str(recovery.transcript) in retried.stderr
        if evidence == "changed-report":
            assert str(other_file) in retried.stderr


@pytest.mark.parametrize("defer_runner", [False, True])
def test_retry_accepts_a_rewritten_report_of_the_same_session(
    recovery: RecoveryFixture, defer_runner: bool,
) -> None:
    (recovery.root / "lose-signal-response").touch()
    first = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert first.returncode == 2 and recovery.pending.exists()
    report = recovery.run_user / "agentbox-session"
    old_inode = report.stat().st_ino
    write_report(report, 3, SID, str(recovery.transcript))
    assert report.stat().st_ino != old_inode
    rewritten = report.read_bytes()
    if defer_runner:
        (recovery.root / "defer-runner").touch()
    resumed = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert (recovery.root / "shutdown").is_file()
    assert recovery.calls("wait") == []
    assert recovery.calls("start") == [["start", CID]]
    if defer_runner:
        assert (recovery.root / "report-before-runner").read_bytes() == rewritten
        assert not (recovery.root / "defer-runner").exists()
    assert not recovery.pending.exists()


def test_unknown_signal_result_keeps_the_recovery_record(recovery: RecoveryFixture) -> None:
    (recovery.root / "lose-signal-response").touch()
    result = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert result.returncode == 2 and recovery.pending.exists()
    (recovery.run_user / "agentbox-session").unlink()
    retried = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert retried.returncode == 2 and recovery.pending.exists()
    assert not (recovery.root / "shutdown").exists()
    assert recovery.calls("start") == recovery.calls("wait") == []


def add_enrollment(recovery: RecoveryFixture) -> None:
    keydir = recovery.run_user.parent / "agent-secrets"
    keydir.mkdir()
    (keydir / "enrollment").write_text("test-enrollment\n")


def test_enrolled_box_keeps_pending_recovery_when_renewal_cannot_be_started(recovery: RecoveryFixture) -> None:
    add_enrollment(recovery)
    (recovery.root / "fail-renew-launch").touch()
    result = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert result.returncode == 2 and recovery.pending.exists()
    assert recovery.calls("start") == [["start", CID]]
    assert not (recovery.root / "renewed").exists()
    (recovery.root / "fail-renew-launch").unlink()
    retried = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    wait_for(recovery.root / "renewed")
    assert (recovery.root / "renewed").read_text().splitlines() == ["test-enrollment"]
    assert recovery.calls("start") == [["start", CID]]
    assert not recovery.pending.exists()


def test_lost_renewal_confirmation_reuses_the_running_loop(recovery: RecoveryFixture) -> None:
    add_enrollment(recovery)
    (recovery.root / "lose-renew-confirmation").touch()
    result = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert result.returncode == 2 and recovery.pending.exists()
    wait_for(recovery.root / "renewed")
    retried = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert len([call for call in recovery.calls("exec") if call[1:2] == ["-d"]]) == 1
    assert (recovery.root / "renewed").read_text().splitlines() == ["test-enrollment"]
    assert recovery.calls("start") == [["start", CID]]
    assert not recovery.pending.exists()


def test_renewal_survives_a_probe_holding_the_lock_during_start(recovery: RecoveryFixture) -> None:
    add_enrollment(recovery)
    (recovery.root / "probe-holds-renew-lock").touch()
    result = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert result.returncode == 0, result.stdout + result.stderr
    wait_for(recovery.root / "renewed")
    assert (recovery.root / "renewed").read_text().splitlines() == ["test-enrollment"]
    assert len([call for call in recovery.calls("exec") if call[1:2] == ["-d"]]) == 1
    assert not recovery.pending.exists()


def test_renewal_command_needs_to_confirm_a_running_loop(recovery: RecoveryFixture) -> None:
    add_enrollment(recovery)
    dotfiles = recovery.root / "callback-dotfiles"
    scripts = dotfiles / "scripts"
    scripts.mkdir(parents=True)
    (dotfiles / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")
    for script in ("agentbox-exec-recovery.py", "agentbox-run.ts", "omp-session-live"):
        (scripts / script).symlink_to(DOTFILES / "scripts" / script)
    write_stub(scripts, "agentbox", f'touch "$FIXTURE_ROOT/renewal-shell-ended"\nexit 0')
    container = json.loads(recovery.container.read_text())
    argv = container["Config"]["Cmd"]
    argv[1] = str(scripts / "agentbox-run.ts")
    recovery.container.write_text(json.dumps(container))
    (recovery.proc / str(RUNNER) / "cmdline").write_text("\0".join(argv) + "\0")
    recovery.env["DOTFILES_DIR"] = str(dotfiles)
    result = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert (recovery.root / "renewal-shell-ended").is_file(), result.stdout + result.stderr
    assert result.returncode == 2 and recovery.pending.exists()
    assert not (recovery.root / "renewed").exists()



def waiter_state(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[0]


@contextmanager
def attached_launcher(recovery: RecoveryFixture) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    wrapper = recovery.root / "agentbox-self-fixture"
    wrapper.write_text(
        f'source "{AGENTBOX}"\n'
        'reenroll_if_not_live() { :; }\n'
        'launch() {\n'
        '    local interrupted=0 hung_up=0\n'
        f'    box_record_write "{BOX}" "{SID}" omp "{"x" * 10_000}"\n'
        f'    box_run "{BOX}" 0 omp docker run --name "{BOX}"\n'
        '}\nlaunch\n'
    )
    host = subprocess.Popen(["bash", str(wrapper), "new"], cwd=recovery.root, env=recovery.env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    waiter_fd = None
    try:
        attached = recovery.root / "attached-client"
        wait_for(attached)
        client, waiter = map(int, attached.read_text().split())
        waiter_fd = os.pidfd_open(waiter)
        for pid in (host.pid, waiter):
            (recovery.proc / str(pid)).symlink_to(f"/proc/{pid}")
        node = recovery.proc / str(client)
        node.mkdir()
        (node / "cmdline").write_text(f"docker\0run\0--name\0{BOX}\0")
        yield host, waiter
    finally:
        # Failures can leave the waiter held for a retry. Unblock only these fixture processes.
        host.terminate()
        host.wait(timeout=5)
        if waiter_fd is not None:
            try:
                signal.pidfd_send_signal(waiter_fd, signal.SIGTERM)
                signal.pidfd_send_signal(waiter_fd, signal.SIGCONT)
            except ProcessLookupError:
                pass
            finally:
                os.close(waiter_fd)
        (recovery.root / "end-attach").touch()


def test_old_attached_launcher_waits_through_stop_and_reattaches(recovery: RecoveryFixture) -> None:
    add_enrollment(recovery)
    with attached_launcher(recovery) as (host, _waiter):
        result = recovery.run(AGENTBOX, "recover-exec", BOX)
        assert result.returncode == 0, result.stdout + result.stderr
        wait_for(recovery.root / "reattached")
        assert host.poll() is None
        calls = [json.loads(line) for line in (recovery.root / "docker.log").read_text().splitlines()]
        renew = next(call for call in calls if call[:2] == ["exec", "-d"])
        assert renew[2:5] == ["--user", "ubuntu", CID]
        assert calls.index(["start", CID]) < calls.index(renew) < calls.index(["attach", BOX])
        assert recovery.calls("rm") == []
        assert not recovery.pending.exists()


@pytest.mark.parametrize("foreign_handoff", [False, True])
def test_retiring_missing_id_leaves_a_same_name_replacement_untouched(
    recovery: RecoveryFixture, foreign_handoff: bool,
) -> None:
    with attached_launcher(recovery) as (host, waiter):
        (recovery.root / "fail-start").touch()
        first = recovery.run(AGENTBOX, "recover-exec", BOX)
        assert first.returncode == 2 and recovery.pending.exists()
        handoff = recovery.run_user / "agentbox-exec-recovery"
        assert handoff.is_file()
        replacement_data = "belongs to the replacement's owner\n"
        if foreign_handoff:
            handoff.write_text(replacement_data)
        assert waiter_state(waiter) == "T"
        replacement = json.loads(recovery.container.read_text())
        replacement["Id"] = "ba" * 32
        recovery.container.write_text(json.dumps(replacement))
        (recovery.root / "saved-id-error").write_text(f"Error response from daemon: No such container: {CID}")
        retried = recovery.run(AGENT_SESSION, "omp", "--resume", SID)
        assert retried.returncode == 0, retried.stdout + retried.stderr
        assert host.poll() is None and waiter_state(waiter) == "T"
        assert str(waiter) in retried.stderr
        assert recovery.calls("start") == [["start", CID]]
        assert recovery.calls("attach") == recovery.calls("rm") == []
        assert not recovery.pending.exists()
        if foreign_handoff:
            assert handoff.read_text() == replacement_data
        else:
            assert not handoff.exists()


def test_unavailable_old_name_keeps_receipt_until_waiter_can_be_decided(recovery: RecoveryFixture) -> None:
    with attached_launcher(recovery) as (host, waiter):
        (recovery.root / "fail-start").touch()
        failed = recovery.run(AGENTBOX, "recover-exec", BOX)
        assert failed.returncode == 2 and recovery.pending.exists()
        (recovery.root / "saved-id-error").write_text(f"Error response from daemon: No such container: {CID}")
        (recovery.root / "name-lookup-fails").touch()
        refused = recovery.run(AGENT_SESSION, "omp", "--resume", SID)
        assert refused.returncode == 3, refused.stdout + refused.stderr
        assert (recovery.root / "name-read-before-retirement").is_file()
        assert host.poll() is None and waiter_state(waiter) == "T"
        assert recovery.pending.exists()
        assert not (recovery.root / "host-omp-argv").exists()
        (recovery.root / "name-lookup-fails").unlink()
        replacement = json.loads(recovery.container.read_text())
        replacement["Id"] = "ba" * 32
        recovery.container.write_text(json.dumps(replacement))
        resumed = recovery.run(AGENT_SESSION, "omp", "--resume", SID)
        assert resumed.returncode == 0, resumed.stdout + resumed.stderr
        assert not recovery.pending.exists()
        assert waiter_state(waiter) == "T" and recovery.calls("attach") == []
        assert recovery.calls("rm") == []


def test_failed_start_preserves_and_retries_the_already_stopped_box(recovery: RecoveryFixture) -> None:
    fail = recovery.root / "fail-start"
    fail.touch()
    failed = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert failed.returncode == 2
    assert recovery.pending.exists()
    assert (recovery.root / "shutdown").is_file()
    assert recovery.transcript.is_file()
    fail.unlink()
    resumed = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert recovery.calls("wait") == []
    assert recovery.calls("start") == [["start", CID], ["start", CID]]
    assert not recovery.pending.exists()


@pytest.mark.parametrize("condition", ["healthy", "other-error", "stale", "another-omp", "reuse"])
def test_recovery_controls_leave_the_box_running(recovery: RecoveryFixture, condition: str) -> None:
    if condition == "healthy":
        recovery.error.unlink()
    elif condition == "other-error":
        recovery.error.write_text("some program said unsafe procfs detected")
    elif condition == "stale":
        write_report(recovery.run_user / "agentbox-session", 44, SID, str(recovery.transcript))
    elif condition == "reuse":
        # A new runner can start a child at the same namespace PID as the old report.
        (recovery.run_user / "agentbox-runner").write_text("version=1\npid=2\n")
    else:
        container = json.loads(recovery.container.read_text())
        extra = 595405
        fake_process(recovery.proc, extra, INIT, 4, ["omp", "--resume", OTHER])
        container["pids"].append(extra)
        recovery.container.write_text(json.dumps(container))
    result = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert not (recovery.root / "host-omp-argv").exists()
    assert result.returncode == (1 if condition in {"healthy", "other-error"} else 2), result.stderr
    assert recovery.calls("rm") == []
    assert not (recovery.root / "shutdown").exists()
    assert not recovery.pending.exists()
    assert recovery.calls("start") == recovery.calls("wait") == []


def test_incompatible_handoff_is_refused_by_the_real_replacement_runner(recovery: RecoveryFixture) -> None:
    before = recovery.transcript.read_bytes()
    (recovery.root / "mutate-handoff").touch()
    refused = recovery.run(AGENTBOX, "recover-exec", BOX)
    assert refused.returncode == 2 and recovery.pending.exists()
    assert not (recovery.root / "box-omp-argv").exists()
    assert recovery.transcript.read_bytes() == before
    assert recovery.calls("rm") == []


def recovery_with_inspect_interruption() -> int:
    main = run_path(str(DOTFILES / "scripts/agentbox-exec-recovery.py"))["main"]
    settings = main.__globals__
    command = settings["command"]

    def inject_timeout(*argv: str, timeout: float = 20, **kwargs: object) -> subprocess.CompletedProcess[str]:
        result = command(*argv, timeout=timeout, **kwargs)
        if argv == ("docker", "inspect", "--type", "container", CID) and result.returncode == 124:
            raise subprocess.TimeoutExpired(argv, timeout)
        return result

    settings["command"] = inject_timeout
    interruption = Path(os.environ["FIXTURE_ROOT"]) / "inspect-interruption"
    if json.loads(interruption.read_text()).get("repeat"):
        settings["STOP_TIMEOUT"] = 8
    sys.argv.pop(1)
    return main()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--box-omp"]:
        sys.exit(box_omp(Path(os.environ["FIXTURE_ROOT"]), sys.argv[2:]))
    if sys.argv[1:2] == ["--inject-inspect-timeout"]:
        sys.exit(recovery_with_inspect_interruption())
    sys.exit(docker_double(Path(os.environ["FIXTURE_ROOT"]), sys.argv[1:]))
