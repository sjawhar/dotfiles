#!/usr/bin/env python3
"""devbox/box-cleanup runs the daily temporary-file sweeps from one systemd timer, one after another.

Its steps are tmp-empty-prune, tmp-stale-reap and session-tmp-reap. Each is killed at its step limit
with whatever it left running, a failing step is counted and the rest still run, the run appends one
line to the log, and a day that freed nothing counts once per UTC day. Every other cleaning is an
agent's, by hand (devbox/box-cleanup.md), so there is no other pass, unit or timer.

Technique: the real script, with BOX_CLEANUP_STEPS set to stand-in steps named as the real ones, each
appending its name to a calls file, BOX_CLEANUP_NOW setting a run's clock, and the state, log, df,
HOME and TMPDIR in a temporary directory. A notice goes through this checkout's scripts/fleet-alert,
which publishes to a stand-in gcloud (gcloud_stub) that records each call.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import cast, final, override

from envoy_cli_stub import ENVOY_CLI, Listener, envoy_cli_env
from gcloud_stub import calls as gcloud_calls
from gcloud_stub import gcloud_env, published, refusals

DOTFILES = Path(__file__).resolve().parents[2]
DEVBOX = DOTFILES / "devbox"
SCRIPT = DEVBOX / "box-cleanup"
# The real steps, in STEPS order.
STEPS = ["tmp-empty-prune", "tmp-stale-reap", "session-tmp-reap"]
START = 1797379200  # 2026-12-16T00:00:00Z
HOUR = 3600
# A key names the host as `hostname -s` does.
HOST = socket.gethostname().split(".")[0]


@final
class DailySweeps(unittest.TestCase):
    root: Path = Path()
    calls: Path = Path()
    log: Path = Path()
    state_file: Path = Path()
    gcloud: Path = Path()

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = self.root / "calls"
        self.log = self.root / "log.jsonl"
        self.state_file = self.root / "xdg-state" / "box-cleanup" / "state.json"
        # The stand-in gcloud fleet-alert publishes to, and its record of each call.
        self.gcloud = self.root / "gcloud"

    def steps(self, reclaimed: int = 1, body: dict[str, str] | None = None) -> list[str]:
        """Every real step as a stand-in that records its run."""
        body = body or {}
        return [f"{name}|{self.root}|echo {name} >>{self.calls}; {body.get(name, '')} echo reclaimed-bytes: {reclaimed}"
                for name in STEPS]

    def run_cleanup(self, *args: str, steps: list[str] | None = None, df: str = "", alert: bool = False,
                    now: int | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
        flags = [] if alert else ["--no-alert"]
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "TMPDIR": str(self.root),
               "XDG_STATE_HOME": str(self.root / "xdg-state"), "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
               "BOX_CLEANUP_LOG": str(self.log), "BOX_CLEANUP_DF": df or f"echo {self.root} 500000000000 1000000000000",
               "BOX_CLEANUP_STEPS": "\n".join(steps if steps is not None else self.steps()),
               **gcloud_env(self.gcloud), **extra}
        if now is not None:
            env["BOX_CLEANUP_NOW"] = str(now)
        return subprocess.run(["bash", str(SCRIPT), *flags, *args], env=env, capture_output=True, text=True,
                              timeout=120, check=False)

    def freed_nothing_for_three_days(self, **extra: str) -> subprocess.CompletedProcess[str]:
        """Three daily runs that free nothing, the last of which speaks; EXTRA is each run's settings."""
        results = [self.run_cleanup(steps=self.steps(reclaimed=0), alert=True, now=START + days * 86400 + 60,
                                    **extra) for days in range(3)]
        for r in results:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return results[-1]

    def failed_for_three_runs(self, **extra: str) -> subprocess.CompletedProcess[str]:
        """Three daily runs in which tmp-empty-prune fails, the last of which speaks; EXTRA is each run's
        settings."""
        results = [self.run_cleanup(steps=self.steps(body={"tmp-empty-prune": "exit 3;"}), alert=True,
                                    now=START + days * 86400 + 60, **extra) for days in range(3)]
        for r in results:
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        return results[-1]

    def called(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").split() if self.calls.exists() else []

    def logged(self) -> list[dict[str, object]]:
        return [cast(dict[str, object], json.loads(line))
                for line in self.log.read_text(encoding="utf-8").splitlines()]

    def state(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.state_file.read_text(encoding="utf-8")))

    def test_each_run_runs_every_step_in_order(self) -> None:
        results = [self.run_cleanup(now=START + 9 * 60 + day * 86400) for day in range(2)]
        for r in results:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), STEPS * 2)
        self.assertIn("box-cleanup: daily pass: tmp-empty-prune 1 B, tmp-stale-reap 1 B, session-tmp-reap 1 B",
                      results[-1].stdout)
        runs = self.logged()
        self.assertEqual(len(runs), 2)
        for run in runs:
            self.assertEqual([s["step"] for s in cast(list[dict[str, object]], run["steps"])], STEPS)
            self.assertEqual(run["freed"], 3)
            self.assertNotIn("pass", run)
            for fs in cast(list[dict[str, object]], run["filesystems"]):
                self.assertEqual(sorted(fs), ["free", "mount", "total"], fs)

    def test_one_failing_step_ends_the_run_non_zero_after_the_others_finish(self) -> None:
        r = self.run_cleanup(steps=self.steps(body={"tmp-empty-prune": "exit 3;"}))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.called(), STEPS)
        [run] = self.logged()
        steps = {cast(str, s["step"]): s for s in cast(list[dict[str, object]], run["steps"])}
        self.assertEqual(steps["tmp-empty-prune"]["exit"], 3)
        self.assertEqual((steps["tmp-stale-reap"]["exit"], steps["tmp-stale-reap"]["reclaimed"]), (0, 1))
        self.assertEqual(run["failed"], 1)
        self.assertEqual(cast(dict[str, int], self.state()["step_fails"])["tmp-empty-prune"], 1)
        self.assertEqual(cast(dict[str, int], self.state()["step_last_exit"])["tmp-empty-prune"], 3)

    def test_no_process_a_step_started_outlives_its_limit(self) -> None:
        # A cleaner's own `timeout` puts its command in a process group of its own, which a kill of the
        # step's group misses. One step leaves such a command behind and ends at once; the other has one
        # under it when its 3-second limit kills it. Neither command may outlive the run.
        left, hung = (f"sleep {900000 + os.getpid() % 10000 * 2 + i}" for i in (0, 1))
        self.addCleanup(subprocess.run, ["pkill", "-f", f"^({left}|{hung})$"], check=False)
        body = {"tmp-empty-prune": f"(timeout 120 {left} &);", "tmp-stale-reap": f"timeout 120 {hung} & wait;"}
        started = time.monotonic()
        r = self.run_cleanup(steps=self.steps(body=body), BOX_CLEANUP_STEP_TIMEOUT="3s")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"box-cleanup: tmp-stale-reap: removed an unreported amount in \d+s, TIMED OUT after 3s")
        [run] = self.logged()
        steps = {cast(str, s["step"]): s for s in cast(list[dict[str, object]], run["steps"])}
        self.assertEqual(steps["tmp-stale-reap"]["exit"], 124)
        self.assertLess(time.monotonic() - started, 40, r.stdout)
        for command in (left, hung):
            found = subprocess.run(["pgrep", "-f", f"^{command}$"], capture_output=True, text=True, check=False)
            self.assertEqual(found.stdout, "", command)

    def test_a_step_session_keeps_its_leader_until_the_run_has_ended_it(self) -> None:
        # The step ends at once while a child it started runs on. When the run signals the child, the
        # session's leader must still exist, so its id, which names the session, cannot have gone to
        # another; once the run has released it, nothing of the session is left.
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
        body = {"tmp-stale-reap": f"{child} & while [[ ! -s {record}.sid ]]; do sleep 0.1; done;"}
        r = self.run_cleanup("--only", "tmp-stale-reap", steps=self.steps(body=body))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((record.parent / "child.leader").read_text(encoding="utf-8"), "alive\n")
        sid = (record.parent / "child.sid").read_text(encoding="utf-8").strip()
        left = subprocess.run(["pgrep", "-s", sid], capture_output=True, text=True, check=False)
        self.assertEqual(left.stdout, "", sid)

    def test_a_step_named_twice_runs_once(self) -> None:
        r = self.run_cleanup("--only", "tmp-stale-reap", "--only", "tmp-stale-reap")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.called(), ["tmp-stale-reap"])
        [run] = self.logged()
        self.assertEqual([s["step"] for s in cast(list[dict[str, object]], run["steps"])], ["tmp-stale-reap"])
        self.assertEqual((run["freed"], run["failed"]), (1, 0))
        r = self.run_cleanup("--only", "")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_only_names_a_step_the_script_has(self) -> None:
        r = self.run_cleanup("--only", "gocache-cap")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--only named a step this script does not have", r.stderr)
        self.assertEqual(self.called(), [])

    def test_there_is_no_other_pass(self) -> None:
        r = self.run_cleanup("--pass", "caps")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("box-cleanup: unknown argument '--pass'", r.stderr)
        self.assertEqual(self.called(), [])

    def test_a_full_disk_alone_posts_nothing(self) -> None:
        r = self.run_cleanup(df=f"echo {self.root} 1 1000000000000", alert=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(gcloud_calls(self.gcloud), [])
        self.assertNotIn("COULD NOT POST", r.stdout + r.stderr)

    def test_freeing_nothing_counts_each_calendar_day_once_whatever_the_timer_jitter(self) -> None:
        # The timer's runs land at 00:09, 00:01, 00:09, 00:01, 00:09 UTC on five days, a manual run
        # follows the third at 15:00, and a run the next day frees something.
        day = 86400
        runs = [START + 9 * 60, START + day + 60, START + 2 * day + 9 * 60, START + 2 * day + 15 * HOUR,
                START + 3 * day + 60, START + 4 * day + 9 * 60]
        counted: list[object] = []
        for now in runs:
            r = self.run_cleanup(steps=self.steps(reclaimed=0), now=now)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            counted.append(self.state()["zero_days"])
        self.assertEqual(counted, [1, 2, 3, 3, 4, 5])
        r = self.run_cleanup(steps=self.steps(reclaimed=1), now=START + 5 * day + 60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state()["zero_days"], 0)
        [*_, last] = self.logged()
        self.assertEqual(last["at"], "2026-12-21T00:01:00Z")

    def test_three_days_of_freeing_nothing_are_posted_once_under_their_key(self) -> None:
        r = self.freed_nothing_for_three_days()
        [post] = published(self.gcloud)
        notification = post["notification"]
        self.assertEqual((notification["program"], notification["key"]),
                         ("box-cleanup", f"box-cleanup/{HOST}/freed-nothing"))
        self.assertTrue(notification["summary"].startswith(f"THE DAILY CLEANUP HAS FREED NOTHING FOR 3 RUNS on {HOST}: "),
                        notification)
        self.assertIn(f"box-cleanup: told #fleet-alerts: {notification['summary']}", r.stdout)
        self.assertNotIn("COULD NOT POST", r.stdout + r.stderr)
        self.assertEqual(self.state()["alerted_at_days"], 3)
        self.assertNotIn("notices_not_taken", self.state())

    def test_a_cleaner_that_stopped_working_is_posted_once_under_its_steps_key(self) -> None:
        r = self.failed_for_three_runs()
        [post] = published(self.gcloud)
        notification = post["notification"]
        self.assertEqual((notification["program"], notification["key"]),
                         ("box-cleanup", f"box-cleanup/{HOST}/step-tmp-empty-prune"))
        self.assertTrue(notification["summary"].startswith(
            f"A CLEANER HAS STOPPED WORKING on {HOST}: tmp-empty-prune (3 runs, last exit 3)."), notification)
        self.assertIn(f"box-cleanup: told #fleet-alerts: {notification['summary']}", r.stdout)
        self.assertEqual(cast(dict[str, int], self.state()["step_alerted"])["tmp-empty-prune"], 3)

    def test_a_notice_that_could_not_be_posted_is_said_and_said_again_the_next_day(self) -> None:
        # gcloud refuses the publish: that is said with fleet-alert's last line, and it does not count
        # as said, so the next day that frees nothing says it again.
        r = self.freed_nothing_for_three_days(STUB_GCLOUD_PUBLISH_EXIT="1")
        self.assertIn("box-cleanup: COULD NOT POST to #fleet-alerts: fleet-alert exited 1: fleet-alert: NOT POSTED: "
                      "gcloud pubsub topics publish exited 1: ERROR: (gcloud.pubsub.topics.publish) PERMISSION_DENIED: "
                      f"the stand-in refused the publish (refusal 1 on this machine, counted in {self.gcloud}/refusals.log)"
                      ": THE DAILY CLEANUP HAS FREED NOTHING FOR 3 RUNS", r.stderr)
        self.assertNotIn("told #fleet-alerts", r.stdout)
        self.assertEqual(len(published(self.gcloud)), 1)  # the one publish gcloud refused
        self.assertEqual(len(refusals(self.gcloud)), 1)
        self.assertEqual(self.state()["alerted_at_days"], 0)
        r = self.run_cleanup(steps=self.steps(reclaimed=0), alert=True, now=START + 3 * 86400 + 60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("box-cleanup: told #fleet-alerts: THE DAILY CLEANUP HAS FREED NOTHING FOR 4 RUNS", r.stdout)
        self.assertEqual([p["notification"]["key"] for p in published(self.gcloud)],
                         [f"box-cleanup/{HOST}/freed-nothing"] * 2)
        self.assertEqual(self.state()["alerted_at_days"], 4)

    def test_a_cleaner_notice_that_could_not_be_posted_is_not_counted_as_said(self) -> None:
        r = self.failed_for_three_runs(STUB_GCLOUD_PUBLISH_EXIT="1")
        self.assertRegex(r.stderr, r"box-cleanup: COULD NOT POST to #fleet-alerts: fleet-alert exited 1: fleet-alert: "
                                   + r"NOT POSTED: [^\n]*PERMISSION_DENIED[^\n]*: A CLEANER HAS STOPPED WORKING")
        self.assertNotIn("told #fleet-alerts", r.stdout)
        self.assertEqual(cast(dict[str, int], self.state()["step_alerted"])["tmp-empty-prune"], 0)
        self.assertEqual(len(refusals(self.gcloud)), 1)
        r = self.run_cleanup(steps=self.steps(body={"tmp-empty-prune": "exit 3;"}), alert=True,
                             now=START + 3 * 86400 + 60)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"box-cleanup: told #fleet-alerts: A CLEANER HAS STOPPED WORKING on {HOST}: tmp-empty-prune "
                      "(4 runs, last exit 3)", r.stdout)
        self.assertEqual(cast(dict[str, int], self.state()["step_alerted"])["tmp-empty-prune"], 4)

    def test_no_notice_reaches_envoy_whatever_it_answers(self) -> None:
        # The control for the routes of before: an Envoy listener, which the Envoy CLI beside the
        # script reached through ENVOY_URL, and an `envoy` on PATH that records its calls. Each is first
        # shown to see a call made to it. Then, whatever the listener answers, a run that speaks posts
        # once through fleet-alert, and neither of them gets anything.
        record = self.root / "envoy.calls"
        stubs = self.root / "envoy-bin"
        stubs.mkdir()
        envoy = stubs / "envoy"
        _ = envoy.write_text(f'#!/bin/sh\necho "$*" >>"{record}"\n', encoding="utf-8")
        envoy.chmod(0o755)
        _ = subprocess.run(["envoy", "probe"], env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"},
                           check=True, timeout=60)
        self.assertEqual(record.read_text(encoding="utf-8"), "probe\n")
        record.unlink()
        for code in (200, 202, 404, 500):
            with self.subTest(code=code):
                listener = Listener({"/v1/messages/publish": code, "/v1/messages/send": code})
                self.addCleanup(listener.close)
                credential = self.root / f"credential-{code}"
                credential.mkdir()
                route = envoy_cli_env(credential, listener.url)
                probe = subprocess.run([str(ENVOY_CLI), "notify", "--message-file", "-", "notifications.role.probe"],
                                       input="probe", env={**os.environ, **route}, capture_output=True, text=True,
                                       timeout=60, check=False)
                self.assertEqual([path for path, _ in listener.posts], ["/v1/messages/publish"], probe.stderr)
                listener.posts.clear()
                self.gcloud = self.root / f"gcloud-{code}"
                r = self.freed_nothing_for_three_days(XDG_STATE_HOME=str(self.root / f"state-{code}"),
                                                      PATH=f"{stubs}:{gcloud_env(self.gcloud)['PATH']}", **route)
                self.assertEqual(listener.posts, [], r.stdout + r.stderr)
                self.assertFalse(record.exists(), record.read_text(encoding="utf-8") if record.exists() else "")
                self.assertEqual([p["notification"]["key"] for p in published(self.gcloud)],
                                 [f"box-cleanup/{HOST}/freed-nothing"], r.stdout + r.stderr)

    def test_a_dry_run_lists_the_steps_and_runs_nothing(self) -> None:
        r = self.run_cleanup("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(re.findall(r"^  ([a-z-]+) ", r.stdout, re.M), STEPS)
        self.assertEqual(self.called(), [])


@final
class DailyUnit(unittest.TestCase):
    """The script, its unit, the installer and the expected timers agree on the one timer."""

    def test_the_real_steps_are_these(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'^\s*"([a-z0-9-]+)\|/', text, re.M), STEPS)

    def test_one_unit_and_one_daily_timer(self) -> None:
        install = (DEVBOX / "install.sh").read_text(encoding="utf-8")
        expected = (DEVBOX / "expected-timers.txt").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^(box-cleanup[a-z-]*)\.timer\b", expected), ["box-cleanup"])
        service = (DEVBOX / "box-cleanup.service").read_text(encoding="utf-8")
        timer = (DEVBOX / "box-cleanup.timer").read_text(encoding="utf-8")
        self.assertRegex(service, r"(?m)^ExecStart=%h/\.dotfiles/devbox/box-cleanup$")
        self.assertRegex(service, r"(?m)^SyslogIdentifier=box-cleanup$")
        self.assertRegex(timer, r"(?m)^OnCalendar=daily$")
        self.assertRegex(install, r"(?m)^arm_user_timer devbox box-cleanup$")
        # unit-health-watch's limit for one run is the unit's own.
        timeout = re.search(r"(?m)^TimeoutStartSec=(\d+)h$", service)
        listed = re.search(r"(?m)^box-cleanup\.timer\s+max_run=(\d+)h\b", expected)
        assert timeout is not None and listed is not None
        self.assertEqual(timeout.group(1), listed.group(1))
        self.assertEqual(sorted(p.name for p in DEVBOX.glob("box-cleanup*.timer")), ["box-cleanup.timer"])
        self.assertEqual(sorted(p.name for p in DEVBOX.glob("box-cleanup*.service")), ["box-cleanup.service"])


if __name__ == "__main__":
    _ = unittest.main()
