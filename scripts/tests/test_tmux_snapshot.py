#!/usr/bin/env python3
"""scripts/tmux-snapshot records each omp pane's session with the command that resumes it.

The session comes from tmux-resurrect-omp's lookup for a pane: the session file the omp holds open,
else the omp's own argv. The resume command names a named profile, as tmux-resurrect-omp's does.
Before 2026-12-28 the snapshot took that lookup's (id, profile) pair for the id and recorded
`omp --resume ('<id>', None)`. Any argument of the omp may be bytes that are not UTF-8 (a Latin-1
file name), and the snapshot reads past it."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from subprocess import Popen

SCRIPT = Path(__file__).resolve().parents[1] / "tmux-snapshot"
LOADER = importlib.machinery.SourceFileLoader("tmux_snapshot", str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
SNAPSHOT = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = SNAPSHOT  # its dataclasses look their module up there
LOADER.exec_module(SNAPSHOT)

SID = "01a19700-0000-7000-8000-0000000e0005"


class SnapshotRecordsTheSession(unittest.TestCase):
    root: Path

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def stand_in_omp(self, binary: str) -> Path:
        """A copy of BINARY named omp, so the kernel names its process `omp`, as the real binary's."""
        omp = self.root / "bin" / "omp"
        omp.parent.mkdir()
        _ = omp.write_bytes(Path(binary).read_bytes())
        omp.chmod(0o755)
        return omp

    def pane(self, body: str) -> int:
        """A shell (the pane) that runs BODY, which starts the stand-in omp as its child."""
        env = {name: value for name, value in os.environ.items() if name != "PI_CONFIG_FILES"}
        shell = Popen(["bash", "-c", body], env=env)
        self.addCleanup(shell.wait)
        self.addCleanup(lambda: Popen(["pkill", "-P", str(shell.pid)]).wait())
        for _ in range(100):
            if SNAPSHOT.omp_sessions.find_omp(shell.pid) is not None:
                return shell.pid
            time.sleep(0.02)
        self.fail("the stand-in omp never started")

    def ai_session(self, pane_pid: int) -> dict[str, str]:
        pane = SNAPSHOT.Pane(pane_id="%9", pane_pid=pane_pid, window_index=1, window_name="work",
                             pane_index=0, cwd="/", command="omp", title="title")
        entry = SNAPSHOT.build_snapshot([pane], "dev")["panes"][0]
        self.assertIsNotNone(entry["ai_session"], "the pane's session was not found")
        return entry["ai_session"]

    def test_a_named_profile_session_file_held_open_is_recorded_with_its_profile(self) -> None:
        session = self.root / ".omp/profiles/theorem/agent/sessions/-src" / f"2026-12-28T09-00-00-000Z_{SID}.jsonl"
        session.parent.mkdir(parents=True)
        session.touch()
        omp = self.stand_in_omp("/bin/sleep")
        got = self.ai_session(self.pane(f'exec 3<"{session}"; "{omp}" 30 & wait'))
        self.assertEqual(got["session_id"], SID)
        self.assertEqual(got["resume_cmd"], f"omp --resume {SID} --profile theorem")

    def test_an_idle_omp_whose_argv_is_not_utf8_is_read_from_its_argv(self) -> None:
        # No session file open: the omp's own command line names the session, and its last argument
        # is the bytes b"arg\xff".
        omp = self.stand_in_omp("/bin/bash")
        pane = self.pane(f'"{omp}" -c "sleep 30; :" --resume {SID} $\'arg\\xff\' & wait')
        omp_pid = SNAPSHOT.omp_sessions.find_omp(pane)
        self.assertIn(b"arg\xff", (Path("/proc") / str(omp_pid) / "cmdline").read_bytes())
        got = self.ai_session(pane)
        self.assertEqual((got["session_id"], got["resume_cmd"]), (SID, f"omp --resume {SID}"))


if __name__ == "__main__":
    unittest.main()
