#!/usr/bin/env python3
"""devbox/box-cleanup runs in four passes, one systemd timer each: daily, hourly, reap and caps.

A pass is one sequential run, and systemd starts no run of a unit while one is active. On 2026-12-16
the single pass that ran every cleaner started at 03:30Z and ran over an hour, so gocache-cap did not
run from 03:37Z to 04:29Z while /mnt/scratch filled. Each cadence now has its own unit and timer, the
script gates nothing by time, each pass keeps its own state, all append to one log, the floor alert is
the caps pass's and the freed-nothing rule the daily pass's.

Technique: the real script, with BOX_CLEANUP_STEPS set to stand-in steps named and passed as the real
ones, each appending its name to a calls file, and the state, log, df, HOME and TMPDIR in a temporary
directory; Envoy is a closed local port, so an alert shows as COULD NOT SEND on stderr and reaches
nobody.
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
DEVBOX = DOTFILES / "devbox"
SCRIPT = DEVBOX / "box-cleanup"
# The real steps' passes, in STEPS order.
PASSES = {"daily": ["tmp-empty-prune", "tmp-stale-reap", "session-tmp-reap"], "hourly": ["docker-cap"],
          "reap": ["session-scratch-reap"], "caps": ["gocache-cap", "nvme-cache-cap"]}
UNITS = {"daily": "box-cleanup", "hourly": "box-cleanup-hourly", "reap": "box-cleanup-reap",
         "caps": "box-cleanup-caps"}
SCHEDULES = {"daily": "daily", "hourly": "hourly", "reap": "*:0/15", "caps": "*:0/15"}


@final
class FourPasses(unittest.TestCase):
    root: Path = Path()
    calls: Path = Path()
    log: Path = Path()
    state_dir: Path = Path()

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = self.root / "calls"
        self.log = self.root / "log.jsonl"
        self.state_dir = self.root / "xdg-state" / "box-cleanup"

    def steps(self, reclaimed: int = 1, body: dict[str, str] | None = None) -> list[str]:
        """Every real step, in its real pass, as a stand-in that records its run."""
        body = body or {}
        return [f"{name}|{pass_}|{self.root}|echo {name} >>{self.calls}; {body.get(name, '')} "
                f"echo reclaimed-bytes: {reclaimed}" for pass_, names in PASSES.items() for name in names]

    def env(self, steps: list[str] | None = None, df: str = "") -> dict[str, str]:
        return {"PATH": os.environ["PATH"], "HOME": str(self.root), "TMPDIR": str(self.root),
                "XDG_STATE_HOME": str(self.root / "xdg-state"), "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
                "BOX_CLEANUP_LOG": str(self.log), "BOX_CLEANUP_DF": df or f"echo {self.root} 500000000000 1000000000000",
                "BOX_CLEANUP_ENVOY_URL": "http://127.0.0.1:9",
                "BOX_CLEANUP_STEPS": "\n".join(steps if steps is not None else self.steps())}

    def run_pass(self, *args: str, steps: list[str] | None = None, df: str = "", alert: bool = False,
                 now: int | None = None) -> subprocess.CompletedProcess[str]:
        flags = [] if alert else ["--no-alert"]
        env = self.env(steps, df)
        if now is not None:
            env["BOX_CLEANUP_NOW"] = str(now)
        return subprocess.run(["bash", str(SCRIPT), *flags, *args], env=env, capture_output=True, text=True,
                              timeout=120, check=False)

    def called(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").split() if self.calls.exists() else []

    def logged(self) -> list[dict[str, object]]:
        return [cast(dict[str, object], json.loads(line))
                for line in self.log.read_text(encoding="utf-8").splitlines()]

    def state(self, pass_: str) -> dict[str, object]:
        name = "state.json" if pass_ == "daily" else f"{pass_}-state.json"
        return cast(dict[str, object], json.loads((self.state_dir / name).read_text(encoding="utf-8")))

    def test_each_pass_runs_its_own_steps_every_time(self) -> None:
        # Two runs in a row: no step waits for an interval, its timer is what says when.
        for pass_, names in PASSES.items():
            for _ in range(2):
                r = self.run_pass("--pass", pass_)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.called(), names * 2, pass_)
            self.calls.unlink()
        self.assertEqual([run["pass"] for run in self.logged()], [p for p in PASSES for _ in range(2)])

    def test_the_default_pass_is_the_daily_one(self) -> None:
        r = self.run_pass()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), PASSES["daily"])
        self.assertIn("box-cleanup: daily pass: tmp-empty-prune 1 B, tmp-stale-reap 1 B, session-tmp-reap 1 B", r.stdout)

    def test_an_unknown_pass_is_refused(self) -> None:
        r = self.run_pass("--pass", "weekly")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("no pass 'weekly'; the passes are daily hourly reap caps", r.stderr)
        self.assertEqual(self.called(), [])

    def test_each_pass_keeps_its_own_state(self) -> None:
        # The file every cleaner shared still holds the caps' streak and a last success; the daily pass
        # drops both, and the caps pass starts its own file.
        self.state_dir.mkdir(parents=True)
        _ = (self.state_dir / "state.json").write_text(json.dumps(
            {"zero_days": 0, "alerted_at_days": 0, "zero_checked_at": 0, "step_fails": {"gocache-cap": 5},
             "step_last_exit": {"gocache-cap": 1}, "step_alerted": {}, "step_last_success": {"tmp-stale-reap": 1}}),
            encoding="utf-8")
        for pass_ in PASSES:
            r = self.run_pass("--pass", pass_)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for pass_, names in PASSES.items():
            state = self.state(pass_)
            self.assertEqual(sorted(cast(dict[str, int], state["step_fails"])), sorted(names), pass_)
            self.assertNotIn("step_last_success", state, pass_)

    def test_two_passes_at_once_each_write_one_whole_log_line(self) -> None:
        # The daily pass is still running when the caps pass starts and ends.
        daily = subprocess.Popen(["bash", str(SCRIPT), "--no-alert", "--pass", "daily"],
                                 env=self.env(self.steps(body={"tmp-stale-reap": "sleep 3;"})),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        caps = self.run_pass("--pass", "caps")
        out, err = daily.communicate(timeout=120)
        self.assertEqual(caps.returncode, 0, caps.stdout + caps.stderr)
        self.assertEqual(daily.returncode, 0, out + err)
        self.assertEqual([run["pass"] for run in self.logged()], ["caps", "daily"])
        self.assertEqual(sorted(cast(dict[str, int], self.state("caps")["step_fails"])), sorted(PASSES["caps"]))
        self.assertEqual(sorted(cast(dict[str, int], self.state("daily")["step_fails"])), sorted(PASSES["daily"]))

    def test_only_names_a_step_of_its_pass(self) -> None:
        r = self.run_pass("--only", "gocache-cap")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--only named a step the daily pass does not have", r.stderr)
        self.assertIn("gocache-cap is the caps pass's: add --pass caps", r.stderr)
        r = self.run_pass("--pass", "caps", "--only", "gocache-cap")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), ["gocache-cap"])

    def test_only_the_caps_pass_says_a_filesystem_is_under_its_floor(self) -> None:
        full = f"echo {self.root} 1 1000000000000"
        for pass_ in ("daily", "hourly", "reap"):
            r = self.run_pass("--pass", pass_, df=full, alert=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertNotIn("UNDER ITS FLOOR", r.stdout + r.stderr, pass_)
        r = self.run_pass("--pass", "caps", df=full, alert=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("COULD NOT SEND over Envoy at http://127.0.0.1:9: DISK UNDER ITS FLOOR AFTER THE CLEANUP", r.stderr)

    def test_only_the_daily_pass_counts_a_day_of_freeing_nothing(self) -> None:
        for pass_ in PASSES:
            r = self.run_pass("--pass", pass_, steps=self.steps(reclaimed=0))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.state(pass_)["zero_days"], 1 if pass_ == "daily" else 0, pass_)

    def test_freeing_nothing_counts_each_calendar_day_once_whatever_the_timer_jitter(self) -> None:
        # The daily timer's runs land at 00:09, 00:01, 00:09, 00:01, 00:09 UTC on five days, a manual
        # run follows the third at 15:00, and a run the next day frees something.
        day = 86400
        start = 1797379200  # 2026-12-16T00:00:00Z
        runs = [start + 9 * 60, start + day + 60, start + 2 * day + 9 * 60, start + 2 * day + 15 * 3600,
                start + 3 * day + 60, start + 4 * day + 9 * 60]
        counted: list[object] = []
        for now in runs:
            r = self.run_pass(steps=self.steps(reclaimed=0), now=now)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            counted.append(self.state("daily")["zero_days"])
        self.assertEqual(counted, [1, 2, 3, 3, 4, 5])
        r = self.run_pass(steps=self.steps(reclaimed=1), now=start + 5 * day + 60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state("daily")["zero_days"], 0)
        [*_, last] = self.logged()
        self.assertEqual(last["at"], "2026-12-21T00:01:00Z")

    def test_a_failing_step_is_counted_in_its_own_pass(self) -> None:
        r = self.run_pass("--pass", "reap", steps=self.steps(body={"session-scratch-reap": "exit 3;"}))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(cast(dict[str, int], self.state("reap")["step_fails"]), {"session-scratch-reap": 1})
        self.assertEqual(cast(dict[str, int], self.state("reap")["step_last_exit"]), {"session-scratch-reap": 3})

    def test_a_dry_run_lists_the_steps_of_its_pass(self) -> None:
        for pass_, names in PASSES.items():
            r = self.run_pass("--pass", pass_, "--dry-run")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(re.findall(r"^  ([a-z-]+) ", r.stdout, re.M), names, pass_)
        self.assertEqual(self.called(), [])


@final
class PassUnits(unittest.TestCase):
    """The script, its units, the installer and the expected timers agree on the four passes."""

    def test_the_real_steps_are_in_these_passes(self) -> None:
        found = re.findall(r'^\s*"([a-z0-9-]+)\|([a-z]+)\|', SCRIPT.read_text(encoding="utf-8"), re.M)
        self.assertEqual(found, [(name, pass_) for pass_, names in PASSES.items() for name in names])
        self.assertRegex(SCRIPT.read_text(encoding="utf-8"), r"(?m)^PASSES=\(daily hourly reap caps\)$")

    def test_each_pass_has_a_unit_and_a_timer_of_its_cadence(self) -> None:
        install = (DEVBOX / "install.sh").read_text(encoding="utf-8")
        expected = (DEVBOX / "expected-timers.txt").read_text(encoding="utf-8")
        for pass_, unit in UNITS.items():
            service = (DEVBOX / f"{unit}.service").read_text(encoding="utf-8")
            timer = (DEVBOX / f"{unit}.timer").read_text(encoding="utf-8")
            self.assertRegex(service, rf"(?m)^ExecStart=%h/\.dotfiles/devbox/box-cleanup --pass {pass_}$", unit)
            self.assertRegex(service, r"(?m)^SyslogIdentifier=box-cleanup$", unit)
            self.assertRegex(timer, rf"(?m)^OnCalendar={re.escape(SCHEDULES[pass_])}$", unit)
            self.assertRegex(install, rf"(?m)^arm_user_timer devbox {unit}$", unit)
            # unit-health-watch's limit for one run is the unit's own.
            timeout = re.search(r"(?m)^TimeoutStartSec=(\d+)(min|h)$", service)
            listed = re.search(rf"(?m)^{re.escape(unit)}\.timer\s+max_run=(\d+)(m|h)\b", expected)
            assert timeout is not None and listed is not None, unit
            minutes = int(timeout.group(1)) * (60 if timeout.group(2) == "h" else 1)
            self.assertEqual(minutes, int(listed.group(1)) * (60 if listed.group(2) == "h" else 1), unit)


if __name__ == "__main__":
    _ = unittest.main()
