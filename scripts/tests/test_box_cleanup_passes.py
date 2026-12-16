#!/usr/bin/env python3
"""devbox/box-cleanup runs in two passes on two timers: the sweeps, and the cache caps beside them.

A pass is one sequential run, and systemd starts no run of a unit while one is active. On 2026-12-16
the single pass that started at 03:30Z ran over an hour, so gocache-cap, which ran every pass, did not
run from 03:37Z to 04:29Z while /mnt/scratch filled. The cache caps (gocache-cap, nvme-cache-cap) now
run as `box-cleanup --caps` from box-cleanup-caps.timer, and box-cleanup.timer runs the other steps.
Each pass keeps its own state, both append to one log, and the floor and freed-nothing alerts stay
with the sweeps pass.

Technique: the real script, with BOX_CLEANUP_STEPS set to stand-in steps named as the real ones that
append their name to a calls file, and the state, log, df, HOME and TMPDIR in a temporary directory;
Envoy is a closed local port, so an alert shows as COULD NOT SEND on stderr and reaches nobody.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast, final, override

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "devbox" / "box-cleanup"
SWEEPS = ["tmp-empty-prune", "tmp-stale-reap", "session-scratch-reap", "session-tmp-reap", "docker-cap"]
CAPS = ["gocache-cap", "nvme-cache-cap"]


@final
class TwoPasses(unittest.TestCase):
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

    def steps(self, reclaimed: int = 1, body: dict[str, str] | None = None) -> list[str]:
        """Every real step's name, in the real order, as a stand-in that records its run."""
        body = body or {}
        return [f"{name}|0|{self.root}|echo {name} >>{self.calls}; {body.get(name, '')} echo reclaimed-bytes: {reclaimed}"
                for name in ["tmp-empty-prune", "tmp-stale-reap", "session-scratch-reap", "session-tmp-reap",
                             "gocache-cap", "nvme-cache-cap", "docker-cap"]]

    def run_pass(self, *args: str, steps: list[str] | None = None, df: str = "",
                 alert: bool = False) -> subprocess.CompletedProcess[str]:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "TMPDIR": str(self.root),
               "XDG_STATE_HOME": str(self.root / "xdg-state"), "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
               "BOX_CLEANUP_STATE": str(self.root / "state.json"), "BOX_CLEANUP_LOG": str(self.log),
               "BOX_CLEANUP_DF": df or f"echo {self.root} 500000000000 1000000000000",
               "BOX_CLEANUP_ENVOY_URL": "http://127.0.0.1:9",
               "BOX_CLEANUP_STEPS": "\n".join(steps if steps is not None else self.steps())}
        flags = [] if alert else ["--no-alert"]
        return subprocess.run(["bash", str(SCRIPT), *flags, *args], env=env, capture_output=True, text=True,
                              timeout=120, check=False)

    def called(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").split() if self.calls.exists() else []

    def logged(self) -> list[dict[str, object]]:
        return [cast(dict[str, object], json.loads(line))
                for line in self.log.read_text(encoding="utf-8").splitlines()]

    def state(self, name: str) -> dict[str, object]:
        return cast(dict[str, object], json.loads((self.root / name).read_text(encoding="utf-8")))

    def test_the_caps_pass_runs_the_cache_caps_and_nothing_else(self) -> None:
        r = self.run_pass("--caps")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), CAPS)
        [run] = self.logged()
        self.assertEqual(run["pass"], "caps", run)
        self.assertEqual([cast(dict[str, object], s)["step"] for s in cast(list[object], run["steps"])], CAPS)
        self.assertIn("box-cleanup: caps pass: gocache-cap 1 B, nvme-cache-cap 1 B; reclaimed 2 B", r.stdout)

    def test_the_sweeps_pass_runs_every_other_step(self) -> None:
        r = self.run_pass()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), SWEEPS)
        [run] = self.logged()
        self.assertEqual(run["pass"], "sweeps", run)

    def test_each_pass_keeps_its_own_state(self) -> None:
        # The single pass's state still holds the caps' old streak; the sweeps pass drops it, and the
        # caps pass starts its own file.
        _ = (self.root / "state.json").write_text(json.dumps(
            {"zero_days": 0, "alerted_at_days": 0, "zero_checked_at": 0, "step_fails": {"gocache-cap": 5},
             "step_last_exit": {"gocache-cap": 1}, "step_alerted": {}, "step_last_success": {}}), encoding="utf-8")
        for args in ((), ("--caps",)):
            r = self.run_pass(*args)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        sweeps = cast(dict[str, int], self.state("state.json")["step_last_success"])
        caps = cast(dict[str, int], self.state("caps-state.json")["step_last_success"])
        self.assertEqual(sorted(sweeps), sorted(SWEEPS))
        self.assertEqual(sorted(caps), sorted(CAPS))
        self.assertNotIn("gocache-cap", cast(dict[str, int], self.state("state.json")["step_fails"]))

    def test_two_passes_at_once_each_write_one_whole_log_line(self) -> None:
        # The sweeps pass is still running when the caps pass starts and ends.
        slow = self.steps(body={"tmp-stale-reap": "sleep 3;"})
        env_steps = self.steps()
        sweeps = subprocess.Popen(["bash", str(SCRIPT), "--no-alert"], env={
            "PATH": os.environ["PATH"], "HOME": str(self.root), "TMPDIR": str(self.root),
            "XDG_STATE_HOME": str(self.root / "xdg-state"), "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
            "BOX_CLEANUP_STATE": str(self.root / "state.json"), "BOX_CLEANUP_LOG": str(self.log),
            "BOX_CLEANUP_DF": f"echo {self.root} 500000000000 1000000000000",
            "BOX_CLEANUP_ENVOY_URL": "http://127.0.0.1:9", "BOX_CLEANUP_STEPS": "\n".join(slow)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        caps = self.run_pass("--caps", steps=env_steps)
        out, err = sweeps.communicate(timeout=120)
        self.assertEqual(caps.returncode, 0, caps.stdout + caps.stderr)
        self.assertEqual(sweeps.returncode, 0, out + err)
        runs = self.logged()
        self.assertEqual(sorted(cast(str, run["pass"]) for run in runs), ["caps", "sweeps"])
        self.assertEqual(runs[0]["pass"], "caps", runs)
        self.assertEqual(sorted(cast(dict[str, int], self.state("caps-state.json")["step_last_success"])),
                         sorted(CAPS))
        self.assertEqual(sorted(cast(dict[str, int], self.state("state.json")["step_last_success"])),
                         sorted(SWEEPS))

    def test_only_names_a_step_of_its_pass(self) -> None:
        r = self.run_pass("--only", "gocache-cap")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--only named a step the sweeps pass does not have", r.stderr)
        self.assertIn("are the caps pass's: add --caps", r.stderr)
        r = self.run_pass("--caps", "--only", "docker-cap")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("the other steps are the sweeps pass's: leave out --caps", r.stderr)
        r = self.run_pass("--caps", "--only", "gocache-cap")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), ["gocache-cap"])

    def test_only_the_sweeps_pass_says_a_filesystem_is_under_its_floor(self) -> None:
        full = f"echo {self.root} 1 1000000000000"
        r = self.run_pass("--caps", df=full, alert=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("UNDER ITS FLOOR", r.stdout + r.stderr)
        r = self.run_pass(df=full, alert=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("COULD NOT SEND over Envoy at http://127.0.0.1:9: DISK UNDER ITS FLOOR AFTER THE CLEANUP", r.stderr)

    def test_the_caps_pass_never_counts_a_day_of_freeing_nothing(self) -> None:
        r = self.run_pass("--caps", steps=self.steps(reclaimed=0))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state("caps-state.json")["zero_days"], 0)
        r = self.run_pass(steps=self.steps(reclaimed=0))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state("state.json")["zero_days"], 1)

    def test_a_dry_run_lists_the_steps_of_its_pass(self) -> None:
        r = self.run_pass("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(re.findall(r"^  ([a-z-]+) ", r.stdout, re.M), SWEEPS)
        self.assertIn("the cache caps (gocache-cap nvme-cache-cap) run in the caps pass: box-cleanup --caps, from "
                      "box-cleanup-caps.timer", r.stdout)
        r = self.run_pass("--caps", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(re.findall(r"^  ([a-z-]+) ", r.stdout, re.M), CAPS)
        self.assertIn("filesystems (the sweeps pass judges their floors):", r.stdout)
        self.assertEqual(self.called(), [])


@final
class CapsUnit(unittest.TestCase):
    """The units, the installer and the expected timers agree on the caps pass."""

    def test_the_caps_steps_are_every_pass_steps_of_the_script(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        found = re.search(r"^CAP_STEPS=\(([^)]*)\)$", text, re.M)
        assert found is not None, "no CAP_STEPS"
        self.assertEqual(found.group(1).split(), CAPS)
        intervals = dict(re.findall(r'^\s*"([a-z0-9-]+)\|(\d+)\|', text, re.M))
        self.assertEqual({cap: intervals.get(cap) for cap in CAPS}, {cap: "0" for cap in CAPS})
        self.assertEqual(sorted(intervals), sorted(SWEEPS + CAPS))

    def test_the_caps_unit_runs_the_caps_pass_every_15_minutes_and_logs_as_box_cleanup(self) -> None:
        devbox = DOTFILES / "devbox"
        service = (devbox / "box-cleanup-caps.service").read_text(encoding="utf-8")
        self.assertRegex(service, r"(?m)^ExecStart=%h/\.dotfiles/devbox/box-cleanup --caps$")
        for unit in ("box-cleanup.service", "box-cleanup-caps.service"):
            self.assertRegex((devbox / unit).read_text(encoding="utf-8"), r"(?m)^SyslogIdentifier=box-cleanup$", unit)
        self.assertRegex((devbox / "box-cleanup-caps.timer").read_text(encoding="utf-8"), r"(?m)^OnCalendar=\*:0/15$")
        install = (devbox / "install.sh").read_text(encoding="utf-8")
        self.assertRegex(install, r"(?m)^arm_user_timer devbox box-cleanup-caps$")
        # unit-health-watch's limit for one run is the unit's own.
        timeout = re.search(r"(?m)^TimeoutStartSec=(\d+)min$", service)
        expected = re.search(r"(?m)^box-cleanup-caps\.timer\s+max_run=(\d+)m\b",
                             (devbox / "expected-timers.txt").read_text(encoding="utf-8"))
        assert timeout is not None and expected is not None
        self.assertEqual(timeout.group(1), expected.group(1))


if __name__ == "__main__":
    _ = unittest.main()
