#!/usr/bin/env python3
"""Regression tests for unit-health-watch: run counts from systemd's journal records, the four
conditions, one message per run, and alert routing.

The incident: from 2026-11-01 16:00Z to 2026-11-02 13:49Z systemd killed 26-98% of each hour's
runs of envoy-role-holder-watch on sami-rocqperf at its 25 s TimeoutStartSec, none completed from
2026-11-02 10:00Z to 13:00Z, and nothing said so. Its healthy hour, 2026-11-01 13:00Z, was 119
runs started and 119 completed.

The noise (dispatch://INFRA-672, 2026-11-03): RUN NEVER ENDS opened 8 times in 48 h for units
whose runs are long by nature and cleared by itself 10-15 min later; units with their own
OnFailure= handler were told twice; a condition was said again after 2 h with nothing new; a
message ran to 3,625 characters.

UNIT_HEALTH_WATCH_SCRIPT=<copy> runs these against another copy of the script. The copy needs
scripts/fleet-alert beside it: the script posts through the fleet-alert in its own directory, so
that a copy under test never reaches the live checkout's. Every post goes through that real
fleet-alert to a stand-in gcloud (gcloud_stub.py). An Envoy listener stand-in (envoy_cli_stub's
Listener) is where any Envoy client of the run would send, and the watch must send it nothing.
"""

import argparse
import calendar
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import subprocess
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from envoy_cli_stub import Listener, envoy_cli_env
from gcloud_stub import gcloud_env, published

