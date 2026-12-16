#!/usr/bin/env python3
"""devbox/box-cleanup keeps the state of its own steps only.

The state file holds each step's failure streak, last exit and alert. A step the script no longer has
would keep its old streak there for good: every failing-step alert would name it, and the zero-reclaim
alert, which goes out only while no streak has reached three runs, could never go out again. So
load_state reads only the entries of a step its pass runs, and write_state leaves the others out. No
step's last success is kept: each pass's timer says when its steps run.

Technique: the real script, run with --no-alert, BOX_CLEANUP_STEPS set to one stand-in step of the
daily pass that succeeds, and BOX_CLEANUP_STATE, BOX_CLEANUP_LOG, BOX_CLEANUP_DF, HOME and TMPDIR in a
temporary directory, so the run writes nothing outside it and sends nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast, final

SCRIPT = Path(__file__).resolve().parents[2] / "devbox" / "box-cleanup"
STEP = "stand-in"
# A name no step of the run has, with a streak past the three runs that make an alert.
GONE = "removed-step"
STEP_KEYS = ("step_fails", "step_last_exit", "step_alerted")
StepState = dict[str, dict[str, int]]


@final
class StateOfSteps(unittest.TestCase):
    def run_cleanup(self, needs: str, seeded: StepState) -> tuple[dict[str, object], bool]:
        """One daily pass with the state `seeded` and the one stand-in step, whose path is `needs`
        (relative to the run's scratch directory): the state it wrote, and whether the step ran."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        state, ran = root / "state.json", root / "ran"
        _ = state.write_text(json.dumps({"zero_days": 0, "alerted_at_days": 0, "zero_checked_at": 0, **seeded,
                                         "step_last_success": {STEP: 1}}), encoding="utf-8")
        env = {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(root),
               "XDG_STATE_HOME": str(root / "xdg-state"), "XDG_CONFIG_HOME": str(root / "xdg-config"),
               "BOX_CLEANUP_STATE": str(state), "BOX_CLEANUP_LOG": str(root / "log.jsonl"),
               "BOX_CLEANUP_DF": f"echo {root} 500000000000 1000000000000",
               "BOX_CLEANUP_ENVOY_URL": "http://127.0.0.1:9",
               "BOX_CLEANUP_STEPS": f"{STEP}|daily|{root / needs}|touch {ran}; echo reclaimed-bytes: 1"}
        result = subprocess.run(["bash", str(SCRIPT), "--no-alert"], env=env, capture_output=True, text=True,
                                timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return cast(dict[str, object], json.loads(state.read_text(encoding="utf-8"))), ran.exists()

    def test_a_run_writes_no_state_for_a_step_it_does_not_have(self) -> None:
        data, ran = self.run_cleanup(".", {"step_fails": {STEP: 2, GONE: 5}, "step_last_exit": {STEP: 1, GONE: 124},
                                           "step_alerted": {GONE: 3}})
        self.assertTrue(ran, "the stand-in step did not run")
        self.assertEqual({key: data[key] for key in STEP_KEYS},
                         {"step_fails": {STEP: 0}, "step_last_exit": {STEP: 0}, "step_alerted": {STEP: 0}})
        self.assertNotIn("step_last_success", data)

    def test_a_step_it_has_keeps_its_state(self) -> None:
        """The stand-in step's path is not on this machine, so it is skipped: the state read for it is
        written back whole, while the removed step's is still left out."""
        data, ran = self.run_cleanup("absent", {"step_fails": {STEP: 2, GONE: 5},
                                                "step_last_exit": {STEP: 1, GONE: 124}, "step_alerted": {GONE: 3}})
        self.assertFalse(ran, "a step whose path is not here ran")
        self.assertEqual({key: data[key] for key in STEP_KEYS},
                         {"step_fails": {STEP: 2}, "step_last_exit": {STEP: 1}, "step_alerted": {STEP: 0}})


if __name__ == "__main__":
    _ = unittest.main()
