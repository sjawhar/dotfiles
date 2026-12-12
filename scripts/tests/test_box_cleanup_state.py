#!/usr/bin/env python3
"""devbox/box-cleanup keeps the state of its own steps only.

The state file holds each step's failure streak, last exit, alert and last success. A step the script
no longer has would keep its old streak there for good: every failing-step alert would name it, and the
zero-reclaim alert, which goes out only while no streak has reached three runs, could never go out
again. So load_state reads only the entries of a step STEPS names, and write_state leaves the others out.

Technique: the real script, run with --no-alert, BOX_CLEANUP_STEPS set to one stand-in step that
succeeds, and BOX_CLEANUP_STATE, BOX_CLEANUP_LOG, BOX_CLEANUP_DF, HOME and TMPDIR in a temporary
directory, so the run writes nothing outside it and sends nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import cast, final

SCRIPT = Path(__file__).resolve().parents[2] / "devbox" / "box-cleanup"
STEP = "stand-in"
# A name no step of the run has, with a streak past the three runs that make an alert.
GONE = "removed-step"
STEP_KEYS = ("step_fails", "step_last_exit", "step_alerted", "step_last_success")
StepState = dict[str, dict[str, int]]


@final
class StateOfSteps(unittest.TestCase):
    def run_cleanup(self, interval: int, seeded: StepState) -> tuple[StepState, bool]:
        """One run with the state `seeded` and the one stand-in step: the per-step state it wrote, and
        whether the step ran."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        state, ran = root / "state.json", root / "ran"
        _ = state.write_text(json.dumps({"zero_days": 0, "alerted_at_days": 0, "zero_checked_at": 0, **seeded}),
                             encoding="utf-8")
        env = {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(root),
               "XDG_STATE_HOME": str(root / "xdg-state"), "XDG_CONFIG_HOME": str(root / "xdg-config"),
               "BOX_CLEANUP_STATE": str(state), "BOX_CLEANUP_LOG": str(root / "log.jsonl"),
               "BOX_CLEANUP_DF": f"echo {root} 500000000000 1000000000000",
               "BOX_CLEANUP_ENVOY_URL": "http://127.0.0.1:9",
               "BOX_CLEANUP_STEPS": f"{STEP}|{interval}|{root}|touch {ran}; echo reclaimed-bytes: 1"}
        result = subprocess.run(["bash", str(SCRIPT), "--no-alert"], env=env, capture_output=True, text=True,
                                timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = cast(StepState, json.loads(state.read_text(encoding="utf-8")))
        return {key: data[key] for key in STEP_KEYS}, ran.exists()

    def test_a_run_writes_no_state_for_a_step_it_does_not_have(self) -> None:
        before = int(time.time())
        got, ran = self.run_cleanup(0, {"step_fails": {STEP: 2, GONE: 5}, "step_last_exit": {STEP: 1, GONE: 124},
                                        "step_alerted": {GONE: 3}, "step_last_success": {GONE: 1}})
        after = int(time.time())
        self.assertTrue(ran, "the stand-in step did not run")
        success = got["step_last_success"].get(STEP, 0)
        self.assertTrue(before <= success <= after, (before, success, after))
        self.assertEqual(got, {"step_fails": {STEP: 0}, "step_last_exit": {STEP: 0}, "step_alerted": {STEP: 0},
                               "step_last_success": {STEP: success}})

    def test_a_step_it_has_keeps_its_state(self) -> None:
        """The stand-in step succeeded 600 s ago and failed twice since: its daily interval skips it, and the
        state read for it is written back whole, while the removed step's is still left out."""
        last = int(time.time()) - 600
        got, ran = self.run_cleanup(86400, {"step_fails": {STEP: 2, GONE: 5}, "step_last_exit": {STEP: 1, GONE: 124},
                                            "step_alerted": {GONE: 3}, "step_last_success": {STEP: last, GONE: 1}})
        self.assertFalse(ran, "the stand-in step ran inside its interval")
        self.assertEqual(got, {"step_fails": {STEP: 2}, "step_last_exit": {STEP: 1}, "step_alerted": {STEP: 0},
                               "step_last_success": {STEP: last}})


if __name__ == "__main__":
    _ = unittest.main()
