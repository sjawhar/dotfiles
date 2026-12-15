#!/usr/bin/env python3
"""shims/omp stops what a session left in its scope when omp ends by a signal, records it, and gives the record to
a resume of that session.

On 2026-12-14 and -15 one session's omp aborted at its memory ceiling, twice, and its children went on in its scope
for 8.5 and 32 hours, holding 94 GiB, until another session stopped them by hand
(dispatch://INFRA-3530/ask/a83043d2-afcf-43b8-8a2b-301325fe0eb5).

Technique: run the shim's own child_scope, scope_cleanup and crash_note functions, taken from shims/omp, in a bash
started with BoundedTestCase.launch. The cleanup cases use a real systemd user scope whose main process ends by
SIGABRT, or exits 0, while two children it started (one carrying OMP_SESSION_ID) keep running.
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
SESSION = "01a00000-0000-7000-8000-00000000c0de"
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
        prelude = f'set -euo pipefail; crash_dir="{self.crash_dir}"; source "{self.fns}"\n'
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

    def run_scope(self, end: str) -> tuple[subprocess.CompletedProcess, list[int]]:
        """A scope whose main process starts the two children, then ENDS ('kill -ABRT $$' or 'exit 0'); the
        wrapper's own steps follow: child_scope, wait, then scope_cleanup when the status says a signal ended it."""
        children = self.root / "children"
        main = self.root / "main.sh"
        main.write_text(MAIN, encoding="utf-8")
        script = (
            'systemd-run --user --scope -q -p OOMPolicy=continue -- bash "$1" "$2" "$3" &\n'
            'pid=$!; sc=$(child_scope "$pid")\n'
            'st=0; wait "$pid" 2>/dev/null || st=$?\n'
            'echo "status=$st"\n'
            'if ((st > 128)); then scope_cleanup "$sc" "$st"; fi\n'
        )
        run = self.bash(script, str(main), str(children), end)
        pids = [int(x) for x in children.read_text(encoding="ascii").split()] if children.exists() else []
        self.addCleanup(lambda: [os.kill(pid, 9) for pid in self.alive(pids)])
        return run, sorted(set(pids))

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
