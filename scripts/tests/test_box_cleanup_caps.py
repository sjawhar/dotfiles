#!/usr/bin/env python3
"""devbox/box-cleanup runs the cache caps first in each pass, and again alongside a long step.

A pass is one sequential run, and systemd starts no new one while it lasts. On 2026-12-16 the pass that
started at 03:30Z ran over an hour, so gocache-cap, which runs every pass, did not run from 03:37Z to
04:29Z while /mnt/scratch filled. The cache caps (CAP_STEPS: gocache-cap, nvme-cache-cap) now run first
in each pass, and while any other step runs, again whenever CAP_EVERY seconds have passed since they last
started.

Technique: the real script, run with --no-alert, BOX_CLEANUP_STEPS set to stand-in steps named as the
real ones that append to a calls file, BOX_CLEANUP_CAP_EVERY set to a few seconds, and the state, log,
df, HOME and TMPDIR in a temporary directory, so the run writes nothing outside it and sends nothing.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import cast, final, override

SCRIPT = Path(__file__).resolve().parents[2] / "devbox" / "box-cleanup"


@final
class CacheCapsThroughAPass(unittest.TestCase):
    root: Path = Path()
    calls: Path = Path()
    log: Path = Path()

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = self.root / "calls"
        self.log = self.root / "log.jsonl"

    def step(self, name: str, interval: int, body: str, path: Path | None = None) -> str:
        """A stand-in step line: NAME runs BODY, after writing its name to the calls file."""
        return f"{name}|{interval}|{path or self.root}|echo {name} >>{self.calls}; {body}"

    def long_step(self, seconds: int, name: str = "tmp-stale-reap", end: str = "echo reclaimed-bytes: 3") -> str:
        return self.step(name, 86400, f"sleep {seconds}; echo {name}-end >>{self.calls}; {end}")

    def caps(self, nvme_path: Path | None = None) -> list[str]:
        return [self.step("gocache-cap", 0, "echo reclaimed-bytes: 1"),
                self.step("nvme-cache-cap", 0, "echo reclaimed-bytes: 2", nvme_path)]

    def run_cleanup(self, steps: list[str], *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        full = {"PATH": os.environ["PATH"], "HOME": str(self.root), "TMPDIR": str(self.root),
                "XDG_STATE_HOME": str(self.root / "xdg-state"), "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
                "BOX_CLEANUP_STATE": str(self.root / "state.json"), "BOX_CLEANUP_LOG": str(self.log),
                "BOX_CLEANUP_DF": f"echo {self.root} 500000000000 1000000000000",
                "BOX_CLEANUP_ENVOY_URL": "http://127.0.0.1:9", "BOX_CLEANUP_STEPS": "\n".join(steps), **env}
        return subprocess.run(["bash", str(SCRIPT), "--no-alert", *args], env=full, capture_output=True, text=True,
                              timeout=120, check=False)

    def called(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").split() if self.calls.exists() else []

    def logged_steps(self) -> list[dict[str, object]]:
        lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1, lines)
        return cast(list[dict[str, object]], json.loads(lines[0])["steps"])

    def state(self) -> dict[str, dict[str, int]]:
        data = cast(dict[str, object], json.loads((self.root / "state.json").read_text(encoding="utf-8")))
        keys = ("step_fails", "step_last_exit", "step_alerted", "step_last_success")
        return {key: cast(dict[str, int], data[key]) for key in keys}

    def test_the_caps_run_first_and_again_alongside_a_long_step(self) -> None:
        # The long step is listed first and runs 5 s; the caps start the pass and run every 2 s beside it.
        r = self.run_cleanup([self.long_step(5), *self.caps()], BOX_CLEANUP_CAP_EVERY="2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.called()
        self.assertEqual(calls[:3], ["gocache-cap", "nvme-cache-cap", "tmp-stale-reap"], calls)
        self.assertEqual(calls[-1], "tmp-stale-reap-end", calls)
        beside = calls[3:-1]
        self.assertGreaterEqual(beside.count("gocache-cap"), 1, calls)
        self.assertEqual(beside.count("gocache-cap"), beside.count("nvme-cache-cap"), calls)
        steps = self.logged_steps()
        alongside = [s for s in steps if s.get("alongside") == "tmp-stale-reap"]
        self.assertEqual(len(alongside), len(beside), steps)
        self.assertEqual({s["step"] for s in alongside}, {"gocache-cap", "nvme-cache-cap"}, steps)
        self.assertTrue(all(s["exit"] == 0 for s in steps), steps)
        long = [s for s in steps if s["step"] == "tmp-stale-reap"]
        self.assertEqual(len(long), 1, steps)
        self.assertEqual(long[0]["reclaimed"], 3, steps)
        self.assertNotIn("alongside", long[0], steps)
        self.assertIn("box-cleanup: gocache-cap (alongside tmp-stale-reap): removed 1 B", r.stdout)
        self.assertRegex(r.stdout, r"box-cleanup: tmp-stale-reap: removed 3 B in \d+s, ok; the cache caps ran "
                                   r"(once|\d+ times) alongside it\n")

    def test_a_pass_shorter_than_cap_every_runs_the_caps_once(self) -> None:
        r = self.run_cleanup([self.long_step(1), *self.caps()])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), ["gocache-cap", "nvme-cache-cap", "tmp-stale-reap", "tmp-stale-reap-end"])
        self.assertFalse(any("alongside" in s for s in self.logged_steps()), r.stdout)

    def test_a_cap_skipped_at_the_start_does_not_run_alongside(self) -> None:
        r = self.run_cleanup([self.long_step(4), *self.caps(nvme_path=self.root / "absent")],
                             BOX_CLEANUP_CAP_EVERY="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.called()
        self.assertNotIn("nvme-cache-cap", calls)
        self.assertGreaterEqual(calls.count("gocache-cap"), 2, calls)
        nvme = [s for s in self.logged_steps() if s["step"] == "nvme-cache-cap"]
        self.assertEqual(len(nvme), 1, nvme)
        self.assertTrue(nvme[0]["skipped"], nvme)

    def test_only_a_long_step_runs_no_cap(self) -> None:
        r = self.run_cleanup([self.long_step(3), *self.caps()], "--only", "tmp-stale-reap",
                             BOX_CLEANUP_CAP_EVERY="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), ["tmp-stale-reap", "tmp-stale-reap-end"])

    def test_a_long_step_keeps_its_own_exit(self) -> None:
        r = self.run_cleanup([self.long_step(3, end="exit 3"), *self.caps()], BOX_CLEANUP_CAP_EVERY="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("box-cleanup: tmp-stale-reap: removed an unreported amount", r.stdout)
        self.assertIn("FAILED (exit 3)", r.stdout)
        steps = self.logged_steps()
        self.assertEqual([s["exit"] for s in steps if s["step"] == "tmp-stale-reap"], [3], steps)
        self.assertTrue(all(s["exit"] == 0 for s in steps if s["step"] != "tmp-stale-reap"), steps)

    def test_a_long_step_keeps_its_timeout(self) -> None:
        r = self.run_cleanup([self.long_step(30), *self.caps()], BOX_CLEANUP_CAP_EVERY="1",
                             BOX_CLEANUP_STEP_TIMEOUT="3s")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("tmp-stale-reap: removed an unreported amount", r.stdout)
        self.assertIn("TIMED OUT after 3s", r.stdout)
        self.assertNotIn("tmp-stale-reap-end", self.called())
        steps = self.logged_steps()
        self.assertEqual([s["exit"] for s in steps if s["step"] == "tmp-stale-reap"], [124], steps)

    def test_a_step_that_ends_during_a_slower_cap_keeps_its_own_end(self) -> None:
        # The long step ends 2 s in, while the cap's second run, from 1 s to 7 s, still runs. Its
        # seconds and its last success, which its interval is measured from, are its own end.
        end_file = self.root / "long-end"
        slow_cap = self.step("gocache-cap", 0, f"if [ $(grep -c '^gocache-cap$' {self.calls}) -ge 2 ]; then sleep 6; fi; "
                                               "echo reclaimed-bytes: 1")
        long = self.step("tmp-stale-reap", 86400, f"sleep 2; date +%s >{end_file}; echo reclaimed-bytes: 3")
        r = self.run_cleanup([long, slow_cap], BOX_CLEANUP_CAP_EVERY="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ended = int(end_file.read_text(encoding="utf-8"))
        recorded = self.state()["step_last_success"]["tmp-stale-reap"]
        self.assertIn(recorded - ended, (0, 1), (ended, recorded, r.stdout))
        long_logged = [s for s in self.logged_steps() if s["step"] == "tmp-stale-reap"]
        self.assertEqual(len(long_logged), 1, long_logged)
        self.assertLessEqual(cast(int, long_logged[0]["seconds"]), 3, long_logged)
        caps_beside = [s for s in self.logged_steps() if s.get("alongside") == "tmp-stale-reap"]
        self.assertGreaterEqual(cast(int, caps_beside[0]["seconds"]), 5, caps_beside)

    def test_a_cap_that_fails_then_recovers(self) -> None:
        # Its first run fails; it still runs beside the long step, and the run that works clears its streak.
        flaky = self.step("gocache-cap", 0, f"if [ $(grep -c '^gocache-cap$' {self.calls}) -eq 1 ]; then exit 7; fi; "
                                            "echo reclaimed-bytes: 1")
        r = self.run_cleanup([self.long_step(3), flaky], BOX_CLEANUP_CAP_EVERY="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("box-cleanup: gocache-cap: removed an unreported amount in 0s, FAILED (exit 7)", r.stdout)
        self.assertIn("box-cleanup: gocache-cap (alongside tmp-stale-reap): removed 1 B", r.stdout)
        exits = [s["exit"] for s in self.logged_steps() if s["step"] == "gocache-cap"]
        self.assertEqual(exits[0], 7, exits)
        self.assertGreaterEqual(len(exits), 2, exits)
        self.assertEqual(exits[-1], 0, exits)
        state = self.state()
        self.assertEqual(state["step_fails"]["gocache-cap"], 0, state)
        self.assertEqual(state["step_last_exit"]["gocache-cap"], 0, state)
        self.assertGreater(state["step_last_success"]["gocache-cap"], 0, state)

    def test_the_runs_beside_a_long_step_keep_the_caps_state(self) -> None:
        start = int(time.time())
        r = self.run_cleanup([self.long_step(4), *self.caps()], BOX_CLEANUP_CAP_EVERY="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        for cap in ("gocache-cap", "nvme-cache-cap"):
            self.assertEqual(state["step_fails"][cap], 0, state)
            self.assertEqual(state["step_last_exit"][cap], 0, state)
            # The last success is a run beside the long step, not the one that started the pass.
            self.assertGreaterEqual(state["step_last_success"][cap], start + 1, state)
        self.assertGreaterEqual(state["step_last_success"]["tmp-stale-reap"], start + 4, state)

    def test_a_timed_out_step_leaves_no_process_behind(self) -> None:
        # The step's own child is in timeout's process group, which the timeout ends with it.
        pid_file = self.root / "child.pid"
        long = self.step("tmp-stale-reap", 86400, f"sleep 60 & echo $! >{pid_file}; wait")
        r = self.run_cleanup([long, *self.caps()], BOX_CLEANUP_CAP_EVERY="1", BOX_CLEANUP_STEP_TIMEOUT="2s")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("TIMED OUT after 2s", r.stdout)
        child = int(pid_file.read_text(encoding="utf-8"))
        deadline = time.time() + 5
        while Path(f"/proc/{child}").exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(Path(f"/proc/{child}").exists(), f"the step's child {child} still runs")

    def test_a_dry_run_lists_the_caps_first(self) -> None:
        r = self.run_cleanup([self.long_step(1), *self.caps()], "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        listed = re.findall(r"^  ([a-z-]+) ", r.stdout, re.M)
        self.assertEqual(listed[:3], ["gocache-cap", "nvme-cache-cap", "tmp-stale-reap"], r.stdout)
        self.assertIn("the cache caps that are due run again alongside a longer step every 900s: gocache-cap "
                      "nvme-cache-cap\n", r.stdout)
        self.assertEqual(self.called(), [])

    def test_a_cap_interval_that_is_not_a_number_of_seconds_is_refused(self) -> None:
        for every in ("0", "ten", "-5", "18446744073709551616"):
            r = self.run_cleanup(self.caps(), BOX_CLEANUP_CAP_EVERY=every)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("BOX_CLEANUP_CAP_EVERY must be a whole number of seconds", r.stderr)
        self.assertEqual(self.called(), [])

    def test_the_cache_caps_are_steps_the_script_runs_every_pass(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        found = re.search(r"^CAP_STEPS=\(([^)]*)\)$", text, re.M)
        self.assertIsNotNone(found, "no CAP_STEPS")
        assert found is not None
        caps = found.group(1).split()
        self.assertEqual(caps, ["gocache-cap", "nvme-cache-cap"])
        intervals = dict(re.findall(r'^\s*"([a-z0-9-]+)\|(\d+)\|', text, re.M))
        self.assertEqual({cap: intervals.get(cap) for cap in caps}, {cap: "0" for cap in caps})


if __name__ == "__main__":
    _ = unittest.main()
