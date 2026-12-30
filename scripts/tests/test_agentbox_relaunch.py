"""Exercise the host relaunch command, attention hook, and real tmux on a private server."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import cast, final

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
elif mode == 'lines':
    f.write(Path(os.environ['HOME'], sid + '.lines').read_text())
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


CHECK_HOOKS = r'''import builtins, json, os, pathlib, re, subprocess, time
home = pathlib.Path(os.environ["HOME"])
_open, _sleep, _stat, _read_text = builtins.open, time.sleep, pathlib.Path.stat, pathlib.Path.read_text
def _flag(name):
    return (home / name).exists()
def _wait(test, seconds=15):
    end = time.monotonic() + seconds
    while not test() and time.monotonic() < end:
        _sleep(0.01)
def _fields(pid):
    with _open(f"/proc/{pid}/stat", "rb") as stream:
        raw = stream.read()
    return raw[raw.rfind(b") ") + 2:].decode().split()
def _children(pid):
    found = []
    for task in os.listdir(f"/proc/{pid}/task"):
        try:
            found += _read_text(pathlib.Path(f"/proc/{pid}/task/{task}/children")).split()
        except OSError:
            pass
    return found
def _gone(pid):
    _wait(lambda: not os.path.exists(f"/proc/{pid}"))
def _release(fifo, pidfile):
    pid = (home / pidfile).read_text().strip()
    with _open(home / fifo, "w") as stream:
        stream.write("done\n")
    _gone(pid)
_argv = _open("/proc/self/cmdline", "rb").read().split(b"\0")
if b"--check-vacated" in _argv:
    _chain = _argv[_argv.index(b"--check-vacated") + 1].decode().split(",")
    _pane = int(_chain[-1].split(":")[0])
    _launchers = {int(node.split(":")[0]) for node in _chain[2:-1]}
    _again = _argv[-2:] == [b"0", b""]
    if _again:
        with _open(home / "rechecked", "a") as mark:
            mark.write("look\n")
        _wait(lambda: _flag("released"))
    else:
        if _flag("gate-transient"):
            _wait(lambda: _flag("transient"))
        if _flag("gate-child"):
            _wait(lambda: bool(_children(_pane)))
        if _flag("gate-launcher-gone"):
            for _pid in _launchers:
                _gone(_pid)
        if _flag("gate-pane-child"):
            _wait(lambda: _flag("pane-child"))
            _child = (home / "pane-child").read_text().strip()
            def _sleeping():
                try:
                    return _open(f"/proc/{_child}/comm").read() == "sleep\n"
                except OSError:
                    return True
            _wait(_sleeping)
    def _patched_open(file, *args, **kwargs):
        path = file if isinstance(file, str) else None
        if path is not None and re.fullmatch(r"/proc/\d+/stat", path):
            if _flag("inject-stat-error"):
                (home / "inject-stat-error").unlink()
                raise PermissionError(13, "injected", path)
            if _flag("inject-vanish") and _flag("transient") and path == f"/proc/{(home / 'transient').read_text().strip()}/stat":
                raise FileNotFoundError(2, "injected", path)
            if not _again and _flag("inject-launcher-vanish") and path in {f"/proc/{pid}/stat" for pid in _launchers}:
                (home / "inject-launcher-vanish").unlink()
                raise FileNotFoundError(2, "injected", path)
        return _open(file, *args, **kwargs)
    builtins.open = _patched_open
    def _patched_stat(self, *args, **kwargs):
        match = re.fullmatch(r"/proc/(\d+)/exe", str(self))
        if match and int(match.group(1)) in _launchers:
            if _flag("inject-exe-eacces"):
                (home / "inject-exe-eacces").unlink()
                raise PermissionError(13, "injected", str(self))
            if _flag("inject-exe-enoent"):
                (home / "inject-exe-enoent").unlink()
                (home / "exe-enoent-done").touch()
                raise FileNotFoundError(2, "injected", str(self))
        return _stat(self, *args, **kwargs)
    pathlib.Path.stat = _patched_stat
    _listed = []
    def _patched_read_text(self, *args, **kwargs):
        path = str(self)
        if not (_again and not _listed and path.startswith(f"/proc/{_pane}/task/") and path.endswith("/children")):
            return _read_text(self, *args, **kwargs)
        _listed.append(path)
        if _flag("release-before-list"):
            _release("typed-fifo", "typed-pid")
        text = _read_text(self, *args, **kwargs)
        if _flag("type-after-empty") and not text.split():
            for command in json.loads((home / "type-argv").read_text()):
                subprocess.run(command, check=False, timeout=10)
            _wait(lambda: _flag("typed-pid") and (home / "typed-pid").read_text().strip() != "")
            _job = (home / "typed-pid").read_text().strip()
            _wait(lambda: _fields(_pane)[5] == _job)
        return text
    pathlib.Path.read_text = _patched_read_text
    def _patched_sleep(seconds):
        if not _again:
            (home / "observed").touch()
        if seconds == 0.05 and _flag("setpgid-armed"):
            (home / "setpgid-go").touch()
            _group = _fields(_pane)[2]
            _wait(lambda: any(_fields(int(pid))[2] != _group for pid in _children(_pane)))
        if seconds == 0.05 and _flag("release-at-reread"):
            _release("transient-fifo", "transient")
        _sleep(seconds)
    time.sleep = _patched_sleep
'''

PRELOAD = r'''
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
static void gate(const char *name) {
    const char *home = getenv("HOME");
    char armed[4096], go[4096];
    if (!home) return;
    snprintf(armed, sizeof armed, "%s/%s-armed", home, name);
    snprintf(go, sizeof go, "%s/%s-go", home, name);
    if (access(armed, F_OK) != 0) return;
    for (int i = 0; i < 3000 && access(go, F_OK) != 0; i++) usleep(10000);
}
int setpgid(pid_t pid, pid_t pgid) {
    static int (*real)(pid_t, pid_t);
    if (!real) real = (int (*)(pid_t, pid_t))dlsym(RTLD_NEXT, "setpgid");
    gate("setpgid");
    return real(pid, pgid);
}
int tcsetpgrp(int fd, pid_t pgrp) {
    static int (*real)(int, pid_t);
    if (!real) real = (int (*)(int, pid_t))dlsym(RTLD_NEXT, "tcsetpgrp");
    gate("tcsetpgrp");
    return real(fd, pgrp);
}
'''


TRANSIENT = shlex.join(["bash", "-c", 'printf "%s" "$$" >"$HOME/transient"; exec cat "$HOME/transient-fifo"'])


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

    def start(self, mode: str, sid: str = SID, *env: str, preload: Path | None = None) -> None:
        command = shlex.join(["env", "OMP_CONTEXT=theorem", *env, "/usr/bin/python3", str(self.fake), sid, mode, "--resume", sid])
        then = '; exec bash -i'
        flag = "-c"
        if mode == "pane-reused":
            then = '; sleep 45 & printf "%s\\n" "$!" >"$HOME/pane-child"; wait'
        elif mode == "pane-exec":
            then = '; printf "%s\\n" "$$" >"$HOME/pane-child"; exec sleep 45'
        elif mode == "slow-shim":
            os.mkfifo(self.home / "unwind")
            command = shlex.join(["bash", "-c", command + '; : >"$HOME/unwinding"; cat "$HOME/unwind" >/dev/null'])
        elif mode == "transient":
            os.mkfifo(self.home / "transient-fifo")
            _ = (self.home / "subst-rc").write_text(f"x=$({TRANSIENT})\n")
            then = '; exec bash --rcfile "$HOME/subst-rc" -i'
        elif mode == "interactive":
            os.mkfifo(self.home / "transient-fifo")
            then = '; exec bash --norc --noprofile -i'
        elif mode == "dies":
            then = '; exit 0'
        elif mode == "exec-shim-interactive":
            os.mkfifo(self.home / "transient-fifo")
            launcher = 'printf "%s" "$$" >"$HOME/transient"; exec cat "$HOME/transient-fifo"'
            command = shlex.join(["bash", "-c", f"{command}; {launcher}"])
            flag, then = "-ic", "; exec bash"
        elif mode in ("jobctl-slow-shim", "jobctl-reaped"):
            if mode == "jobctl-slow-shim":
                os.mkfifo(self.home / "unwind")
                command = shlex.join(["bash", "-c", command + '; : >"$HOME/unwinding"; cat "$HOME/unwind" >/dev/null'])
            else:
                command = shlex.join(["bash", "-c", command + "; true"])
            flag, then = "-ic", "; exec bash"
        elif mode == "interactive-preload":
            os.mkfifo(self.home / "transient-fifo")
            then = '; exec bash --norc --noprofile -i'
        elif mode == "lc-person":
            os.mkfifo(self.home / "transient-fifo")
            flag = "-lc"
            then = f'; {TRANSIENT} >/dev/null; read -r answer; printf "%s\\n" "$answer" >"$HOME/answer"; exec bash -l'
        elif mode in ("stdin-script", "stdin-script-s"):
            os.mkfifo(self.home / "transient-fifo")
            _ = (self.home / "script").write_text(
                f'{TRANSIENT} >/dev/null\nread -r answer </dev/tty\nprintf "%s\\n" "$answer" >"$HOME/answer"\n')
            then = '; exec bash <"$HOME/script"' if mode == "stdin-script" else '; exec bash -s <"$HOME/script"'
        elif mode == "non-interactive-person":
            os.mkfifo(self.home / "transient-fifo")
            then = f'; {TRANSIENT} >/dev/null; read -r answer; printf "%s\\n" "$answer" >"$HOME/answer"'
        elif mode == "held-pane":
            command = shlex.join(["bash", "-c", command + "; for i in 1 2 3 4 5 6; do sleep 0.5; done"])
            command = f'trap "" HUP; mkfifo "$HOME/pane-fifo"; {command}'
            then = '; read -r -t 20 _ <>"$HOME/pane-fifo"'
        elif mode == "exec-shim":
            command = shlex.join(["bash", "-c", command + "; exec sleep 20"])
        prefix = ["env", f"LD_PRELOAD={preload}"] if preload is not None else []
        _ = self.tmux("new-session", "-d", "-s", sid, "-c", str(self.home), *prefix, "bash", flag, command + then)
        eventually(lambda: "╭──" in self.tmux("capture-pane", "-p", "-t", sid))
        if mode == "jobs":
            eventually(lambda: "⚙ 1" in self.tmux("capture-pane", "-p", "-t", sid))

    def hooks(self, *flags: str) -> None:
        """CHECK_HOOKS in the vacancy check's processes, with these flag files."""
        _ = (self.home / "sitecustomize.py").write_text(CHECK_HOOKS)
        self.env["PYTHONPATH"] = str(self.home)
        for flag in flags:
            (self.home / flag).touch()

    def preload(self) -> Path:
        """PRELOAD, built into $HOME/gate.so; the test is skipped where no C compiler is found."""
        compiler = shutil.which("cc", path="/usr/bin:/bin:/usr/local/bin") or ""
        if not compiler:
            pytest.skip("no C compiler for the setpgid/tcsetpgrp preload")
        source, built = self.home / "gate.c", self.home / "gate.so"
        _ = source.write_text(PRELOAD)
        _ = subprocess.run([compiler, "-shared", "-fPIC", "-o", str(built), str(source), "-ldl"], check=True, timeout=60)
        return built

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
    h.send("a")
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
        tree = h.transcript().with_suffix("")
        tree.mkdir()
        with (tree / "child.jsonl").open("wb") as stream:
            _ = stream.truncate(50_000_001)
    assert any(SID in line and reason in line for line in h.launch("--all", "--dry-run").splitlines())
    assert not h.pending.exists()
    assert not h.record()


