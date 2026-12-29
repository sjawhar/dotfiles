#!/usr/bin/env python3
"""shims/omp stops what a session left in its scope when omp ends by a signal, records it, and gives the record to
a resume of that session. It leaves running omp's daemon broker and the services that broker runs in persist or
detached mode or for another session.

On 2026-12-14 and -15 one session's omp aborted at its memory ceiling, twice, and its children went on in its scope
for 8.5 and 32 hours, holding 94 GiB, until another session stopped them by hand
(dispatch://INFRA-3530/ask/a83043d2-afcf-43b8-8a2b-301325fe0eb5). At 09:02:10Z on 2026-12-24 a planned restart of
session 01a29a1d (dispatch://INFRA-9191) stopped its scope's broker and the detached service sb77-restored-resume-quota
with it.

Technique: run the shim's own child_scope, scope_cleanup and crash_note functions, taken from shims/omp, in a bash
started with BoundedTestCase.launch. The cleanup cases use a real systemd user scope whose main process ends by
SIGABRT, or exits 0, while two children it started (one carrying OMP_SESSION_ID) keep running. The broker case puts a
stand-in for omp's broker in the scope, once as omp 18 has it and once as omp 19 has it: a process with the broker's
argument, its folder in its environment, and a record for each service it starts, as omp's broker writes them.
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
STORE = DOTFILES / "scripts/tests/omp_daemon_store.py"
SESSION = "01a00000-0000-7000-8000-00000000c0de"
OTHER = "01a00000-0000-7000-8000-0000000041e5"
# Of each generation of omp, the broker's argument, the variable that names its folder, and that folder in ~/.omp/run.
BROKERS = (
    ("__omp_worker_daemon_broker", "OMP_DAEMON_RUNTIME_DIR", "daemons/c0de"),
    ("__omp_worker_daemon", "OMP_DAEMON_DIR", "daemon"),
)
# The scope's main process: two children that carry the session's id, as omp's tool processes do, and would run for
# ten minutes; their pids written to $1, then its own end, $2. Their stdio is not the launch's pipes, which they would
# otherwise hold open for those ten minutes.
MAIN = """\
export OMP_SESSION_ID=%s
sleep 600 </dev/null >/dev/null 2>&1 &
python3 -c 'import time; time.sleep(600)' </dev/null >/dev/null 2>&1 &
jobs -p >"$1"
sleep 1
eval "$2"
""" % SESSION
# The scope's main process for the broker case: one ordinary tool process, then a broker (BROKER, $3) in a session of
# its own, as omp starts it. Each pid goes to $1 as "<label> <pid>"; the broker writes "ready" when its services run.
# Then it lives a second more, as MAIN does, so that child_scope sees it in its scope before it ends.
BROKER_MAIN = """\
export OMP_SESSION_ID=%s
sleep 600 </dev/null >/dev/null 2>&1 &
echo "tool $!" >>"$1"
env "$6=$4" setsid bash "$3" "$1" "$5" "$4" </dev/null >/dev/null 2>&1 &
echo "broker $!" >>"$1"
for _ in $(seq 100); do grep -qx ready "$1" && break; sleep 0.1; done
sleep 1
eval "$2"
""" % SESSION
# The broker's services, each in a session of its own and each with the record omp's broker writes:
#   det     detached: its output goes to its record's output.log. It starts a daemon of its own the way `ssh -f` does
#           (a second fork, a new session, its parent gone, its output elsewhere), which only shares its environment.
#   keep    persist mode, started by the session that ends.
#   mine    session mode, started by the session that ends: stopped with it.
#   theirs  session mode, started by another session.
# and orphan, a daemon another session's service left when it ended (as a build leaves its bazel server), and old, a
# detached service an earlier broker started before it ended, so that it is no child of this one.
BROKER = """\
pids=$1 rt=$3
if [ "$2" = __omp_worker_daemon ]; then logs=$rt/units id=-id; else logs=$rt/daemons id=; fi
boot=$(cat /proc/sys/kernel/random/boot_id)
record() { # NAME PID PERSIST DETACHED OWNER
    echo "$1 $2" >>"$pids"
    if [ -n "$id" ]; then
        hold=leases
        if [ "$4" = true ]; then hold=detached; elif [ "$3" = true ]; then hold=persist; fi
        python3 %s "$rt" "$1" "$5" "$2" "$hold"
        return
    fi
    printf '{"daemon":{"name":"%%s","pid":%%s,"processStart":"%%s:%%s","state":"running","persist":%%s,"detached":%%s,"owner":"%%s"}}' \\
        "$1" "$2" "$boot" "$(awk '{print $22}' "/proc/$2/stat")" "$3" "$4" "$5" >"$logs/$1/meta.json"
}
mkdir -p "$logs/det$id" "$logs/keep$id" "$logs/mine$id" "$logs/theirs$id" "$logs/old$id"
PI_TOOL_CALL_ID=call-old setsid -f bash -c 'echo old $$ >>"$0"; exec sleep 600' "$pids" </dev/null >>"$logs/old$id/output.log" 2>&1
PI_TOOL_CALL_ID=call-det setsid bash -c 'setsid -f bash -c "echo escape \\$\\$ >>$0; exec sleep 600" </dev/null >/dev/null 2>&1; sleep 600; :' "$pids" \\
    </dev/null >>"$logs/det$id/output.log" 2>&1 &
record det $! true true %s
PI_TOOL_CALL_ID=call-keep setsid sleep 600 </dev/null >/dev/null 2>&1 &
record keep $! true false %s
PI_TOOL_CALL_ID=call-mine setsid sleep 600 </dev/null >/dev/null 2>&1 &
record mine $! false false %s
OMP_SESSION_ID=%s PI_TOOL_CALL_ID=call-theirs setsid sleep 600 </dev/null >/dev/null 2>&1 &
record theirs $! false false %s
OMP_SESSION_ID=%s PI_TOOL_CALL_ID=call-gone setsid -f bash -c 'echo orphan $$ >>"$0"; exec sleep 600' "$pids" </dev/null >/dev/null 2>&1
for _ in $(seq 100); do grep -q '^escape ' "$pids" && grep -q '^orphan ' "$pids" && grep -q '^old ' "$pids" && break; sleep 0.1; done
echo ready >>"$pids"
wait
""" % (STORE, SESSION, SESSION, SESSION, OTHER, OTHER, OTHER)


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
        # The session id comes from the scope's processes alone, never from the one running this test.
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

    def run_broker_scope(self, argument: str, variable: str, folder: str) -> tuple[subprocess.CompletedProcess, dict[str, int]]:
        """A scope whose main process starts a tool process and a broker with its services, then ends by SIGABRT."""
        labels = self.root / "pids"
        main, broker = self.root / "main.sh", self.root / "broker.sh"
        main.write_text(BROKER_MAIN, encoding="utf-8")
        broker.write_text(BROKER, encoding="utf-8")
        runtime = self.root / "run" / folder
        runtime.mkdir(parents=True)
        run = self.wrapped(str(main), str(labels), "kill -ABRT $$", str(broker), str(runtime), argument, variable)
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
    def test_a_signal_end_leaves_the_broker_and_the_services_that_outlive_the_session(self) -> None:
        for broker in BROKERS:
            with self.subTest(broker=broker[0]):
                run, pids = self.run_broker_scope(*broker)
                said = run.stdout + run.stderr
                self.assertIn("status=134", run.stdout, said)
                kept = ("broker", "det", "escape", "keep", "old", "orphan", "theirs")
                stopped = ("tool", "mine")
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
                (self.root / "pids").unlink()
                log.unlink()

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
