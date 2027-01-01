#!/usr/bin/env python3
"""shims/omp stops what a session left in its scope when omp ends by a signal, records it, and gives the record to
a resume of that session. It leaves running omp's daemon broker, the services that broker runs and the processes of
other sessions.

On 2026-12-14 and -15 one session's omp aborted at its memory ceiling, twice, and its children went on in its scope
for 8.5 and 32 hours, holding 94 GiB, until another session stopped them by hand
(dispatch://INFRA-3530/ask/a83043d2-afcf-43b8-8a2b-301325fe0eb5). At 09:02:10Z on 2026-12-24 a planned restart of
session 01a29a1d (dispatch://INFRA-9191) stopped its scope's broker and the detached service sb77-restored-resume-quota
with it.

Technique: run the shim's own child_scope, scope_cleanup and crash_note functions, taken from shims/omp, in a bash
started with BoundedTestCase.launch. The cleanup cases use a real systemd user scope whose main process ends by
SIGABRT, or exits 0, while two children it started (one carrying OMP_SESSION_ID) keep running. The broker cases put a
stand-in for omp 19's daemon, or for omp 18's broker, in the scope: a process with its argument that starts a service
of the session, one of another session and detached ones that write their unit's output.log. omp 19's daemon also
runs four units as omp 19 does (its children, each in a process group of its own, with pipes to the daemon), with
rows in the units table of the daemon.db it holds open (its OMP_DAEMON_DIR names an empty decoy; the rows' labels hold
a newline and a stop line): a persist unit, whose row starts 50 s off its process, as after a clock step, beside a
stale lease row with its pid nearer its start; a lease-held unit, whose row starts with it; a unit whose only row is
a lease row a day older than it; and a unit whose row starts with it and holds it by null. omp 18's broker runs a
persist service and a session-mode one, each with the record (meta.json) omp 18 writes for it. Each of these forks a
second process into a session of its own, as `ssh -f` does: the lease-held and session-mode ones' are stopped, the
others' stay.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase

SHIM = Path(__file__).resolve().parents[1] / "omp"
DOTFILES = SHIM.parents[1]
SESSION = "01a00000-0000-7000-8000-00000000c0de"
OTHER = "01a00000-0000-7000-8000-0000000041e5"
MAIN = """\
export OMP_SESSION_ID=%s
sleep 600 </dev/null >/dev/null 2>&1 &
python3 -c 'import time; time.sleep(600)' </dev/null >/dev/null 2>&1 &
jobs -p >"$1"
sleep 1
eval "$2"
""" % SESSION
BROKER_MAIN = """\
export OMP_SESSION_ID=%s
sleep 600 </dev/null >/dev/null 2>&1 &
echo "tool $!" >>"$1"
rt=(); [ "$5" = daemons ] && rt=(OMP_DAEMON_RUNTIME_DIR="$4"); [ "$5" = units ] && rt=(OMP_DAEMON_DIR="$4/decoy")
setsid env "${rt[@]}" bash "$3" "$1" "$4" "$5" "$6" </dev/null >/dev/null 2>&1 &
echo "broker $!" >>"$1"
for _ in $(seq 100); do grep -qx ready "$1" && break; sleep 0.1; done
sleep 1
eval "$2"
""" % SESSION
BROKER = """\
pids=$1 dir=$2 units=$3
mkdir -p "$dir/$units/det" "$dir/$units/old"
PI_TOOL_CALL_ID=call-old setsid -f bash -c 'echo old $$ >>"$0"; exec sleep 600' "$pids" </dev/null >>"$dir/$units/old/output.log" 2>&1
PI_TOOL_CALL_ID=call-det setsid bash -c 'setsid -f bash -c "echo escape \\$\\$ >>$0; exec sleep 600" </dev/null >/dev/null 2>&1; sleep 600; :' "$pids" \\
    </dev/null >>"$dir/$units/det/output.log" 2>&1 &