@pytest.fixture
def sleeper() -> Iterator[Callable[..., int]]:
    """Start a process that sleeps with ARGS on its command line; each is killed at the end of the test."""
    started: list[subprocess.Popen[bytes]] = []

    def start(*args: str) -> int:
        started.append(subprocess.Popen(["/usr/bin/python3", "-c", "import time; time.sleep(600)", *args]))
        return started[-1].pid

    yield start
    for process in started:
        process.kill()
        _ = process.wait()


def omp_18_record(h: Harness, name: str, *, broker: int | None = None, text: str | None = None, **fields: object) -> None:
    """A running omp 18 service NAME of SID under a broker folder, with BROKER as its broker's pid (None: no broker
    runs; a live broker has written its project in scope.json), and TEXT as its meta.json in place of the record."""
    folder = h.home / ".omp/run/daemons/broker"
    meta = folder / "daemons" / name / "meta.json"
    meta.parent.mkdir(parents=True)
    _ = meta.write_text(text if text is not None else json.dumps({"daemon": {"owner": SID, "name": name, "state": "running", **fields}}))
    if broker is not None:
        _ = (folder / "broker.pid").write_text(json.dumps({"pid": broker}))
        _ = (folder / "scope.json").write_text(json.dumps({"projectDir": str(h.home)}))


def test_dry_run_refuses_an_owned_detached_service(h: Harness, sleeper: Callable[..., int]) -> None:
    h.start("idle")
    omp_18_record(h, "server", broker=sleeper("__omp_worker_daemon_broker"))
    assert "jobs (owned service)" in h.launch(SID, "--dry-run")
    assert not h.pending.exists()
    assert not h.record()


def test_dry_run_reads_an_omp_18_record_without_its_broker_by_its_process(h: Harness, sleeper: Callable[..., int]) -> None:
    """With its broker gone, an omp 18 record is a live service only while its own process runs (omp 18's broker.ts
    pinDaemon): one with no process, or whose process has ended, is no service. One whose process runs is UNKNOWN,
    since no omp 18 broker is left to stop it, and the `omp` on PATH may be an omp 19 that stops another session's
    service of the same name."""
    h.start("idle")
    no_pid = int(Path("/proc/sys/kernel/pid_max").read_text())  # a pid is always below pid_max
    omp_18_record(h, "no process recorded")
    omp_18_record(h, "ended", pid=no_pid)
    assert any(SID in line and "would relaunch" in line for line in h.launch(SID, "--dry-run").splitlines())
    omp_18_record(h, "orphan", pid=sleeper("server.js"))
    assert "jobs (owned service UNKNOWN: omp 18 service orphan" in h.launch(SID, "--dry-run")


def test_dry_run_refuses_when_an_omp_18_record_cannot_be_read(h: Harness, sleeper: Callable[..., int]) -> None:
    """A record that is not JSON (here cut short mid-write) may be a live service of this session: UNKNOWN."""
    h.start("idle")
    omp_18_record(h, "half", broker=sleeper("__omp_worker_daemon_broker"), text='{"daemon":{"owner":"' + SID + '","na')
    assert "jobs (owned service UNKNOWN" in h.launch(SID, "--dry-run")


def test_dry_run_refuses_an_omp_18_service_whose_project_is_unknown(h: Harness, sleeper: Callable[..., int]) -> None:
    """omp 18's `omp ps stop NAME` with no --dir stops NAME in the project of the directory it runs in (ps-cli.ts
    actionClient), where another session may own a service of that name. So a broker folder whose scope.json names no
    absolute project directory leaves its services UNKNOWN, and nothing names a project to stop them in."""
    h.start("idle")
    omp_18_record(h, "web", broker=sleeper("__omp_worker_daemon_broker"))
    assert "jobs (owned service)" in h.launch(SID, "--dry-run")
    scope = h.home / ".omp/run/daemons/broker/scope.json"
    for text in ("{}", '{"projectDir": null}', '{"projectDir": ""}', '{"projectDir": "relative/dir"}', '{"projectDir": 7}'):
        _ = scope.write_text(text)
        assert "jobs (owned service UNKNOWN" in h.launch(SID, "--dry-run"), text


@pytest.mark.parametrize("denied", ["daemons/broker/daemons/web/meta.json", "daemons/broker/daemons/web", "daemons/broker/daemons",
                                    "daemons/broker", "daemons", "daemons/broker/broker.pid", "daemons/broker/scope.json"])
def test_dry_run_refuses_when_an_omp_18_store_path_cannot_be_read(h: Harness, sleeper: Callable[..., int], denied: str) -> None:
    """glob() passes over a directory it cannot read, so a record under one read as no record, and a broker.pid that
    could not be read read as no broker, which passes over a record that names no process. Any part of omp 18's store
    that exists and cannot be read may hold a live service of this session: UNKNOWN."""
    if os.geteuid() == 0:
        pytest.skip("root reads a directory that denies access")
    h.start("idle")
    omp_18_record(h, "web", broker=sleeper("__omp_worker_daemon_broker"))
    path = h.home / ".omp/run" / denied
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        assert "jobs (owned service UNKNOWN" in h.launch(SID, "--dry-run")
    finally:
        path.chmod(mode)
    assert "jobs (owned service)" in h.launch(SID, "--dry-run")