SCRIPT = Path(
    os.environ.get("UNIT_HEALTH_WATCH_SCRIPT")
    or Path(__file__).resolve().parents[1] / "unit-health-watch"
)
LOADER = importlib.machinery.SourceFileLoader("unit_health_watch", str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
WATCH = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(WATCH)

UNIT = "envoy-role-holder-watch.service"
TIMER = "envoy-role-holder-watch.timer"
TEN_Z = float(
    calendar.timegm(time.strptime("2026-11-02 10:00:00", "%Y-%m-%d %H:%M:%S"))
)
ELEVEN_Z = TEN_Z + 3600
DESCRIPTION = "Alert when an Envoy role's holder process is gone, or an agent tmux pane sits at a shell"
# What socket.gethostname() reads on sami-devbox, where this watch runs.
DEVBOX_FQDN = "sami-devbox.us-west4-a.c.theorem-agent-infra.internal"
# What a run's message is posted under: its program, the machine's short name and the run's UTC
# stamp, since this watch says each fact once by itself.
RUN_KEY = "unit-health-watch/sami-devbox/20261102T110000Z"


class Told:
    """What one run said: each post the stand-in gcloud published for #fleet-alerts, as (key,
    summary), each request the Envoy listener stand-in got, as (path, body), and the text of each
    report file the run wrote, which is where a run that only clears says it."""

    def __init__(self, notifications: list[dict], envoy: list[tuple[str, dict]], reports: list[str]) -> None:
        self.notifications = notifications
        self.posts = [(notification["key"], notification["summary"]) for notification in notifications]
        self.texts = [summary for _, summary in self.posts]
        self.envoy = envoy
        self.reports = reports

    @property
    def said(self) -> list:
        """Everything the run said anywhere: empty when it said nothing."""
        return [*self.posts, *self.envoy]


def options(state: Path, **overrides) -> argparse.Namespace:
    with (
        unittest.mock.patch.object(sys, "argv", [str(SCRIPT)]),
        unittest.mock.patch.object(WATCH, "run_once", side_effect=lambda parsed: parsed),
    ):
        parsed = WATCH.main()
    vars(parsed).update(state=state, **overrides)
    return parsed


def record(
    at: float,
    message_id: str,
    message: str,
    invocation: str,
    unit: str = UNIT,
    **fields,
) -> dict:
    """One journal record the way `journalctl -o json` hands it over."""
    entry = {
        "__REALTIME_TIMESTAMP": str(int(at * 1e6)),
        "MESSAGE": message,
        "USER_UNIT": unit,
        "USER_INVOCATION_ID": invocation,
    }
    if message_id:
        entry["MESSAGE_ID"] = message_id
    entry.update(fields)
    return entry


def run_records(
    start: float, outcome: str, invocation: str, unit: str = UNIT, seconds: float = 25.0
) -> list[dict]:
    """The records systemd writes for one run of a oneshot unit, copied from the real journal."""
    name = unit
    out = [
        record(
            start,
            WATCH.UNIT_STARTING,
            f"Starting {name} - {DESCRIPTION}...",
            invocation,
            unit,
            JOB_TYPE="start",
        )
    ]
    end = start + seconds
    if outcome == "done":
        out.append(
            record(
                end,
                WATCH.UNIT_STARTED,
                f"Finished {name} - {DESCRIPTION}.",
                invocation,
                unit,
                JOB_TYPE="start",
                JOB_RESULT="done",
            )
        )
    elif outcome == "timeout":
        out += [
            record(
                end,
                "",
                f"{name}: start operation timed out. Terminating.",
                invocation,
                unit,
            ),
            record(
                end,
                WATCH.UNIT_PROCESS_EXIT,
                f"{name}: Main process exited, code=killed, status=15/TERM",
                invocation,
                unit,
            ),
            record(
                end,
                WATCH.UNIT_RESULT,
                f"{name}: Failed with result 'timeout'.",
                invocation,
                unit,
                UNIT_RESULT="timeout",
            ),
            record(
                end,
                WATCH.UNIT_FAILED,
                f"Failed to start {name} - {DESCRIPTION}.",
                invocation,
                unit,
                JOB_TYPE="start",
                JOB_RESULT="failed",
            ),
        ]
    elif outcome == "exit-code":
        out += [
            record(
                end,
                WATCH.UNIT_PROCESS_EXIT,
                f"{name}: Main process exited, code=exited, status=1/FAILURE",
                invocation,
                unit,
            ),
            record(
                end,
                WATCH.UNIT_RESULT,
                f"{name}: Failed with result 'exit-code'.",
                invocation,
                unit,
                UNIT_RESULT="exit-code",
            ),
            record(
                end,
                WATCH.UNIT_FAILED,
                f"Failed to start {name} - {DESCRIPTION}.",
                invocation,
                unit,
                JOB_TYPE="start",
                JOB_RESULT="failed",
            ),
        ]
    if outcome != "running":
        out.append(
            record(
                end,
                WATCH.UNIT_RESOURCES,
                f"{name}: Consumed 1.811s CPU time.",
                invocation,
                unit,
            )
        )
    return out


def incident_hour() -> list[dict]:
    """The 10:00Z hour of 2026-11-02 as the journal holds it: 118 runs started about 30 s apart, 0
    completed, 116 killed at the 25 s limit and 2 that failed on their exit code."""
    out = []
    for index in range(118):
        outcome = "exit-code" if index in (40, 90) else "timeout"
        out += run_records(TEN_Z + 21 + index * 30.3, outcome, f"inv{index:04d}")
    return out


def healthy_hour(runs: int = 119) -> list[dict]:
    """The same unit's 13:00Z hour of 2026-11-01: 119 runs started, 119 completed."""
    out = []
    for index in range(runs):
        out += run_records(
            TEN_Z + 10 + index * 30.0, "done", f"ok{index:04d}", seconds=2.0
        )
    return out


def timer_unit(**overrides) -> dict:
    """envoy-role-holder-watch's timer and service as `discover()` reads them."""
    unit = {
        "timer": TIMER,
        "service": UNIT,
        "load_state": "loaded",
        "active_state": "active",
        "unit_file_state": "enabled",
        "period": 30.0,
        "trigger": "OnUnitActiveSec=30s",
        "inactive_trigger": False,
        "last_trigger": ELEVEN_Z - 10,
        "next_elapse": None,
        "timer_since": TEN_Z - 86400,
        "slack": 1.0,
        "service_type": "oneshot",
        "service_state": "inactive",
        "service_substate": "dead",
        "timeout_start": 25.0,
        "documentation": ["/home/sami/.dotfiles/scripts/envoy-role-holder-watch.md"],
        "invocation": "",
        "run_started": None,
        "service_inactive_since": ELEVEN_Z - 5,
    }
    unit.update(overrides)
    return unit


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.expected = Path(self.tmp.name) / "expected-timers.txt"
        self.expected.write_text("", encoding="utf-8")
        self.input_dirs = {
            name: Path(self.tmp.name) / name
            for name in ("registry", "transcripts")
        }
        for directory in self.input_dirs.values():
            directory.mkdir()
        # The stand-in gcloud the real scripts/fleet-alert publishes to, and its record.
        self.gcloud = Path(self.tmp.name) / "gcloud"
        # Where any Envoy client of the run would send (ENVOY_URL, with a stand-in credential and no
        # envoy.json of this machine's): the watch must send it nothing, whatever it would answer.
        self.listener = Listener()
        envoy = Path(self.tmp.name) / "envoy"
        envoy.mkdir()
        self.patches = [
            unittest.mock.patch.object(WATCH, "last_own_line", lambda *a: (None, "")),
            unittest.mock.patch.dict(os.environ, {"BOX_HEALTH_OWNER": "", **gcloud_env(self.gcloud),
                                                  **envoy_cli_env(envoy, self.listener.url)}),
            # The machine this watch runs on, by the name Python reads there: its own host
            # decides nothing about these messages.
            unittest.mock.patch.object(WATCH.socket, "gethostname", lambda: DEVBOX_FQDN),
        ]
        for patch in self.patches:
            patch.start()
        self.journal_reads: list[tuple[float, float]] = []

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self.listener.close()
        self.tmp.cleanup()

    def answer(self, code: int) -> None:
        """Make the Envoy listener stand-in answer CODE to a publish and to a send."""
        self.listener.codes.update({"/v1/messages/publish": code, "/v1/messages/send": code})

    def reports_now(self) -> dict[Path, str]:
        """Each report file beside the state file, with its text."""
        return {path: path.read_text() for path in (self.state.parent / "reports").glob("*.txt")}

    def told_since(self, posts: int, requests: int, reports: dict[Path, str] | None = None) -> Told:
        """What was said after the stand-in gcloud had POSTS publishes and the listener REQUESTS,
        with each report file written or rewritten since REPORTS (reports_now())."""
        written = [text for path, text in sorted(self.reports_now().items())
                   if reports is not None and reports.get(path) != text]
        return Told([post["notification"] for post in published(self.gcloud)[posts:]],
                    self.listener.posts[requests:], written)

    def run_watch(
        self, units: list[dict], records: list[dict], now: float, **overrides
    ) -> Told:
        overrides.setdefault("expected", self.expected)
        for name, directory in self.input_dirs.items():
            overrides.setdefault(name, directory)
        overrides.setdefault("reboot_window", Path(self.tmp.name) / "reboot-window")

        def read(services, since, until, require_records=False):
            self.journal_reads.append((since, until))
            return [
                r
                for r in records
                if since <= int(r["__REALTIME_TIMESTAMP"]) / 1e6 <= until + 1
            ]

        before = len(published(self.gcloud)), len(self.listener.posts), self.reports_now()
        with (
            unittest.mock.patch.object(WATCH, "discover", lambda: units),
            unittest.mock.patch.object(WATCH, "journal_records", read),
            unittest.mock.patch.object(WATCH.time, "time", lambda: now),
        ):
            WATCH.run_once(options(self.state, **overrides))
        return self.told_since(*before)

    def report_of(self, text: str) -> str:
        """The report file a message names in its `Full report: <path>` ending."""
        self.assertIn("Full report: ", text)
        path = Path(text.rsplit("Full report: ", 1)[1].strip())
        self.assertEqual(path.parent, self.state.parent / "reports")
        return path.read_text()


class UserManagerReadFailures(Harness):
    """A failed user-manager read is not evidence that timers disappeared."""

    present_timer = "present.timer"
    present_service = "present.service"
    other_timer = "other.timer"
    other_service = "other.service"
    missing_timer = "missing.timer"
    system_timer = "agent-clean.timer"
    system_service = "agent-clean.service"
    other_system_timer = "other-system.timer"
    other_system_service = "other-system.service"

    def setUp(self) -> None:
        super().setUp()
        self.patches.pop(0).stop()  # Exercise the service-output journal boundary too.

    def commands(self, failure: str = "", system_enabled: bool | None = None,
                 user_missing: bool = True):
        real_run = subprocess.run

        def block(name: str) -> str:
            if name == self.other_timer:
                return block(self.present_timer).replace(self.present_timer, self.other_timer).replace(
                    self.present_service, self.other_service
                )
            if name == self.other_service:
                return block(self.present_service).replace(self.present_service, self.other_service)
            if name == self.other_system_service:
                return block(self.system_service).replace(self.system_service, self.other_system_service)
            if name == self.present_timer:
                trigger = TEN_Z - 120 if failure in {"journal-empty-unfired", "journal-whitespace-unfired", "journal-outside-unfired"} else ELEVEN_Z - 10
                schedule = (
                    "TimersCalendar={ OnCalendar=*-*-* *:*:00 ; next_elapse=1s }\n"
                    if failure.startswith("coalesced-")
                    else "TimersMonotonic={ OnUnitActiveUSec=30s ; next_elapse=1s }\n"
                )
                return (
                    f"Id={name}\nUnit={self.present_service}\nLoadState=loaded\n"
                    f"ActiveState=active\nUnitFileState=enabled\n"
                    f"{schedule}"
                    "NextElapseUSecRealtime=\nRandomizedDelayUSec=0\nAccuracyUSec=1s\n"
                    f"LastTriggerUSec=@{trigger}\nActiveEnterTimestamp=@{TEN_Z - 86400}\n"
                )
            if name in {self.present_service, self.system_service}:
                coalesced = name == self.present_service and failure.startswith("coalesced-")
                running = name == self.present_service and failure == "journal-history-error"
                active = "active" if coalesced else "activating" if running else "inactive"
                if coalesced:
                    age = {"coalesced-recent-run": 1800, "coalesced-window-boundary": 3600}.get(failure, 7200)
                    started = f"@{ELEVEN_Z - age}"
                elif running:
                    started = f"@{ELEVEN_Z - 1200}"
                elif failure in {"journal-partial-started", "system-journal-partial-started"}:
                    started = f"@{ELEVEN_Z - 120}"
                else:
                    started = ""
                inactive = TEN_Z - 120 if failure in {
                    "journal-empty-unfired", "journal-whitespace-unfired", "journal-outside-unfired",
                    "system-journal-empty-unfired", "system-journal-whitespace-unfired", "system-journal-outside-unfired",
                } else ELEVEN_Z - 5
                timeout = "infinity" if running else "25s"
                return (
                    f"Id={name}\nType={'simple' if coalesced else 'oneshot'}\nLoadState=loaded\n"
                    f"ActiveState={active}\nSubState={'' if failure == 'coalesced-no-substate' else 'exited' if failure == 'coalesced-exited' else 'running' if coalesced else 'dead'}\n"
                    f"Result=success\nTimeoutStartUSec={timeout}\nTimeoutStopUSec=1min\nOnFailure=\n"
                    f"Documentation=\nInvocationID={'running' if running or coalesced else ''}\n"
                    f"ExecMainStartTimestamp={started}\nInactiveExitTimestamp={started}\n"
                    f"InactiveEnterTimestamp=@{inactive}\nConditionResult=yes\n"
                    "ConditionTimestamp=\nConditions=[unprintable]\n"
                )
            if name == self.missing_timer:
                if user_missing:
                    return f"Id={name}\nLoadState=not-found\nUnitFileState=\nUnit=\n"
                return (
                    f"Id={name}\nUnit={self.present_service}\nLoadState=loaded\n"
                    "ActiveState=active\nUnitFileState=enabled\n"
                    "TimersMonotonic={ OnUnitActiveUSec=30s ; next_elapse=1s }\n"
                    f"LastTriggerUSec=@{ELEVEN_Z - 10}\nActiveEnterTimestamp=@{TEN_Z - 86400}\n"
                )
            if name == self.system_timer:
                enabled = "enabled" if system_enabled else "disabled"
                trigger = TEN_Z - 120 if failure in {"system-journal-empty-unfired", "system-journal-whitespace-unfired", "system-journal-outside-unfired"} else ELEVEN_Z - 10
                return (
                    f"Id={name}\nUnit={self.system_service}\nLoadState=loaded\n"
                    f"ActiveState=active\nUnitFileState={enabled}\n"
                    f"TimersMonotonic={{ OnUnitActiveUSec=30s ; next_elapse=1s }}\n"
                    "NextElapseUSecRealtime=\nRandomizedDelayUSec=0\nAccuracyUSec=1s\n"
                    f"LastTriggerUSec=@{trigger}\nActiveEnterTimestamp=@{TEN_Z - 86400}\n"
                )
            if name == self.other_system_timer:
                if failure == "system-journal-partial-started":
                    return block(self.system_timer).replace(self.system_timer, self.other_system_timer).replace(
                        self.system_service, self.other_system_service
                    )
                return f"Id={name}\nUnit=\nLoadState=not-found\nUnitFileState=\n"
            raise AssertionError(f"unexpected unit: {name}")

        def run(argv, **kwargs):
            if argv[:2] == ["systemd-analyze", "calendar"] and failure.startswith("coalesced-"):
                output = (
                    "Next elapse: Mon 2026-11-02 11:01:00 UTC\n"
                    "Iteration #2: Mon 2026-11-02 11:02:00 UTC\n"
                    "Iteration #3: Mon 2026-11-02 11:03:00 UTC\n"
                )
                return subprocess.CompletedProcess(argv, 0, output, "")
            if argv[:2] == ["systemctl", "--user"]:
                if "list-timers" in argv:
                    if failure == "list-timeout":
                        raise subprocess.TimeoutExpired(argv, 60)
                    if failure == "empty-both":
                        return subprocess.CompletedProcess(argv, 0, "", "")
                    if failure == "list-error-with-output":
                        return subprocess.CompletedProcess(
                            argv, 1, f"- - - - {self.present_timer} {self.present_service}\n",
                            "manager unavailable",
                        )
                    text = f"- - - - {self.present_timer} {self.present_service}\n"
                    if failure == "journal-partial-started":
                        text += f"- - - - {self.other_timer} {self.other_service}\n"
                    return subprocess.CompletedProcess(argv, 0, text, "")
                if "list-unit-files" in argv:
                    if failure == "unit-files-error":
                        return subprocess.CompletedProcess(argv, 1, "", "manager unavailable")
                    if failure == "unit-files-empty":
                        return subprocess.CompletedProcess(argv, 0, "", "")
                    text = f"{self.present_timer} enabled\n"
                    if failure == "journal-partial-started":
                        text += f"{self.other_timer} enabled\n"
                    return subprocess.CompletedProcess(argv, 0, text, "")
                if "show" in argv:
                    names = argv[argv.index("--") + 1:]
                    if failure == "show-no-load" and self.missing_timer in names:
                        return subprocess.CompletedProcess(argv, 0, f"Id={self.missing_timer}\n", "")
                    if self.present_timer in names and failure in {
                        "timer-no-times", "timer-empty-times", "service-no-inactive",
                    }:
                        text = block(self.present_timer)
                        if failure == "timer-no-times":
                            text = text.replace(f"LastTriggerUSec=@{ELEVEN_Z - 10}\n", "")
                            text = text.replace(f"ActiveEnterTimestamp=@{TEN_Z - 86400}\n", "")
                        elif failure == "timer-empty-times":
                            text = text.replace(f"LastTriggerUSec=@{ELEVEN_Z - 10}", "LastTriggerUSec=")
                            text = text.replace(f"ActiveEnterTimestamp=@{TEN_Z - 86400}", "ActiveEnterTimestamp=")
                        else:
                            text = text.replace("OnUnitActiveUSec=30s", "OnUnitInactiveUSec=30s")
                            text = text.replace(f"LastTriggerUSec=@{ELEVEN_Z - 10}", f"LastTriggerUSec=@{TEN_Z}")
                        return subprocess.CompletedProcess(argv, 0, text, "")
                    if self.present_service in names and failure in {"service-no-inactive", "service-no-onfailure"}:
                        text = block(self.present_service)
                        omitted = f"InactiveEnterTimestamp=@{ELEVEN_Z - 5}\n" if failure == "service-no-inactive" else "OnFailure=\n"
                        return subprocess.CompletedProcess(argv, 0, text.replace(omitted, ""), "")
                    if failure == "show-no-schedule" and self.present_timer in names:
                        text = block(self.present_timer).replace(
                            "TimersMonotonic={ OnUnitActiveUSec=30s ; next_elapse=1s }\n", ""
                        )
                        return subprocess.CompletedProcess(argv, 0, text, "")
                    if failure == "service-no-state" and self.present_service in names:
                        return subprocess.CompletedProcess(
                            argv, 0, f"Id={self.present_service}\nLoadState=loaded\nType=oneshot\n", ""
                        )
                    if failure == "service-running-no-start" and self.present_service in names:
                        text = block(self.present_service).replace("ActiveState=inactive", "ActiveState=activating")
                        return subprocess.CompletedProcess(argv, 0, text, "")
                    if failure == "service-show-error" and self.present_service in names:
                        return subprocess.CompletedProcess(argv, 1, "", "manager unavailable")
                    if failure == "show-timeout" and self.missing_timer in names:
                        raise subprocess.TimeoutExpired(argv, 60)
                    if failure == "partial-show" and len(names) > 1 and self.missing_timer in names:
                        return subprocess.CompletedProcess(argv, 0, block(self.missing_timer), "")
                    if failure in {"empty-both", "show-empty"}:
                        return subprocess.CompletedProcess(argv, 0, "", "")
                    if failure == "show-error" and self.missing_timer in names:
                        return subprocess.CompletedProcess(argv, 1, block(self.missing_timer), "manager unavailable")
                    return subprocess.CompletedProcess(argv, 0, "\n".join(block(name) for name in names), "")
                raise AssertionError(f"unexpected user systemctl call: {argv}")
            if argv[:2] == ["journalctl", "--user"]:
                if "--output-fields=MESSAGE" in argv:
                    self.user_own_calls.append(argv)
                    own = json.dumps({"__REALTIME_TIMESTAMP": str(int((ELEVEN_Z - 1) * 1_000_000)),
                                      "MESSAGE": "fixture output"})
                    if failure == "own-timeout":
                        raise subprocess.TimeoutExpired(argv, 30)
                    if failure == "own-error-with-output":
                        return subprocess.CompletedProcess(argv, 1, own, "journal unavailable")
                    if failure == "own-malformed":
                        return subprocess.CompletedProcess(argv, 0, "{broken\n", "")
                    if failure == "own-decode":
                        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
                    if failure == "own-infinite-time":
                        return subprocess.CompletedProcess(argv, 0, '{"__REALTIME_TIMESTAMP":1e400,"MESSAGE":"x"}', "")
                    if failure == "own-fractional-time":
                        return subprocess.CompletedProcess(argv, 0, '{"__REALTIME_TIMESTAMP":1.5,"MESSAGE":"x"}', "")
                    if failure == "own-surrogate":
                        return subprocess.CompletedProcess(argv, 0, json.dumps({
                            "__REALTIME_TIMESTAMP": str(int((ELEVEN_Z - 1) * 1_000_000)),
                            "MESSAGE": "\ud800",
                        }), "")
                    if failure == "own-unicode-separators":
                        output = {"__REALTIME_TIMESTAMP": str(int((ELEVEN_Z - 1) * 1_000_000)),
                                  "MESSAGE": "first\u2028second\u2029third"}
                        return subprocess.CompletedProcess(argv, 0, json.dumps(output, ensure_ascii=False) + "\n", "")
                    return subprocess.CompletedProcess(argv, 0, "", "")
                start = record(ELEVEN_Z - 1200, WATCH.UNIT_STARTING, f"Starting {self.present_service}.",
                               "running", self.present_service, JOB_TYPE="start")
                done = record(ELEVEN_Z - 5, WATCH.UNIT_STARTED, f"Finished {self.present_service}.",
                              "ok", self.present_service, JOB_TYPE="start", JOB_RESULT="done")
                valid = json.dumps(start if failure == "journal-history-error" else done)
                self.user_journal_calls.append(argv)
                if failure.startswith("coalesced-"):
                    return subprocess.CompletedProcess(argv, 0, "", "")
                if failure == "journal-unicode-separators":
                    done["MESSAGE"] = f"Finished {self.present_service}.\u2028detail\u2029end"
                    return subprocess.CompletedProcess(argv, 0, json.dumps(done, ensure_ascii=False) + "\n", "")
                if failure == "journal-binary-message":
                    done["MESSAGE"] = list(f"Finished {self.present_service}.".encode() + b"\xff")
                    return subprocess.CompletedProcess(argv, 0, json.dumps(done) + "\n", "")
                if failure == "journal-partial-started":
                    done["USER_UNIT"] = self.other_service
                    done["MESSAGE"] = f"Finished {self.other_service}."
                    return subprocess.CompletedProcess(argv, 0, json.dumps(done), "")
                if failure.startswith("own-"):
                    events = (
                        run_records(ELEVEN_Z - 120, "timeout", "first", self.present_service, seconds=10)
                        + run_records(ELEVEN_Z - 60, "timeout", "second", self.present_service, seconds=10)
                    )
                    return subprocess.CompletedProcess(argv, 0, "\n".join(map(json.dumps, events)), "")
                if failure == "journal-decode":
                    raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
                if failure == "journal-bad-invocation":
                    done["USER_INVOCATION_ID"] = ["bad"]
                    return subprocess.CompletedProcess(argv, 0, json.dumps(done), "")
                if failure == "journal-infinite-time":
                    done["__REALTIME_TIMESTAMP"] = "infinite"
                    return subprocess.CompletedProcess(argv, 0, json.dumps(done).replace('"infinite"', "1e400"), "")
                if failure == "journal-fractional-time":
                    done["__REALTIME_TIMESTAMP"] = 1.5
                    return subprocess.CompletedProcess(argv, 0, json.dumps(done), "")
                if failure == "journal-surrogate":
                    done["MESSAGE"] = "\ud800"
                    return subprocess.CompletedProcess(argv, 0, json.dumps(done), "")
                if failure == "journal-result-surrogate":
                    done["UNIT_RESULT"] = "\ud800"
                    return subprocess.CompletedProcess(argv, 0, json.dumps(done), "")
                if failure in {"journal-outside-window", "journal-outside-unfired"}:
                    done["__REALTIME_TIMESTAMP"] = str(int((TEN_Z - 86400) * 1_000_000))
                    return subprocess.CompletedProcess(argv, 0, json.dumps(done), "")
                if failure in {"history-other-only", "history-other-unfinished"}:
                    events = run_records(ELEVEN_Z - 300, "done", "done", self.present_service, seconds=60)
                    if failure == "history-other-unfinished":
                        events.append(record(ELEVEN_Z - 100, WATCH.UNIT_STARTING, "Starting other.service.",
                                             "running", "other.service", JOB_TYPE="start"))
                    return subprocess.CompletedProcess(argv, 0, "\n".join(map(json.dumps, events)), "")
                if failure == "journal-timeout":
                    raise subprocess.TimeoutExpired(argv, 90)
                if failure == "journal-error":
                    return subprocess.CompletedProcess(argv, 1, "", "journal unavailable")
                if failure == "journal-error-with-output":
                    return subprocess.CompletedProcess(argv, 1, valid, "journal unavailable")
                if failure == "journal-history-error":
                    since = next(float(arg.split("@", 1)[1]) for arg in argv if arg.startswith("--since=@"))
                    if since < ELEVEN_Z - 86400:
                        return subprocess.CompletedProcess(argv, 1, "", "journal unavailable")
                if failure == "journal-completion-error":
                    since = next(float(arg.split("@", 1)[1]) for arg in argv if arg.startswith("--since=@"))
                    if since > ELEVEN_Z - 600:
                        return subprocess.CompletedProcess(argv, 1, "", "journal unavailable")
                if failure in {"journal-empty-fired", "journal-empty-unfired", "history-empty-unfired"}:
                    return subprocess.CompletedProcess(argv, 0, "", "")
                if failure == "journal-whitespace-unfired":
                    return subprocess.CompletedProcess(argv, 0, " \n", "")
                if failure == "journal-malformed":
                    return subprocess.CompletedProcess(argv, 0, "not json\n", "")
                if failure == "journal-mixed-malformed":
                    return subprocess.CompletedProcess(argv, 0, valid + "\n{broken\n", "")
                if failure == "journal-blank-line":
                    return subprocess.CompletedProcess(argv, 0, valid + "\n\n", "")
                if failure == "journal-empty-object":
                    return subprocess.CompletedProcess(argv, 0, "{}\n", "")
                if failure == "journal-nonobject":
                    return subprocess.CompletedProcess(argv, 0, "null\n", "")
                if failure == "journal-foreign":
                    other = record(ELEVEN_Z - 5, WATCH.UNIT_STARTED, "Finished other.service.",
                                   "other", "other.service", JOB_RESULT="done")
                    return subprocess.CompletedProcess(argv, 0, json.dumps(other), "")
                return subprocess.CompletedProcess(argv, 0, valid, "")
            if argv[:3] == ["sudo", "-n", "systemctl"]:
                if system_enabled is None:
                    return subprocess.CompletedProcess(argv, 1, "", "sudo unavailable")
                names = argv[argv.index("--") + 1:]
                if failure == "system-service-error" and self.system_service in names:
                    return subprocess.CompletedProcess(argv, 1, "", "system manager unavailable")
                return subprocess.CompletedProcess(argv, 0, "\n".join(block(name) for name in names), "")
            if argv[:3] == ["sudo", "-n", "journalctl"]:
                if failure == "system-journal-error":
                    return subprocess.CompletedProcess(argv, 1, "", "system journal unavailable")
                if failure == "system-journal-decode":
                    raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
                event = {
                    "__REALTIME_TIMESTAMP": str(int((ELEVEN_Z - 5) * 1_000_000)),
                    "UNIT": self.system_service,
                    "INVOCATION_ID": "system-ok",
                    "MESSAGE_ID": WATCH.UNIT_STARTED,
                    "JOB_RESULT": "done",
                    "MESSAGE": f"Finished {self.system_service}.",
                }
                if failure == "system-journal-unicode-separators":
                    event["MESSAGE"] = f"Finished {self.system_service}.\u2028detail\u2029end"
                    return subprocess.CompletedProcess(argv, 0, json.dumps(event, ensure_ascii=False) + "\n", "")
                if failure == "system-journal-bad-invocation":
                    event["INVOCATION_ID"] = ["bad"]
                    return subprocess.CompletedProcess(argv, 0, json.dumps(event), "")
                if failure == "system-journal-infinite-time":
                    event["__REALTIME_TIMESTAMP"] = "infinite"
                    return subprocess.CompletedProcess(argv, 0, json.dumps(event).replace('"infinite"', "1e400"), "")
                if failure == "system-journal-fractional-time":
                    event["__REALTIME_TIMESTAMP"] = 1.5
                    return subprocess.CompletedProcess(argv, 0, json.dumps(event), "")
                if failure == "system-journal-surrogate":
                    event["MESSAGE"] = "\ud800"
                    return subprocess.CompletedProcess(argv, 0, json.dumps(event), "")
                if failure == "system-journal-result-surrogate":
                    event["UNIT_RESULT"] = "\ud800"
                    return subprocess.CompletedProcess(argv, 0, json.dumps(event), "")
                if failure in {"system-journal-outside-window", "system-journal-outside-unfired"}:
                    event["__REALTIME_TIMESTAMP"] = str(int((TEN_Z - 86400) * 1_000_000))
                    return subprocess.CompletedProcess(argv, 0, json.dumps(event), "")
                if failure == "system-journal-partial-started":
                    event["UNIT"] = self.other_system_service
                    event["MESSAGE"] = f"Finished {self.other_system_service}."
                    return subprocess.CompletedProcess(argv, 0, json.dumps(event), "")
                valid = json.dumps(event)
                if failure in {"system-journal-empty-fired", "system-journal-empty-unfired"}:
                    return subprocess.CompletedProcess(argv, 0, "", "")
                if failure == "system-journal-whitespace-unfired":
                    return subprocess.CompletedProcess(argv, 0, " \n", "")
                if failure == "system-journal-malformed":
                    return subprocess.CompletedProcess(argv, 0, "not json\n", "")
                if failure == "system-journal-mixed-malformed":
                    return subprocess.CompletedProcess(argv, 0, valid + "\n{broken\n", "")
                if failure == "system-journal-blank-line":
                    return subprocess.CompletedProcess(argv, 0, valid + "\n\n", "")
                if failure == "system-journal-empty-object":
                    return subprocess.CompletedProcess(argv, 0, "{}\n", "")
                if failure == "system-journal-nonobject":
                    return subprocess.CompletedProcess(argv, 0, "[]\n", "")
                if failure == "system-journal-foreign":
                    event["UNIT"] = "other.service"
                    return subprocess.CompletedProcess(argv, 0, json.dumps(event), "")
                return subprocess.CompletedProcess(argv, 0, valid, "")
            return real_run(argv, **kwargs)
        self.user_own_calls = []

        return unittest.mock.patch.object(WATCH.subprocess, "run", side_effect=run)

    def drive(self, failure: str = "", system_enabled: bool | None = None,
              user_missing: bool = True, report: bool = False, json_report: bool = False) -> tuple[Told, str]:
        output = io.StringIO()
        before = len(published(self.gcloud)), len(self.listener.posts), self.reports_now()
        self.user_journal_calls = []
        opts = options(
            self.state, expected=self.expected, report=report, json=json_report,
            registry=self.input_dirs["registry"], transcripts=self.input_dirs["transcripts"],
            reboot_window=Path(self.tmp.name) / "reboot-window",
        )
        with (
            self.commands(failure, system_enabled, user_missing),
            unittest.mock.patch.object(WATCH.time, "time", lambda: ELEVEN_Z),
            contextlib.redirect_stdout(output),
        ):
            WATCH.run_once(opts)
        return self.told_since(*before), output.getvalue()

    def seed_user_incidents(self) -> dict:
        incidents = {
            f"{self.present_service}|killed": {"opened_at": TEN_Z, "why": "earlier failure"},
            f"{self.missing_timer}|timer-no-completion": {"opened_at": TEN_Z, "why": "earlier silence"},
        }
        self.state.write_text(json.dumps({"incidents": incidents}), encoding="utf-8")
        return incidents

    def test_list_timers_timeout_does_not_open_missing(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        told, output = self.drive("list-timeout")
        self.assertFalse(any("EXPECTED TIMER MISSING" in text for text in told.texts))
        self.assertFalse(any("NO RUN COMPLETED" in text for text in told.texts))
        self.assertIn("UNKNOWN", output)

    def test_list_timers_nonzero_with_output_is_unknown(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        told, output = self.drive("list-error-with-output")
        self.assertIn("UNKNOWN", output)
        self.assertFalse(any("EXPECTED TIMER MISSING" in text for text in told.texts))

    def test_discovered_service_show_failure_freezes_user_incidents(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        original = self.seed_user_incidents()
        told, output = self.drive("service-show-error")
        self.assertEqual(json.loads(self.state.read_text())["incidents"], original)
        self.assertIn("UNKNOWN", output)
        self.assertFalse(any("cleared" in text or "closed" in text or "EXPECTED TIMER MISSING" in text
                             for text in told.texts))

    def test_user_show_nonzero_is_unknown_not_missing(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        _, output = self.drive("show-error", report=True)
        self.assertIn("UNKNOWN", output)
        self.assertNotIn("not-found", output)
        self.assertNotIn("EXPECTED TIMER MISSING", output)

    def test_failed_user_read_keeps_json_report_parseable(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        _, output = self.drive("list-timeout", report=True, json_report=True)
        report = json.loads(output)
        self.assertIn("unknown", report["expected"]["timers"][self.missing_timer])

    def test_run_command_failure_is_logged_only_to_stderr(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(WATCH.subprocess, "run", side_effect=subprocess.TimeoutExpired(["probe"], 1)),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(WATCH.run_command(["probe"], timeout=1), "")
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("failed", stderr.getvalue())

    def test_user_journal_failures_freeze_user_scope_but_not_system(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n{self.system_timer} scope=system\n")
        original = {
            f"{self.present_service}|killed": {"opened_at": TEN_Z, "why": "earlier failure"},
            f"{self.present_timer}|timer-no-completion": {"opened_at": TEN_Z, "why": "earlier silence"},
        }
        data = {
            "incidents": original,
            "run_times": {self.present_service: {"at": TEN_Z, "p99": 60, "runs": 1}},
            "expected_first_seen": {f"user|{self.present_timer}": TEN_Z},
            "last_summary": {self.present_service: {"started": 3, "completed": 2}},
        }
        for failure in (
            "journal-timeout", "journal-error", "journal-error-with-output", "journal-empty-fired",
            "journal-malformed", "journal-mixed-malformed", "journal-blank-line", "journal-empty-object",
            "journal-nonobject", "journal-foreign", "journal-completion-error",
            "journal-decode", "journal-bad-invocation", "journal-infinite-time", "journal-fractional-time",
            "journal-outside-window", "journal-surrogate", "journal-result-surrogate",
        ):
            with self.subTest(failure=failure):
                self.state.write_text(json.dumps(data), encoding="utf-8")
                told, output = self.drive(failure, system_enabled=False)
                after = json.loads(self.state.read_text())
                self.assertTrue(self.user_journal_calls)
                self.assertEqual({key: after["incidents"][key] for key in original}, original)
                self.assertEqual(after["run_times"], data["run_times"])
                self.assertEqual(after["last_summary"], data["last_summary"])
                self.assertEqual(after["expected_first_seen"], data["expected_first_seen"])
                self.assertIn("UNKNOWN", output)
                self.assertFalse(any(f"{self.present_service} RUNS KILLED AT THE TIME LIMIT cleared" in text
                                     or f"{self.present_timer} NO RUN COMPLETED" in text for text in told.texts))
                self.assertTrue(any(f"{self.system_timer} EXPECTED TIMER NOT ENABLED" in text for text in told.texts))

    def test_failed_user_journal_does_not_prevent_system_clear(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n{self.system_timer} scope=system\n")
        user = f"{self.present_service}|killed"
        system = f"{self.system_timer}|timer-disabled"
        original = {"opened_at": TEN_Z, "why": "earlier"}
        self.state.write_text(json.dumps({"incidents": {
            user: original, system: {"opened_at": TEN_Z, "why": "earlier", "scope": "system"},
        }}), encoding="utf-8")
        told, _ = self.drive("journal-timeout", system_enabled=True)
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertEqual(incidents[user], original)
        self.assertNotIn(system, incidents)
        self.assertTrue(any("EXPECTED TIMER NOT ENABLED cleared" in text for text in told.texts + told.reports))

    def test_failed_user_journal_keeps_json_report_parseable(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        _, output = self.drive("journal-timeout", report=True, json_report=True)
        report = json.loads(output)
        self.assertIn("unknown", report["expected"]["timers"][self.present_timer])

    def test_user_journal_accepts_unicode_line_separators_in_message(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        key = f"{self.present_service}|killed"
        self.state.write_text(json.dumps({"incidents": {key: {"opened_at": TEN_Z, "why": "earlier"}}}))
        told, output = self.drive("journal-unicode-separators")
        self.assertNotIn(key, json.loads(self.state.read_text())["incidents"])
        self.assertNotIn("UNKNOWN", output)
        self.assertTrue(any("RUNS KILLED AT THE TIME LIMIT cleared" in text for text in told.texts + told.reports))

    def test_user_journal_accepts_binary_message_byte_arrays(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        key = f"{self.present_service}|killed"
        self.state.write_text(json.dumps({"incidents": {key: {"opened_at": TEN_Z, "why": "earlier"}}}))
        told, output = self.drive("journal-binary-message")
        self.assertNotIn(key, json.loads(self.state.read_text())["incidents"])
        self.assertNotIn("UNKNOWN", output)
        self.assertTrue(any("RUNS KILLED AT THE TIME LIMIT cleared" in text for text in told.texts + told.reports))

    def test_partial_user_journal_missing_a_started_service_freezes_user_scope(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n{self.other_timer}\n{self.system_timer} scope=system\n")
        original = {
            f"{self.present_service}|killed": {"opened_at": TEN_Z, "why": "earlier"},
            f"{self.other_service}|killed": {"opened_at": TEN_Z, "why": "earlier"},
        }
        self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
        told, output = self.drive("journal-partial-started", system_enabled=False)
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertEqual({key: incidents[key] for key in original}, original)
        self.assertIn("UNKNOWN", output)
        self.assertTrue(any(f"{self.system_timer} EXPECTED TIMER NOT ENABLED" in text for text in told.texts))

    def test_coalesced_timer_does_not_require_an_extra_service_record(self) -> None:
        units = [
            timer_unit(service=self.present_service, last_trigger=ELEVEN_Z - 10, service_state="inactive"),
            timer_unit(service=self.other_service, last_trigger=ELEVEN_Z - 10,
                       service_state="active", run_started=ELEVEN_Z - 7200),
        ]
        since = ELEVEN_Z - 3600
        self.user_journal_calls = []
        with self.commands():
            records = WATCH.journal_records(
                [self.present_service, self.other_service], since, ELEVEN_Z,
                WATCH.journal_expected(units, since, ELEVEN_Z),
            )
        self.assertIsNotNone(records)
        self.assertEqual([item["USER_UNIT"] for item in records], [self.present_service])

    def test_coalesced_calendar_timer_still_detects_long_running_service(self) -> None:
        told, output = self.drive("coalesced-long-run")
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertTrue(self.user_journal_calls)
        self.assertTrue(any(
            f"--since=@{int(ELEVEN_Z - 3600)}" in argv for argv in self.user_journal_calls
        ))
        self.assertNotIn("UNKNOWN", output)
        self.assertIn(f"{self.present_service}|stuck", incidents)
        self.assertTrue(any("RUN NEVER ENDS" in text for text in told.texts))

    def test_expected_coalesced_calendar_timer_is_not_unknown(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        told, output = self.drive("coalesced-long-run")
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertNotIn("UNKNOWN", output)
        self.assertIn(f"{self.present_service}|stuck", incidents)
        self.assertTrue(any("RUN NEVER ENDS" in text for text in told.texts))

    def test_started_in_window_still_requires_a_journal_record(self) -> None:
        for failure in ("coalesced-recent-run", "coalesced-window-boundary"):
            with self.subTest(failure=failure):
                told, output = self.drive(failure)
                incidents = json.loads(self.state.read_text())["incidents"]
                self.assertTrue(self.user_journal_calls)
                self.assertIn("UNKNOWN", output)
                self.assertNotIn(f"{self.present_service}|stuck", incidents)
                self.assertFalse(any("RUN NEVER ENDS" in text for text in told.texts))

    def test_coalesced_active_exited_service_is_not_a_running_hang(self) -> None:
        told, output = self.drive("coalesced-exited")
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertNotIn("UNKNOWN", output)
        self.assertNotIn(f"{self.present_service}|stuck", incidents)
        self.assertFalse(any("RUN NEVER ENDS" in text for text in told.texts))

    def test_coalesced_service_without_substate_is_unknown(self) -> None:
        told, output = self.drive("coalesced-no-substate")
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertIn("UNKNOWN", output)
        self.assertNotIn(f"{self.present_service}|stuck", incidents)
        self.assertFalse(any("RUN NEVER ENDS" in text for text in told.texts))

    def test_failed_journal_is_visible_without_expected_user_timer(self) -> None:
        self.expected.write_text(f"{self.system_timer} scope=system\n")
        _, output = self.drive("journal-timeout", system_enabled=True, report=True, json_report=True)
        report = json.loads(output)
        self.assertEqual(report["user_scope"]["status"], "UNKNOWN")
        self.assertTrue(any(row["service"] == self.present_service and row.get("unknown")
                            for row in report["units"]))
        _, text = self.drive("journal-timeout", system_enabled=True, report=True)
        self.assertIn("UNKNOWN", text)

    def test_service_output_journal_failure_freezes_user_scope_only(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n{self.system_timer} scope=system\n")
        original = {
            f"{self.present_service}|dead-timer": {"opened_at": TEN_Z, "why": "earlier"},
            f"{self.present_timer}|timer-stale": {"opened_at": TEN_Z, "why": "earlier"},
        }
        data = {
            "incidents": original,
            "run_times": {self.present_service: {"at": TEN_Z, "p99": 60, "runs": 1}},
            "expected_first_seen": {f"user|{self.present_timer}": TEN_Z, "user|retired.timer": TEN_Z},
            "last_summary": {self.present_service: {"started": 3, "completed": 2}},
        }
        for failure in ("own-timeout", "own-error-with-output", "own-malformed", "own-decode",
                        "own-infinite-time", "own-fractional-time", "own-surrogate"):
            with self.subTest(failure=failure):
                self.state.write_text(json.dumps(data), encoding="utf-8")
                told, output = self.drive(failure, system_enabled=False)
                after = json.loads(self.state.read_text())
                self.assertTrue(self.user_own_calls)
                self.assertEqual({key: after["incidents"][key] for key in original}, original)
                self.assertEqual(after["run_times"], data["run_times"])
                self.assertEqual(after["expected_first_seen"], data["expected_first_seen"])
                self.assertEqual(after["last_summary"], data["last_summary"])
                self.assertIn("UNKNOWN", output)
                self.assertFalse(any(self.present_service in text or self.present_timer in text for text in told.texts))
                self.assertTrue(any(f"{self.system_timer} EXPECTED TIMER NOT ENABLED" in text for text in told.texts))

    def test_failed_service_output_journal_does_not_prevent_system_clear(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n{self.system_timer} scope=system\n")
        user = f"{self.present_service}|dead-timer"
        system = f"{self.system_timer}|timer-disabled"
        original = {"opened_at": TEN_Z, "why": "earlier"}
        self.state.write_text(json.dumps({"incidents": {
            user: original, system: {"opened_at": TEN_Z, "why": "earlier", "scope": "system"},
        }}), encoding="utf-8")
        told, _ = self.drive("own-timeout", system_enabled=True)
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertTrue(self.user_own_calls)
        self.assertEqual(incidents[user], original)
        self.assertNotIn(system, incidents)
        self.assertTrue(any("EXPECTED TIMER NOT ENABLED cleared" in text for text in told.texts + told.reports))

    def test_empty_but_successful_service_output_read_allows_user_incident(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        told, _ = self.drive("own-success")
        self.assertTrue(self.user_own_calls)
        self.assertTrue(any(f"{self.present_service} RUNS KILLED AT THE TIME LIMIT" in text for text in told.texts))

    def test_service_output_accepts_unicode_line_separators(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        told, output = self.drive("own-unicode-separators")
        self.assertTrue(self.user_own_calls)
        self.assertNotIn("UNKNOWN", output)
        self.assertTrue(any(f"{self.present_service} RUNS KILLED AT THE TIME LIMIT" in text for text in told.texts))

    def test_failed_runtime_history_read_preserves_cache_and_incidents(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        original = {f"{self.present_service}|killed": {"opened_at": TEN_Z, "why": "earlier"}}
        cache = {self.present_service: {"at": TEN_Z - 86400, "p99": 3600, "longest": 3600, "runs": 1}}
        self.state.write_text(json.dumps({"incidents": original, "run_times": cache}), encoding="utf-8")
        told, output = self.drive("journal-history-error")
        after = json.loads(self.state.read_text())
        self.assertTrue(any(
            float(arg.split("@", 1)[1]) < ELEVEN_Z - 86400
            for argv in self.user_journal_calls for arg in argv if arg.startswith("--since=@")
        ))
        self.assertEqual(after["run_times"], cache)
        self.assertEqual(after["incidents"], original)
        self.assertIn("UNKNOWN", output)
        self.assertFalse(any("RUN NEVER ENDS" in text or "cleared" in text for text in told.texts))

    def test_empty_valid_history_read_keeps_existing_cache(self) -> None:
        cache = {self.present_service: {"at": TEN_Z - 86400, "p99": 3600, "longest": 3600, "runs": 1}}
        before = json.loads(json.dumps(cache))
        unit = timer_unit(
            service=self.present_service, last_trigger=ELEVEN_Z - 3 * 86400,
            run_started=ELEVEN_Z - 3 * 86400,
        )
        self.user_journal_calls = []
        with self.commands("history-empty-unfired"):
            history = WATCH.run_time_history([unit], ELEVEN_Z, cache)
        self.assertTrue(self.user_journal_calls)
        self.assertEqual(cache, before)
        self.assertEqual(history, before)

    def test_history_without_completed_samples_preserves_that_services_cache(self) -> None:
        other = "other.service"
        original = {
            self.present_service: {"at": TEN_Z - 86400, "p99": 3600, "longest": 3600, "runs": 1},
            other: {"at": TEN_Z - 86400, "p99": 7200, "longest": 7200, "runs": 1},
        }
        units = [
            timer_unit(service=name, last_trigger=ELEVEN_Z - 3 * 86400, run_started=ELEVEN_Z - 3 * 86400)
            for name in (self.present_service, other)
        ]
        for failure in ("history-other-only", "history-other-unfinished"):
            with self.subTest(failure=failure):
                cache = json.loads(json.dumps(original))
                self.user_journal_calls = []
                with self.commands(failure):
                    history = WATCH.run_time_history(units, ELEVEN_Z, cache)
                self.assertTrue(self.user_journal_calls)
                self.assertNotEqual(cache[self.present_service], original[self.present_service])
                self.assertEqual(cache[other], original[other])
                self.assertEqual(history[other], original[other])

    def test_empty_user_journal_without_expected_events_is_not_unknown(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        _, output = self.drive("journal-empty-unfired", report=True)
        row = next(line for line in output.splitlines() if line.startswith(self.present_timer))
        self.assertNotIn("UNKNOWN", row)

    def test_out_of_window_journal_is_unknown_even_without_expected_events(self) -> None:
        for failure, timer, system_enabled in (
            ("journal-outside-unfired", self.present_timer, None),
            ("system-journal-outside-unfired", self.system_timer, True),
        ):
            with self.subTest(failure=failure):
                suffix = " scope=system" if system_enabled else ""
                self.expected.write_text(f"{timer}{suffix}\n")
                _, output = self.drive(failure, system_enabled=system_enabled, report=True)
                row = next(line for line in output.splitlines() if line.startswith(timer))
                self.assertIn("UNKNOWN", row)

    def test_whitespace_journal_without_expected_events_is_unknown(self) -> None:
        for failure, timer, system_enabled in (
            ("journal-whitespace-unfired", self.present_timer, None),
            ("system-journal-whitespace-unfired", self.system_timer, True),
        ):
            with self.subTest(failure=failure):
                suffix = " scope=system" if system_enabled else ""
                self.expected.write_text(f"{timer}{suffix}\n")
                _, output = self.drive(failure, system_enabled=system_enabled, report=True)
                row = next(line for line in output.splitlines() if line.startswith(timer))
                self.assertIn("UNKNOWN", row)

    def test_bad_system_journal_freezes_system_but_not_user_scope(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n{self.system_timer} scope=system\n")
        original = {f"{self.system_timer}|timer-disabled": {"opened_at": TEN_Z, "why": "earlier", "scope": "system"}}
        for failure in (
            "system-journal-empty-fired", "system-journal-malformed", "system-journal-mixed-malformed",
            "system-journal-blank-line", "system-journal-empty-object",
            "system-journal-nonobject", "system-journal-foreign",
            "system-journal-decode", "system-journal-bad-invocation", "system-journal-infinite-time",
            "system-journal-fractional-time", "system-journal-outside-window", "system-journal-surrogate",
            "system-journal-result-surrogate",
        ):
            with self.subTest(failure=failure):
                self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
                told, output = self.drive(failure, system_enabled=True)
                incidents = json.loads(self.state.read_text())["incidents"]
                self.assertEqual({key: incidents[key] for key in original}, original)
                self.assertNotIn(f"{self.system_timer}|timer-no-completion", incidents)
                self.assertIn("UNKNOWN", output)
                self.assertTrue(any(f"{self.missing_timer} EXPECTED TIMER MISSING" in text for text in told.texts))

    def test_empty_system_journal_without_expected_events_is_not_unknown(self) -> None:
        self.expected.write_text(f"{self.system_timer} scope=system\n")
        _, output = self.drive("system-journal-empty-unfired", system_enabled=True, report=True)
        row = next(line for line in output.splitlines() if line.startswith(self.system_timer))
        self.assertNotIn("UNKNOWN", row)

    def test_system_journal_accepts_unicode_line_separators_in_message(self) -> None:
        self.expected.write_text(f"{self.system_timer} scope=system\n")
        key = f"{self.system_timer}|timer-disabled"
        self.state.write_text(json.dumps({"incidents": {key: {"opened_at": TEN_Z, "why": "earlier", "scope": "system"}}}))
        told, output = self.drive("system-journal-unicode-separators", system_enabled=True)
        self.assertNotIn(key, json.loads(self.state.read_text())["incidents"])
        self.assertNotIn("UNKNOWN", output)
        self.assertTrue(any(f"{self.system_timer} EXPECTED TIMER NOT ENABLED cleared" in text
                            for text in told.texts + told.reports))

    def test_failed_system_journal_does_not_prevent_user_clear(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n{self.system_timer} scope=system\n")
        user = f"{self.missing_timer}|timer-missing"
        system = f"{self.system_timer}|timer-disabled"
        original = {"opened_at": TEN_Z, "why": "earlier", "scope": "system"}
        self.state.write_text(json.dumps({"incidents": {
            user: {"opened_at": TEN_Z, "why": "earlier", "scope": "user"}, system: original,
        }}), encoding="utf-8")
        told, _ = self.drive("system-journal-malformed", system_enabled=True, user_missing=False)
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertNotIn(user, incidents)
        self.assertEqual(incidents[system], original)
        self.assertTrue(any("EXPECTED TIMER MISSING cleared" in text for text in told.texts + told.reports))

    def test_partial_system_journal_missing_a_started_service_freezes_system_scope(self) -> None:
        self.expected.write_text(
            f"{self.missing_timer}\n{self.system_timer} scope=system\n{self.other_system_timer} scope=system\n"
        )
        original = {
            f"{self.system_timer}|timer-disabled": {"opened_at": TEN_Z, "why": "earlier", "scope": "system"},
            f"{self.other_system_timer}|timer-disabled": {"opened_at": TEN_Z, "why": "earlier", "scope": "system"},
        }
        self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
        told, output = self.drive("system-journal-partial-started", system_enabled=True)
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertEqual({key: incidents[key] for key in original}, original)
        self.assertIn("UNKNOWN", output)
        self.assertTrue(any(f"{self.missing_timer} EXPECTED TIMER MISSING" in text for text in told.texts))

    def test_show_timeout_freezes_already_discovered_user_incidents(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        original = self.seed_user_incidents()
        told, output = self.drive("show-timeout")
        self.assertEqual(json.loads(self.state.read_text())["incidents"], original)
        self.assertIn("user manager read failed", output)
        self.assertFalse(any("cleared" in text or "closed" in text or "EXPECTED TIMER MISSING" in text
                             for text in told.texts))

    def test_supplemental_show_failure_marks_discovered_user_timer_unknown(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n{self.missing_timer}\n")
        _, output = self.drive("show-error", report=True)
        row = next(line for line in output.splitlines() if line.startswith(self.present_service))
        self.assertIn("UNKNOWN", row)
        self.assertNotIn("EXPECTED TIMER MISSING", output)

    def test_partial_show_output_is_unknown_not_missing(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\nanother.timer\n")
        _, output = self.drive("partial-show", report=True)
        rows = [line for line in output.splitlines() if line.startswith((self.missing_timer, "another.timer"))]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("UNKNOWN" in line for line in rows))
        self.assertNotIn("EXPECTED TIMER MISSING", output)

    def test_show_without_loadstate_is_unknown_not_missing(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        told, output = self.drive("show-no-load")
        self.assertIn("UNKNOWN", output)
        self.assertFalse(any("EXPECTED TIMER MISSING" in text for text in told.texts))

    def test_discovery_missing_schedule_or_service_state_does_not_clear(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        original = self.seed_user_incidents()
        for failure in ("show-no-schedule", "service-no-state"):
            with self.subTest(failure=failure):
                self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
                told, output = self.drive(failure)
                self.assertEqual(json.loads(self.state.read_text())["incidents"], original)
                self.assertIn("UNKNOWN", output)
                self.assertFalse(any("cleared" in text or "closed" in text for text in told.texts))

    def test_missing_timer_timestamps_do_not_clear_dead_timer_incident(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        original = {f"{self.present_service}|dead-timer": {"opened_at": TEN_Z, "why": "earlier"}}
        self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
        told, output = self.drive("timer-no-times")
        self.assertEqual(json.loads(self.state.read_text())["incidents"], original)
        self.assertIn("UNKNOWN", output)
        self.assertFalse(any("cleared" in text or "closed" in text for text in told.texts))

    def test_missing_inactive_timestamp_does_not_open_stopped_timer(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        told, output = self.drive("service-no-inactive")
        self.assertIn("UNKNOWN", output)
        self.assertFalse(any("TIMER STOPPED FIRING" in text or "EXPECTED TIMER HAS NOT RUN" in text
                             for text in told.texts))

    def test_missing_onfailure_does_not_clear_service_incident(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        original = {f"{self.present_service}|no-completion": {"opened_at": TEN_Z, "why": "earlier"}}
        self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
        told, output = self.drive("service-no-onfailure")
        self.assertEqual(json.loads(self.state.read_text())["incidents"], original)
        self.assertIn("UNKNOWN", output)
        self.assertFalse(any("cleared" in text or "closed" in text for text in told.texts))

    def test_present_empty_timer_timestamps_are_not_a_failed_read(self) -> None:
        self.expected.write_text(f"{self.present_timer}\n")
        _, output = self.drive("timer-empty-times", report=True)
        row = next(line for line in output.splitlines() if line.startswith(self.present_timer))
        self.assertNotIn("UNKNOWN", row)

    def test_running_service_without_start_time_preserves_stuck_incident(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        original = {f"{self.present_service}|stuck": {"opened_at": TEN_Z, "why": "earlier"}}
        self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
        told, output = self.drive("service-running-no-start")
        self.assertEqual(json.loads(self.state.read_text())["incidents"], original)
        self.assertIn("UNKNOWN", output)
        self.assertFalse(any("cleared" in text or "closed" in text or "EXPECTED TIMER MISSING" in text
                             for text in told.texts))

    def test_alert_report_marks_discovered_users_unknown_when_supplemental_show_fails(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n{self.system_timer} scope=system\n")
        told, _ = self.drive("show-error", system_enabled=False)
        self.assertEqual(len(told.texts), 1)
        report = self.report_of(told.texts[0])
        row = next(line for line in report.splitlines() if line.startswith(self.present_service))
        self.assertIn("UNKNOWN", row)

    def test_failed_user_read_does_not_clear_open_incidents(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        original = self.seed_user_incidents()
        told, _ = self.drive("list-timeout")
        self.assertEqual(json.loads(self.state.read_text())["incidents"], original)
        self.assertFalse(any("cleared" in text or "closed" in text for text in told.texts))

    def test_failed_user_read_preserves_cached_observations(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        original = self.seed_user_incidents()
        data = json.loads(self.state.read_text())
        data["expected_first_seen"] = {f"user|{self.missing_timer}": TEN_Z, "user|removed.timer": TEN_Z}
        data["run_times"] = {self.present_service: {"at": TEN_Z, "p99": 30}}
        data["last_summary"] = {self.present_service: {"started": 3, "completed": 2}}
        self.state.write_text(json.dumps(data), encoding="utf-8")
        self.drive("show-error")
        after = json.loads(self.state.read_text())
        self.assertEqual(after["incidents"], original)
        self.assertEqual(after["expected_first_seen"], data["expected_first_seen"])
        self.assertEqual(after["run_times"], data["run_times"])
        self.assertEqual(after["last_summary"], data["last_summary"])

    def test_empty_user_list_and_show_do_not_open_or_clear_incidents(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        original = self.seed_user_incidents()
        told, output = self.drive("empty-both")
        self.assertEqual(json.loads(self.state.read_text())["incidents"], original)
        self.assertIn("UNKNOWN", output)
        self.assertFalse(any("EXPECTED TIMER MISSING" in text or "NO RUN COMPLETED" in text
                             or "cleared" in text or "closed" in text for text in told.texts))

    def test_empty_user_show_is_unknown(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        _, output = self.drive("show-empty", report=True)
        self.assertIn("UNKNOWN", output)
        self.assertNotIn("EXPECTED TIMER MISSING", output)

    def test_list_unit_files_failure_is_unknown(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        _, output = self.drive("unit-files-error", report=True)
        self.assertIn("UNKNOWN", output)
        self.assertNotIn("EXPECTED TIMER MISSING", output)

    def test_empty_list_unit_files_is_unknown(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        _, output = self.drive("unit-files-empty", report=True)
        self.assertIn("UNKNOWN", output)
        self.assertNotIn("EXPECTED TIMER MISSING", output)

    def test_successful_read_of_missing_unit_opens_missing(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        told, _ = self.drive()
        self.assertTrue(any(f"{self.missing_timer} EXPECTED TIMER MISSING" in text for text in told.texts))

    def test_user_failure_keeps_user_incidents_but_system_incident_opens_and_clears(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n{self.system_timer} scope=system\n")
        original = self.seed_user_incidents()
        opened, _ = self.drive("list-timeout", system_enabled=False)
        state = json.loads(self.state.read_text())["incidents"]
        self.assertTrue(any(f"{self.system_timer} EXPECTED TIMER NOT ENABLED" in text for text in opened.texts))
        self.assertEqual({key: state[key] for key in original}, original)
        self.assertNotIn(f"{self.missing_timer}|timer-missing", state)
        self.assertFalse(any(f"{self.missing_timer} EXPECTED TIMER MISSING" in text for text in opened.texts))
        self.assertIn(f"{self.system_timer}|timer-disabled", state)
        cleared, _ = self.drive("list-timeout", system_enabled=True)
        state = json.loads(self.state.read_text())["incidents"]
        self.assertTrue(any(f"{self.system_timer} EXPECTED TIMER NOT ENABLED cleared" in text
                            for text in cleared.texts + cleared.reports))
        self.assertEqual({key: state[key] for key in original}, original)
        self.assertNotIn(f"{self.system_timer}|timer-disabled", state)

    def test_system_failure_keeps_system_incident_but_user_incident_opens_and_clears(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n{self.system_timer} scope=system\n")
        original = {f"{self.system_timer}|timer-disabled": {"opened_at": TEN_Z, "why": "earlier"}}
        self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
        opened, _ = self.drive(system_enabled=None, user_missing=True)
        state = json.loads(self.state.read_text())["incidents"]
        self.assertTrue(any(f"{self.missing_timer} EXPECTED TIMER MISSING" in text for text in opened.texts))
        self.assertEqual({key: state[key] for key in original}, original)
        cleared, _ = self.drive(system_enabled=None, user_missing=False)
        state = json.loads(self.state.read_text())["incidents"]
        self.assertTrue(any(f"{self.missing_timer} EXPECTED TIMER MISSING cleared" in text
                            for text in cleared.texts + cleared.reports))
        self.assertEqual({key: state[key] for key in original}, original)

    def test_system_subread_failure_freezes_system_but_not_user_scope(self) -> None:
        self.expected.write_text(
            f"{self.missing_timer}\n{self.system_timer} scope=system\n{self.other_system_timer} scope=system\n"
        )
        original = {
            f"{self.system_timer}|timer-disabled": {"opened_at": TEN_Z, "why": "earlier"},
            f"{self.other_system_timer}|timer-disabled": {"opened_at": TEN_Z, "why": "earlier"},
        }
        for failure in ("system-service-error", "system-journal-error"):
            with self.subTest(failure=failure):
                self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
                told, _ = self.drive(failure, system_enabled=True)
                state = json.loads(self.state.read_text())["incidents"]
                self.assertEqual({key: state[key] for key in original}, original)
                self.assertNotIn(f"{self.other_system_timer}|timer-missing", state)
                self.assertTrue(any(f"{self.missing_timer} EXPECTED TIMER MISSING" in text for text in told.texts))

    def test_new_expected_incidents_record_their_scope(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n{self.system_timer} scope=system\n")
        self.drive(system_enabled=False)
        incidents = json.loads(self.state.read_text())["incidents"]
        self.assertEqual(incidents[f"{self.missing_timer}|timer-missing"]["scope"], "user")
        self.assertEqual(incidents[f"{self.system_timer}|timer-disabled"]["scope"], "system")

    def test_retired_incidents_clear_only_when_their_scope_is_readable(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n{self.system_timer} scope=system\n")
        original = {
            "retired-user.timer|timer-disabled": {"opened_at": TEN_Z, "why": "old", "scope": "user"},
            "retired-system.timer|timer-disabled": {"opened_at": TEN_Z, "why": "old", "scope": "system"},
            "legacy.timer|timer-disabled": {"opened_at": TEN_Z, "why": "old"},
        }
        for failure, enabled, cleared_key, retained_key in (
            ("list-timeout", True, "retired-system.timer|timer-disabled", "retired-user.timer|timer-disabled"),
            ("", None, "retired-user.timer|timer-disabled", "retired-system.timer|timer-disabled"),
        ):
            with self.subTest(failure=failure, system_enabled=enabled):
                self.state.write_text(json.dumps({"incidents": original}), encoding="utf-8")
                self.drive(failure, system_enabled=enabled)
                incidents = json.loads(self.state.read_text())["incidents"]
                self.assertNotIn(cleared_key, incidents)
                self.assertEqual(incidents[retained_key], original[retained_key])
                if failure:
                    self.assertEqual(incidents["legacy.timer|timer-disabled"], original["legacy.timer|timer-disabled"])
                else:
                    self.assertNotIn("legacy.timer|timer-disabled", incidents)

    def test_unscoped_system_incident_clears_when_user_read_fails(self) -> None:
        self.expected.write_text(f"{self.system_timer} scope=system\n")
        key = f"{self.system_timer}|timer-disabled"
        original = {"opened_at": TEN_Z, "why": "earlier"}
        self.state.write_text(json.dumps({"incidents": {key: original}}), encoding="utf-8")
        told, _ = self.drive("list-timeout", system_enabled=True)
        self.assertNotIn(key, json.loads(self.state.read_text())["incidents"])
        self.assertTrue(any("EXPECTED TIMER NOT ENABLED cleared" in text for text in told.texts + told.reports))

    def test_unscoped_user_incident_stays_when_user_read_fails(self) -> None:
        self.expected.write_text(f"{self.missing_timer}\n")
        key = f"{self.missing_timer}|timer-no-completion"
        original = {"opened_at": TEN_Z, "why": "earlier"}
        self.state.write_text(json.dumps({"incidents": {key: original}}), encoding="utf-8")
        self.drive("list-timeout")
        self.assertEqual(json.loads(self.state.read_text())["incidents"][key], original)


class ExpectedCompletion(Harness):
    """The expected list must detect a timer that fires but never starts its service."""

    timer = "agent-clean.timer"
    service = "agent-clean.service"
    at = float(calendar.timegm(time.strptime("2026-12-20 19:00:00", "%Y-%m-%d %H:%M:%S")))
    condition = "ConditionPathExists=/etc/agent-clean.release"

    def system_records(self) -> list[dict]:
        events = []
        for stamp in ("04:39:26", "06:24:59", "12:00:55", "18:05:10"):
            when = calendar.timegm(time.strptime(f"2026-12-20 {stamp}", "%Y-%m-%d %H:%M:%S"))
            events.append({
                "__REALTIME_TIMESTAMP": str(when * 1_000_000),
                "UNIT": self.service,
                "INVOCATION_ID": "previous-invocation",
                "MESSAGE_ID": WATCH.UNIT_STARTED,
                "JOB_TYPE": "start",
                "JOB_RESULT": "done",
                "MESSAGE": f"{self.service} was skipped because of an unmet condition check ({self.condition}).",
            })
        return events

    def system_boundary(self) -> list[dict]:
        return [{
            "__REALTIME_TIMESTAMP": str(int((self.at - 30) * 1_000_000)),
            "UNIT": self.service,
            "INVOCATION_ID": "boundary",
            "MESSAGE_ID": WATCH.UNIT_RESOURCES,
            "MESSAGE": f"{self.service}: Consumed resources.",
        }]

    def system_commands(
        self, records: list[dict], sudo_available: bool = True, journal_available: bool = True,
        timer_load: str = "loaded", timer_enabled: str = "enabled",
        last_trigger: str = "Sun 2026-12-20 18:05:10 UTC",
        service_type: str = "oneshot", service_state: str = "inactive", service_invocation: str = "",
        service_substate: str = "dead", period: str = "6h",
        inactive_enter: str = "", service_result: str = "success", condition_result: str = "no",
        timer_since: str = "Sat 2026-12-19 00:00:00 UTC", service_started: str = "",
        calendar: bool = False, calendar_exit: int = 0, calendar_output: str = "",
    ):
        real_run = subprocess.run

        def run(argv, **kwargs):
            if calendar and argv[:2] == ["systemd-analyze", "calendar"]:
                return subprocess.CompletedProcess(argv, calendar_exit, calendar_output, "calendar failed")
            if argv[:2] != ["sudo", "-n"]:
                return real_run(argv, **kwargs)
            if not sudo_available:
                return subprocess.CompletedProcess(argv, 1, "", "sudo: a password is required")
            if "systemctl" in argv:
                self.assertNotIn("--user", argv)
                if self.timer in argv:
                    if timer_load == "not-found":
                        output = f"Id={self.timer}\nUnit=\nLoadState=not-found\nUnitFileState=\n"
                    else:
                        output = (
                            f"Id={self.timer}\nUnit={self.service}\nLoadState={timer_load}\n"
                            f"ActiveState=active\nUnitFileState={timer_enabled}\n"
                            + ("TimersCalendar={ OnCalendar=*-*-* 00/6:00:00 ; next_elapse=(null) }\n"
                               if calendar else f"TimersMonotonic={{ OnUnitActiveUSec={period} ; next_elapse=0 }}\n")
                            + "NextElapseUSecRealtime=\nRandomizedDelayUSec=0\nAccuracyUSec=1s\n"
                            + f"LastTriggerUSec={last_trigger}\nActiveEnterTimestamp={timer_since}\n"
                        )
                else:
                    output = (
                        f"Id={self.service}\nType={service_type}\nLoadState=loaded\n"
                        f"ActiveState={service_state}\nSubState={service_substate}\nConditionResult={condition_result}\n"
                        f"InvocationID={service_invocation}\nInactiveEnterTimestamp={inactive_enter}\n"
                        f"ExecMainStartTimestamp={service_started}\n"
                        f"InactiveExitTimestamp={service_started or ('Sun 2026-12-20 18:58:00 UTC' if service_state in WATCH.RUNNING_STATES else '')}\n"
                        "TimeoutStartUSec=5h\nTimeoutStopUSec=1min\nOnFailure=\n"
                        "Documentation=\nConditions=[unprintable]\n"
                        f"Result={service_result}\nConditionTimestamp=Sun 2026-12-20 18:05:10 UTC\n"
                    )
                return subprocess.CompletedProcess(argv, 0, output, "")
            if "journalctl" in argv:
                self.assertIn("--system", argv)
                self.assertIn(f"UNIT={self.service}", argv)
                if not journal_available:
                    return subprocess.CompletedProcess(argv, 1, "", "journal access denied")
                return subprocess.CompletedProcess(argv, 0, "\n".join(map(json.dumps, records)), "")
            return real_run(argv, **kwargs)

        return unittest.mock.patch.object(WATCH.subprocess, "run", side_effect=run)

    def test_condition_skips_without_starts_open_the_completion_condition(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands(self.system_records()):
            told = self.run_watch([], [], self.at)
        self.assertEqual(len(told.texts), 1)
        self.assertIn("NO RUN COMPLETED IN 3 PERIODS", told.texts[0])
        self.assertIn(self.condition, told.texts[0])
        self.assertIn("2026-12-20T18:05:10Z", told.texts[0])

    def test_failed_calendar_period_is_unknown_and_preserves_open_incident(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands(self.system_records()):
            opened = self.run_watch([], [], self.at)
        self.assertTrue(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in opened.texts))
        for code, text in ((0, ""), (1, "Next elapse: Sun 2026-12-20 18:00:00 UTC\n"
                                             "Iteration #2: Mon 2026-12-21 00:00:00 UTC\n")):
            with self.subTest(exit=code):
                output = io.StringIO()
                with self.system_commands(
                    self.system_records(), calendar=True, calendar_exit=code, calendar_output=text
                ):
                    states, found, error = WATCH.assess_expected(
                        options(self.state, expected=self.expected), self.at + 1, [], True
                    )
                    with contextlib.redirect_stdout(output):
                        told = self.run_watch([], [], self.at + 1)
                self.assertIn("UNKNOWN", WATCH.expected_text(states, found, error))
                self.assertIn(f"{self.timer}: UNKNOWN", output.getvalue())
                self.assertIn(f"{self.timer}|timer-no-completion", json.loads(self.state.read_text())["incidents"])
                self.assertFalse(any("cleared" in text for text in told.texts))

    def test_user_service_incident_survives_unknown_calendar_period(self) -> None:
        self.state.write_text(json.dumps({
            "incidents": {f"{UNIT}|killed": {"opened_at": self.at - 60, "why": "test"}}
        }))
        unit = timer_unit(period=None, trigger="unknown period: OnCalendar=hourly")
        told = self.run_watch([unit], [], self.at)
        self.assertIn(f"{UNIT}|killed", json.loads(self.state.read_text())["incidents"])
        self.assertFalse(any("closed" in text or "cleared" in text for text in told.texts))

    def test_empty_journal_cannot_prove_a_simple_service_completed(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands(
            [], service_type="simple", service_invocation="current",
            inactive_enter="Sun 2026-12-20 18:59:30 UTC", condition_result="yes",
        ):
            states, found, error = WATCH.assess_expected(
                options(self.state, expected=self.expected), self.at, [], True
            )
        self.assertIn("UNKNOWN", WATCH.expected_text(states, found, error))
        self.assertNotIn("  ok", WATCH.expected_text(states, found, error))

    def test_empty_simple_service_journal_is_unknown_in_historical_report(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands(
            [], service_type="simple", service_invocation="current",
            inactive_enter="Sun 2026-12-20 18:59:30 UTC", condition_result="yes",
        ):
            states, found, error = WATCH.assess_expected(
                options(self.state, expected=self.expected), self.at, [], False
            )
        self.assertIn("UNKNOWN", WATCH.expected_text(states, found, error))

    def test_empty_simple_service_journal_is_unknown_even_without_a_recent_inactive_time(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        for inactive, invocation in (
            ("", "current"),
            ("Sat 2026-12-19 00:00:00 UTC", "current"),
            ("", ""),
        ):
            with self.subTest(inactive=inactive, invocation=invocation), self.system_commands(
                [], service_type="simple", service_invocation=invocation,
                inactive_enter=inactive, condition_result="yes",
            ):
                states, found, error = WATCH.assess_expected(
                    options(self.state, expected=self.expected), self.at, [], True
                )
                self.assertIn("UNKNOWN", WATCH.expected_text(states, found, error))

    def test_ambiguous_simple_service_state_preserves_open_incident(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        failed = [{
            "__REALTIME_TIMESTAMP": str(int((self.at - 60) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "current",
            "MESSAGE_ID": WATCH.UNIT_RESULT, "UNIT_RESULT": "exit-code",
            "MESSAGE": f"{self.service}: Failed with result 'exit-code'.",
        }]
        kwargs = {
            "service_type": "simple", "service_invocation": "current",
            "inactive_enter": "Sun 2026-12-20 18:59:30 UTC", "condition_result": "yes",
        }
        with self.system_commands(failed, **kwargs):
            opened = self.run_watch([], [], self.at)
        with self.system_commands([], **kwargs):
            told = self.run_watch([], [], self.at + 1)
        self.assertTrue(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in opened.texts))
        self.assertIn(f"{self.timer}|timer-no-completion", json.loads(self.state.read_text())["incidents"])
        self.assertFalse(any("cleared" in text for text in told.texts))

    def test_rearmed_timer_preserves_open_incident_during_first_window(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands(self.system_records()):
            opened = self.run_watch([], [], self.at)
        with self.system_commands(self.system_boundary(), timer_since="Sun 2026-12-20 18:59:00 UTC", condition_result="yes"):
            told = self.run_watch([], [], self.at + 1)
        self.assertTrue(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in opened.texts))
        self.assertIn(f"{self.timer}|timer-no-completion", json.loads(self.state.read_text())["incidents"])
        self.assertFalse(any("cleared" in text for text in told.texts))

    def test_newly_armed_timer_gives_first_run_its_allowed_time(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        records = [{
            "__REALTIME_TIMESTAMP": str(int((self.at - 60) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "first",
            "MESSAGE_ID": WATCH.UNIT_STARTING, "JOB_TYPE": "start",
            "MESSAGE": f"Starting {self.service}.",
        }]
        with self.system_commands(
            records, timer_since="Sun 2026-12-20 18:59:00 UTC",
            service_state="activating", service_invocation="first",
            service_started="Sun 2026-12-20 18:59:00 UTC", condition_result="yes",
        ):
            states, found, error = WATCH.assess_expected(
                options(self.state, expected=self.expected), self.at, [], True
            )
        self.assertEqual(error, "")
        self.assertNotIn("unknown", states[self.timer])
        self.assertNotIn("timer-no-completion", found.get(self.timer, {}))

    def test_old_timer_gives_its_first_started_run_max_run(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        records = [{
            "__REALTIME_TIMESTAMP": str(int((self.at - 61) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "first",
            "MESSAGE_ID": WATCH.UNIT_STARTING, "JOB_TYPE": "start",
            "MESSAGE": f"Starting {self.service}.",
        }]
        with self.system_commands(
            records, service_state="activating", service_invocation="first",
            service_started="Sun 2026-12-20 18:59:00 UTC", condition_result="yes",
        ):
            _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
            _, later, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at + 5 * 3600, [], True)
        self.assertNotIn("timer-no-completion", found.get(self.timer, {}))
        self.assertIn("timer-no-completion", later.get(self.timer, {}))

    def test_condition_skips_do_not_consume_the_first_run_grace(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        records = self.system_records() + [{
            "__REALTIME_TIMESTAMP": str(int((self.at - 61) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "first",
            "MESSAGE_ID": WATCH.UNIT_STARTING, "JOB_TYPE": "start",
            "MESSAGE": f"Starting {self.service}.",
        }]
        with self.system_commands(
            records, service_state="activating", service_invocation="first",
            service_started="Sun 2026-12-20 18:59:00 UTC", condition_result="yes",
        ):
            _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        self.assertNotIn("timer-no-completion", found.get(self.timer, {}))

    def test_historical_replay_uses_prior_observation_not_a_later_rearm(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        records = self.system_records() + [{
            "__REALTIME_TIMESTAMP": str(int((self.at - 24 * 3600) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "earlier",
            "MESSAGE_ID": WATCH.UNIT_RESULT, "UNIT_RESULT": "exit-code",
            "MESSAGE": f"{self.service}: Failed with result 'exit-code'.",
        }]
        with self.system_commands(records, timer_since="Mon 2026-12-21 00:00:00 UTC"):
            states, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], False)
        self.assertNotIn("completion_pending", states[self.timer])
        self.assertIn("timer-no-completion", found.get(self.timer, {}))

    def test_historical_replay_waits_when_first_observation_is_too_recent(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands(self.system_records(), timer_since="Mon 2026-12-21 00:00:00 UTC"):
            states, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], False)
        self.assertTrue(states[self.timer].get("completion_pending"))
        self.assertNotIn("timer-no-completion", found.get(self.timer, {}))

    def test_first_seen_is_remembered_when_arm_time_is_missing(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands([], timer_since="", last_trigger="", condition_result="yes"):
            first = self.run_watch([], [], self.at)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.run_watch([], [], self.at + 23 * 3600 + 1, report=True)
            later = self.run_watch([], [], self.at + 23 * 3600 + 1)
        self.assertFalse(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in first.texts))
        self.assertIn("NO RUN COMPLETED IN 3 PERIODS", output.getvalue())
        self.assertTrue(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in later.texts))

    def test_unlisted_system_timer_does_not_open_expected_completion(self) -> None:
        unit = timer_unit(
            timer=self.timer, service=self.service, scope="system", period=6 * 3600,
            last_trigger=self.at - 60, timer_since=self.at - 2 * 86400,
        )
        with self.system_commands(self.system_records()):
            told = self.run_watch([unit], self.system_records(), self.at)
        self.assertFalse(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in told.texts))

    def test_expected_timer_may_count_condition_skips_as_completion(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h skip_ok=yes\n")
        with self.system_commands(self.system_records(), condition_result="yes"):
            states, found, error = WATCH.assess_expected(
                options(self.state, expected=self.expected), self.at, [], True
            )
        self.assertEqual(error, "")
        self.assertNotIn("unknown", states[self.timer])
        self.assertNotIn("timer-no-completion", found.get(self.timer, {}))

    def test_skip_ok_accepts_condition_timestamp_when_journal_line_is_missing(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h skip_ok=yes\n")
        with self.system_commands(self.system_boundary()):
            states, found, error = WATCH.assess_expected(
                options(self.state, expected=self.expected), self.at, [], True
            )
        self.assertEqual(error, "")
        self.assertNotIn("unknown", states[self.timer])
        self.assertNotIn("timer-no-completion", found.get(self.timer, {}))

    def test_skip_ok_does_not_accept_an_unrelated_skipped_job(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h skip_ok=yes\n")
        records = [{
            "__REALTIME_TIMESTAMP": str(int((self.at - 60) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "previous",
            "JOB_RESULT": "skipped", "MESSAGE": f"{self.service}: job skipped.",
        }]
        with self.system_commands(records, condition_result="yes"):
            _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        self.assertIn("timer-no-completion", found.get(self.timer, {}))

    def test_skip_ok_also_applies_to_an_expected_user_timer(self) -> None:
        self.expected.write_text(f"{TIMER} max_run=5h skip_ok=yes\n")
        unit = timer_unit(period=6 * 3600, last_trigger=self.at - 60, timer_since=self.at - 2 * 86400)
        records = [
            record(self.at - 60, WATCH.UNIT_STARTED,
                   f"{UNIT} was skipped because of an unmet condition check (ConditionPathExists=/missing).",
                   "old-id", JOB_TYPE="start", JOB_RESULT="done")
        ]
        told = self.run_watch([unit], records, self.at)
        self.assertFalse(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in told.texts))

    def test_skip_ok_clears_an_open_condition_and_does_not_repeat(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands(self.system_records()):
            opened = self.run_watch([], [], self.at)
            self.expected.write_text(f"{self.timer} scope=system max_run=5h skip_ok=yes\n")
            cleared = self.run_watch([], [], self.at + 1)
            quiet = self.run_watch([], [], self.at + 2)
        self.assertTrue(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in opened.texts))
        self.assertTrue(any("NO RUN COMPLETED IN 3 PERIODS cleared" in text for text in cleared.texts + cleared.reports))
        self.assertFalse(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in quiet.texts))

    def test_skip_ok_does_not_count_a_skip_before_the_completion_window(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h skip_ok=yes\n")
        with self.system_commands(self.system_records()):
            _, found, _ = WATCH.assess_expected(
                options(self.state, expected=self.expected), self.at + 23 * 3600, [], False
            )
        self.assertIn("timer-no-completion", found.get(self.timer, {}))

    def test_recent_finished_run_prevents_the_completion_condition(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        records = self.system_records()
        records.append({
            "__REALTIME_TIMESTAMP": str(int((self.at - 60) * 1_000_000)),
            "UNIT": self.service,
            "INVOCATION_ID": "recent",
            "MESSAGE_ID": WATCH.UNIT_STARTED,
            "JOB_TYPE": "start",
            "JOB_RESULT": "done",
            "MESSAGE": f"Finished {self.service}.",
        })
        with self.system_commands(records):
            states, found, error = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
            told = self.run_watch([], [], self.at)
        self.assertEqual(error, "")
        self.assertNotIn("unknown", states[self.timer])
        self.assertNotIn("timer-no-completion", found.get(self.timer, {}))
        self.assertFalse(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in told.texts))

    def test_system_timer_without_sudo_is_unknown_not_healthy(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        output = io.StringIO()
        with self.system_commands([], sudo_available=False):
            states, found, error = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
            with contextlib.redirect_stdout(output):
                self.run_watch([], [], self.at)
        self.assertEqual(error, "")
        line = WATCH.expected_text(states, found, error)
        self.assertIn("UNKNOWN", line)
        self.assertNotIn("  ok", line)
        self.assertIn(f"{self.timer}: UNKNOWN", output.getvalue())

    def test_unreadable_system_journal_is_unknown(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands([], journal_available=False):
            states, found, error = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        self.assertIn("UNKNOWN", WATCH.expected_text(states, found, error))

    def test_empty_system_journal_is_unknown_after_a_condition_check(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands([], last_trigger="", condition_result="no"):
            states, found, error = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        self.assertIn("UNKNOWN", WATCH.expected_text(states, found, error))

    def test_coalesced_running_system_timer_is_judged_without_unknown(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system\n")
        with self.system_commands(
            [], period="1min", last_trigger="Sun 2026-12-20 18:59:50 UTC",
            service_type="simple", service_state="active", service_substate="running",
            service_started="Sun 2026-12-20 17:00:00 UTC", condition_result="yes",
        ):
            states, found, error = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        self.assertNotIn("UNKNOWN", WATCH.expected_text(states, found, error))
        self.assertIn("timer-no-completion", found[self.timer])

    def test_historical_empty_system_journal_does_not_infer_current_running_state(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system\n")
        with self.system_commands(
            [], period="1min", last_trigger="Sun 2026-12-20 18:59:50 UTC",
            service_type="simple", service_state="active", service_substate="running",
            service_started="Sun 2026-12-20 17:00:00 UTC", condition_result="yes",
        ):
            states, found, error = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], False)
        self.assertIn("UNKNOWN", WATCH.expected_text(states, found, error))

    def test_completion_window_is_three_periods_plus_max_run(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        for age, should_open in ((23 * 3600 - 1, False), (23 * 3600 + 1, True)):
            with self.subTest(age=age):
                records = self.system_records() + [{
                    "__REALTIME_TIMESTAMP": str(int((self.at - age) * 1_000_000)),
                    "UNIT": self.service, "INVOCATION_ID": "finished",
                    "MESSAGE_ID": WATCH.UNIT_STARTED, "JOB_RESULT": "done",
                    "JOB_TYPE": "start", "MESSAGE": f"Finished {self.service}.",
                }]
                with self.system_commands(records):
                    _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
                self.assertEqual("timer-no-completion" in found.get(self.timer, {}), should_open)

    def test_newer_failure_is_the_reason_instead_of_an_older_skip(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        records = self.system_records() + [{
            "__REALTIME_TIMESTAMP": str(int((self.at - 60) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "failed",
            "MESSAGE_ID": WATCH.UNIT_RESULT, "UNIT_RESULT": "exit-code",
            "MESSAGE": f"{self.service}: Failed with result 'exit-code'.",
        }]
        with self.system_commands(records):
            _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        self.assertIn("Failed with result 'exit-code'", found[self.timer]["timer-no-completion"])

    def test_condition_timestamp_supplies_reason_when_skip_line_is_missing(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        with self.system_commands(self.system_boundary()):
            _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        reason = found[self.timer]["timer-no-completion"]
        self.assertIn("ConditionResult=no", reason)
        self.assertIn("2026-12-20T18:05:10Z", reason)

    def test_simple_service_that_ended_successfully_is_complete(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        started = {
            "__REALTIME_TIMESTAMP": str(int((self.at - 120) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "current",
            "MESSAGE_ID": WATCH.UNIT_STARTED, "JOB_RESULT": "done", "JOB_TYPE": "start",
            "MESSAGE": f"Started {self.service}.",
        }
        stop = {
            "__REALTIME_TIMESTAMP": str(int((self.at - 30) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "current",
            "MESSAGE_ID": "9d1aaa27d60140bd96365438aad20286",
            "JOB_RESULT": "done", "JOB_TYPE": "stop", "MESSAGE": f"Stopped {self.service}.",
        }
        with self.system_commands([started, stop], service_type="simple", service_invocation="current"):
            _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        self.assertNotIn("timer-no-completion", found.get(self.timer, {}))

    def test_simple_service_still_running_at_replay_time_is_not_complete(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        started = {
            "__REALTIME_TIMESTAMP": str(int((self.at - 120) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "current",
            "MESSAGE_ID": WATCH.UNIT_STARTED, "JOB_RESULT": "done", "JOB_TYPE": "start",
            "MESSAGE": f"Started {self.service}.",
        }
        with self.system_commands([started], service_type="simple", service_state="active", service_invocation="current"):
            _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], False)
        self.assertIn("timer-no-completion", found.get(self.timer, {}))

    def test_simple_service_start_and_inactive_state_do_not_prove_completion(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        started = {
            "__REALTIME_TIMESTAMP": str(int((self.at - 120) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "current",
            "MESSAGE_ID": WATCH.UNIT_STARTED, "JOB_RESULT": "done", "JOB_TYPE": "start",
            "MESSAGE": f"Started {self.service}.",
        }
        with self.system_commands(
            [started], service_type="simple", service_invocation="current",
            inactive_enter="Sun 2026-12-20 18:59:30 UTC", service_result="success",
        ):
            states, found, error = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        self.assertIn("UNKNOWN", WATCH.expected_text(states, found, error))

    def test_simple_service_failure_is_not_erased_by_reset_state(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        failed = {
            "__REALTIME_TIMESTAMP": str(int((self.at - 60) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "current",
            "MESSAGE_ID": WATCH.UNIT_RESULT, "UNIT_RESULT": "exit-code",
            "MESSAGE": f"{self.service}: Failed with result 'exit-code'.",
        }
        with self.system_commands(
            [failed], service_type="simple", service_invocation="current",
            inactive_enter="Sun 2026-12-20 18:59:30 UTC", service_result="success",
        ):
            _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
        self.assertIn("timer-no-completion", found.get(self.timer, {}))

    def test_simple_service_stopped_inside_window_counts_when_start_is_older(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        stop = {
            "__REALTIME_TIMESTAMP": str(int((self.at - 30) * 1_000_000)),
            "UNIT": self.service, "INVOCATION_ID": "old",
            "MESSAGE_ID": "9d1aaa27d60140bd96365438aad20286",
            "JOB_RESULT": "done", "JOB_TYPE": "stop", "MESSAGE": f"Stopped {self.service}.",
        }
        with self.system_commands([stop], service_type="simple", service_state="active"):
            _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], False)
        self.assertNotIn("timer-no-completion", found.get(self.timer, {}))

    def test_system_timer_missing_disabled_and_stale_use_expected_conditions(self) -> None:
        self.expected.write_text(f"{self.timer} scope=system max_run=5h\n")
        cases = (
            ({"timer_load": "not-found"}, "timer-missing"),
            ({"timer_enabled": "disabled"}, "timer-disabled"),
            ({"last_trigger": "Sat 2026-12-19 00:00:00 UTC"}, "timer-stale"),
        )
        for config, kind in cases:
            with self.subTest(kind=kind), self.system_commands(self.system_boundary(), **config):
                _, found, _ = WATCH.assess_expected(options(self.state, expected=self.expected), self.at, [], True)
                self.assertIn(kind, found[self.timer])
                if kind == "timer-disabled":
                    self.assertNotIn("timer-no-completion", found[self.timer])

    def test_user_timer_condition_skips_also_open_the_condition(self) -> None:
        self.expected.write_text(f"{TIMER} max_run=5h\n")
        unit = timer_unit(period=6 * 3600, last_trigger=self.at - 60, timer_since=self.at - 2 * 86400)
        records = [
            record(self.at - 60, WATCH.UNIT_STARTED,
                   f"{UNIT} was skipped because of an unmet condition check (ConditionPathExists=/missing).",
                   "old-id", JOB_TYPE="start", JOB_RESULT="done")
        ]
        told = self.run_watch([unit], records, self.at)
        self.assertTrue(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in told.texts))
        self.assertTrue(any("ConditionPathExists=/missing" in text for text in told.texts))

    def test_disabled_stopped_timer_reports_disabled_not_no_completion(self) -> None:
        self.expected.write_text(f"{TIMER} max_run=5h\n")
        unit = timer_unit(unit_file_state="disabled", active_state="inactive", period=6 * 3600)
        told = self.run_watch([unit], [], self.at)
        self.assertTrue(any("EXPECTED TIMER NOT ENABLED" in text for text in told.texts))
        self.assertFalse(any("NO RUN COMPLETED IN 3 PERIODS" in text for text in told.texts))


class TheIncidentHour(Harness):
    def test_counts_match_the_journal(self) -> None:
        runs = WATCH.runs_from_records(incident_hour())[UNIT]
        counts = WATCH.tally(runs, TEN_Z, ELEVEN_Z)
        self.assertEqual(counts["started"], 118)
        self.assertEqual(counts["completed"], 0)
        self.assertEqual(counts["killed"], 116)
        self.assertEqual(counts["failed"], 2)
        self.assertEqual(counts["failures"], {"exit-code": 2})
        self.assertEqual(counts["last_failure"]["outcome"], "timeout")
        self.assertIn(
            f"{UNIT}: start operation timed out. Terminating.",
            counts["last_failure"]["lines"],
        )

    def test_the_twenty_hour_failure_alerts(self) -> None:
        told = self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
        self.assertEqual(
            len(told.posts), 1, "one message for the run, not one per condition"
        )
        key, text = told.posts[0]
        self.assertEqual(key, RUN_KEY)
        self.assertIn(", for the box's owner: ", text)
        self.assertNotIn("lead-box-health", text)
        self.assertLessEqual(len(text), 600)
        self.assertTrue(text.startswith("UNIT RUNS NOT COMPLETING on "))
        self.assertIn("NO RUN COMPLETED - completed 0 of 118 runs", text)
        self.assertIn("RUNS KILLED AT THE TIME LIMIT - 116 of 118 runs", text)
        # The detail is in the report the message names.
        report = self.report_of(text)
        self.assertIn(
            "118 started, 0 completed, 116 killed at its 25s start limit (TimeoutStartSec)",
            report,
        )
        self.assertIn("2 failed otherwise (2 exit-code)", report)
        self.assertIn("Failed with result 'timeout'.", report)
        self.assertIn(f"journalctl --user -u {UNIT} --since 2026-11-02T10:00:00Z", report)
        self.assertIn("envoy-role-holder-watch.md", report)

    def test_the_same_failure_is_said_once(self) -> None:
        records = incident_hour()
        self.run_watch([timer_unit()], records, ELEVEN_Z)
        told = self.run_watch([timer_unit()], records, ELEVEN_Z + 60)
        self.assertEqual(told.said, [])

    def test_still_failing_hours_later_is_no_new_fact_and_is_not_said_again(self) -> None:
        """It used to be said again once after 2 h (STILL NOT COMPLETING), with nothing new."""
        records = incident_hour()
        late = []
        for index in range(118):
            late += run_records(
                ELEVEN_Z + 7200 + 21 + index * 30.4, "timeout", f"late{index:04d}"
            )
        self.run_watch([timer_unit()], records, ELEVEN_Z)
        for at in (ELEVEN_Z + 10800, ELEVEN_Z + 10860):
            told = self.run_watch(
                [timer_unit(last_trigger=at - 10)], records + late, at
            )
            self.assertEqual(told.said, [])

    def test_a_new_unit_failing_while_one_is_open_is_said_alone(self) -> None:
        other = "fixture-second-watch.service"
        records = incident_hour()
        self.run_watch([timer_unit()], records, ELEVEN_Z)
        second = []
        for index in range(118):
            second += run_records(
                TEN_Z + 300 + 21 + index * 30.3, "timeout", f"mem{index:04d}", unit=other
            )
        fresh = ELEVEN_Z + 290
        units = [
            timer_unit(last_trigger=fresh),
            timer_unit(service=other, timer="fixture-second-watch.timer", last_trigger=fresh),
        ]
        told = self.run_watch(units, records + second, ELEVEN_Z + 300)
        self.assertEqual(len(told.posts), 1)
        text = told.texts[0]
        self.assertIn(other, text)
        self.assertNotIn(UNIT, text, "the unit already said is not said again")


class AHealthyHour(Harness):
    def test_119_of_119_is_quiet(self) -> None:
        runs = WATCH.runs_from_records(healthy_hour())[UNIT]
        counts = WATCH.tally(runs, TEN_Z, ELEVEN_Z)
        self.assertEqual(
            (counts["started"], counts["completed"], counts["killed"]), (119, 119, 0)
        )
        told = self.run_watch([timer_unit()], healthy_hour(), ELEVEN_Z)
        self.assertEqual(told.said, [])

    def test_recovery_clears(self) -> None:
        self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
        recovered: list[dict] = []
        for index in range(119):
            recovered += run_records(
                ELEVEN_Z + 10 + index * 30.0, "done", f"rec{index:04d}", seconds=2.0
            )
        told = self.run_watch(
            [timer_unit(last_trigger=ELEVEN_Z + 3590)], recovered, ELEVEN_Z + 3600
        )
        self.assertEqual(told.posts, [], "a run that only clears posts nothing")
        clears = sorted((self.state.parent / "reports").glob("*-clear.txt"))
        self.assertEqual(len(clears), 1)
        report = clears[0].read_text()
        self.assertIn("NO RUN COMPLETED cleared", report)
        self.assertIn("RUNS KILLED AT THE TIME LIMIT cleared", report)


class TheKillShare(Harness):
    def counts(self, done: int, killed: int) -> dict:
        records = []
        for index in range(done + killed):
            records += run_records(
                TEN_Z + 10 + index * 30.0,
                "timeout" if index < killed else "done",
                f"r{index}",
            )
        return WATCH.tally(WATCH.runs_from_records(records)[UNIT], TEN_Z, ELEVEN_Z)

    def test_over_the_share_alerts(self) -> None:
        found = WATCH.judge(
            timer_unit(),
            self.counts(done=88, killed=31),
            ELEVEN_Z,
            options(Path("/dev/null")),
        )
        self.assertIn("killed", found)
        self.assertNotIn("no-completion", found)

    def test_at_the_share_does_not(self) -> None:
        found = WATCH.judge(
            timer_unit(),
            self.counts(done=90, killed=30),
            ELEVEN_Z,
            options(Path("/dev/null")),
        )
        self.assertEqual(found, {})

    def test_one_killed_run_is_not_a_share(self) -> None:
        found = WATCH.judge(
            timer_unit(),
            self.counts(done=1, killed=1),
            ELEVEN_Z,
            options(Path("/dev/null")),
        )
        self.assertEqual(found, {})

    def test_killed_share_above_threshold_alerts(self) -> None:
        # 83 runs: 47 completed, 36 killed at the time limit.
        found = WATCH.judge(
            timer_unit(),
            self.counts(done=47, killed=36),
            ELEVEN_Z,
            options(Path("/dev/null")),
        )
        self.assertIn("killed", found)


class ADeadTimer(Harness):
    def test_a_timer_that_stopped_firing_alerts_with_no_runs_at_all(self) -> None:
        unit = timer_unit(
            last_trigger=ELEVEN_Z - 3 * 3600, service_inactive_since=ELEVEN_Z - 3 * 3600
        )
        told = self.run_watch([unit], [], ELEVEN_Z)
        self.assertEqual(len(told.posts), 1)
        self.assertIn("TIMER STOPPED FIRING", told.texts[0])
        self.assertIn("last fired 3.0h ago", told.texts[0])

    def test_an_enabled_timer_that_is_not_active_alerts(self) -> None:
        unit = timer_unit(
            active_state="inactive",
            last_trigger=None,
            period=86400.0,
            trigger="OnCalendar=*-*-* 22:00:00 UTC",
        )
        found = WATCH.judge(
            unit, WATCH.tally([], TEN_Z, ELEVEN_Z), ELEVEN_Z, options(Path("/dev/null"))
        )
        self.assertIn("dead-timer", found)
        self.assertIn("enabled but inactive", found["dead-timer"])

    def test_a_disabled_stopped_timer_is_left_alone(self) -> None:
        unit = timer_unit(
            active_state="inactive", unit_file_state="disabled", last_trigger=None
        )
        found = WATCH.judge(
            unit, WATCH.tally([], TEN_Z, ELEVEN_Z), ELEVEN_Z, options(Path("/dev/null"))
        )
        self.assertEqual(found, {})

    def test_a_healthy_unit_whose_timer_is_late_but_inside_two_periods_is_quiet(
        self,
    ) -> None:
        unit = timer_unit(last_trigger=ELEVEN_Z - 60)
        counts = WATCH.tally(
            WATCH.runs_from_records(healthy_hour())[UNIT], TEN_Z, ELEVEN_Z
        )
        self.assertEqual(
            WATCH.judge(unit, counts, ELEVEN_Z, options(Path("/dev/null"))), {}
        )

    def test_a_long_run_that_never_ends_is_stuck(self) -> None:
        unit = timer_unit(
            service_state="activating",
            run_started=ELEVEN_Z - 2 * 3600,
            last_trigger=ELEVEN_Z - 2 * 3600,
        )
        found = WATCH.judge(
            unit, WATCH.tally([], TEN_Z, ELEVEN_Z), ELEVEN_Z, options(Path("/dev/null"))
        )
        self.assertEqual(set(found), {"stuck"})

    def test_an_hourly_run_inside_its_limit_is_not_stuck(self) -> None:
        # An hourly unit with no start limit: the fixture's 25 s TimeoutStartSec would make a
        # 40 min oneshot run one that systemd failed to end, which is stuck.
        unit = timer_unit(
            period=3600.0,
            timeout_start=None,
            service_state="activating",
            run_started=ELEVEN_Z - 40 * 60,
            last_trigger=ELEVEN_Z - 40 * 60,
        )
        found = WATCH.judge(
            unit, WATCH.tally([], TEN_Z, ELEVEN_Z), ELEVEN_Z, options(Path("/dev/null"))
        )
        self.assertEqual(found, {})


class AUnitThatIsRemoved(Harness):
    def test_its_open_conditions_close(self) -> None:
        self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
        told = self.run_watch([], [], ELEVEN_Z + 300)
        self.assertEqual(told.posts, [], "a run that only clears posts nothing")
        self.assertIn("no loaded timer starts this unit any more", "".join(told.reports))
        told = self.run_watch([], [], ELEVEN_Z + 600)
        self.assertEqual(told.said, [])


IMPORT = "transcript-import.service"


def finished_runs(unit: str, durations: list[float], before: float) -> list[dict]:
    """One completed run of each duration, one after another, all done by `before`."""
    out = []
    start = before
    for index, seconds in enumerate(durations):
        start -= seconds + 600.0
        out += run_records(start, "done", f"{unit}-{index:03d}", unit=unit, seconds=seconds)
    return out


class ALongRunAgainstItsOwnHistory(Harness):
    """Replayed over this box's user journal (2026-11-01 10:50Z to 11-03 03:34Z), the old
    two-period floor opened RUN NEVER ENDS 13 times, and every one of those runs ended by itself:
    transcript-import (every 10 min, floor 22 min, TimeoutStartSec 50 min) ran 32-45 min,
    agent-files-archive (every 20 min, floor 43 min, no start limit) 69 and 88 min."""

    IMPORT_UNIT = {
        "service": IMPORT,
        "timer": "transcript-import.timer",
        "period": 600.0,
        "trigger": "OnUnitActiveSec=10min",
        "timeout_start": 3000.0,
        "timeout_stop": 90.0,
        "documentation": [],
    }
    ARCHIVE = {
        "service": "agent-files-archive.service",
        "timer": "agent-files-archive.timer",
        "period": 1200.0,
        "trigger": "OnUnitActiveSec=20min",
        "timeout_start": None,
        "documentation": [],
    }
    # 98 runs of 6 min and 2 of 40 min: p95 6 min, p99 and longest 40 min.
    ARCHIVE_RUNS = [360.0] * 49 + [2400.0] + [360.0] * 49 + [2400.0]

    def run_long(self, age: float, durations=None, **overrides) -> Told:
        values = dict(self.IMPORT_UNIT)
        values.update(
            service_state="activating", run_started=ELEVEN_Z - age, last_trigger=ELEVEN_Z - age
        )
        values.update(overrides)
        records = finished_runs(values["service"], durations or [1080.0] * 20, ELEVEN_Z - age)
        return self.run_watch([timer_unit(**values)], records, ELEVEN_Z)

    def test_a_run_under_twice_its_p99_is_quiet(self) -> None:
        told = self.run_long(30 * 60)
        self.assertEqual(told.said, [])

    def test_a_run_over_twice_its_p99_alerts(self) -> None:
        told = self.run_long(40 * 60)
        self.assertEqual(len(told.posts), 1)
        text = told.texts[0]
        self.assertIn(f"{IMPORT} RUN NEVER ENDS", text)
        self.assertIn(
            "over its 36min limit (2 x its p99 run time of 18min over 20 runs, longest 18min)", text
        )

    def test_a_run_that_ends_within_the_units_own_range_is_quiet(self) -> None:
        """agent-files-archive's 69 min run: past its floor and past twice its p95, inside twice
        its p99 and its longest."""
        told = self.run_long(69 * 60, durations=self.ARCHIVE_RUNS, **self.ARCHIVE)
        self.assertEqual(told.said, [])

    def test_a_truly_hung_run_still_alerts(self) -> None:
        """The same unit, one run 3 h on: past twice the longest run it ever completed."""
        told = self.run_long(3 * 3600, durations=self.ARCHIVE_RUNS, **self.ARCHIVE)
        self.assertEqual(len(told.posts), 1)
        text = told.texts[0]
        self.assertIn("agent-files-archive.service RUN NEVER ENDS", text)
        self.assertIn("over its 80min limit (2 x its p99 run time of 40min", text)

    def test_the_limit_stops_where_systemd_should_have_ended_the_run(self) -> None:
        # p99 40 min: twice that is past TimeoutStartSec 50 min + TimeoutStopSec 90 s.
        self.assertEqual(self.run_long(50 * 60, durations=[2400.0] * 20).said, [])
        text = self.run_long(53 * 60, durations=[2400.0] * 20).texts[0]
        self.assertIn("over its 52min limit (its TimeoutStartSec + TimeoutStopSec)", text)

    def test_a_oneshot_past_its_timeout_alerts_even_under_the_floor(self) -> None:
        """omp-session-sql-sweep: hourly, floor 2.1 h, TimeoutStartSec 45 min. A run still going
        at 50 min is one systemd failed to end."""
        sweep = {
            "service": "omp-session-sql-sweep.service",
            "timer": "omp-session-sql-sweep.timer",
            "period": 3600.0,
            "slack": 300.0,
            "timeout_start": 2700.0,
            "on_failure": ["omp-session-sql-sweep-failed.service"],
        }
        self.assertEqual(self.run_long(40 * 60, durations=[600.0] * 20, **sweep).said, [])
        text = self.run_long(50 * 60, durations=[600.0] * 20, **sweep).texts[0]
        self.assertIn("omp-session-sql-sweep.service RUN NEVER ENDS", text)
        self.assertIn("(its TimeoutStartSec + TimeoutStopSec)", text)

    def test_a_simple_service_is_not_held_to_its_start_limit(self) -> None:
        """infra977-trial-feed: Type=simple, TimeoutStartSec 2 min, runs for hours by design."""
        feed = {
            "service": "infra977-trial-feed.service",
            "timer": "infra977-trial-feed.timer",
            "period": 7200.0,
            "service_type": "simple",
            "timeout_start": 120.0,
        }
        told = self.run_long(30 * 60, service_state="active", **feed)
        self.assertEqual(told.said, [])

    def test_the_two_period_floor_holds_when_twice_the_p99_is_shorter(self) -> None:
        # Every 20 min, no start limit, p99 20 min; the floor is 42 min.
        runs = [1200.0] * 20
        self.assertEqual(self.run_long(41 * 60, durations=runs, **self.ARCHIVE).said, [])
        text = self.run_long(43 * 60, durations=runs, **self.ARCHIVE).texts[0]
        self.assertIn("over its 42min limit (two periods, at least 15min)", text)

    def test_the_history_is_read_once_an_hour_and_only_for_a_long_run(self) -> None:
        def lookbacks() -> int:
            return sum(1 for since, until in self.journal_reads if until - since > 86400)

        self.run_watch([timer_unit()], healthy_hour(), ELEVEN_Z)
        self.assertEqual(lookbacks(), 0, "nothing runs long, so no history is read")
        self.run_long(30 * 60)
        self.assertEqual(lookbacks(), 1)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["run_times"][IMPORT]["runs"], 20)
        self.assertEqual(state["run_times"][IMPORT]["p99"], 1080.0)
        self.run_long(30 * 60)
        self.assertEqual(lookbacks(), 1, "the hour-old cache answers")


class AUnitWithItsOwnOnFailureHandler(Harness):
    """omp-session-sql-sweep and omp-login-watch (deleted since, under INFRA-2397) each had an
    OnFailure= handler that said a failed run; this watch said the same failures again (5 + 3
    messages for one unit)."""

    HANDLER = {"on_failure": ["a-unit-failed.service"]}

    def test_its_failed_runs_are_left_to_its_handler(self) -> None:
        told = self.run_watch([timer_unit(**self.HANDLER)], incident_hour(), ELEVEN_Z)
        self.assertEqual(told.said, [])
        self.assertEqual(json.loads(self.state.read_text())["incidents"], {})

    def test_its_timer_stopping_is_still_said(self) -> None:
        unit = timer_unit(
            last_trigger=ELEVEN_Z - 3 * 3600,
            service_inactive_since=ELEVEN_Z - 3 * 3600,
            **self.HANDLER,
        )
        told = self.run_watch([unit], [], ELEVEN_Z)
        self.assertEqual(len(told.posts), 1)
        self.assertIn("TIMER STOPPED FIRING", told.texts[0])

    def test_a_failure_open_when_the_handler_appears_closes_without_a_false_clear(
        self,
    ) -> None:
        self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
        told = self.run_watch(
            [timer_unit(last_trigger=ELEVEN_Z + 50, **self.HANDLER)],
            incident_hour(),
            ELEVEN_Z + 60,
        )
        self.assertEqual(told.said, [])
        self.assertEqual(json.loads(self.state.read_text())["incidents"], {})


class EveryMessage(Harness):
    """At most 600 characters, ending with the report file that holds the detail."""

    NAMES = [f"lane-{index}-watch" for index in range(6)]

    def stopped(self, name: str) -> dict:
        return timer_unit(
            service=f"{name}.service",
            timer=f"{name}.timer",
            last_trigger=ELEVEN_Z - 3 * 3600,
            service_inactive_since=ELEVEN_Z - 3 * 3600,
        )

    def test_every_message_is_at_most_600_chars_and_names_its_report(self) -> None:
        sent: list[str] = []
        stopped = [self.stopped(name) for name in self.NAMES]
        sent += self.run_watch(stopped, [], ELEVEN_Z).texts
        self.assertEqual(len(sent), 1, "six units, one message")
        self.assertIn("more in the report", sent[0])
        first = self.report_of(sent[0])
        for name in self.NAMES:
            self.assertIn(f"{name}.service: TIMER STOPPED FIRING", first)
        fine = [
            timer_unit(service=f"{name}.service", timer=f"{name}.timer", last_trigger=ELEVEN_Z + 290)
            for name in self.NAMES[:3]
        ]
        sent += self.run_watch(fine + stopped[3:], [], ELEVEN_Z + 300).texts
        # Opened and cleared in one pass: one message.
        sent += self.run_watch(
            [timer_unit(last_trigger=ELEVEN_Z + 590)] + stopped[3:4],
            incident_hour(),
            ELEVEN_Z + 600,
        ).texts
        self.assertEqual(len(sent), 2, "the pass that only clears posts nothing")
        self.assertEqual(len(sorted((self.state.parent / "reports").glob("*-clear.txt"))), 1)
        for text in sent:
            self.assertLessEqual(len(text), 600, text)
            self.report_of(text)
        self.assertTrue(sent[1].startswith("UNIT RUNS NOT COMPLETING on "))
        self.assertIn("also lane-4-watch.service TIMER STOPPED FIRING closed", sent[1])

    def test_reports_older_than_a_week_are_pruned(self) -> None:
        reports = self.state.parent / "reports"
        reports.mkdir(parents=True)
        old = reports / "20261025T000000Z-open.txt"
        old.write_text("old")
        os.utime(old, (ELEVEN_Z - 8 * 86400, ELEVEN_Z - 8 * 86400))
        self.run_watch([self.stopped(self.NAMES[0])], [], ELEVEN_Z)
        self.assertFalse(old.exists())
        self.assertEqual(len(list(reports.glob("*-open.txt"))), 1)


class Routing(Harness):
    """Every notice is posted in #fleet-alerts through scripts/fleet-alert (dispatch://INFRA-7300's
    approved R2: alerts reach each fan through Slack, and no alert route names a fan's role). There
    is no other route: BOX_HEALTH_OWNER, whose session once heard them over Envoy, is not read."""

    # A session id as BOX_HEALTH_OWNER named one, and a value the watch once refused at start.
    OWNERS = ("01a19999-0000-7000-8000-000000000001", "not-a-session-id")

    REFUSED = ("COULD NOT POST to #fleet-alerts: fleet-alert exited 1: fleet-alert: NOT POSTED: gcloud pubsub"
               " topics publish exited 1: ERROR: (gcloud.pubsub.topics.publish) PERMISSION_DENIED: the"
               " stand-in refused the publish (refusal 1 on this machine, counted in ")

    def test_the_runs_message_is_posted_once_through_fleet_alert(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            told = self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
        [notification] = told.notifications
        self.assertEqual((notification["program"], notification["key"]), ("unit-health-watch", RUN_KEY))
        self.assertTrue(notification["summary"].startswith(
            "UNIT RUNS NOT COMPLETING on sami-devbox, for the box's owner: "), notification)
        # The summary is the whole message the run composed, and the log says it was posted.
        self.assertIn(f"told #fleet-alerts: {notification['summary']}\n", out.getvalue())
        self.assertEqual(told.envoy, [])

    def test_a_post_that_fails_is_said_with_fleet_alerts_last_line(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"STUB_GCLOUD_PUBLISH_EXIT": "1"}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            told = self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
        self.assertEqual(len(told.posts), 1)  # the one publish gcloud refused
        self.assertIn(self.REFUSED, out.getvalue())
        self.assertIn("refusals.log): UNIT RUNS NOT COMPLETING on sami-devbox", out.getvalue())
        self.assertNotIn("told #fleet-alerts", out.getvalue())
        self.assertEqual(told.envoy, [])

    def test_a_run_message_whose_post_failed_is_posted_by_the_next_pass_under_its_key(self) -> None:
        # One failed gcloud or Pub/Sub call used to lose the message for good: its news was
        # recorded as said, and nothing kept the message.
        with unittest.mock.patch.dict(os.environ, {"STUB_GCLOUD_PUBLISH_EXIT": "1"}), \
                contextlib.redirect_stdout(io.StringIO()):
            failed = self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
        self.assertEqual([key for key, _ in failed.posts], [RUN_KEY])  # the publish gcloud refused
        with contextlib.redirect_stdout(io.StringIO()) as out:
            told = self.run_watch([timer_unit(last_trigger=ELEVEN_Z + 50)], incident_hour(), ELEVEN_Z + 60)
        # The same message under the same key: the sink claims a key once per UTC day.
        self.assertEqual(told.posts, failed.posts)
        self.assertIn(f"told #fleet-alerts: {told.texts[0]}\n", out.getvalue())
        self.assertNotIn("pending_alerts", json.loads(self.state.read_text()))
        self.assertEqual(told.envoy, [])

    def test_a_run_message_that_keeps_failing_is_tried_on_three_more_passes_then_dropped(self) -> None:
        keys: list[list[str]] = []
        logs: list[str] = []
        with unittest.mock.patch.dict(os.environ, {"STUB_GCLOUD_PUBLISH_EXIT": "1"}):
            for index in range(5):
                at = ELEVEN_Z + 60 * index
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    told = self.run_watch([timer_unit(last_trigger=at - 10)], incident_hour(), at)
                keys.append([key for key, _ in told.posts])
                logs.append(out.getvalue())
        # Tried by the pass that found it and on exactly three more, and not on a fifth.
        self.assertEqual(keys, [[RUN_KEY]] * 4 + [[]])
        dropped = f"dropped the run's message {RUN_KEY} after 4 failed tries: UNIT RUNS NOT COMPLETING on sami-devbox"
        self.assertEqual([dropped in log for log in logs], [False, False, False, True, False], logs[3])
        self.assertNotIn("pending_alerts", json.loads(self.state.read_text()))

    def test_a_run_message_that_was_posted_is_not_posted_again(self) -> None:
        # The control: a post that was taken leaves nothing to retry, so the next pass, with
        # nothing new, posts nothing.
        with contextlib.redirect_stdout(io.StringIO()):
            first = self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
            again = self.run_watch([timer_unit(last_trigger=ELEVEN_Z + 50)], incident_hour(), ELEVEN_Z + 60)
        self.assertEqual([key for key, _ in first.posts], [RUN_KEY])
        self.assertEqual(again.said, [])
        self.assertNotIn("pending_alerts", json.loads(self.state.read_text()))

    def test_whatever_envoy_would_answer_no_notice_goes_to_envoy(self) -> None:
        # The control for the old routes, a publish to the box owner's role and a send to a fixed
        # session: whatever a listener would answer, the run makes no Envoy request at all, and
        # its one notice is the post.
        for code in (200, 202, 404, 500):
            with self.subTest(code=code):
                self.answer(code)
                self.state.unlink(missing_ok=True)
                with contextlib.redirect_stdout(io.StringIO()):
                    told = self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
                self.assertEqual(told.envoy, [])
                self.assertEqual([key for key, _ in told.posts], [RUN_KEY])

    def test_a_box_health_owner_in_the_environment_is_ignored(self) -> None:
        # Until this change a session id there heard the run's message over Envoy instead, through
        # a send no deadline could cut short, and any other value stopped the watch at start. Now
        # the message is posted once through fleet-alert, and whatever the listener would answer,
        # no request reaches it.
        for owner in self.OWNERS:
            for code in (200, 202):
                with self.subTest(owner=owner, code=code):
                    self.answer(code)
                    self.state.unlink(missing_ok=True)
                    with unittest.mock.patch.dict(os.environ, {"BOX_HEALTH_OWNER": owner}), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        told = self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z)
                    self.assertEqual([key for key, _ in told.posts], [RUN_KEY])
                    self.assertEqual(told.envoy, [])
                    self.assertNotIn("told session", out.getvalue())
                    self.assertNotIn("SEND to session", out.getvalue())

    def test_dry_run_sends_nothing_and_writes_no_state(self) -> None:
        told = self.run_watch([timer_unit()], incident_hour(), ELEVEN_Z, dry_run=True)
        self.assertEqual(told.said, [])
        self.assertEqual(self.state.read_text(), "")
        self.assertFalse((self.state.parent / "reports").exists())


class DeadSessions(Harness):
    """A registered session that is gone and that nothing restarts: posted in #fleet-alerts under
    its own key, naming its own role and its entry's `lead=`, and sent to neither."""

    SESSION = "01a1dead-0000-7000-8000-000000000001"
    KEY = f"unit-health-watch/sami-devbox/session-gone/{SESSION}"

    def report(self, role: str = "", lead: str = "", data: dict | None = None) -> tuple[Told, list[str], dict, str]:
        item = {"session": self.SESSION, "title": "SOMEONE", "note": "a promised rerun", "role": role,
                "lead": lead, "auto_restart": "no", "transcript": "/t.jsonl", "written": ELEVEN_Z - 3600}
        state = SavedState(data)
        opts = options(self.state, registry=self.input_dirs["registry"], transcripts=self.input_dirs["transcripts"],
                       reboot_window=Path(self.tmp.name) / "reboot-window")
        before = len(published(self.gcloud)), len(self.listener.posts)
        with unittest.mock.patch.object(WATCH, "dead_sessions", lambda *a: ([item], 1)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            said = WATCH.report_dead_sessions(state, opts, ELEVEN_Z)
        return self.told_since(*before), said, state.data, out.getvalue()

    def test_a_gone_session_is_posted_once_under_its_own_key(self) -> None:
        told, said, data, out = self.report()
        [notification] = told.notifications
        self.assertEqual((notification["program"], notification["key"]), ("unit-health-watch", self.KEY))
        self.assertTrue(notification["summary"].startswith(
            f"SESSION GONE AND NOT RESTARTED on {DEVBOX_FQDN}: {self.SESSION} (SOMEONE)."), notification)
        self.assertIn(f"told #fleet-alerts: {notification['summary']}\n", out)
        self.assertEqual(told.envoy, [])
        self.assertEqual(said, [self.SESSION])
        self.assertIn(self.SESSION, data["dead_sessions"])

    def test_the_notice_names_its_role_and_lead_and_goes_to_neither(self) -> None:
        told, said, _, _ = self.report(role="some-worker", lead="some-lead")
        [(key, text)] = told.posts
        self.assertEqual(key, self.KEY)
        self.assertIn(f"{self.SESSION} (SOMEONE, role some-worker, lead=some-lead).", text)
        self.assertEqual(told.envoy, [])
        self.assertEqual(said, [self.SESSION])

    def test_a_post_that_fails_is_said_and_told_again_the_next_pass(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"STUB_GCLOUD_PUBLISH_EXIT": "1"}):
            told, said, data, out = self.report()
        self.assertEqual(len(told.posts), 1)  # the one publish gcloud refused
        self.assertIn(Routing.REFUSED, out)
        self.assertIn(f"refusals.log): SESSION GONE AND NOT RESTARTED on {DEVBOX_FQDN}: {self.SESSION}", out)
        # Not recorded as said, so the next pass tells it again.
        self.assertEqual(said, [])
        self.assertNotIn(self.SESSION, data["dead_sessions"])
        told, said, data, _ = self.report(data=data)
        self.assertEqual([key for key, _ in told.posts], [self.KEY])
        self.assertEqual(said, [self.SESSION])

    def test_whatever_envoy_would_answer_no_gone_session_goes_to_envoy(self) -> None:
        # The control for the old routes, a publish to the entry's lead and to the box owner's role.
        for code in (200, 202, 404, 500):
            with self.subTest(code=code):
                self.answer(code)
                told, _, _, _ = self.report(lead="some-lead")
                self.assertEqual(told.envoy, [])
                self.assertEqual([key for key, _ in told.posts], [self.KEY])

    def test_a_box_health_owner_in_the_environment_is_ignored_for_a_gone_session(self) -> None:
        for owner in Routing.OWNERS:
            with self.subTest(owner=owner), unittest.mock.patch.dict(os.environ, {"BOX_HEALTH_OWNER": owner}):
                told, said, _, _ = self.report()
                self.assertEqual([key for key, _ in told.posts], [self.KEY])
                self.assertEqual(told.envoy, [])
                self.assertEqual(said, [self.SESSION])

    def test_an_auto_restart_entry_is_promised_no_restart(self) -> None:
        """The off-box watch that restarted `auto_restart=yes` sessions is retired (INFRA-5867), so a
        notice names the entry's value and sends nobody to wait for a restart that will not come."""
        for value in ("yes", "no"):
            with self.subTest(auto_restart=value):
                item = {"session": self.SESSION, "title": "SOMEONE", "note": "", "role": "", "lead": "",
                        "auto_restart": value, "transcript": "/t.jsonl", "written": ELEVEN_Z - 3600}
                text = str(WATCH.dead_session_message(item, "/registry", "host"))
                self.assertIn(f"The registry says auto_restart={value}, and nothing restarts a session", text)
                self.assertNotIn("bring it back", text)
                self.assertNotIn("rocqperf", text)


class SavedState:
    """The watch's State as report_dead_sessions meets it: its data, and a copy of that data at
    each commit."""

    def __init__(self, data: dict | None = None) -> None:
        self.data = dict(data or {})
        self.commits: list[dict] = []

    def commit(self, _options: argparse.Namespace) -> None:
        self.commits.append(json.loads(json.dumps(self.data)))


class SlowPosts:
    """A stand-in for the watch's post() on a fake clock: each post takes SECONDS, or its whole
    timeout when that is shorter, and then has not finished; with TAKEN false each is refused at
    once. Each call records its key, its text, the timeout it was given, the clock when it began,
    and the state file as it was on disk then."""

    START = 5000.0

    def __init__(self, seconds: float, state: Path, taken: bool = True) -> None:
        self.now = self.START
        self.seconds = seconds
        self.state = state
        self.taken = taken
        self.calls: list[dict] = []

    def clock(self) -> float:
        return self.now

    def wait(self, seconds: float) -> None:
        self.now += seconds

    def record(self, key: str, text: str, timeout: float) -> None:
        saved = self.state.read_text() if self.state.exists() else ""
        self.calls.append({"key": key, "text": text, "timeout": timeout, "at": self.now,
                           "saved": json.loads(saved or "{}")})

    def __call__(self, key: str, text: str, timeout: float = 70.0) -> tuple[bool, str]:
        self.record(key, text, timeout)
        if not self.taken:
            return False, "fleet-alert exited 1: fleet-alert: NOT POSTED: refused"
        if self.seconds > timeout:
            self.now += timeout
            return False, f"fleet-alert did not finish within {timeout:.0f} s"
        self.now += self.seconds
        return True, ""


# The run's time for its notices: 30 s inside devbox/unit-health-watch.service's 180 s
# TimeoutStartSec, as scripts/unit-health-watch.md says. Written here, not read from the watch.
BUDGET = 150.0
OWNER = "01a19999-0000-7000-8000-000000000001"


class DeliveryDeadline(Harness):
    """The unit's TimeoutStartSec is 180 s, and a run systemd kills there writes no state: its next
    pass would post the same gone sessions again, and could be killed the same way before the run's
    own message. So the run's message goes first, every notice is delivered by 150 s into the run
    or not tried, each gone session is written as said the moment it is told, and a notice that was
    not tried waits for the next pass."""

    GONE = [f"01a1dead-0000-7000-8000-00000000000{n}" for n in range(1, 6)]

    def gone_key(self, session: str) -> str:
        return f"unit-health-watch/sami-devbox/session-gone/{session}"

    def deliver(self, posts: SlowPosts, units: list[dict], records: list[dict], now: float,
                gone: list[str] | None = None, before: float = 0.0) -> str:
        """One pass with GONE (by default all five) gone, and BEFORE seconds of work before its
        delivery begins (prune_reports runs just before it)."""
        items = [{"session": session, "title": "SOMEONE", "note": "", "role": "", "lead": "", "auto_restart": "no",
                  "transcript": "/t.jsonl", "written": ELEVEN_Z - 3600}
                 for session in (self.GONE if gone is None else gone)]
        with unittest.mock.patch.object(WATCH, "post", posts), \
                unittest.mock.patch.object(WATCH.time, "monotonic", posts.clock), \
                unittest.mock.patch.object(WATCH, "dead_sessions", lambda *a: (items, len(items))), \
                unittest.mock.patch.object(WATCH, "prune_reports", lambda _options: posts.wait(before)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.run_watch(units, records, now)
        return out.getvalue()

    def test_slow_posts_stop_at_the_deadline_and_the_next_pass_tells_the_rest(self) -> None:
        # Each post takes 60 s: the run's message ends at 60 s, the first gone session at 120 s,
        # the second is cut off at the 150 s deadline, and the last three are not tried.
        slow = SlowPosts(60.0, self.state)
        out = self.deliver(slow, [timer_unit()], incident_hour(), ELEVEN_Z)
        deadline = SlowPosts.START + BUDGET
        self.assertEqual([call["key"] for call in slow.calls],
                         [RUN_KEY, self.gone_key(self.GONE[0]), self.gone_key(self.GONE[1])])
        for call in slow.calls:
            self.assertLessEqual(call["timeout"], deadline - call["at"], call)
        self.assertLessEqual(slow.now, deadline)
        self.assertEqual(out.count("COULD NOT POST to #fleet-alerts: not tried, 0 s are left"), 3, out)
        # When the second gone session's post began, the file already held the run's news and the
        # first gone session as said: a kill there would post neither again.
        saved = slow.calls[2]["saved"]
        self.assertTrue(saved["incidents"], saved)
        self.assertEqual(list(saved["dead_sessions"]), [self.GONE[0]])
        self.assertEqual(list(json.loads(self.state.read_text())["dead_sessions"]), [self.GONE[0]])
        # The next pass has nothing new about the units, and quick posts: it tells the four left,
        # and not the first again.
        quick = SlowPosts(1.0, self.state)
        self.deliver(quick, [timer_unit()], incident_hour(), ELEVEN_Z + 60)
        self.assertEqual([call["key"] for call in quick.calls], [self.gone_key(session) for session in self.GONE[1:]])
        self.assertEqual(sorted(json.loads(self.state.read_text())["dead_sessions"]), sorted(self.GONE))

    def test_quick_posts_deliver_everything_in_one_pass(self) -> None:
        # The control: with time to spare, the budget holds nothing back.
        quick = SlowPosts(1.0, self.state)
        self.deliver(quick, [timer_unit()], incident_hour(), ELEVEN_Z)
        self.assertEqual(sorted(call["key"] for call in quick.calls),
                         sorted([RUN_KEY] + [self.gone_key(session) for session in self.GONE]))
        self.assertEqual(sorted(json.loads(self.state.read_text())["dead_sessions"]), sorted(self.GONE))

    def test_with_a_box_health_owner_set_every_notice_still_posts_inside_the_budget(self) -> None:
        # Until this change a session BOX_HEALTH_OWNER named heard every notice over Envoy, through
        # a send whose urllib timeout bounds each blocking step and not the whole request, so no
        # deadline could cut it short. Now the owner is not read: every notice is a post, which
        # fleet-alert's subprocess timeout cuts at what is left, exactly as with no owner set.
        slow = SlowPosts(60.0, self.state)
        with unittest.mock.patch.dict(os.environ, {"BOX_HEALTH_OWNER": OWNER}):
            self.deliver(slow, [timer_unit()], incident_hour(), ELEVEN_Z)
        self.assertEqual([call["key"] for call in slow.calls],
                         [RUN_KEY, self.gone_key(self.GONE[0]), self.gone_key(self.GONE[1])])
        self.assertLessEqual(slow.now, SlowPosts.START + BUDGET)
        self.assertEqual(self.listener.posts, [])

    def test_a_run_message_not_tried_for_lack_of_time_is_posted_by_the_next_pass(self) -> None:
        # The work before delivery leaves 5 s of the 150: the run's message is not tried. Its news
        # is recorded as said all the same, so only the message kept for it can still say it.
        slow = SlowPosts(1.0, self.state)
        out = self.deliver(slow, [timer_unit()], incident_hour(), ELEVEN_Z, gone=[], before=BUDGET - 5)
        self.assertEqual(slow.calls, [])
        self.assertIn("COULD NOT POST to #fleet-alerts: not tried, 5 s are left", out)
        quick = SlowPosts(1.0, self.state)
        self.deliver(quick, [timer_unit()], incident_hour(), ELEVEN_Z + 60, gone=[])
        self.assertEqual([call["key"] for call in quick.calls], [RUN_KEY])
        self.assertTrue(quick.calls[0]["text"].startswith("UNIT RUNS NOT COMPLETING on sami-devbox"))
        self.assertNotIn("pending_alerts", json.loads(self.state.read_text()))
        # A clear posts nothing, now or on the next pass, and keeps no pending message.
        recovered: list[dict] = []
        for index in range(119):
            recovered += run_records(ELEVEN_Z + 10 + index * 30.0, "done", f"rec{index:04d}", seconds=2.0)
        slow = SlowPosts(1.0, self.state)
        self.deliver(slow, [timer_unit(last_trigger=ELEVEN_Z + 3590)], recovered, ELEVEN_Z + 3600, gone=[],
                     before=BUDGET - 5)
        self.assertEqual(slow.calls, [])
        quick = SlowPosts(1.0, self.state)
        self.deliver(quick, [timer_unit(last_trigger=ELEVEN_Z + 3650)], recovered, ELEVEN_Z + 3660, gone=[])
        self.assertEqual(quick.calls, [])
        self.assertNotIn("pending_alerts", json.loads(self.state.read_text()))

    def test_a_pass_with_no_time_to_try_a_failed_message_counts_no_failed_try(self) -> None:
        # A refused try counts; a pass that had no time to try counts nothing, so the message is
        # still tried four times in all before it is dropped.
        calls: list[int] = []
        for index, before in enumerate((0.0, BUDGET - 5, 0.0, 0.0, 0.0, 0.0)):
            at = ELEVEN_Z + 60 * index
            refused = SlowPosts(1.0, self.state, taken=False)
            self.deliver(refused, [timer_unit(last_trigger=at - 10)], incident_hour(), at, gone=[], before=before)
            self.assertEqual({call["key"] for call in refused.calls} - {RUN_KEY}, set())
            calls.append(len(refused.calls))
        self.assertEqual(calls, [1, 0, 1, 1, 1, 0])


class Parsing(unittest.TestCase):
    def test_timespans(self) -> None:
        self.assertEqual(WATCH.parse_timespan("30s"), 30.0)
        self.assertEqual(WATCH.parse_timespan("1min 30s"), 90.0)
        self.assertEqual(WATCH.parse_timespan("10min"), 600.0)
        self.assertAlmostEqual(WATCH.parse_timespan("1d 15h 37min 3.8s"), 142623.8)
        self.assertIsNone(WATCH.parse_timespan("infinity"))

    def test_period_from_monotonic_triggers_ignores_one_shot_ones(self) -> None:
        props = {
            "TimersMonotonic": [
                "{ OnUnitActiveUSec=30s ; next_elapse=1d 15h 37min 3.802307s }",
                "{ OnActiveUSec=10s ; next_elapse=1min 14.104426s }",
            ]
        }
        self.assertEqual(WATCH.timer_period(props), (30.0, "OnUnitActiveSec=30s"))
        self.assertEqual(
            WATCH.timer_period(
                {"TimersMonotonic": ["{ OnActiveUSec=1s ; next_elapse=1s }"]}
            )[0],
            None,
        )

    def test_period_from_a_calendar(self) -> None:
        analyze = (
            "  Original form: hourly\n"
            "Normalized form: *-*-* *:00:00\n"
            "    Next elapse: Mon 2026-11-02 15:00:00 UTC\n"
            "       From now: 46min left\n"
            "   Iteration #2: Mon 2026-11-02 16:00:00 UTC\n"
            "   Iteration #3: Mon 2026-11-02 17:00:00 UTC\n"
        )
        self.assertEqual(WATCH.calendar_period_from(analyze), 3600.0)
        props = {
            "TimersCalendar": [
                "{ OnCalendar=*-*-* *:00:00 ; next_elapse=Mon 2026-11-02 15:00:00 UTC }"
            ]
        }
        self.assertEqual(
            WATCH.timer_period(props, lambda spec: 3600.0),
            (3600.0, "OnCalendar=*-*-* *:00:00"),
        )

    def test_valid_one_shot_calendar_is_not_an_unknown_period(self) -> None:
        props = {"TimersCalendar": ["{ OnCalendar=2099-01-01 00:00:00 ; next_elapse=(null) }"]}
        for text in ("Next elapse: Thu 2099-01-01 00:00:00 UTC\n", "Next elapse: never\n"):
            with self.subTest(output=text), unittest.mock.patch.object(
                WATCH.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, text, "")
            ):
                self.assertEqual(WATCH.timer_period(props), (None, "fires once"))

    def test_unreadable_calendar_schedule_is_unknown_even_with_monotonic_trigger(self) -> None:
        props = {
            "TimersCalendar": ["{ OnCalendar=hourly }"],
            "TimersMonotonic": ["{ OnUnitActiveUSec=30s ; next_elapse=0 }"],
        }
        period, trigger = WATCH.timer_period(props)
        self.assertIsNone(period)
        self.assertIn("unknown period", trigger)

    def test_systemctl_times(self) -> None:
        self.assertEqual(WATCH.parse_when("Mon 2026-11-02 11:00:00 UTC"), ELEVEN_Z)
        self.assertIsNone(WATCH.parse_when(""))


class TheCompletionWindow(unittest.TestCase):
    def test_max_run_widens_the_no_completion_window(self) -> None:
        """box-cleanup (max_run 4h) was read as NO RUN COMPLETED 17.6 min into a normal run,
        because the window was a fixed hour. A run may take up to its owner's max_run, so the
        window spans at least one full run plus a period."""
        options = argparse.Namespace(window=3600.0)
        hourly_4h = {"period": 3600.0, "slack": 0.0, "max_run": 4 * 3600.0}
        self.assertGreaterEqual(WATCH.window_for(hourly_4h, options), 4 * 3600.0)

    def test_a_unit_without_max_run_keeps_the_two_period_window(self) -> None:
        options = argparse.Namespace(window=3600.0)
        hourly = {"period": 3600.0, "slack": 0.0}
        self.assertEqual(WATCH.window_for(hourly, options), 2 * 3600.0 + 60)


class ALeftoverStreamJobFile(Harness):
    """scripts/stream-job is deleted (INFRA-2397), and nothing runs a job file any more. A job file
    left behind (a session-cpu-record.job, in Sol's probe of 723f0675) made this watch say
    "job-stale ... has never finished" of a job nobody runs. A leftover job file is no finding;
    the control in the same run is an expected timer this box lacks, which is still one."""

    def test_a_leftover_job_file_raises_nothing_and_a_missing_timer_still_does(self) -> None:
        jobs = Path(self.tmp.name) / "stream_jobs"
        jobs.mkdir(exist_ok=True)
        job = jobs / "session-cpu-record.job"
        job.write_text(
            "owner=01a10000-0000-0000-0000-000000000000\n"
            "command=$HOME/.dotfiles/scripts/session-cpu-record sample\n"
            "every=5m\n",
            encoding="utf-8",
        )
        os.utime(job, (ELEVEN_Z - 3600, ELEVEN_Z - 3600))
        self.expected.write_text("fixture-gone.timer  owner=the test\n", encoding="utf-8")
        with unittest.mock.patch.object(WATCH, "show", lambda names, props: {}):
            told = self.run_watch(
                [],
                [],
                ELEVEN_Z,
                stream_jobs=jobs,
                stream_job_state=Path(self.tmp.name) / "stream_job_state",
            )
        self.assertEqual(told.envoy, [])
        texts = told.texts
        self.assertEqual(len(texts), 1, texts)
        self.assertIn("EXPECTED TIMER MISSING", texts[0])
        self.assertIn("fixture-gone.timer", texts[0])
        self.assertNotIn("session-cpu-record", texts[0])
        self.assertNotIn("STREAM JOB", texts[0])
        incidents = json.loads(self.state.read_text(encoding="utf-8"))["incidents"]
        self.assertIn("fixture-gone.timer|timer-missing", incidents)
        self.assertEqual([key for key in incidents if "session-cpu-record" in key], [])


if __name__ == "__main__":
    unittest.main()
