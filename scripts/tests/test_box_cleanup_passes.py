#!/usr/bin/env python3
"""devbox/box-cleanup runs in two passes, one systemd timer each: the caps every 15 minutes, the sweeps daily.

A pass is one run, and systemd starts no run of a unit while one is active. On 2026-12-16 the single
pass that ran every cleaner started at 03:30Z and ran over an hour, so gocache-cap did not run from
03:37Z to 04:29Z while /mnt/scratch filled. The daily sweeps now have a unit of their own and run one
after another. The caps pass starts its steps together, docker-cap only once per UTC hour: run one
after another they reached the pass's 15 minutes the same day (gocache-cap 192-548 s a pass, docker-cap
out of budget, the reaper skipped). Each is killed at the end of the pass's 14 minutes, and
docker-cap and the reaper get that, less 30 s, as their budget. Each pass keeps its own state, both
append to one log, the floor alert is the caps pass's and the freed-nothing rule the daily pass's.

Technique: the real script, with BOX_CLEANUP_STEPS set to stand-in steps named and passed as the real
ones, each appending its name to a calls file, BOX_CLEANUP_NOW setting a run's clock, and the state,
log, df, HOME and TMPDIR in a temporary directory; Envoy is a closed local port, so an alert shows as
COULD NOT SEND on stderr and reaches nobody.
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

DOTFILES = Path(__file__).resolve().parents[2]
DEVBOX = DOTFILES / "devbox"
SCRIPT = DEVBOX / "box-cleanup"
# The real steps' passes, in STEPS order.
PASSES = {"daily": ["tmp-empty-prune", "tmp-stale-reap", "session-tmp-reap"],
          "caps": ["gocache-cap", "nvme-cache-cap", "docker-cap", "session-scratch-reap"]}
UNITS = {"daily": "box-cleanup", "caps": "box-cleanup-caps"}
SCHEDULES = {"daily": "daily", "caps": "*:0/15"}
HOUR = 3600
START = 1797379200  # 2026-12-16T00:00:00Z


@final
class TwoPasses(unittest.TestCase):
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
                 now: int | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
        flags = [] if alert else ["--no-alert"]
        env = {**self.env(steps, df), **extra}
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

    def test_the_daily_pass_runs_its_steps_every_time_and_is_the_default(self) -> None:
        results = [self.run_pass() for _ in range(2)]
        for r in results:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), PASSES["daily"] * 2)
        self.assertIn("box-cleanup: daily pass: tmp-empty-prune 1 B, tmp-stale-reap 1 B, session-tmp-reap 1 B",
                      results[-1].stdout)
        self.assertEqual([run["pass"] for run in self.logged()], ["daily", "daily"])

    def test_the_caps_pass_runs_its_steps_at_once(self) -> None:
        # Stand-ins of 3, 1, 2 and 1 s: the pass takes about the longest, not their 7 s sum.
        durations = {"gocache-cap": 3, "nvme-cache-cap": 1, "docker-cap": 2, "session-scratch-reap": 1}
        timed = self.steps(body={name: f"sleep {seconds};" for name, seconds in durations.items()})
        started = time.monotonic()
        r = self.run_pass("--pass", "caps", steps=timed, now=START + 30)
        took = time.monotonic() - started
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(self.called()), sorted(PASSES["caps"]))
        self.assertGreaterEqual(took, 3, r.stdout)
        self.assertLess(took, 5.5, r.stdout)
        [run] = self.logged()
        self.assertEqual(run["pass"], "caps", run)
        steps = cast(list[dict[str, object]], run["steps"])
        # The log keeps the pass's order, and each step's own seconds, bytes and exit.
        self.assertEqual([s["step"] for s in steps], PASSES["caps"])
        for step in steps:
            self.assertEqual((step["exit"], step["reclaimed"]), (0, 1), step)
            self.assertGreaterEqual(cast(int, step["seconds"]), durations[cast(str, step["step"])], step)
            # What the filesystems did is the pass's, not one step's, when the steps run at once.
            self.assertEqual((step["moved"], step["gained"]), (None, None), step)
        self.assertIn("box-cleanup: caps pass: gocache-cap 1 B, nvme-cache-cap 1 B, docker-cap 1 B, "
                      "session-scratch-reap 1 B", r.stdout)

    def test_one_failing_step_ends_the_pass_non_zero_after_the_others_finish(self) -> None:
        body = {"gocache-cap": "exit 3;", "session-scratch-reap": f"sleep 2; echo reaped >>{self.calls};"}
        r = self.run_pass("--pass", "caps", steps=self.steps(body=body), now=START + 30)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("reaped", self.called())
        [run] = self.logged()
        steps = {cast(str, s["step"]): s for s in cast(list[dict[str, object]], run["steps"])}
        self.assertEqual(steps["gocache-cap"]["exit"], 3)
        self.assertEqual((steps["session-scratch-reap"]["exit"], steps["session-scratch-reap"]["reclaimed"]), (0, 1))
        self.assertGreaterEqual(cast(int, steps["session-scratch-reap"]["seconds"]), 2)
        self.assertEqual(run["failed"], 1)
        self.assertEqual(cast(dict[str, int], self.state("caps")["step_fails"])["gocache-cap"], 1)

    def test_docker_cap_runs_once_in_each_utc_hour_across_15_minute_passes(self) -> None:
        # The timer's runs, each with up to a minute of jitter, over two hours and a bit.
        runs = [START + 30, START + 15 * 60 + 20, START + 30 * 60 + 5, START + 45 * 60 + 59,
                START + HOUR + 10, START + HOUR + 15 * 60, START + HOUR + 45 * 60 + 40, START + 2 * HOUR + 45]
        ran: list[bool] = []
        for now in runs:
            if self.calls.exists():
                self.calls.unlink()
            r = self.run_pass("--pass", "caps", now=now)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            ran.append("docker-cap" in self.called())
            self.assertEqual(sorted(c for c in self.called() if c != "docker-cap"),
                             ["gocache-cap", "nvme-cache-cap", "session-scratch-reap"], now)
        self.assertEqual(ran, [True, False, False, False, True, False, False, True])
        skipped = [s for run in self.logged() for s in cast(list[dict[str, object]], run["steps"])
                   if s["step"] == "docker-cap" and s.get("skipped")]
        self.assertEqual(len(skipped), 5, skipped)
        self.assertIn("hourly, and its run in the pass of 00:00Z worked; the next hour's first pass runs it",
                      cast(str, skipped[0]["reason"]))

    def test_a_failed_docker_cap_runs_again_in_the_next_pass_of_the_hour(self) -> None:
        # Sol's probe of 2026-12-16: docker-cap exiting 3 still spent its hour, and the next pass
        # skipped it. Only a run that works spends the hour.
        failing = self.steps(body={"docker-cap": "exit 3;"})
        r = self.run_pass("--pass", "caps", steps=failing, now=START + 30)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("docker-cap", self.called())
        self.assertEqual(self.state("caps")["step_last_run"], {})
        self.assertEqual(cast(dict[str, int], self.state("caps")["step_fails"])["docker-cap"], 1)
        ran: list[bool] = []
        for now in (START + 15 * 60 + 20, START + 30 * 60 + 5):
            self.calls.unlink()
            r = self.run_pass("--pass", "caps", now=now)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            ran.append("docker-cap" in self.called())
        self.assertEqual(ran, [True, False])
        self.assertEqual(self.state("caps")["step_last_run"], {"docker-cap": START + 15 * 60 + 20})
        self.assertEqual(cast(dict[str, int], self.state("caps")["step_fails"])["docker-cap"], 0)

    def test_the_log_keeps_the_bytes_a_step_freed_by_phase(self) -> None:
        body = {"docker-cap": "echo docker-cap: reclaimed-by-phase: builder-cache=5 images=3 volumes=0;"}
        r = self.run_pass("--pass", "caps", steps=self.steps(body=body), now=START + 30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        [run] = self.logged()
        steps = {cast(str, s["step"]): s for s in cast(list[dict[str, object]], run["steps"])}
        self.assertEqual(steps["docker-cap"]["phases"], {"builder-cache": 5, "images": 3, "volumes": 0})
        self.assertNotIn("phases", steps["gocache-cap"])

    def test_docker_cap_and_the_reaper_get_what_is_left_of_the_pass(self) -> None:
        body = {"docker-cap": f"echo docker=$DOCKER_CAP_BUDGET_SECONDS >>{self.calls};",
                "session-scratch-reap": f"echo reap=$SESSION_SCRATCH_RUN_SECONDS >>{self.calls};"}
        r = self.run_pass("--pass", "caps", steps=self.steps(body=body), now=START + 30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        budgets = dict(c.split("=") for c in self.called() if "=" in c)
        self.assertEqual(sorted(budgets), ["docker", "reap"])
        for name, value in budgets.items():
            self.assertTrue(770 <= int(value) <= 810, (name, value))
        self.assertRegex(r.stdout, r"box-cleanup: docker-cap: (\d+)s of the pass left: it stops itself at \d+s "
                                   r"\(DOCKER_CAP_BUDGET_SECONDS\) and is killed at \1s")

    def test_a_slow_step_skips_no_other(self) -> None:
        # Run one after another, a 125-second pass whose gocache-cap took 6 s left under 2 minutes, so
        # docker-cap and the reaper waited for the next pass. At once, every step starts with the pass.
        slow = self.steps(body={"gocache-cap": "sleep 6;"})
        r = self.run_pass("--pass", "caps", steps=slow, now=START + 30, BOX_CLEANUP_PASS_SECONDS="125")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(self.called()), sorted(PASSES["caps"]))
        self.assertNotIn("skipped", r.stdout)
        self.assertRegex(r.stdout, r"box-cleanup: session-scratch-reap: 12[45]s of the pass left")

    def test_no_process_a_step_started_outlives_the_pass(self) -> None:
        # A cleaner's own `timeout` puts its command in a process group of its own, which a kill of the
        # step's group misses. One step here leaves such a command behind and ends at once; the other has
        # one under it when the 3-second pass kills it. Neither command may outlive the pass.
        left, hung = (f"sleep {900000 + os.getpid() % 10000 * 2 + i}" for i in (0, 1))
        self.addCleanup(subprocess.run, ["pkill", "-f", f"^({left}|{hung})$"], check=False)
        body = {"nvme-cache-cap": f"(timeout 120 {left} &);", "gocache-cap": f"timeout 120 {hung} & wait;"}
        started = time.monotonic()
        r = self.run_pass("--pass", "caps", steps=self.steps(body=body), now=START + 30, BOX_CLEANUP_PASS_SECONDS="3")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        # Killed at what was left of the pass when it started: up to 3 s, less the second boundaries the
        # setup crossed.
        killed = re.search(r"box-cleanup: gocache-cap: removed an unreported amount in \d+s, TIMED OUT after (\d+)s",
                           r.stdout)
        if killed is None:
            self.fail(r.stdout)
        self.assertIn(int(killed.group(1)), (1, 2, 3), r.stdout)
        [run] = self.logged()
        steps = {cast(str, s["step"]): s for s in cast(list[dict[str, object]], run["steps"])}
        self.assertEqual(steps["gocache-cap"]["exit"], 124)
        self.assertLess(time.monotonic() - started, 20, r.stdout)
        for command in (left, hung):
            found = subprocess.run(["pgrep", "-f", f"^{command}$"], capture_output=True, text=True, check=False)
            self.assertEqual(found.stdout, "", command)

    def test_a_step_session_keeps_its_leader_until_the_pass_has_ended_it(self) -> None:
        # The step ends at once while a child it started runs on. When the pass signals the child, the
        # session's leader must still exist, so its id, which names the session, cannot have gone to
        # another; once the pass has released it, nothing of the session is left.
        record = self.root / "child"
        child = self.root / "child.sh"
        _ = child.write_text(
            "#!/bin/bash\n"
            "sid=$(ps -o sid= -p $$ | tr -d ' ')\n"
            f'echo "$sid" >"{record}.sid"\n'
            f"trap 'if kill -0 \"$sid\" 2>/dev/null; then echo alive; else echo gone; fi >\"{record}.leader\"; "
            "exit 0' TERM\n"
            f"sleep {800000 + os.getpid() % 10000} &\n"
            "wait\n", encoding="utf-8")
        child.chmod(0o755)
        self.addCleanup(subprocess.run, ["pkill", "-f", f"^sleep {800000 + os.getpid() % 10000}$"], check=False)
        body = {"gocache-cap": f"{child} & while [[ ! -s {record}.sid ]]; do sleep 0.1; done;"}
        r = self.run_pass("--pass", "caps", "--only", "gocache-cap", steps=self.steps(body=body), now=START + 30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((record.parent / "child.leader").read_text(encoding="utf-8"), "alive\n")
        sid = (record.parent / "child.sid").read_text(encoding="utf-8").strip()
        left = subprocess.run(["pgrep", "-s", sid], capture_output=True, text=True, check=False)
        self.assertEqual(left.stdout, "", sid)

    def test_a_step_named_twice_runs_once(self) -> None:
        r = self.run_pass("--pass", "caps", "--only", "gocache-cap", "--only", "gocache-cap", now=START + 30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), ["gocache-cap"])
        [run] = self.logged()
        self.assertEqual([s["step"] for s in cast(list[dict[str, object]], run["steps"])], ["gocache-cap"])
        self.assertEqual((run["freed"], run["failed"]), (1, 0))
        r = self.run_pass("--pass", "caps", "--only", "")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_an_unknown_pass_or_pass_time_is_refused(self) -> None:
        r = self.run_pass("--pass", "hourly")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("no pass 'hourly'; the passes are daily caps", r.stderr)
        for seconds in ("0", "ten", "18446744073709551616"):
            r = self.run_pass("--pass", "caps", BOX_CLEANUP_PASS_SECONDS=seconds)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("BOX_CLEANUP_PASS_SECONDS must be a whole number of seconds", r.stderr)
        self.assertEqual(self.called(), [])

    def test_each_pass_keeps_its_own_state(self) -> None:
        # The file every cleaner shared still holds the caps' streak and a last success; the daily pass
        # drops both, and the caps pass starts its own file, with when docker-cap last ran.
        self.state_dir.mkdir(parents=True)
        _ = (self.state_dir / "state.json").write_text(json.dumps(
            {"zero_days": 0, "alerted_at_days": 0, "zero_checked_at": 0, "step_fails": {"gocache-cap": 5},
             "step_last_exit": {"gocache-cap": 1}, "step_alerted": {}, "step_last_success": {"tmp-stale-reap": 1}}),
            encoding="utf-8")
        for pass_ in PASSES:
            r = self.run_pass("--pass", pass_, now=START + 30)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for pass_, names in PASSES.items():
            state = self.state(pass_)
            self.assertEqual(sorted(cast(dict[str, int], state["step_fails"])), sorted(names), pass_)
            self.assertNotIn("step_last_success", state, pass_)
        self.assertEqual(self.state("caps")["step_last_run"], {"docker-cap": START + 30})
        self.assertEqual(self.state("daily")["step_last_run"], {})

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
        r = self.run_pass(df=full, alert=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("UNDER ITS FLOOR", r.stdout + r.stderr)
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
        runs = [START + 9 * 60, START + day + 60, START + 2 * day + 9 * 60, START + 2 * day + 15 * HOUR,
                START + 3 * day + 60, START + 4 * day + 9 * 60]
        counted: list[object] = []
        for now in runs:
            r = self.run_pass(steps=self.steps(reclaimed=0), now=now)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            counted.append(self.state("daily")["zero_days"])
        self.assertEqual(counted, [1, 2, 3, 3, 4, 5])
        r = self.run_pass(steps=self.steps(reclaimed=1), now=START + 5 * day + 60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state("daily")["zero_days"], 0)
        [*_, last] = self.logged()
        self.assertEqual(last["at"], "2026-12-21T00:01:00Z")

    def test_a_failing_step_is_counted_in_its_own_pass(self) -> None:
        r = self.run_pass("--pass", "caps", steps=self.steps(body={"session-scratch-reap": "exit 3;"}))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(cast(dict[str, int], self.state("caps")["step_fails"])["session-scratch-reap"], 1)
        self.assertEqual(cast(dict[str, int], self.state("caps")["step_last_exit"])["session-scratch-reap"], 3)

    def test_a_dry_run_lists_the_steps_of_its_pass(self) -> None:
        for pass_, names in PASSES.items():
            r = self.run_pass("--pass", pass_, "--dry-run")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(re.findall(r"^  ([a-z-]+) ", r.stdout, re.M), names, pass_)
        self.assertEqual(self.called(), [])


@final
class PassUnits(unittest.TestCase):
    """The script, its units, the installer and the expected timers agree on the two passes."""

    def test_the_real_steps_are_in_these_passes(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        found = re.findall(r'^\s*"([a-z0-9-]+)\|([a-z]+)\|', text, re.M)
        self.assertEqual(found, [(name, pass_) for pass_, names in PASSES.items() for name in names])
        self.assertRegex(text, r"(?m)^PASSES=\(daily caps\)$")

    def test_each_pass_has_a_unit_and_a_timer_of_its_cadence(self) -> None:
        install = (DEVBOX / "install.sh").read_text(encoding="utf-8")
        expected = (DEVBOX / "expected-timers.txt").read_text(encoding="utf-8")
        listed_units = re.findall(r"(?m)^(box-cleanup[a-z-]*)\.timer\b", expected)
        self.assertEqual(sorted(listed_units), sorted(UNITS.values()))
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
        self.assertEqual(sorted(p.name for p in DEVBOX.glob("box-cleanup*.timer")),
                         sorted(f"{unit}.timer" for unit in UNITS.values()))


if __name__ == "__main__":
    _ = unittest.main()