def omp_19_store(h: Harness, units: list[dict[str, object]] | None, *, daemon: bool = True) -> None:
    """An omp 19 store in the session's home, and an `omp` whose `ps --all --json` answers with UNITS as omp 19 does:
    from its live daemon, or (DAEMON false) from the store with no daemon running. None: an omp 18, whose answer is a
    list of broker scopes."""
    store = h.home / ".omp/run/daemon/daemon.db"
    store.parent.mkdir(parents=True, exist_ok=True)
    if not store.exists():
        _ = store.write_bytes(b"")
    answer = h.home / "omp-ps.json"
    board: object = []
    if units is not None:
        live: dict[str, object] = {"daemon": {"pid": 4242, "build": "19.9.0", "startedAt": 0}} if daemon else {}
        board = {**live, "reports": [{"scope": {"kind": "session", "id": SID}, "units": units}]}
    _ = answer.write_text(json.dumps(board))
    omp = h.home / "bin/omp"
    _ = omp.write_text(f'#!/bin/bash\n[[ "$*" == "ps --all --json" ]] && exec cat "{answer}"\nexit 1\n')
    omp.chmod(0o700)


def unit(key: str, owner: str, state: str = "running", kind: str = "proc") -> dict[str, object]:
    return {"id": f"{key}-id", "kind": kind, "key": key, "label": key, "owner": owner, "state": state,
            "scope": {"kind": "session", "id": owner}}


def test_dry_run_refuses_an_owned_service_of_omp_19(h: Harness) -> None:
    h.start("idle")
    others = [unit("ended", SID, "exited"), unit("theirs", "01a00000-0000-7000-8000-0000000041e5"),
              unit("language server", SID, kind="lsp")]
    omp_19_store(h, others)
    assert any(SID in line and "would relaunch" in line for line in h.launch(SID, "--dry-run").splitlines())
    omp_19_store(h, [*others, unit("server", SID)])
    assert "jobs (owned service)" in h.launch(SID, "--dry-run")


def sqlite_store(h: Harness, units: list[dict[str, object]]) -> None:
    """omp 19's daemon.db in the session's home with UNITS as its rows (units_db)."""
    units_db(h.home / ".omp/run/daemon/daemon.db", units)


def units_db(store: Path, units: list[dict[str, object]]) -> None:
    """omp 19's daemon.db at STORE with UNITS as its rows: the `units` table of omp 19's daemon/store.ts (schema
    version 1), with each unit's board row as its `snapshot`."""
    store.parent.mkdir(parents=True, exist_ok=True)
    store.unlink(missing_ok=True)
    with closing(sqlite3.connect(store)) as db:
        _ = db.execute("""CREATE TABLE units (id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL,
            scope_key TEXT NOT NULL, key TEXT NOT NULL, label TEXT NOT NULL, policy TEXT NOT NULL, proc TEXT,
            env_hash TEXT, snapshot TEXT NOT NULL, pid INTEGER, pid_started_at INTEGER, child_fds TEXT,
            module_state TEXT, output_offset INTEGER NOT NULL DEFAULT 0, owner TEXT,
            completion TEXT NOT NULL DEFAULT '{"capable":false}', pending_completions TEXT NOT NULL DEFAULT '[]',
            updated_at INTEGER NOT NULL)""")
        for row in units:
            _ = db.execute("INSERT INTO units (id, kind, scope, scope_key, key, label, policy, snapshot, owner, updated_at)"
                           " VALUES (?, ?, ?, ?, ?, ?, '{}', ?, ?, 0)",
                           (row["id"], row["kind"], json.dumps(row["scope"]), "scope", row["key"], row["label"],
                            json.dumps(row), row["owner"]))
        db.commit()


def test_dry_run_reads_omp_19_s_store_itself_when_no_omp_19_can(h: Harness) -> None:
    """Where the `omp` on PATH is omp 18 and no omp 19 daemon runs, daemon.db is read with sqlite. A session whose
    units there have all ended, or whose processes have all ended, relaunches. A live unit stays UNKNOWN, since
    nothing on the machine can stop it, and so does a store sqlite cannot read."""
    h.start("idle")
    omp_19_store(h, None)
    no_pid = int(Path("/proc/sys/kernel/pid_max").read_text())  # a pid is always below pid_max
    ended = [unit("ended", SID, "exited"), unit("theirs", "01a00000-0000-7000-8000-0000000041e5"),
             unit("language server", SID, kind="lsp"), {**unit("orphan", SID), "pids": [no_pid]}]
    sqlite_store(h, ended)
    assert any(SID in line and "would relaunch" in line for line in h.launch(SID, "--dry-run").splitlines())
    sqlite_store(h, [*ended, {**unit("server", SID), "pids": [os.getpid()]}])
    assert "jobs (owned service UNKNOWN" in h.launch(SID, "--dry-run")
    sqlite_store(h, [*ended, unit("no pids recorded", SID)])
    assert "jobs (owned service UNKNOWN" in h.launch(SID, "--dry-run")
    _ = (h.home / ".omp/run/daemon/daemon.db").write_bytes(b"not a database")
    assert "jobs (owned service UNKNOWN" in h.launch(SID, "--dry-run")


def test_dry_run_refuses_when_omp_19_s_offline_read_drops_a_live_unit(h: Harness) -> None:
    """With no omp 19 daemon running, `omp ps` reads the store and answers [] when any read fails (store.ts
    readStoredUnits): one malformed `envs` row empties the whole board, and a malformed unit row drops that unit.
    So an offline board is checked against the store: a unit of this session that omp 19 would show as live there
    (detached, its main process running) and the board left out is UNKNOWN, as is a store sqlite cannot read."""
    h.start("idle")
    no_pid = int(Path("/proc/sys/kernel/pid_max").read_text())  # a pid is always below pid_max
    detached = {"survive": "detached"}
    ended = [unit("ended", SID, "exited"), {**unit("theirs", "01a00000-0000-7000-8000-0000000041e5"), "policy": detached, "pids": [os.getpid()]},
             {**unit("gone", SID), "policy": detached, "pids": [no_pid]}, {**unit("attached", SID), "pids": [os.getpid()]}]
    omp_19_store(h, [], daemon=False)
    sqlite_store(h, ended)
    assert any(SID in line and "would relaunch" in line for line in h.launch(SID, "--dry-run").splitlines())
    server = {**unit("server", SID), "policy": detached, "pids": [os.getpid()]}
    sqlite_store(h, [*ended, server])
    omp_19_store(h, [server], daemon=False)
    assert "jobs (owned service)" in h.launch(SID, "--dry-run")
    omp_19_store(h, [], daemon=False)
    assert "jobs (owned service UNKNOWN" in h.launch(SID, "--dry-run")
    _ = (h.home / ".omp/run/daemon/daemon.db").write_bytes(b"not a database")
    assert "jobs (owned service UNKNOWN" in h.launch(SID, "--dry-run")


def omp_services(run: Path, proc: Path) -> subprocess.CompletedProcess[str]:
    """scripts/omp_services.py RUN SID with PROC as its /proc and no `omp` on PATH."""
    empty = proc.parent / "no-omp"
    empty.mkdir(exist_ok=True)
    return subprocess.run(["/usr/bin/python3", "-B", str(DOTFILES / "scripts/omp_services.py"), str(run), SID],
                          env={"PATH": str(empty), "AGENTBOX_PROC": str(proc)}, capture_output=True, text=True, timeout=60, check=False)


@pytest.mark.parametrize("broken", ["cmdline", "exe"])
def test_an_omp_18_broker_whose_process_cannot_be_read_is_unknown(tmp_path: Path, broken: str) -> None:
    """broker.pid names a process whose /proc entry exists and cannot be read: it may be the live broker, so the
    session's service in its folder is UNKNOWN. It read as no broker, and a record that names no process of its own was
    passed over as a service that has ended."""
    if os.geteuid() == 0 and broken == "cmdline":
        pytest.skip("root reads a file that denies access")
    run, proc = tmp_path / "run", tmp_path / "proc" / "4242"
    folder = run / "daemons/broker"
    (folder / "daemons/web").mkdir(parents=True)
    _ = (folder / "daemons/web/meta.json").write_text(json.dumps({"daemon": {"owner": SID, "name": "web", "state": "running"}}))
    _ = (folder / "broker.pid").write_text(json.dumps({"pid": 4242}))
    _ = (folder / "scope.json").write_text(json.dumps({"projectDir": str(tmp_path)}))
    proc.mkdir(parents=True)
    _ = (proc / "cmdline").write_bytes(b"/usr/bin/omp\0__omp_worker_daemon_broker\0")
    (proc / "exe").symlink_to("/usr/bin/python3")
    done = omp_services(run, proc.parent)
    assert (done.returncode, done.stdout.split("\x1f")[:4]) == (0, [str(tmp_path), "web", "web", "/usr/bin/python3"]), done.stderr
    if broken == "cmdline":
        (proc / "cmdline").chmod(0)
    else:
        (proc / "exe").unlink()
        _ = (proc / "exe").write_text("")  # readlink fails (EINVAL), as it does on a link it may not read
    done = omp_services(run, proc.parent)
    assert (done.returncode, done.stdout) == (3, ""), done.stderr
    assert f"{proc}: whether it is the omp 18 broker" in done.stderr