echo "det $!" >>"$pids"
PI_TOOL_CALL_ID=call-mine setsid sleep 600 </dev/null >/dev/null 2>&1 &
echo "mine $!" >>"$pids"
OMP_SESSION_ID=%s PI_TOOL_CALL_ID=call-theirs setsid sleep 600 </dev/null >/dev/null 2>&1 &
echo "theirs $!" >>"$pids"
OMP_SESSION_ID=%s PI_TOOL_CALL_ID=call-gone setsid -f bash -c 'echo orphan $$ >>"$0"; exec sleep 600' "$pids" </dev/null >/dev/null 2>&1
if [ "$units" = daemons ]; then
    service() {
        mkdir -p "$dir/daemons/$1"
        PI_TOOL_CALL_ID="call-$1" setsid bash -c 'setsid -f bash -c "echo $1child \\$\\$ >>$0; exec sleep 600" </dev/null >/dev/null 2>&1; exec sleep 600' \\
            "$pids" "$1" </dev/null >/dev/null 2>&1 &
        printf '{"daemon":{"name":"%%s","pid":%%s,"processStart":"%%s:%%s","state":"running","persist":%%s,"detached":false,"owner":"%s"}}' \\
            "$1" "$!" "$(cat /proc/sys/kernel/random/boot_id)" "$(awk '{print $22}' "/proc/$!/stat")" "$2" >"$dir/daemons/$1/meta.json"
        echo "$1 $!" >>"$pids"
    }
    service keep true
    service sess false
fi
if [ "$units" = units ]; then
    unit() {
        exec {out}< <(PI_TOOL_CALL_ID="call-$1" exec python3 -c 'import os, sys; os.setpgid(0, 0); os.execvp(sys.argv[1], sys.argv[1:])' \\
            bash -c 'setsid -f bash -c "echo $1child \\$\\$ >>$0; exec sleep 600" </dev/null >/dev/null 2>&1; exec sleep 600' "$pids" "$1" </dev/null 2>&1)
        echo "$1 $!" >>"$pids"
        rows+=("$1" "$!")
    }
    rows=()
    unit unit
    unit lease
    unit lost
    unit odd
    python3 - "$dir/daemon.db" "$pids" "${rows[@]}" <<'EOF'
import json, os, sqlite3, sys, time
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode = WAL")
db.execute("CREATE TABLE units (id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL, scope_key TEXT NOT NULL, "
           "key TEXT NOT NULL, label TEXT NOT NULL, policy TEXT NOT NULL, proc TEXT, env_hash TEXT, snapshot TEXT NOT NULL, "
           "pid INTEGER, pid_started_at INTEGER, child_fds TEXT, module_state TEXT, output_offset INTEGER NOT NULL DEFAULT 0, "
           "owner TEXT, completion TEXT NOT NULL DEFAULT '{}', pending_completions TEXT NOT NULL DEFAULT '[]', "
           "updated_at INTEGER NOT NULL)")
btime = next(int(line.split()[1]) for line in open("/proc/stat") if line.startswith("btime "))
theirs = next(line.split()[1] for line in open(sys.argv[2]) if line.startswith("theirs "))
held = {"unit": [("persist", 50000), ("leases", -10000)], "lease": [("leases", 0)], "lost": [("leases", -86400000)],
        "odd": [(None, 0)]}
args = sys.argv[3:]
for name, pid in zip(args[0::2], args[1::2]):
    start = int(open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[19])
    for n, (hold, offset) in enumerate(held[name]):
        policy = {"hold": hold, "idleMs": 0, "onIdle": "stop", "restart": "no", "survive": "exec"}
        db.execute("INSERT INTO units (id, kind, scope, scope_key, key, label, policy, snapshot, pid, pid_started_at, "
                   "owner, updated_at) VALUES (?, 'proc', 'global', '', ?, ?, ?, '{}', ?, ?, ?, ?)",
                   (f"{name}{n}", name, name + "\\nstop\\t" + theirs, json.dumps(policy), int(pid),
                    btime * 1000 + start * 1000 // os.sysconf("SC_CLK_TCK") + offset,
                    os.environ["OMP_SESSION_ID"], int(time.time() * 1000)))
