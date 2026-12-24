"""Exercise the host relaunch command, attention hook, and real tmux on a private server."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import final

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
SID = "01daaaaa-0000-7000-8000-000000000001"
PODS = "01a27c74-ab7d-718f-b08c-01a5d5e21ec2"
FAKE = r'''
import ctypes, json, os, signal, subprocess, sys, time, tty
from pathlib import Path

sid, mode = sys.argv[1:3]
transcript = Path(os.environ['HOME']) / ("2026-12-22T00-00-00Z_" + sid + ".jsonl")
record = Path(os.environ['HOME']) / (sid + '.record')
ctypes.CDLL(None).prctl(15, b'omp', 0, 0, 0)
tty.setcbreak(0)
f = transcript.open('a', buffering=1)
def entry(role, reason=None):
    print(json.dumps({'type': 'message', 'message': {'role': role, 'stopReason': reason}}), file=f)
def show(glyph='π', extra=''):
    print('\033[2J\033[H╭── ' + glyph + ' ' + extra, flush=True)
def end():
    entry('assistant', 'stop')
    show()
def hup(*_):
    if mode == 'admission-race':
        entry('user')
        with record.open('a') as r: print('admitted before hangup, no tool dispatched', file=r)
    with record.open('a') as r: print('hup', file=r)
    sys.exit(0)
signal.signal(signal.SIGHUP, hup)
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
print(json.dumps({'type': 'session', 'id': sid, 'cwd': os.getcwd()}), file=f)
if mode == 'busy':
    entry('user')
    show('⠋')
elif mode == 'tool':
    entry('assistant', 'toolUse')
    show() # A stale screen must not override an outstanding tool call.
elif mode == 'tool-stop':
    print(json.dumps({'type': 'message', 'message': {'role': 'assistant', 'stopReason': 'stop',
        'content': [{'type': 'toolCall', 'id': 'one', 'name': 'bash'}]}}), file=f)
    show()
elif mode == 'job-ledger':
    print(json.dumps({'type': 'message', 'message': {'role': 'toolResult',
        'details': {'async': {'state': 'running', 'jobId': 'bg_1', 'type': 'bash'}}}}), file=f)
    end()
else:
    end()
if mode == 'jobs': show(extra='⚙ 1')
if mode == 'children':
    subprocess.Popen(['bash', '-c', 'sleep 45 & wait'])
while True:
    op = os.read(0, 1)
    if not op or op == b'q': break
    if op == b'b':
        entry('user')
        show('⠋')
    if op == b's': show('⠋')  # turn already started, transcript unchanged
    if op == b't': entry('assistant', 'toolUse')  # tool already started, screen unchanged
    if op in (b'i', b'a'):
        if op == b'i': end()
        payload = json.dumps(dict(pane=os.environ['TMUX_PANE'], server=os.environ['TMUX'].split(',')[1],
                                  session=sid, title=sid, at='test', cwd=os.getcwd()))
        subprocess.Popen(['setsid', '-w', os.environ['ATTENTION'], 'push', payload, str(time.time_ns() // 1_000_000)])
'''

SHIM = r'''#!/bin/bash
sid=${2##*_}; sid=${sid%.jsonl}
printf '%s\n' "$*" >>"$HOME/$sid.record"
if [[ "$1" == --restore ]] && tail -1 "$2" | grep -q '"role": "user"'; then
    echo 'continued interrupted turn' >>"$HOME/$sid.record"
fi
export OMP_SESSION_STORAGE=sql
export OMP_SESSION_SQL_DSN_FILE="$XDG_RUNTIME_DIR/omp-session-sql/dsn"
exec /usr/bin/python3 "$HOME/replacement.py" "$@"
'''

REPLACEMENT = r'''
import ctypes, os, sys, tty
from pathlib import Path

ctypes.CDLL(None).prctl(15, b'omp', 0, 0, 0)
sid = Path(sys.argv[2]).stem.rsplit('_', 1)[-1]
Path(os.environ['HOME'], sid + '.pid').write_text(str(os.getpid()))
tty.setcbreak(0)
while os.read(0, 1) not in (b'', b'q'): pass
'''

PSQL = r'''#!/bin/bash
for arg; do
    case "$arg" in sid=*) sid=${arg#*=};; pid=*) pid=${arg#*=};; esac
done
cat >/dev/null
if [[ -e "$HOME/$sid.hold" ]]; then
    touch "$HOME/$sid.probed"
    exit 0
fi
if [[ "$(cat "$HOME/$sid.pid" 2>/dev/null)" == "$pid" ]]; then echo 1; fi
'''


def eventually(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 12
    while not check():
        assert time.monotonic() < deadline, "condition did not become true"
        time.sleep(0.03)


@final
class Harness:
    def __init__(self, root: Path, tmux: str) -> None:
        self.home = root / "home"
        self.home.mkdir()
        self.runtime = root / "run"
        self.runtime.mkdir()
        self.pending = self.runtime / "omp-relaunch"
        self.env = {
            "HOME": str(self.home), "PI_CODING_AGENT_DIR": str(self.home / ".omp"),
            "XDG_RUNTIME_DIR": str(self.runtime), "TMPDIR": str(root),
            "TMUX_TMPDIR": str(root.parent), "PATH": "/usr/bin:/bin:/usr/local/bin",
            "ATTENTION": str(DOTFILES / "scripts/tmux-attention"),
        }
        self.tmux_bin = tmux
        self.socket = "p2" + hashlib.sha256(os.fsencode(root)).hexdigest()[:7]
        self.fake = self.home / "fake.py"
        _ = self.fake.write_text(FAKE)
        _ = (self.home / "replacement.py").write_text(REPLACEMENT)
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        self.env["PATH"] = f"{bin_dir}:" + self.env["PATH"]
        pg = bin_dir / "psql"
        _ = pg.write_text(PSQL)
        pg.chmod(0o700)
        route = self.runtime / "omp-session-sql" / "dsn"
        route.parent.mkdir()
        _ = route.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        checkout = self.home / ".dotfiles"
        (checkout / "shims").mkdir(parents=True)
        (checkout / "scripts").mkdir()
        for path, source in ((checkout / "shims/omp", SHIM), (checkout / "scripts/omp-session-live", "#!/bin/bash\nexit 1\n")):
            _ = path.write_text(source)
            path.chmod(0o700)

    def tmux(self, *args: str, check: bool = True) -> str:
        return subprocess.run([self.tmux_bin, "-L", self.socket, "-f", "/dev/null", *args], env=self.env,
                              text=True, capture_output=True, check=check, timeout=10).stdout

    def start(self, mode: str, sid: str = SID, *env: str) -> None:
        command = shlex.join(["env", "OMP_CONTEXT=theorem", *env, "/usr/bin/python3", str(self.fake), sid, mode, "--resume", sid])
        then = '; exec bash -i'
        if mode == "pane-reused":
            then = '; sleep 45 & printf "%s\\n" "$!" >"$HOME/pane-child"; wait'
        elif mode == "pane-exec":
            then = '; printf "%s\\n" "$$" >"$HOME/pane-child"; exec sleep 45'
        elif mode in ("slow-shim", "held-pane"):
            # A launcher between the pane's shell and omp, as the omp shim is, that runs commands
            # of its own for 3 s after omp exits, as its scope_cleanup does.
            command = shlex.join(["bash", "-c", command + "; for i in 1 2 3 4 5 6; do sleep 0.5; done"])
            if mode == "held-pane":
                # A shell that outlives a respawn-pane -k and then waits, with no child, in a builtin.
                command = f'trap "" HUP; mkfifo "$HOME/pane-fifo"; {command}'
                then = '; read -r -t 20 _ <>"$HOME/pane-fifo"'
        elif mode == "exec-shim":
            # A launcher that runs another program in its own place after omp exits, for longer
            # than a loaded host takes to reach the check (a program that already ended left the
            # pane vacant, and respawning it then is right).
            command = shlex.join(["bash", "-c", command + "; exec sleep 20"])
        _ = self.tmux("new-session", "-d", "-s", sid, "-c", str(self.home), "bash", "-c", command + then)
        eventually(lambda: "╭──" in self.tmux("capture-pane", "-p", "-t", sid))

    def send(self, key: str, sid: str = SID) -> None:
        _ = self.tmux("send-keys", "-t", sid, key)

    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(DOTFILES / "scripts/agentbox"), "relaunch", *args],
                              env=self.env, text=True, capture_output=True, timeout=15)

    def launch(self, *args: str) -> str:
        result = self.cli(*args)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def record(self, sid: str = SID) -> str:
        path = self.home / (sid + ".record")
        return path.read_text() if path.exists() else ""

    def transcript(self, sid: str = SID) -> Path:
        return self.home / ("2026-12-22T00-00-00Z_" + sid + ".jsonl")

    def log(self) -> str:
        path = self.pending / "relaunch.log"
        return path.read_text() if path.exists() else ""


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    tmux = shutil.which("tmux", path="/usr/bin:/bin:/usr/local/bin")
    assert tmux is not None
    harness = Harness(tmp_path, tmux)
    try:
        yield harness
    finally:
        _ = harness.tmux("kill-server", check=False)


def test_busy_request_relaunches_only_after_idle(h: Harness) -> None:
    h.start("busy")
    assert "busy" in h.launch(SID)
    assert (h.pending / SID).exists()
    h.send("a")  # Same hook as an ask; a busy push is not a turn boundary.
    eventually(lambda: "busy" in h.log())
    assert not h.record()
    h.send("i")
    eventually(lambda: f"--restore {h.transcript()}" in h.record())
    assert h.record().splitlines()[0] == "hup"


@pytest.mark.parametrize(("mode", "extra", "reason"), [
    ("idle", (), "would relaunch"), ("children", (), "children"), ("jobs", (), "jobs"),
    ("tool", (), "tool call"), ("idle", ("OMP_SESSION_STORAGE=sql",), "already SQL"),
    ("tool-stop", (), "tool call"), ("job-ledger", (), "jobs"),
    ("idle", ("AGENTBOX_RUNNER_PID=1",), "box session"),
    ("idle", ("OMP_RELAUNCH_MAX_BYTES=1",), "over 50 MB"),
])
def test_dry_run_classifies_sessions_without_writing(h: Harness, mode: str, extra: tuple[str, ...], reason: str) -> None:
    if extra == ("OMP_RELAUNCH_MAX_BYTES=1",):
        h.env["OMP_RELAUNCH_MAX_BYTES"] = "50000000"
    h.start(mode, SID, *extra)
    if extra == ("OMP_RELAUNCH_MAX_BYTES=1",):
        # Most of the bytes live in the subagent directory, not the root transcript.
        tree = h.transcript().with_suffix("")
        tree.mkdir()
        with (tree / "child.jsonl").open("wb") as stream:
            _ = stream.truncate(50_000_001)
    assert any(SID in line and reason in line for line in h.launch("--all", "--dry-run").splitlines())
    assert not h.pending.exists()
    assert not h.record()


def test_dry_run_refuses_an_owned_detached_service(h: Harness) -> None:
    h.start("idle")
    meta = h.home / ".omp/run/daemons/broker/daemons/server/meta.json"
    meta.parent.mkdir(parents=True)
    _ = meta.write_text('{"daemon":{"owner":"' + SID + '","name":"server","state":"running"}}')
    assert "jobs (owned service)" in h.launch(SID, "--dry-run")
    assert not h.pending.exists()
    assert not h.record()


def test_already_idle_relaunches_without_an_attention_event(h: Harness) -> None:
    h.start("idle")
    _ = h.launch(SID)
    eventually(lambda: f"--restore {h.transcript()}" in h.record())


@pytest.mark.parametrize(("operation", "reason"), [("b", "changed"), ("s", "busy"), ("t", "tool call")])
def test_final_read_refuses_after_waiting_for_global_lock(h: Harness, operation: str, reason: str) -> None:
    h.start("busy")
    _ = h.launch(SID)
    with (h.pending / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        h.send("i")
        eventually(lambda: "waiting for relaunch lock" in h.log())
        h.send(operation)
        if operation == "s":
            eventually(lambda: "⠋" in h.tmux("capture-pane", "-p", "-t", SID))
        else:
            marker = '"role": "user"' if operation == "b" else '"stopReason": "toolUse"'
            eventually(lambda: marker in h.transcript().read_text().splitlines()[-1])
    eventually(lambda: f"skip: {reason}" in h.log())
    assert not h.record()
    assert (h.pending / SID).exists()
    h.send("i")
    eventually(lambda: "--restore" in h.record())


@pytest.mark.parametrize("new_file", [False, True], ids=["append", "create"])
def test_final_read_refuses_child_write_during_screen_capture(h: Harness, new_file: bool) -> None:
    h.start("idle")
    child = h.transcript().with_suffix("") / "child.jsonl"
    child.parent.mkdir()
    if not new_file:
        _ = child.write_text('{"type":"message","message":{"role":"assistant","stopReason":"stop"}}\n')
    script = r'''
import importlib.util, sys
from pathlib import Path

source, sid, path = sys.argv[1:]
spec = importlib.util.spec_from_file_location("relaunch", source)
r = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = r
spec.loader.exec_module(r)
s, = (s for s in r.sessions() if s.sid == sid)
guard, reason = r.probe(s)
assert guard is not None, reason
tree = r.tree_snapshot(s.path)
signals = []
r.signal.pidfd_send_signal = lambda fd, sig: signals.append((fd, sig))
r.wait_pid = lambda *_: True
assert not r.replace(s, guard, -1, tree)
assert signals == [(-1, r.signal.SIGHUP)], signals
signals.clear()

screen = r.screen
def capture(session):
    result = screen(session)
    with Path(path).open("a") as handle:
        handle.write('{"type":"custom","customType":"tool_execution_start"}\n')
    return result
r.screen = capture
reason = r.replace(s, guard, -1, tree)
assert "changed transcript" in reason and not signals, (reason, signals)
print(reason)
'''
    result = subprocess.run(["/usr/bin/python3", "-B", "-c", script,
                             str(DOTFILES / "scripts/agentbox-relaunch.py"), SID, str(child)],
                            env=h.env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert "changed transcript" in result.stdout


def test_restore_recovers_a_last_instant_admission_before_tool_dispatch(h: Harness) -> None:
    h.start("admission-race")
    _ = h.launch(SID)
    eventually(lambda: "continued interrupted turn" in h.record())
    assert h.record().splitlines() == ["admitted before hangup, no tool dispatched", "hup",
                                       f"--restore {h.transcript()}", "continued interrupted turn"]


def test_all_relaunches_pods_last(h: Harness) -> None:
    h.start("idle", PODS)
    h.start("busy", SID)
    lines = h.launch("--all").splitlines()
    assert [row for row in lines if SID in row or PODS in row][-1].startswith(PODS)
    assert (h.pending / PODS).exists()
    assert not h.record(PODS)
    h.send("i")
    eventually(lambda: f"{PODS} relaunched" in h.log())
    assert re.findall(r"(\S+) relaunched", h.log()) == [SID, PODS]


@pytest.mark.parametrize("state", ["job", "tool"])
def test_idle_root_refuses_active_nested_transcript(h: Harness, state: str) -> None:
    h.start("idle")
    child = h.transcript().with_suffix("") / "nested" / "child.jsonl"
    child.parent.mkdir(parents=True)
    tail = ('{"type":"message","message":{"role":"toolResult","details":{"async":{"state":"running","jobId":"bg_1"}}}}\n' +
            '{"type":"message","message":{"role":"assistant","stopReason":"stop"}}\n'
            if state == "job" else '{"type":"custom","customType":"tool_execution_start"}\n')
    _ = child.write_text(tail)
    assert f"subagent {state}" in h.launch(SID, "--dry-run")
    _ = h.launch(SID)
    h.send("i")
    eventually(lambda: f"skip: subagent {state}" in h.log())
    assert not h.record()


def test_lock_survives_respawn_until_sql_lease(h: Harness) -> None:
    h.start("idle", SID)
    h.start("busy", PODS)
    hold = h.home / (SID + ".hold")
    hold.touch()
    _ = h.launch("--all")
    eventually(lambda: "--restore" in h.record())
    h.send("i", PODS)
    eventually(lambda: f"{PODS} waiting for relaunch lock" in h.log())
    eventually(lambda: (h.home / (SID + ".probed")).exists() or f"{SID} relaunched" in h.log())
    assert f"{SID} relaunched" not in h.log()
    assert not h.record(PODS)
    hold.unlink()
    eventually(lambda: f"{PODS} relaunched" in h.log())
    assert re.findall(r"(\S+) relaunched", h.log()) == [SID, PODS]


@pytest.mark.parametrize("resolution", ["lease", "exit"])
def test_lease_timeout_keeps_lock_until_replacement_is_resolved(h: Harness, resolution: str) -> None:
    # Cross the deadline only once the fake database has answered "no lease".
    # Other clocks (including the second worker's) still advance normally.
    clock = h.home / "sitecustomize.py"
    _ = clock.write_text(f'''import sys, time
from pathlib import Path
real = time.monotonic
probed = Path({str(h.home / (SID + '.probed'))!r})
advance = Path({str(h.home / 'advance-clock')!r})
def monotonic():
    if sys._getframe(1).f_code.co_name == 'wait_replacement' and probed.exists() and advance.exists():
        return real() + 121
    return real()
time.monotonic = monotonic
''')
    h.env["PYTHONPATH"] = str(h.home)
    h.start("idle", SID)
    h.start("busy", PODS)
    hold = h.home / (SID + ".hold")
    hold.touch()
    _ = h.launch("--all")
    eventually(lambda: (h.home / (SID + ".probed")).exists())
    h.send("i", PODS)
    eventually(lambda: f"{PODS} waiting for relaunch lock" in h.log())
    (h.home / "advance-clock").touch()
    eventually(lambda: f"{SID} failed:" in h.log())
    pane = h.tmux("display-message", "-p", "-t", SID, "#{pane_id}").strip()
    assert pane in h.log()
    with (h.pending / "lock").open("a") as lock:
        with pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert f"{SID} failed: pane {pane}" in h.log()
    pid = int((h.home / (SID + ".pid")).read_text())
    assert Path(f"/proc/{pid}").exists()
    assert not h.record(PODS)
    if resolution == "lease":
        hold.unlink()
    else:
        h.send("q")
    eventually(lambda: f"{PODS} relaunched" in h.log())
    resolved = "holds SQL lease" if resolution == "lease" else "exited"
    assert f"{SID} pane {pane} replacement {resolved}; releasing relaunch lock" in h.log()
    assert f"{SID} relaunched" not in h.log()  # The timeout remains a reported failure.


@pytest.mark.parametrize("mode", ["pane-reused", "pane-exec"])
def test_refuses_to_replace_pane_running_a_new_command(h: Harness, mode: str) -> None:
    h.start(mode)
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"]
    child = int((h.home / "pane-child").read_text())
    assert Path(f"/proc/{child}").exists()


def test_respawns_a_pane_whose_shim_unwinds_slowly(h: Harness) -> None:
    # 2026-12-24 08:32Z: the omp shim, which runs commands of its own as it ends, was still
    # unwinding when check_vacated looked, the respawn was refused as "pane %112 changed after omp
    # exited", and CLEAN 01a2a0d9 stayed down until it was resumed by hand.
    h.start("slow-shim")
    _ = h.launch(SID)
    eventually(lambda: f"--restore {h.transcript()}" in h.record() or "changed after omp exited" in h.log())
    assert f"--restore {h.transcript()}" in h.record(), h.log()
    assert h.record().splitlines()[0] == "hup"


def test_refuses_a_pane_whose_shim_runs_another_program(h: Harness) -> None:
    # Same pid and start time, another executable: the launcher is no longer the one that ran omp.
    h.start("exec-shim")
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"]


def test_refuses_a_pane_given_a_new_process_while_its_shim_unwinds(h: Harness) -> None:
    # The old shell outlives respawn-pane -k and ends up childless: the wait ends well, but the
    # pane now runs another process, which a respawn would kill.
    h.start("held-pane")
    pane = h.tmux("display-message", "-p", "-t", SID, "#{pane_pid}").strip()
    _ = h.launch(SID)

    def checking() -> bool:
        for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                args = cmdline.read_bytes().split(b"\0")
            except OSError:
                continue
            if b"--check-vacated" in args and any(f",{pane}:".encode() in arg for arg in args):
                return True
        return False

    eventually(checking)
    _ = h.tmux("respawn-pane", "-k", "-t", SID, "exec sleep 12")
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"]
    assert h.tmux("display-message", "-p", "-t", SID, "#{pane_current_command}").strip() == "sleep"


def test_check_vacated_reads_a_chain_from_a_worker_started_before_executables_were_sent() -> None:
    # A relaunch worker waits for its session to be idle, so it can outlive a publish: one started
    # before dotfiles#833 sends pid:start entries, and a checker that refused those would strand
    # the session it had just hung up.
    gone = subprocess.Popen(["true"])
    _ = gone.wait()
    with subprocess.Popen(["sleep", "30"]) as pane:
        try:
            start = (Path(f"/proc/{pane.pid}/stat").read_text().rsplit(")", 1)[1].split())[19]
            exe = Path(f"/proc/{pane.pid}/exe").stat()
            shell = f"{exe.st_dev}:{exe.st_ino}"
            for chain, vacated in ((f"{gone.pid}:1,{pane.pid}:{start}", 0),
                                   (f"{gone.pid}:1:0:0,{pane.pid}:{start}:{shell}", 0),
                                   (f"{gone.pid}:1:0,{pane.pid}:{start}", 1)):
                checked = subprocess.run(["/usr/bin/python3", str(DOTFILES / "scripts/agentbox-relaunch.py"),
                                          "--check-vacated", f"{shell},{chain}"],
                                         capture_output=True, text=True, timeout=60, check=False)
                assert checked.returncode == vacated, (chain, checked.stderr)
        finally:
            pane.kill()


def test_check_vacated_waits_out_a_legacy_launcher_whose_executable_cannot_be_read(tmp_path: Path) -> None:
    # A pid:start entry carries no executable, so none is read: a launcher that is not dumpable
    # (its /proc/PID/exe closed to its own user) is waited out as before #833, not refused.
    gone = subprocess.Popen(["true"])
    _ = gone.wait()
    hidden = "import ctypes, time; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); time.sleep(1.5)"
    fifo = tmp_path / "pane-fifo"
    os.mkfifo(fifo)

    def start(pid: int) -> str:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]

    # The pane's shell then waits in a builtin, with no child, as itself.
    shell = f'/usr/bin/python3 -c {shlex.quote(hidden)}; read -r -t 30 _ <>"$1"'
    with subprocess.Popen(["bash", "-c", shell, "pane", str(fifo)]) as pane:
        try:
            pane_exe = Path(f"/proc/{pane.pid}/exe").stat()
            children = Path(f"/proc/{pane.pid}/task/{pane.pid}/children")
            eventually(lambda: children.read_text().strip() != "")
            launcher = int(children.read_text().split()[0])

            def hidden_exe() -> bool:
                try:
                    _ = Path(f"/proc/{launcher}/exe").stat()
                except PermissionError:
                    return True
                return False

            eventually(hidden_exe)
            chain = f"{gone.pid}:1,{launcher}:{start(launcher)},{pane.pid}:{start(pane.pid)}"
            checked = subprocess.run(["/usr/bin/python3", str(DOTFILES / "scripts/agentbox-relaunch.py"),
                                      "--check-vacated", f"{pane_exe.st_dev}:{pane_exe.st_ino},{chain}"],
                                     capture_output=True, text=True, timeout=60, check=False)
            assert checked.returncode == 0, checked.stderr
        finally:
            pane.kill()


def test_dry_run_does_not_create_agentbox_scratch(h: Harness) -> None:
    h.start("idle")
    scratch = h.home / "uncreated-scratch"
    h.env["AGENTBOX_SCRATCH"] = str(scratch)
    assert "would relaunch" in h.launch(SID, "--dry-run")
    assert not scratch.exists()
    assert not h.pending.exists()