def test_a_unit_whose_process_cannot_be_read_is_live_in_omp_19_s_store(tmp_path: Path) -> None:
    """With no omp 19 program to read the store, a unit has ended only when none of its processes has a /proc entry.
    An entry that exists and cannot be read (here a link that loops; from Python 3.14 on, an access error too) may be
    a live process: UNKNOWN. Path.exists() read it as absent."""
    run, proc = tmp_path / "run", tmp_path / "proc"
    proc.mkdir()
    units_db(run / "daemon/daemon.db", [{**unit("server", SID), "pids": [4243]}])
    done = omp_services(run, proc)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", ""), "no /proc entry: the unit has ended"
    (proc / "4243").symlink_to("4243")
    done = omp_services(run, proc)
    assert done.returncode == 3, done.stdout + done.stderr
    assert f"its sqlite rows name live services of {SID} (server)" in done.stderr


LEDGER = r'''
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("relaunch", sys.argv[1])
r = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = r
spec.loader.exec_module(r)
print(r.ledger_pending(Path(sys.argv[2]), 0))
'''


@pytest.mark.parametrize(("tool", "notice", "job"), [
    ("bash", "Backgrounded as job bg_7; its output is injected into the conversation as a follow-up the moment it finishes.", "bg_7"),
    ("bash", "\n\n".join(("make: building", "Backgrounded as job bg_8 (killed once it has run 300s in total; `timeout: 0` disables the "
                                             + "deadline); its output is injected into the conversation as a follow-up the moment it finishes.")), "bg_8"),
    ("eval", "Backgrounded as job bash-42; its output is injected into the conversation as a follow-up the moment it finishes.", "bash-42"),
    ("bash", "[backgrounded as cargo-build-2, deadline 300s total; result arrives as follow-up; never poll]", "cargo-build-2"),
    ("bash", "[backgrounded as sleep (moved to background after 60s), no deadline; result arrives as follow-up; never poll]", "sleep"),
    ("eval", "[backgrounded as job, no deadline; result arrives as follow-up; never poll]", "job"),
    ("task", "Spawned agent `Scout` (job `scout-1`).", "scout-1"),
])
def test_a_backgrounded_job_of_omp_18_or_19_is_pending_until_its_result(tmp_path: Path, tool: str, notice: str, job: str) -> None:
    started = {"type": "message", "message": {"role": "toolResult", "toolName": tool, "content": [{"type": "text", "text": notice}]}}
    finished = {"type": "custom_message", "customType": "async-result", "details": {"jobs": [{"jobId": job}]}}
    for lines, pending in (([started], "True"), ([started, finished], "False")):
        assert ledger(tmp_path, lines) == pending, lines