db.commit()
EOF
    exec {db}<"$dir/daemon.db"
fi
for _ in $(seq 100); do
    grep -q '^escape ' "$pids" && grep -q '^orphan ' "$pids" && grep -q '^old ' "$pids" &&
        { [ "$units" != daemons ] || { grep -q '^keepchild ' "$pids" && grep -q '^sesschild ' "$pids"; }; } &&
        { [ "$units" != units ] || { grep -q '^unitchild ' "$pids" && grep -q '^leasechild ' "$pids" && grep -q '^lostchild ' "$pids" &&
            grep -q '^oddchild ' "$pids"; }; } && break
    sleep 0.1
done
echo ready >>"$pids"
wait
""" % (OTHER, OTHER, SESSION)


def functions() -> str:
    text = SHIM.read_text(encoding="utf-8")
    out = []
    for name in ("child_scope", "scope_cleanup"):
        m = re.search(rf"^    {name}\(\) \{{\n.*?^    \}}\n", text, re.S | re.M)
        assert m, f"shims/omp defines no {name}()"
        out.append(m.group(0))
    m = re.search(r"^crash_note\(\) \{\n.*?^\}\n", text, re.S | re.M)
    assert m, "shims/omp defines no crash_note()"
    out.append(m.group(0))
    return "".join(out)


def user_scopes_work() -> bool:
    if not shutil.which("systemd-run"):
        return False
    return subprocess.run(["systemd-run", "--user", "--scope", "-q", "--", "true"], capture_output=True).returncode == 0


class CrashCleanup(BoundedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fns = self.root / "fns.sh"
        self.fns.write_text(functions(), encoding="utf-8")
        self.state = self.root / "state"
        self.crash_dir = self.state / "omp" / "crash-cleanup"
        self.env = {**{k: v for k, v in os.environ.items() if k != "OMP_SESSION_ID"}, "XDG_STATE_HOME": str(self.state)}

    def bash(self, script: str, *args: str) -> subprocess.CompletedProcess:
        prelude = f'set -euo pipefail; DOTFILES_DIR="{DOTFILES}"; crash_dir="{self.crash_dir}"; source "{self.fns}"\n'
        return self.launch(["bash", "-c", prelude + script, "bash", *args], env=self.env, timeout=90)

    def alive(self, pids: list[int]) -> list[int]:
        out = []
        for pid in pids:
            try:
                state = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").rsplit(")", 1)[1].split()[0]
            except OSError:
                continue
            if state != "Z":
                out.append(pid)
        return out

    def wrapped(self, *args: str) -> subprocess.CompletedProcess:
        """A scope whose main process is `bash ARGS…`, then the wrapper's own steps: child_scope, wait, then
        scope_cleanup when the status says a signal ended it."""
        script = (
            'systemd-run --user --scope -q -p OOMPolicy=continue -- bash "$@" &\n'
            'pid=$!; sc=$(child_scope "$pid")\n'
            'st=0; wait "$pid" 2>/dev/null || st=$?\n'
            'echo "status=$st sc=$sc"\n'
            'if ((st > 128)); then scope_cleanup "$sc" "$st"; fi\n'
        )
        return self.bash(script, *args)

    def run_scope(self, end: str) -> tuple[subprocess.CompletedProcess, list[int]]:
        """A scope whose main process starts the two children, then ENDS ('kill -ABRT $$' or 'exit 0')."""
        children = self.root / "children"
        main = self.root / "main.sh"
        main.write_text(MAIN, encoding="utf-8")
        run = self.wrapped(str(main), str(children), end)
        pids = [int(x) for x in children.read_text(encoding="ascii").split()] if children.exists() else []
        self.addCleanup(lambda: [os.kill(pid, 9) for pid in self.alive(pids)])
        return run, sorted(set(pids))

    def run_broker_scope(self, worker: str, units: str) -> tuple[subprocess.CompletedProcess, dict[str, int]]:
        """A scope whose main process starts a tool process and a broker (argument WORKER, unit logs under UNITS) with
        its services, then ends by SIGABRT."""
        labels = self.root / "pids"
        main, broker = self.root / "main.sh", self.root / "broker.sh"
        main.write_text(BROKER_MAIN, encoding="utf-8")
        broker.write_text(BROKER, encoding="utf-8")
        run = self.wrapped(str(main), str(labels), "kill -ABRT $$", str(broker), str(self.root / "daemon"), units, worker)
        pids: dict[str, int] = {}
        for line in labels.read_text(encoding="ascii").splitlines() if labels.exists() else []:
            label, _, pid = line.partition(" ")
            if pid:
                pids[label] = int(pid)
        self.addCleanup(lambda: [os.kill(pid, 9) for pid in self.alive(list(pids.values()))])
        return run, pids

    @unittest.skipUnless(user_scopes_work(), "needs systemd user scopes")
    def test_a_signal_end_stops_and_records_what_the_session_left(self) -> None:
        run, pids = self.run_scope("kill -ABRT $$")
        self.assertIn("status=134", run.stdout, run.stdout + run.stderr)
        self.assertEqual(len(pids), 2, run.stdout + run.stderr)
        self.assertEqual(self.alive(pids), [], "a child the session left is still running")
        log = self.crash_dir / f"{SESSION}.log"
        self.assertTrue(log.exists(), run.stderr)
        text = log.read_text(encoding="utf-8")
        self.assertIn("omp ended by signal 6", text)
        for pid in pids:
            self.assertIn(f"pid={pid} ", text)
        self.assertIn("cmd=sleep 600", text)
        self.assertIn("time.sleep(600)", text)
        self.assertIn(f"omp --resume {SESSION}", run.stderr)

    @unittest.skipUnless(user_scopes_work(), "needs systemd user scopes")
    def test_a_normal_end_leaves_the_children_alone(self) -> None:
        run, pids = self.run_scope("exit 0")
        self.assertIn("status=0", run.stdout, run.stdout + run.stderr)
        self.assertEqual(len(self.alive(pids)), 2, "a normal end stopped the session's children")
        self.assertFalse(self.crash_dir.exists())

    @unittest.skipUnless(user_scopes_work(), "needs systemd user scopes")
    def test_a_signal_end_leaves_the_broker_and_its_services(self) -> None:
        self.check_broker_scope("__omp_worker_daemon", "units")

    @unittest.skipUnless(user_scopes_work(), "needs systemd user scopes")
    def test_a_signal_end_leaves_omp_18_s_broker_and_its_services(self) -> None:
        self.check_broker_scope("__omp_worker_daemon_broker", "daemons")

    def check_broker_scope(self, worker: str, units: str) -> None:
        run, pids = self.run_broker_scope(worker, units)
        said = run.stdout + run.stderr
        self.assertIn("status=134", run.stdout, said)
        kept: tuple[str, ...] = ("broker", "det", "escape", "mine", "old", "orphan", "theirs")
        kept += {"daemons": ("keep", "keepchild", "sess"),
                 "units": ("unit", "unitchild", "lease", "lost", "lostchild", "odd", "oddchild")}[units]
        stopped = ("tool", {"daemons": "sesschild", "units": "leasechild"}[units])
        self.assertEqual(sorted(pids), sorted(kept + stopped), said)
        self.assertEqual(self.alive([pids[label] for label in stopped]), [], f"a process the session left runs: {said}")
        for label in kept:
            self.assertEqual(self.alive([pids[label]]), [pids[label]], f"the shim stopped {label}: {said}")
        log = self.crash_dir / f"{SESSION}.log"
        self.assertTrue(log.exists(), said)
        text = log.read_text(encoding="utf-8")
        for label in stopped:
            self.assertRegex(text, rf"(?m)^pid={pids[label]} ", label)
        for label in kept:
            self.assertRegex(text, rf"(?m)^kept pid={pids[label]} ", label)
        held = {os.readlink(f"/proc/{pids['broker']}/fd/{fd}") for fd in os.listdir(f"/proc/{pids['broker']}/fd")}
        for label in ("unit", "lease", "lost", "odd") if units == "units" else ():
            fields = Path(f"/proc/{pids[label]}/stat").read_text(encoding="ascii").rsplit(")", 1)[1].split()
            self.assertEqual((int(fields[1]), int(fields[2])), (pids["broker"], pids[label]), label)
            for fd in (1, 2):
                end = os.readlink(f"/proc/{pids[label]}/fd/{fd}")
                self.assertTrue(end.startswith("pipe:") and end in held, f"{label} fd {fd}: {end}")

    def test_a_resume_gets_the_record_once(self) -> None:
        self.crash_dir.mkdir(parents=True)
        record = self.crash_dir / f"{SESSION}.log"
        record.write_text("## 2026-12-15T07:18:00Z: omp ended by signal 6\npid=1 cwd=/ cmd=watch-release.sh\n", "utf-8")
        for args in ([f"-r", SESSION[:8]], [f"--resume={SESSION}"], ["--restore", f"/x/2026_{SESSION}.jsonl"]):
            with self.subTest(args=args):
                first = self.bash('crash_note "$@"', *args)
                note = Path(first.stdout.strip())
                self.assertTrue(note.is_file(), first.stdout + first.stderr)
                self.assertIn("watch-release.sh", note.read_text(encoding="utf-8"))
                self.assertFalse(record.exists(), "the record stayed undelivered")
                again = self.bash('crash_note "$@"', *args)
                self.assertEqual(again.stdout.strip(), "", "a second resume got the record again")
                for delivered in self.crash_dir.glob("*.delivered.log"):
                    delivered.rename(record)

    def test_a_long_record_makes_a_short_note(self) -> None:
        self.crash_dir.mkdir(parents=True)
        record = self.crash_dir / f"{SESSION}.log"
        script = "sh -c set -eu\n" + "export LONG=1\n" * 20
        text = "## x\n" + "".join(f"pid={pid} cwd=/ cmd={script}\n" for pid in range(1, 1307))
        record.write_text(text, "utf-8")
        note = Path(self.bash('crash_note "$@"', "-r", SESSION).stdout.strip()).read_text(encoding="utf-8")
        self.assertLess(len(note), 8000)
        self.assertIn("pid=1 cwd=/ cmd=sh -c set -eu\n", note)
        listed = note.count("\npid=")
        self.assertIn(f"\n{1306 - listed} more are in the full record.\n", note)
        (delivered,) = self.crash_dir.glob("*.delivered.log")
        self.assertIn(str(delivered), note)
        self.assertEqual(delivered.read_text(encoding="utf-8"), text)

    def test_no_note_without_a_named_resume_or_with_the_callers_own(self) -> None:
        self.crash_dir.mkdir(parents=True)
        record = self.crash_dir / f"{SESSION}.log"
        record.write_text("## x\npid=1 cwd=/ cmd=watcher\n", "utf-8")
        for args in ([], ["hello"], ["-r"], ["--continue"]):
            with self.subTest(args=args):
                self.assertEqual(self.bash('crash_note "$@"', *args).stdout.strip(), "")
        own = self.bash('crash_note "$@"', "-r", SESSION, "--append-system-prompt=mine")
        self.assertEqual(own.stdout.strip(), "")
        self.assertIn(str(record), own.stderr)
        self.assertTrue(record.exists(), "the caller's own --append-system-prompt consumed the record")


if __name__ == "__main__":
    unittest.main()