def ledger(tmp_path: Path, lines: Sequence[Mapping[str, object]]) -> str:
    transcript = tmp_path / "session.jsonl"
    _ = transcript.write_text("".join(json.dumps(line) + "\n" for line in lines))
    result = subprocess.run(["/usr/bin/python3", "-B", "-c", LEDGER, str(DOTFILES / "scripts/agentbox-relaunch.py"), str(transcript)],
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


TASK_CALLS = pytest.mark.parametrize("async_", [
    {"state": "running", "jobId": "a-1", "jobIds": ["a-1", "b-2"], "type": "task"},  # omp 19: every job in jobIds
    {"state": "running", "jobId": "a-1", "type": "task"},  # omp 18: only the first job; the listing names the rest
], ids=["omp-19", "omp-18"])


def spawned(async_: dict[str, object]) -> dict[str, object]:
    """A task call that spawns agents A (job a-1) and B (job b-2), as omp 18 or omp 19 (ASYNC_) records it."""
    text = "Spawned 2 background agents using Scout.\n- `A` (job `a-1`)\n- `B` (job `b-2`)"
    return {"type": "message", "message": {"role": "toolResult", "toolName": "task", "content": [{"type": "text", "text": text}],
                                           "details": {"async": async_}}}


A_ENDED = {"type": "custom_message", "customType": "async-result", "details": {"jobs": [{"jobId": "a-1"}]}}


@TASK_CALLS
def test_every_job_of_a_task_call_is_pending_until_its_result(tmp_path: Path, async_: dict[str, object]) -> None:
    """A task call that spawns several agents leaves each of them running until its own result arrives."""
    b_ended = {"type": "custom_message", "customType": "async-result", "details": {"jobs": [{"jobId": "b-2"}]}}
    assert ledger(tmp_path, [spawned(async_), A_ENDED]) == "True"
    assert ledger(tmp_path, [spawned(async_), A_ENDED, b_ended]) == "False"


def test_a_report_quoted_above_a_mixed_task_call_s_listing_is_no_job(tmp_path: Path) -> None:
    """A task call that runs some agents inline and spawns others writes the inline reports first, then the spawn
    listing (omp 18's task-spawn-feedback.md): only the lines after its "Spawned " line name jobs."""
    text = "Report of Scout: I read the listing\n- `Scout` (job `s-1`)\n\nSpawned 1 background agent.\n- `Bg` (job `bg-1`)"
    started = {"type": "message", "message": {"role": "toolResult", "toolName": "task", "content": [{"type": "text", "text": text}],
                                              "details": {"async": {"state": "running", "jobId": "bg-1", "type": "task"}}}}
    finished = {"type": "custom_message", "customType": "async-result", "details": {"jobs": [{"jobId": "bg-1"}]}}
    assert ledger(tmp_path, [started]) == "True"
    assert ledger(tmp_path, [started, finished]) == "False"


def through_xd(result: Mapping[str, object]) -> dict[str, object]:
    """RESULT, a toolResult entry, as omp 18 records it when the call was `write xd://<its tool>` (tools/xdev.ts
    dispatchXdevTool, then internal-urls/xd-protocol.ts): a write result with the tool's content, whose details.xdev
    names the tool and holds the tool's details as inner. A session's transcript of 2026-11-04 holds such a task call."""
    m = cast(dict[str, object], result["message"])
    xdev: dict[str, object] = {"tool": m["toolName"], "mode": "execute", "args": {}, "tier": "exec", "inner": m.get("details")}
    return {**result, "message": {**m, "toolName": "write", "details": {"xdev": xdev}}}


BG_7 = {"type": "message", "message": {"role": "toolResult", "toolName": "bash",
                                       "content": [{"type": "text", "text": "[backgrounded as bg_7, no deadline; result arrives as follow-up; never poll]"}],
                                       "details": {"async": {"state": "running", "jobId": "bg_7", "type": "bash"}}}}


@pytest.mark.parametrize(("started", "job"), [
    pytest.param(through_xd(BG_7), "bg_7", id="bash"),
    pytest.param(through_xd({"type": "message", "message": {
        "role": "toolResult", "toolName": "task", "content": [{"type": "text", "text": "[shaken ~123 tokens — recover: artifact://31428 (region 60)]"}],
        "details": {"async": {"state": "running", "jobId": "Infra1087.Fresh1087", "type": "task"}, "progress": [], "results": []}}}),
        "Infra1087.Fresh1087", id="task"),
])
def test_a_job_started_through_xd_is_pending_until_its_result(tmp_path: Path, started: dict[str, object], job: str) -> None:
    """omp 18's `write xd://bash` and `write xd://task` start a job as a direct call does. Such a task call (a session's
    transcript, 2026-11-04) ran its job for 6 minutes until its async-result, and the ledger read no job in it, so the
    session read as idle."""
    finished = {"type": "custom_message", "customType": "async-result", "details": {"jobs": [{"jobId": job}]}}
    assert ledger(tmp_path, [started]) == "True"
    assert ledger(tmp_path, [started, finished]) == "False"


@pytest.mark.parametrize("xd", [False, True], ids=["direct", "through-xd"])
@pytest.mark.parametrize(("status", "pending"), [("completed", "False"), ("failed", "False"), ("cancelled", "False"), ("running", "True")])
def test_a_job_a_wait_call_reports_ended_is_no_longer_pending(tmp_path: Path, status: str, pending: str, xd: bool) -> None:
    """A `wait` call, made directly or with omp 18's `write xd://wait`, takes the result of each job it reports ended,
    and omp 18 and omp 19 then write no async-result for that job (wait.ts): its report is the job's completion."""
    waited = {"type": "message", "message": {"role": "toolResult", "toolName": "wait", "content": [{"type": "text", "text": "done"}],
                                             "details": {"op": "wait", "jobs": [{"id": "bg_7", "type": "bash", "status": status}]}}}
    assert ledger(tmp_path, [BG_7, through_xd(waited) if xd else waited]) == pending


def kill_report(job: str, status: str | None, outcome: str = "cancelled", op: str = "cancel") -> dict[str, object]:
    """The result of `write proc://JOB/kill` as omp 18 and omp 19 record it (proc-protocol.ts, then job-control.ts
    executeCancel): the job report in details.proc, with JOB's row at STATUS (None: no row) and the kill's OUTCOME. OP
    other than "cancel" makes it a report of no kill."""
    rows = [] if status is None else [{"id": job, "type": "task", "status": status, "label": job, "durationMs": 1200}]
    report = {"op": op, "meta": {"source": {"type": "report", "value": "background jobs snapshot"}}, "jobs": rows,
              "cancelled": [{"id": job, "status": outcome}]}
    return {"type": "message", "message": {"role": "toolResult", "toolName": "write", "details": {"proc": report},
                                           "content": [{"type": "text", "text": f"## Cancelled (1)\n\n- Cancelled background job {job}."}]}}


REFUSED_KILL = {"type": "message", "message": {"role": "toolResult", "toolName": "write", "isError": True,
                                               "content": [{"type": "text", "text": "Background job or service not found: b-2"}]}}


@TASK_CALLS
def test_dry_run_relaunches_once_a_kill_report_ends_the_last_job(h: Harness, async_: dict[str, object]) -> None:
    """B killed with `write proc://b-2/kill` after A finished: the kill's report takes B's result (job-control.ts
    buildJobResult consumes each job it reports ended, on omp 18 and omp 19), so no async-result follows for B."""
    lines = [spawned(async_), A_ENDED, kill_report("b-2", "cancelled")]
    _ = (h.home / f"{SID}.lines").write_text("".join(json.dumps(line) + "\n" for line in lines))
    h.start("lines")
    out = h.launch(SID, "--dry-run")
    assert any(SID in line and "would relaunch" in line for line in out.splitlines()), out


@TASK_CALLS
@pytest.mark.parametrize(("after", "pending"), [
    pytest.param([A_ENDED, kill_report("b-2", "cancelled")], "False", id="killed"),
    pytest.param([A_ENDED, kill_report("b-2", "completed", "already_completed")], "False", id="already-ended"),
    pytest.param([kill_report("b-2", "cancelled")], "True", id="sibling-running"),
    pytest.param([A_ENDED, kill_report("b-2", "running")], "True", id="kill-outlived"),
    pytest.param([A_ENDED, REFUSED_KILL], "True", id="kill-refused"),
    pytest.param([A_ENDED, kill_report("b-2", None, "not_found")], "True", id="no-job-row"),
    pytest.param([A_ENDED, kill_report("b-2", "cancelled", op="wait")], "True", id="not-a-kill-report"),
    pytest.param([A_ENDED, through_xd(kill_report("b-2", "cancelled"))], "False", id="killed-through-xd"),
    pytest.param([A_ENDED, through_xd(kill_report("b-2", "running"))], "True", id="outlived-through-xd"),
])
def test_a_kill_report_ends_only_the_jobs_it_reports_ended(tmp_path: Path, async_: dict[str, object],
                                                          after: list[dict[str, object]], pending: str) -> None:
    """A kill's report ends each job whose row it gives a status other than running. A job it lists as running (omp 19:
    a shell child that outlived the kill, whose end is delivered later), a kill that failed, a report with no row for
    the job, and a sibling the kill did not name all leave the session busy."""
    assert ledger(tmp_path, [spawned(async_), *after]) == pending


@pytest.mark.parametrize(("tool", "text", "details"), [
    ("bash", "A cell is auto-backgrounded as an async job; the notice reads `[backgrounded as ${jobId}, …]`.", None),
    ("read", "Backgrounded as job example from the manual", None),
    ("read", "12|Backgrounded as job bg_7; its output is injected into the conversation as a follow-up the moment it finishes.", {"meta": {}}),
    ("grep", "notes.md:3: [backgrounded as bg_7, no deadline; result arrives as follow-up; never poll]", None),
    ("bash", "Backgrounded as job bg_7; its output is injected into the conversation as a follow-up the moment it finishes.\nWall time: 0.1 seconds", None),
    ("bash", "[backgrounded as bg_7, no deadline; result arrives as follow-up; never poll]", {"exitCode": 0}),
])
def test_a_quoted_notice_is_no_job(tmp_path: Path, tool: str, text: str, details: dict[str, object] | None) -> None:
    """Only bash, eval and task start jobs, each with its notice as the last (task: first) line and a running
    details.async, so a notice quoted in another tool's output, inside a command's output, or in a result whose
    details say it ran in the foreground is no job: no result will ever come for it."""
    result: dict[str, object] = {"role": "toolResult", "toolName": tool, "content": [{"type": "text", "text": text}]}
    if details is not None:
        result["details"] = details
    assert ledger(tmp_path, [{"type": "message", "message": result}]) == "False"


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
    assert f"{SID} relaunched" not in h.log()


@pytest.mark.parametrize("mode", ["pane-reused", "pane-exec"])
def test_refuses_to_replace_pane_running_a_new_command(h: Harness, mode: str) -> None:
    h.hooks("released", "gate-pane-child")
    h.start(mode)
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"]
    child = int((h.home / "pane-child").read_text())
    assert Path(f"/proc/{child}").exists()


def test_respawns_a_pane_whose_shim_unwinds_slowly(h: Harness) -> None:
    h.hooks("released")
    h.start("slow-shim")
    _ = h.launch(SID)
    eventually(lambda: (h.home / "observed").exists())
    assert h.record().splitlines() == ["hup"]
    with (h.home / "unwind").open("w") as unwind:
        _ = unwind.write("done\n")
    eventually(lambda: f"--restore {h.transcript()}" in h.record() or "changed after omp exited" in h.log())
    assert f"--restore {h.transcript()}" in h.record(), h.log()
    assert h.record().splitlines()[0] == "hup"


def pane_children(h: Harness) -> list[int]:
    pane = int(h.tmux("display-message", "-p", "-t", SID, "#{pane_pid}"))
    return [int(pid) for pid in Path(f"/proc/{pane}/task/{pane}/children").read_text().split()]


def end_transient(h: Harness) -> None:
    child = pane_children(h)
    with (h.home / "transient-fifo").open("w") as fifo:
        _ = fifo.write("done\n")
    eventually(lambda: not any(Path(f"/proc/{pid}").exists() for pid in child))


def test_respawns_a_pane_whose_shell_runs_a_short_child_of_its_own(h: Harness) -> None:
    h.hooks("gate-transient")
    h.start("transient")
    _ = h.launch(SID)
    eventually(lambda: (h.home / "rechecked").exists() or "changed after omp exited" in h.log())
    assert (h.home / "rechecked").exists(), h.log()
    end_transient(h)
    (h.home / "released").touch()
    eventually(lambda: f"--restore {h.transcript()}" in h.record() or "changed after omp exited" in h.log())
    assert f"--restore {h.transcript()}" in h.record(), h.log()


def test_refuses_a_pane_whose_shell_child_outlasts_the_second_looks(h: Harness) -> None:
    h.hooks("gate-transient", "released")
    h.start("transient")
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"]
    assert pane_children(h)
    end_transient(h)


def test_looks_again_end_at_once_when_the_pane_is_given_another_process(h: Harness) -> None:
    h.hooks("gate-transient")
    h.env["AGENTBOX_RECHECK_PAUSE_MS"] = "210"
    delay = h.home / "bin/sleep"
    _ = delay.write_text('#!/bin/bash\n[[ "$*" != 0.210 ]] || echo wait >>"$HOME/delays"\nexec /usr/bin/sleep "$@"\n')
    delay.chmod(0o700)
    h.start("transient")
    _ = h.launch(SID)
    eventually(lambda: (h.home / "rechecked").exists() or "changed after omp exited" in h.log())
    assert (h.home / "rechecked").exists(), h.log()
    _ = h.tmux("respawn-pane", "-k", "-t", SID, "exec sleep 30")
    (h.home / "released").touch()
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"]
    assert h.tmux("display-message", "-p", "-t", SID, "#{pane_current_command}").strip() == "sleep"
    assert (h.home / "rechecked").read_text().splitlines() == ["look"]
    assert (h.home / "delays").read_text().splitlines() == ["wait"]


def test_check_vacated_reports_a_pane_whose_process_is_another_one() -> None:
    gone = subprocess.Popen(["true"])
    _ = gone.wait()
    with subprocess.Popen(["sleep", "30"]) as pane:
        try:
            start = int(Path(f"/proc/{pane.pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
            exe = Path(f"/proc/{pane.pid}/exe").stat()
            shell = f"{exe.st_dev}:{exe.st_ino}"
            only_omp = subprocess.run(["/usr/bin/python3", str(DOTFILES / "scripts/agentbox-relaunch.py"),
                                       "--check-vacated", f"{shell},{gone.pid}:1:0:0"], capture_output=True, text=True, timeout=60, check=False)
            assert only_omp.returncode == 4, only_omp.stderr
            for chain, wait in ((f"{gone.pid}:1:0:0,{pane.pid}:{start + 1}:{shell}", "0"),
                                (f"{gone.pid}:1:0:0,{pane.pid}:{start + 1}:{shell}", "30"),
                                (f"{gone.pid}:1:0:0,{gone.pid}:{start}:{shell}", "0")):
                checked = subprocess.run(["/usr/bin/python3", str(DOTFILES / "scripts/agentbox-relaunch.py"),
                                          "--check-vacated", f"{shell},{chain}", wait],
                                         capture_output=True, text=True, timeout=60, check=False)
                assert checked.returncode == 3, (chain, checked.stderr)
        finally:
            pane.kill()


def typed(h: Harness, line: str, *, enter: bool = True) -> None:
    if line:
        _ = h.tmux("send-keys", "-t", SID, "-l", line)
    if enter:
        _ = h.tmux("send-keys", "-t", SID, "Enter")


def person_takes_the_pane(h: Harness, command: str) -> None:
    """Once omp is hung up, a person runs COMMAND in the pane's interactive shell, whose first part
    is TRANSIENT. The first check looks while TRANSIENT runs; TRANSIENT then ends, and looks again
    (if any) go on only after that."""
    h.hooks("gate-transient")
    h.start("interactive")
    pane = h.tmux("display-message", "-p", "-t", SID, "#{pane_pid}").strip()
    _ = h.launch(SID)
    eventually(lambda: Path(f"/proc/{pane}/cmdline").read_bytes() == b"bash\0--norc\0--noprofile\0-i\0")
    typed(h, command)
    eventually(lambda: (h.home / "rechecked").exists() or "changed after omp exited" in h.log())
    end_transient(h)


def test_refuses_at_once_a_pane_where_a_person_ran_a_command_and_types_a_line(h: Harness) -> None:
    person_takes_the_pane(h, TRANSIENT + " >/dev/null")
    typed(h, 'printf operator-input >"$HOME/typed-marker"', enter=False)
    (h.home / "released").touch()
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert "--restore" not in h.record(), h.log()
    assert not (h.home / "rechecked").exists()
    typed(h, "")
    eventually(lambda: (h.home / "typed-marker").exists())


def test_refuses_at_once_a_pane_where_a_person_ran_a_command_and_waits_in_read(h: Harness) -> None:
    person_takes_the_pane(h, TRANSIENT + ' >/dev/null; read -r answer; printf "%s\\n" "$answer" >"$HOME/answer"')
    (h.home / "released").touch()
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert "--restore" not in h.record(), h.log()
    assert not (h.home / "rechecked").exists()
    typed(h, "yes")
    eventually(lambda: (h.home / "answer").exists())
    assert (h.home / "answer").read_text() == "yes\n"


def test_refuses_at_once_a_typed_command_that_ends_as_the_check_reads_it(h: Harness) -> None:
    h.hooks("inject-vanish")
    person_takes_the_pane(h, TRANSIENT + " >/dev/null")
    typed(h, 'printf operator-input >"$HOME/typed-marker"', enter=False)
    (h.home / "released").touch()
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert "--restore" not in h.record(), h.log()
    assert not (h.home / "rechecked").exists()
    assert "vacancy check failed" not in h.log(), h.log()
    typed(h, "")
    eventually(lambda: (h.home / "typed-marker").exists())


def test_refuses_at_once_a_launcher_that_runs_another_program_in_a_group_of_its_own(h: Harness) -> None:
    h.hooks("gate-transient")
    h.start("exec-shim-interactive")
    _ = h.launch(SID)
    eventually(lambda: (h.home / "rechecked").exists() or "changed after omp exited" in h.log())
    end_transient(h)
    (h.home / "released").touch()
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert "--restore" not in h.record(), h.log()
    assert not (h.home / "rechecked").exists()


def test_refuses_at_once_a_pane_whose_shell_is_not_interactive(h: Harness) -> None:
    h.hooks("gate-transient")
    h.start("non-interactive-person")
    _ = h.launch(SID)
    eventually(lambda: (h.home / "rechecked").exists() or "changed after omp exited" in h.log())
    end_transient(h)
    (h.home / "released").touch()
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert "--restore" not in h.record(), h.log()
    assert not (h.home / "rechecked").exists()
    typed(h, "yes")
    eventually(lambda: (h.home / "answer").exists())


def test_refuses_at_once_a_launcher_whose_executable_cannot_be_read(h: Harness) -> None:
    h.hooks("released", "inject-exe-eacces")
    h.start("slow-shim")
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"], h.log()
    assert not (h.home / "inject-exe-eacces").exists()
    assert not (h.home / "rechecked").exists()
    assert "vacancy check failed: PermissionError" in h.log(), h.log()
    with (h.home / "unwind").open("w") as unwind:
        _ = unwind.write("done\n")


@pytest.mark.parametrize("mode", ["slow-shim", "jobctl-slow-shim"])
def test_waits_out_a_launcher_reaped_between_the_listing_and_its_read(h: Harness, mode: str) -> None:
    h.hooks("released", "inject-launcher-vanish")
    h.start(mode)
    _ = h.launch(SID)
    eventually(lambda: not (h.home / "inject-launcher-vanish").exists() and (h.home / "observed").exists()
               or "--restore" in h.record() or "changed after omp exited" in h.log())
    assert h.record().splitlines() == ["hup"], h.log()
    with (h.home / "unwind").open("w") as unwind:
        _ = unwind.write("done\n")
    eventually(lambda: f"--restore {h.transcript()}" in h.record() or "changed after omp exited" in h.log())
    assert f"--restore {h.transcript()}" in h.record(), h.log()


def launcher_holds_the_terminal(h: Harness) -> int:
    """The pane's only child, omp's launcher, a job holding the terminal in a group of its own."""
    pane = int(h.tmux("display-message", "-p", "-t", SID, "#{pane_pid}"))
    launchers = Path(f"/proc/{pane}/task/{pane}/children").read_text().split()
    assert len(launchers) == 1, launchers
    fields = Path(f"/proc/{pane}/stat").read_text().rsplit(") ", 1)[1].split()
    assert fields[5] == launchers[0] != fields[2], fields
    return int(launchers[0])


def test_waits_out_a_launcher_whose_executable_is_gone_as_it_ends(h: Harness) -> None:
    h.hooks("released", "inject-exe-enoent")
    h.start("jobctl-slow-shim")
    _ = launcher_holds_the_terminal(h)
    _ = h.launch(SID)
    eventually(lambda: (h.home / "exe-enoent-done").exists() and (h.home / "observed").exists() or "--restore" in h.record()
               or "changed after omp exited" in h.log())
    assert h.record().splitlines() == ["hup"], h.log()
    with (h.home / "unwind").open("w") as unwind:
        _ = unwind.write("done\n")
    eventually(lambda: f"--restore {h.transcript()}" in h.record() or "changed after omp exited" in h.log())
    assert f"--restore {h.transcript()}" in h.record(), h.log()


def test_relaunches_a_job_control_pane_whose_launcher_was_reaped_before_the_check(h: Harness) -> None:
    preload = h.preload()
    h.hooks("released", "gate-launcher-gone")
    h.start("jobctl-reaped", preload=preload)
    _ = launcher_holds_the_terminal(h)
    (h.home / "tcsetpgrp-armed").touch()
    try:
        _ = h.launch(SID)
        eventually(lambda: f"--restore {h.transcript()}" in h.record() or "changed after omp exited" in h.log())
        assert f"--restore {h.transcript()}" in h.record(), h.log()
    finally:
        (h.home / "tcsetpgrp-go").touch()


def test_the_second_read_refuses_a_typed_command_first_seen_in_the_shells_group(h: Harness) -> None:
    preload = h.preload()
    h.hooks("gate-child", "released")
    h.start("interactive-preload", preload=preload)
    pane = h.tmux("display-message", "-p", "-t", SID, "#{pane_pid}").strip()
    _ = h.launch(SID)
    eventually(lambda: Path(f"/proc/{pane}/cmdline").read_bytes() == b"bash\0--norc\0--noprofile\0-i\0")
    (h.home / "setpgid-armed").touch()
    try:
        typed(h, TRANSIENT + " >/dev/null")
        eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
        assert "--restore" not in h.record(), h.log()
        assert not (h.home / "rechecked").exists()
    finally:
        (h.home / "setpgid-go").touch()
    eventually(lambda: (h.home / "transient").exists())
    end_transient(h)


TYPED_JOB = shlex.join(["bash", "-c", 'printf "%s" "$$" >"$HOME/typed-pid"; exec cat "$HOME/typed-fifo"'])


def test_refuses_a_job_seen_holding_the_terminal_that_is_gone_before_the_children_are_read(h: Harness) -> None:
    h.hooks("gate-transient", "release-before-list")
    os.mkfifo(h.home / "typed-fifo")
    h.start("transient")
    pane = h.tmux("display-message", "-p", "-t", SID, "#{pane_pid}").strip()
    _ = h.launch(SID)
    eventually(lambda: (h.home / "rechecked").exists() or "changed after omp exited" in h.log())
    end_transient(h)
    typed(h, TYPED_JOB)
    eventually(lambda: (h.home / "typed-pid").exists() and (h.home / "typed-pid").read_text() != ""
               and Path(f"/proc/{pane}/stat").read_text().rsplit(") ", 1)[1].split()[5] == (h.home / "typed-pid").read_text())
    (h.home / "released").touch()
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert "--restore" not in h.record(), h.log()


def test_refuses_a_job_that_takes_the_terminal_after_an_empty_read(h: Harness) -> None:
    h.hooks("gate-transient", "type-after-empty")
    os.mkfifo(h.home / "typed-fifo")
    tmux = [h.tmux_bin, "-L", h.socket, "-f", "/dev/null", "send-keys", "-t", SID]
    _ = (h.home / "type-argv").write_text(json.dumps([[*tmux, "-l", TYPED_JOB], [*tmux, "Enter"]]))
    h.start("transient")
    _ = h.launch(SID)
    eventually(lambda: (h.home / "rechecked").exists() or "changed after omp exited" in h.log())
    end_transient(h)
    (h.home / "released").touch()
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert "--restore" not in h.record(), h.log()
    assert (h.home / "typed-pid").exists()
    with (h.home / "typed-fifo").open("w") as fifo:
        _ = fifo.write("done\n")


def test_refuses_at_once_a_login_pane_command_that_goes_on_to_read(h: Harness) -> None:
    h.hooks("gate-transient", "release-at-reread", "released")
    h.start("lc-person")
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert "--restore" not in h.record(), h.log()
    assert not (h.home / "rechecked").exists()
    typed(h, "yes")
    eventually(lambda: (h.home / "answer").exists())
    assert (h.home / "answer").read_text() == "yes\n"


@pytest.mark.parametrize("mode", ["stdin-script", "stdin-script-s"])
def test_refuses_at_once_a_pane_shell_that_reads_a_script_on_its_input(h: Harness, mode: str) -> None:
    h.hooks("gate-transient", "released")
    h.start(mode)
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert "--restore" not in h.record(), h.log()
    assert not (h.home / "rechecked").exists()
    end_transient(h)
    typed(h, "yes")
    eventually(lambda: (h.home / "answer").exists())


def test_never_respawns_a_pane_whose_shell_is_gone_while_tmux_reports_its_pid(h: Harness) -> None:
    h.start("dies")
    _ = h.tmux("set-option", "-p", "-t", SID, "remain-on-exit", "on")
    pane = h.tmux("display-message", "-p", "-t", SID, "#{pane_pid}").strip()
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"], h.log()
    assert h.tmux("display-message", "-p", "-t", SID, "#{pane_dead} #{pane_pid}").split() == ["1", pane]


def test_refuses_at_once_a_check_that_failed(h: Harness) -> None:
    h.hooks("released", "inject-stat-error")
    h.start("idle")
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"], h.log()
    assert not (h.home / "inject-stat-error").exists()
    assert not (h.home / "rechecked").exists()


CHECK_STUB = r"""import os, subprocess, sys
stub = os.environ["STUB"]
with open(f"{stub}/looks", "a") as looks:
    looks.write(" ".join(sys.argv[1:]) + "\n")
statuses = open(f"{stub}/statuses").read().split()
status = statuses[min(len(open(f"{stub}/looks").read().splitlines()), len(statuses)) - 1]
status, _, delay = status.partition("@")
if delay:
    import time
    time.sleep(float(delay))
if status == "real":
    sys.exit(subprocess.call([sys.executable, os.environ["REAL"], *sys.argv[1:]]))
sys.exit(int(status))
"""


def relaunch_vacated(tmp_path: Path, identities: list[str], statuses: list[str], chain: str = "CHAIN",
                     **env: str) -> tuple[str, int, int, float]:
    """scripts/agentbox's move_relaunch_vacated alone, for pane %5 with pid 100: tmux answers
    IDENTITIES, one per query, and the check STATUSES, one per look ("real": the real check). The
    answer, the looks, the tmux queries and the seconds it took."""
    source = (DOTFILES / "scripts/agentbox").read_text()
    body = re.search(r"(?ms)^move_relaunch_vacated\(\) \{\n.*?^\}\n", source)
    times = re.search(r"(?ms)^move_recheck_times\(\) \{\n.*?^\}\n", source)
    assert body is not None
    stub = tmp_path / "stub"
    (stub / "scripts").mkdir(parents=True)
    _ = (stub / "identities").write_text("".join(f"{line}\n" for line in identities))
    _ = (stub / "statuses").write_text(" ".join(statuses))
    _ = (stub / "scripts/agentbox-relaunch.py").write_text(CHECK_STUB)
    tmux = stub / "tmux"
    _ = tmux.write_text('#!/bin/bash\necho "$*" >>"$STUB/queries"\nline=$(head -n 1 "$STUB/identities")\n'
                        + 'sed -i 1d "$STUB/identities"\nprintf "%s\\n" "$line"\n')
    tmux.chmod(0o700)
    script = ('set -euo pipefail\nMOVE_TMUX_BIN="$STUB/tmux"\nMOVE_TMUX=()\nDOTFILES_DIR="$STUB"\n'
              + (times[0] if times else "") + body[0]
              + 'if move_relaunch_vacated %5 100 "$1"; then echo accepted; else echo refused; fi\n')
    began = time.monotonic()
    result = subprocess.run(["bash", "-c", script, "vacated", chain], capture_output=True, text=True, timeout=60, check=False,
                            env={"PATH": "/usr/bin:/bin", "STUB": str(stub), "REAL": str(DOTFILES / "scripts/agentbox-relaunch.py"), **env})
    seconds = time.monotonic() - began
    assert result.returncode == 0, result.stderr
    def count(name: str) -> int:
        path = stub / name
        return len(path.read_text().splitlines()) if path.exists() else 0

    return result.stdout.strip(), count("looks"), count("queries"), seconds


def test_move_relaunch_vacated_asks_tmux_before_every_look(tmp_path: Path) -> None:
    assert relaunch_vacated(tmp_path, ["%5:100", "%5:999", "%5:100"], ["1", "0"])[:3] == ("refused", 1, 2)


@pytest.mark.parametrize("status", ["3", "4", "5", "2", "7"])
def test_move_relaunch_vacated_refuses_every_answer_but_a_refusal_at_once(tmp_path: Path, status: str) -> None:
    assert relaunch_vacated(tmp_path, ["%5:100"] * 3, [status, "0"])[:3] == ("refused", 1, 1)


def test_move_relaunch_vacated_checks_a_malformed_chain_once(tmp_path: Path) -> None:
    assert relaunch_vacated(tmp_path, ["%5:100"] * 20, ["real"], chain="garbage")[:2] == ("refused", 1)


@pytest.mark.parametrize(("window", "pause", "times"), [
    ("1000", "10", "1000 10"), ("10000", "1000", "10000 1000"), ("", "", "2500 200"), ("abc", "-1", "2500 200"),
    ("99999999", "08", "2500 200"), ("10001", "1001", "2500 200"), ("0x10", "1e2", "2500 200"), ("0100", "0050", "100 50"),
])
def test_move_recheck_times_takes_digits_within_their_caps(window: str, pause: str, times: str) -> None:
    found = re.search(r"(?ms)^move_recheck_times\(\) \{\n.*?^\}\n", (DOTFILES / "scripts/agentbox").read_text())
    assert found is not None
    result = subprocess.run(["bash", "-c", "set -euo pipefail\n" + found[0] + "move_recheck_times\n"], capture_output=True, text=True,
                            timeout=30, check=False, env={"PATH": "/usr/bin:/bin", "AGENTBOX_RECHECK_MS": window, "AGENTBOX_RECHECK_PAUSE_MS": pause})
    assert (result.returncode, result.stdout.strip()) == (0, times), result.stderr


def test_move_relaunch_vacated_takes_no_look_that_ends_after_its_deadline(tmp_path: Path) -> None:
    assert relaunch_vacated(tmp_path, ["%5:100"] * 5, ["1", "0@5"],
                            AGENTBOX_RECHECK_MS="3000", AGENTBOX_RECHECK_PAUSE_MS="10")[:2] == ("refused", 2)


def test_move_relaunch_vacated_starts_no_look_after_its_deadline(tmp_path: Path) -> None:
    slow = tmp_path / "bin"
    slow.mkdir()
    _ = (slow / "sleep").write_text("#!/bin/bash\nexec /usr/bin/sleep 5\n")
    (slow / "sleep").chmod(0o700)
    assert relaunch_vacated(tmp_path, ["%5:100"] * 5, ["1", "0"], PATH=f"{slow}:/usr/bin:/bin",
                            AGENTBOX_RECHECK_MS="3000", AGENTBOX_RECHECK_PAUSE_MS="10")[:2] == ("refused", 1)


ZOMBIE_LAUNCHER = r"""import os, sys, time
child = os.fork()
if child == 0:
    os.execv("/usr/bin/sleep", ["sleep", "1"])
while not os.readlink(f"/proc/{child}/exe").endswith("/sleep"):  # its recorded executable is sleep's
    time.sleep(0.01)
print(child, flush=True)
os.waitid(os.P_PID, child, os.WEXITED | os.WNOWAIT)  # ended, not reaped: a zombie
print("ended", flush=True)
time.sleep(2)
os.waitpid(child, 0)
time.sleep(30)
"""


def test_check_vacated_waits_out_a_launcher_that_has_ended_but_is_not_reaped() -> None:
    gone = subprocess.Popen(["true"])
    _ = gone.wait()
    with subprocess.Popen(["/usr/bin/python3", "-c", ZOMBIE_LAUNCHER], stdout=subprocess.PIPE, text=True) as pane:
        try:
            assert pane.stdout is not None
            child = int(cast(str, pane.stdout.readline()))

            def node(pid: int) -> str:
                exe = Path(f"/proc/{pid}/exe").stat()
                return f"{pid}:{Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]}:{exe.st_dev}:{exe.st_ino}"

            launcher, shell = node(child), node(pane.pid)
            assert cast(str, pane.stdout.readline()).strip() == "ended"
            identity = shell.split(":", 2)[2]
            began = time.monotonic()
            checked = subprocess.run(["/usr/bin/python3", str(DOTFILES / "scripts/agentbox-relaunch.py"), "--check-vacated",
                                      f"{identity},{gone.pid}:1:0:0,{launcher},{shell}", "30"],
                                     capture_output=True, text=True, timeout=60, check=False)
            assert checked.returncode == 0, checked.stderr
            assert time.monotonic() - began > 1.5
        finally:
            pane.kill()


REUSED_GROUP = r"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("relaunch", sys.argv[1])
r = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = r
spec.loader.exec_module(r)
case = sys.argv[2]
# A pane shell 100 (group 100) whose recorded launcher 200 (start 5) is a job in group 200 holding
# the terminal. First poll: the launcher runs. Then it is reaped, and the shell's children read
# empty while the terminal still names group 200: a typed job given pid 200 again (start 9, case
# leader); a group 200 whose leader is gone and whose other member runs (members); or nothing (empty).
polls = []
def stat_fields(pid):
    late = len(polls) > 1
    if pid == 100:
        return ["S", "1", "100", "100", "34816", "200"] + ["0"] * 13 + ["1"]
    if pid == 200 and not (late and case != "leader"):
        return ["S", "999" if late else "100", "200", "100", "34816", "200"] + ["0"] * 13 + ["9" if late else "5"]
    return None
def killpg(pgid, signal):
    if pgid != 200 or case == "empty":
        raise ProcessLookupError(3, "no such process group")
r.os.killpg = killpg
def child_pids(pid):
    polls.append(pid)
    return set() if len(polls) > 1 else {200}
r.stat_fields, r.child_pids = stat_fields, child_pids
r.executable_identity = lambda pid: (1, 1)
r.time.sleep = lambda seconds: None
print(r.wait_vacated(100, 1, (1, 1), (300, 3, None), [(200, 5, (1, 1)), (100, 1, None)], 30))
"""


@pytest.mark.parametrize(("case", "answer"), [("leader", "final"), ("members", "final"), ("empty", "vacated")])
def test_a_launcher_group_whose_pid_was_reused_is_a_job(case: str, answer: str) -> None:
    result = subprocess.run(["/usr/bin/python3", "-B", "-c", REUSED_GROUP, str(DOTFILES / "scripts/agentbox-relaunch.py"), case],
                            capture_output=True, text=True, timeout=60, check=False)
    assert (result.returncode, result.stdout.strip()) == (0, answer), result.stderr


def test_check_vacated_reports_an_exited_pane_shell_as_changed() -> None:
    gone = subprocess.Popen(["true"])
    _ = gone.wait()
    with subprocess.Popen(["bash", "-c", 'sleep 0 & printf "%s\\n" "$!"; exec sleep 30'], stdout=subprocess.PIPE, text=True) as parent:
        try:
            assert parent.stdout is not None
            child = int(cast(str, parent.stdout.readline()))
            stat = Path(f"/proc/{child}/stat")
            eventually(lambda: stat.read_text().rsplit(") ", 1)[1].split()[0] == "Z")
            start = stat.read_text().rsplit(")", 1)[1].split()[19]
            exe = Path("/usr/bin/bash").stat()
            shell = f"{exe.st_dev}:{exe.st_ino}"
            for wait in ("0", "30"):
                checked = subprocess.run(["/usr/bin/python3", str(DOTFILES / "scripts/agentbox-relaunch.py"),
                                          "--check-vacated", f"{shell},{gone.pid}:1:0:0,{child}:{start}:{shell}", wait],
                                         capture_output=True, text=True, timeout=60, check=False)
                assert checked.returncode == 3, (wait, checked.stderr)
        finally:
            parent.kill()


def test_refuses_a_pane_whose_shim_runs_another_program(h: Harness) -> None:
    h.start("exec-shim")
    _ = h.launch(SID)
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"]


def test_refuses_a_pane_given_a_new_process_while_its_shim_unwinds(h: Harness) -> None:
    h.hooks("released")
    h.start("held-pane")
    _ = h.launch(SID)
    eventually(lambda: (h.home / "observed").exists())
    _ = h.tmux("respawn-pane", "-k", "-t", SID, "exec sleep 12")
    eventually(lambda: "changed after omp exited" in h.log() or "--restore" in h.record())
    assert h.record().splitlines() == ["hup"]
    assert h.tmux("display-message", "-p", "-t", SID, "#{pane_current_command}").strip() == "sleep"


def test_check_vacated_reads_a_chain_from_a_worker_started_before_executables_were_sent() -> None:
    gone = subprocess.Popen(["true"])
    _ = gone.wait()
    with subprocess.Popen(["sleep", "30"]) as pane:
        try:
            start = (Path(f"/proc/{pane.pid}/stat").read_text().rsplit(")", 1)[1].split())[19]
            exe = Path(f"/proc/{pane.pid}/exe").stat()
            shell = f"{exe.st_dev}:{exe.st_ino}"
            for chain, vacated in ((f"{gone.pid}:1,{pane.pid}:{start}", 0),
                                   (f"{gone.pid}:1:0:0,{pane.pid}:{start}:{shell}", 0),
                                   (f"{gone.pid}:1:0,{pane.pid}:{start}", 4)):
                checked = subprocess.run(["/usr/bin/python3", str(DOTFILES / "scripts/agentbox-relaunch.py"),
                                          "--check-vacated", f"{shell},{chain}"],
                                         capture_output=True, text=True, timeout=60, check=False)
                assert checked.returncode == vacated, (chain, checked.stderr)
        finally:
            pane.kill()


def test_check_vacated_waits_out_a_legacy_launcher_whose_executable_cannot_be_read(tmp_path: Path) -> None:
    gone = subprocess.Popen(["true"])
    _ = gone.wait()
    hidden = "import ctypes, time; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); time.sleep(1.5)"
    fifo = tmp_path / "pane-fifo"
    os.mkfifo(fifo)

    def start(pid: int) -> str:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]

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
