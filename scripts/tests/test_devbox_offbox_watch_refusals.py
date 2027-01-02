"""The refusals of devbox-offbox-watch: the six reasons it does not restart a dead session.

A restarter's refusals are the whole of its safety, and the watch is moving off sami-rocqperf into
a CronJob in the dispatch cluster (dispatch://INFRA-993), where the same six must hold. Each one
is here:

1. a writeback stall on the watched box -- a resume into a stalled box hangs, as 87 did on
   2026-11-04;
2. the restart budget, 3 in 10 minutes and 10 in an hour across every session;
3. a live process that RUNS the session, so a restart can never make a duplicate;
4. a session that died again within 30 minutes of its own restart;
5. a box whose omp is being relaunched in place right now (`agentbox restart`). At 10:10Z on
   2026-11-05 a pass read such a session as dead -- it is, for those seconds -- and asked the host
   to restart it; only `agentbox new`'s own duplicate guard stopped there being two of it. The
   marker expires, because a session nothing may ever restart again is worse than one restarted
   twice;
6. an answer omp-session-live could not give (`live <id> unknown`): an omp on SQL storage started
   from a prompt is seen by its lease alone, so a lease read that failed is not "dead".

The watch is driven here with a stand-in for the box: the probe's and the acting half's own output
as text, which is what it reads in a real run. The transport (ssh over stdin on sami-rocqperf, a
forced command from the cluster) is checked in its own test at the end.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import time
from pathlib import Path

import pytest

from gcloud_stub import gcloud_env, opens_a_section, published

WATCH_PATH = Path(__file__).resolve().parent.parent / "devbox-offbox-watch"
SESSION = "01a1a7fc-a94f-72f8-9651-bd5ecd335709"
RESUME = f"agentbox new --dir /srv/work -- omp --resume {SESSION}"


def load_watch():
    spec = importlib.util.spec_from_loader(
        "devbox_offbox_watch", importlib.machinery.SourceFileLoader("devbox_offbox_watch", str(WATCH_PATH)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


watch = load_watch()


def probe_text(**facts: str) -> str:
    """What devbox-offbox-probe prints for one registry entry with auto_restart=yes."""
    lines = {
        "host": "sami-devbox",
        "now": "2026-11-05T10:10:00Z",
        "pressure_io_full_avg10": "0.1",
        "writeback_d_count": "0",
        "writeback_d_procs": "",
        "registry_present": "yes",
    }
    lines.update(facts)
    text = "".join(f"{k}={v}\n" for k, v in lines.items())
    return text + (f"===ENTRY {SESSION}.entry\n"
                   f"session={SESSION}\ntitle=UTIL\ntmux=agents\ncwd=/srv/work\n"
                   f"resume={RESUME}\nauto_restart=yes\nowner_note=it runs the merge train\n"
                   f"===END\n")


def live_text(*lines: str) -> str:
    """What `devbox-offbox-act live` prints. With no reading but the scan, the session is dead."""
    return "".join(line + "\n" for line in lines) + "boxscan ok 3 containers\n"


class FakeBox:
    """sami-devbox, as far as this watch can tell: canned answers and a record of every ask."""

    def __init__(self, probe: str, live: str) -> None:
        self.probe_text = probe
        self.live_text = live
        self.asks: list[list[str]] = []
        self.restarted: list[str] = []
        self.forced = False
        self.key = ""

    def _done(self, stdout: str, code: int = 0) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args=["ssh"], returncode=code, stdout=stdout, stderr="")

    def ask_probe(self, remote_proc, registry, train, timeout=None):
        self.asks.append(["probe"])
        return self._done(self.probe_text)

    def ask_live(self, ids, fresh, timeout=None):
        self.asks.append(["live", *ids])
        return self._done(self.live_text)

    def ask_restart(self, entry, timeout=None):
        self.asks.append(["restart", entry["session"]])
        self.restarted.append(entry["session"])
        return self._done("window=agents:chief @7\npane=%7\n")

    def ask_await(self, session, seconds, timeout=None):
        self.asks.append(["await", session])
        return self._done("live\n")


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run one pass against a stand-in box and collect every notice it sent."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(watch.Reporter, "send",
                        lambda self, targets, kind, text, about="": sent.append((kind, text)) or True)
    state_path = tmp_path / "state.json"

    def run(live: str, probe: str | None = None, state: dict | None = None,
            extra: list[str] | None = None) -> tuple[FakeBox, list[tuple[str, str]], dict]:
        if state is not None:
            state_path.write_text(json.dumps(state))
        box = FakeBox(probe if probe is not None else probe_text(), live)
        monkeypatch.setattr(watch, "Remote", lambda *a, **k: box)
        code = watch.main(["--state", str(state_path), "--owner", "OWNER",
                           "--chief", "CHIEF", *(extra or [])])
        assert code == 0, f"the pass exited {code}"
        return box, sent, json.loads(state_path.read_text())

    return run


def test_a_writeback_stall_refuses_every_restart(harness) -> None:
    box, sent, _ = harness(live_text(f"live {SESSION} 0"),
                           probe=probe_text(pressure_io_full_avg10="9.4"))
    assert box.restarted == []
    assert any(kind == "refuse-stall" for kind, _ in sent), sent


def test_the_restart_budget_refuses_past_three_in_ten_minutes(harness) -> None:
    now = time.time()
    box, sent, _ = harness(live_text(f"live {SESSION} 0"),
                           state={"restarts": [{"at": now - 60, "session": f"other-{i}"} for i in range(3)]})
    assert box.restarted == []
    kinds = [kind for kind, _ in sent]
    assert "refuse-limit" in kinds, sent


def test_a_live_process_that_runs_the_session_stops_a_restart(harness) -> None:
    """The `proc` reading is both a reason it is alive and the thing that would make a restart a
    duplicate, so the outcome is the same from either side: nothing is restarted."""
    box, sent, _ = harness(live_text(f"proc {SESSION} 4242 bash -lc omp --resume {SESSION}"))
    assert box.restarted == []
    assert not any(kind.startswith("restart") for kind, _ in sent), sent


def test_a_session_that_died_again_within_thirty_minutes_is_not_restarted_again(harness) -> None:
    now = time.time()
    box, sent, _ = harness(live_text(f"live {SESSION} 0"),
                           state={"restarts": [], "sessions": {SESSION: {"last_restart": now - 300}}})
    assert box.restarted == []
    assert any(kind == "refuse-flap" for kind, _ in sent), sent


def test_a_box_mid_relaunch_is_not_restarted(harness) -> None:
    """The fifth refusal. The session is dead by every reading, and it is coming back by itself."""
    box, sent, _ = harness(live_text(f"live {SESSION} 0", f"restarting {SESSION} 12"))
    assert box.restarted == []
    message = [text for kind, text in sent if kind == "refuse-box-restart"]
    assert len(message) == 1, sent
    assert SESSION in message[0]
    assert "12 s into its relaunch" in message[0], message[0]
    assert str(watch.BOX_RESTART_SECONDS) in message[0]


def test_an_expired_relaunch_marker_does_not_hold_a_session_for_ever(harness) -> None:
    """A relaunch that died leaves its marker behind. Past BOX_RESTART_SECONDS the session is
    restarted, because unrestartable for ever is the worse failure."""
    old = watch.BOX_RESTART_SECONDS + 60
    box, sent, _ = harness(live_text(f"live {SESSION} 0", f"restarting {SESSION} {old}"))
    assert box.restarted == [SESSION]
    assert not any(kind == "refuse-box-restart" for kind, _ in sent), sent


def test_the_marker_does_not_make_a_session_look_alive(harness) -> None:
    """A `restarting` line is a refusal, not a liveness reading: the watch must not record the
    session as live and clear the state a real restart needs."""
    _, _, state = harness(live_text(f"live {SESSION} 0", f"restarting {SESSION} 5"))
    assert not state.get("sessions", {}).get(SESSION, {}).get("last_seen_live")


def test_an_answer_omp_session_live_could_not_give_refuses_a_restart(harness) -> None:
    """The sixth refusal. An omp on SQL storage started from a prompt is seen by its lease alone,
    so a session omp-session-live could not answer for (exit 3, a lease read that failed) looks
    dead to every other reading, and is not."""
    why = "omp-session-live exited 3: omp-session-live: cannot read the SQL session leases"
    box, sent, state = harness(live_text(f"live {SESSION} unknown {why}"))
    assert box.restarted == []
    message = [text for kind, text in sent if kind == "refuse-unknown"]
    assert len(message) == 1 and SESSION in message[0] and why in message[0], sent
    assert not state.get("sessions", {}).get(SESSION, {}).get("last_seen_live")
    box, _, _ = harness(live_text(f"live {SESSION} 0"))
    assert box.restarted == [SESSION]


def test_a_restart_whose_check_gets_no_answer_says_so(harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FakeBox, "ask_await", lambda self, session, seconds, timeout=None: self._done("unknown\n", 1))
    box, sent, _ = harness(live_text(f"live {SESSION} 0"))
    assert box.restarted == [SESSION]
    restarted = [text for kind, text in sent if kind == "restart"]
    assert len(restarted) == 1 and "could not tell whether it is up" in restarted[0], sent



def test_report_only_restarts_nothing_and_names_what_it_would_have(harness) -> None:
    box, sent, _ = harness(live_text(f"live {SESSION} 0"), extra=["--report-only"])
    assert box.restarted == []
    message = [text for kind, text in sent if kind == "report-only"]
    assert len(message) == 1 and RESUME in message[0], sent


def test_report_only_names_the_resolved_stream_and_all_box_dirs(harness) -> None:
    probe = probe_text().replace("tmux=agents", "tmux=agents:rocq")
    box, sent, _ = harness(live_text(f"live {SESSION} 0"), probe=probe, extra=["--report-only"])
    assert box.restarted == []
    message = [text for kind, text in sent if kind == "report-only"]
    assert len(message) == 1
    assert "tmux agents:rocq" in message[0] and "/srv/work" in message[0] and RESUME in message[0]


def test_invalid_stream_reports_a_refusal_but_still_restarts_in_chief(harness) -> None:
    probe = probe_text().replace("tmux=agents", "tmux=agents:not-a-stream")
    box, sent, _ = harness(live_text(f"live {SESSION} 0"), probe=probe)
    assert box.restarted == [SESSION]
    refused = [text for kind, text in sent if kind == "refuse-window"]
    assert len(refused) == 1 and "not-a-stream" in refused[0] and "chief" in refused[0]
    restarted = [text for kind, text in sent if kind == "restart"]
    assert len(restarted) == 1 and "agents:chief" in restarted[0]


def test_every_pass_writes_one_shadow_line(harness, tmp_path: Path) -> None:
    """The arming condition is a day of agreement with the watcher on sami-rocqperf, so a pass
    that found nothing to do is evidence too and writes its line like any other."""
    log = tmp_path / "shadow.jsonl"
    harness(live_text(f"holder {SESSION} host 4242"), extra=["--shadow-log", str(log)])
    harness(live_text(f"live {SESSION} 0", f"restarting {SESSION} 9"),
            extra=["--shadow-log", str(log), "--report-only"])
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(lines) == 2, log.read_text()
    assert lines[0]["live"] == [SESSION] and lines[0]["dead"] == []
    assert lines[1]["dead"] == [SESSION]
    assert lines[1]["restarting"] == {SESSION: 9}
    assert lines[1]["refused"]["box_restart"] and lines[1]["mode"] == "report-only"
    assert lines[1]["reached"] == "judged"


def test_the_forced_command_transport_sends_verbs_and_no_script() -> None:
    """From the cluster every call is a verb and a session id, which the pinned
    devbox-offbox-act on the host parses itself; the resume line is never sent."""
    remote = watch.Remote("sami-devbox", 30, forced=True, key="/etc/offbox/id_ed25519")
    sent: list[tuple[str, str]] = []
    remote._ssh = lambda command, stdin, timeout: sent.append((command, stdin)) or \
        subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="", stderr="")
    remote.ask_probe("/proc", "/registry", "/train")
    remote.ask_live([SESSION], 120)
    remote.ask_restart({"session": SESSION, "tmux": "agents", "title": "UTIL",
                        "cwd": "/srv/work", "resume": RESUME})
    remote.ask_await(SESSION, 45)
    assert [command for command, _ in sent] == [
        "probe", f"live {SESSION}", f"restart {SESSION}", f"await {SESSION}"]
    assert [stdin for _, stdin in sent] == ["", "", "", ""]
    assert RESUME not in " ".join(command for command, _ in sent)


def test_the_stdin_transport_still_ships_the_two_halves() -> None:
    """sami-rocqperf keeps shipping the scripts until the cutover, so the old transport has to go
    on working: the script's own text on stdin, `bash -s --` and the arguments."""
    remote = watch.Remote("sami-devbox", 30)
    sent: list[tuple[str, str]] = []
    remote._ssh = lambda command, stdin, timeout: sent.append((command, stdin)) or \
        subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="", stderr="")
    remote.ask_live([SESSION], 120)
    command, stdin = sent[0]
    assert command == f"bash -s -- live 120 {SESSION}"
    assert stdin.startswith("#!/usr/bin/env bash")


def test_every_refusal_prints_one_structured_line_for_a_log_monitor(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """In the dispatch cluster there is no Envoy client in the pod and its state directory dies
    with the pass, so a refusal that is only an Envoy message reaches nobody. Every message is
    therefore also one `OFFBOX-ALERT <json>` line on stdout, which a log monitor matches and posts
    to #fleet-alerts and the box-health role (the INFRA lead's call on agent-infra#2194). That
    monitor, agent-infra's monitoring/offboxwatch.go, today sends a notification for each kind of
    line it matches, at most one per 300 s, to #fleet-alerts and, through the alert sink's
    box-health route, to INFRA's Legion controller, with the whole line in the pod's log; this
    script does not change it.

    Reporter.send is NOT stubbed here: this is the line itself, not what the refusal decided.
    """
    box = FakeBox(probe_text(), live_text(f"live {SESSION} 0", f"restarting {SESSION} 11"))
    monkeypatch.setattr(watch, "Remote", lambda *a, **k: box)
    assert watch.main(["--state", str(tmp_path / "state.json"), "--owner", "OWNER", "--chief", "CHIEF",
                       "--dry-run"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines()
             if line.startswith(watch.ALERT_MARKER + " ")]
    assert len(lines) == 1, lines
    alert = json.loads(lines[0][len(watch.ALERT_MARKER) + 1:])
    assert alert["kind"] == "refuse-box-restart"
    assert alert["targets"] == ["OWNER"]
    assert alert["host"] == "sami-devbox"
    assert SESSION in alert["text"] and "11 s into its relaunch" in alert["text"]
    assert alert["iso"].endswith("Z") and alert["dry_run"] is True
    assert box.restarted == []


TRAIN_TOPIC = "notifications.role.legion-linux-controller"
STALL_REFUSAL_KEY = f"devbox-offbox-watch/sami-devbox/refuse-stall/{SESSION}"
OTHER = "01a1b0b0-0000-7000-8000-000000000002"
ENVOY_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >>"$STUB_ENVOY_RECORD"
case "$1" in
  role)
    read -r _ holder state < <(grep -- "^$3 " <<<"${STUB_ENVOY_ROLES:-}")
    if [ -n "$holder" ]; then
      printf '{\n  "role": "%s",\n  "holder": "%s",\n  "state": "%s",\n  "holder_state": "%s"\n}\n' \
        "$3" "$holder" "$state" "$state"
      exit 0
    fi
    status="${STUB_ENVOY_ROLE_REFUSAL:-404}"
    body='{"error":"upstream unavailable"}'
    [ "$status" = 404 ] && body='{"error":"no holder","reason":"unclaimed"}'
    printf 'envoy: Envoy at http://127.0.0.1:9020 failed GET /v1/roles/%s: %s\ncurl: (22) The requested URL returned error: %s\n' \
      "$3" "$body" "$status" >&2
    exit 1 ;;
  send) cat >/dev/null; printf '{"event_id": "e1", "topic": "notifications.agent.%s"}\n' "${!#}" ;;
esac
"""


def unset_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("BOX_HEALTH_OWNER", "OFFBOX_VL_LEAD", "OFFBOX_MERGE_TRAIN_OWNER"):
        monkeypatch.delenv(name, raising=False)


def stand_ins(directory: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """The real Reporter and the real scripts/fleet-alert, with a stand-in gcloud under it and a
    stand-in envoy: (the gcloud directory gcloud_stub reads, the file the envoy records into)."""
    unset_targets(monkeypatch)
    gcloud = directory / "gcloud"
    for name, value in gcloud_env(gcloud).items():
        monkeypatch.setenv(name, value)
    envoy = directory / "envoy"
    envoy.write_text(ENVOY_STUB)
    envoy.chmod(0o755)
    record = directory / "envoy.calls"
    monkeypatch.setenv("STUB_ENVOY_RECORD", str(record))
    monkeypatch.setattr(watch, "ENVOY", envoy)
    return gcloud, record


def stalled_pass(directory: Path, monkeypatch: pytest.MonkeyPatch, state: dict | None = None,
                 probe: str | None = None, live: str | None = None, extra: list[str] | None = None) -> None:
    """One pass with no chief, whose one notice is the box owner's: by default the refusal of a
    dead session while the box is in a writeback stall."""
    if state is not None:
        (directory / "state.json").write_text(json.dumps(state))
    box = FakeBox(probe if probe is not None else probe_text(pressure_io_full_avg10="9.4"),
                  live if live is not None else live_text(f"live {SESSION} 0"))
    monkeypatch.setattr(watch, "Remote", lambda *a, **k: box)
    assert watch.main(["--state", str(directory / "state.json"), "--chief", "", *(extra or [])]) == 0


def test_the_defaults_post_box_notices_to_fleet_alerts_and_name_no_role_of_a_fan_or_a_lead(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no flag and no environment, the box's notices go to #fleet-alerts and the merge
    train's to LINUX's controller. No default names a fan's role (dispatch://INFRA-7300's R2) or a
    standing lead's, which nobody holds since those roles ended (dispatch://INFRA-2397)."""
    unset_targets(monkeypatch)
    captured: list[dict] = []
    monkeypatch.setattr(watch, "run", lambda args: captured.append(vars(args)) or 0)
    assert watch.main(["--state", str(tmp_path / "state.json")]) == 0
    [args] = captured
    assert args["owner"] == "fleet-alerts", args
    assert args["merge_train_owner"] == TRAIN_TOPIC, args
    values = [value for value in args.values() if isinstance(value, str)]
    assert [value for value in values if value.startswith("notifications.role.superfan-")] == [], args
    assert [value for value in values if "notifications.role." in value and "lead-" in value] == [], args


def test_a_box_notice_is_posted_once_to_fleet_alerts(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    gcloud, record = stand_ins(tmp_path, monkeypatch)
    stalled_pass(tmp_path, monkeypatch)
    [post] = published(gcloud)
    notification = post["notification"]
    assert (notification["program"], notification["key"]) == ("devbox-offbox-watch", STALL_REFUSAL_KEY)
    assert opens_a_section(notification["url"]), notification["url"]
    assert notification["subject"].startswith(
        "NOT RESTARTED, 1 dead session(s) on sami-devbox, which is in a writeback stall: UTIL"), notification
    assert f"told #fleet-alerts: {notification['subject'].removesuffix('…')}" in capsys.readouterr().out
    assert not record.exists(), record.read_text()
    assert not (tmp_path / "undelivered").exists()


def test_a_box_notice_that_could_not_be_posted_is_kept_and_logged(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    gcloud, record = stand_ins(tmp_path, monkeypatch)
    monkeypatch.setenv("STUB_GCLOUD_PUBLISH_EXIT", "1")
    stalled_pass(tmp_path, monkeypatch)
    out = capsys.readouterr().out
    refused = ("fleet-alert exited 1: fleet-alert: NOT POSTED: gcloud pubsub topics publish exited 1: ERROR:"
               " (gcloud.pubsub.topics.publish) PERMISSION_DENIED: the stand-in refused the publish"
               " (refusal 1 on this machine, counted in ")
    assert f"COULD NOT POST to #fleet-alerts: {refused}" in out
    assert "refusals.log): NOT RESTARTED, 1 dead session(s) on sami-devbox" in out
    assert "told #fleet-alerts" not in out
    [kept] = (tmp_path / "undelivered").glob("*-refuse-stall.txt")
    text = kept.read_text()
    assert f"#fleet-alerts: {refused}" in text
    assert "NOT RESTARTED, 1 dead session(s) on sami-devbox" in text
    assert f"kept at {kept}" in out
    assert len(published(gcloud)) == 1
    assert not record.exists(), record.read_text()


def test_whatever_becomes_of_the_post_no_box_notice_goes_to_envoy(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control for the old route, the box owner's role over Envoy: whether the post is taken or
    refused, the stand-in envoy never runs for a box notice."""
    for code in ("0", "1"):
        directory = tmp_path / f"publish-exit-{code}"
        directory.mkdir()
        gcloud, record = stand_ins(directory, monkeypatch)
        monkeypatch.setenv("STUB_GCLOUD_PUBLISH_EXIT", code)
        stalled_pass(directory, monkeypatch)
        assert [post["notification"]["key"] for post in published(gcloud)] == [STALL_REFUSAL_KEY], code
        assert not record.exists(), record.read_text()


def test_a_notice_about_one_session_is_posted_under_a_key_that_names_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sink posts one line per key and UTC day, so a key of the kind alone would post one
    session's refusal and drop the next session's that day."""
    gcloud, record = stand_ins(tmp_path, monkeypatch)
    stalled_pass(tmp_path, monkeypatch, probe=probe_text(),
                 state={"restarts": [], "sessions": {SESSION: {"last_restart": time.time() - 300}}})
    assert [post["notification"]["key"] for post in published(gcloud)] == [
        f"devbox-offbox-watch/sami-devbox/refuse-flap/{SESSION}"]
    assert not record.exists(), record.read_text()


def levels(gcloud: Path) -> list[tuple[str, str, str]]:
    return [(note["key"].removeprefix("devbox-offbox-watch/sami-devbox/"), note["level"], note["state"])
            for note in (post["notification"] for post in published(gcloud))]


def test_the_end_of_a_box_alert_goes_out_as_cleared_under_the_key_of_the_alert(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gcloud, _ = stand_ins(tmp_path, monkeypatch)
    stalled = {"stall_since": time.time() - 3600}
    stalled_pass(tmp_path, monkeypatch, state=stalled, live=live_text(f"live {SESSION} 1"), probe=probe_text(pressure_io_full_avg10="9.4"))
    opened = levels(gcloud)
    assert ("stall", "notification", "firing") in opened, opened
    kept = json.loads((tmp_path / "state.json").read_text())
    stalled_pass(tmp_path, monkeypatch, state=kept, live=live_text(f"live {SESSION} 1"),
                 probe=probe_text(pressure_io_full_avg10="unknown"))
    assert levels(gcloud) == opened, "a pass that could not read the pressure ends nothing"
    ends = json.loads((tmp_path / "state.json").read_text()) | {"ssh_alerted": True, "ssh_fail_streak": 3}
    stalled_pass(tmp_path, monkeypatch, state=ends, live=live_text(f"live {SESSION} 1"), probe=probe_text())
    assert [note for note in levels(gcloud)[len(opened):] if note[2] == "cleared"] == [
        ("box-down", "notification", "cleared"), ("stall", "notification", "cleared")]


class SilentBox(FakeBox):
    def ask_probe(self, *_args, **_kwargs) -> subprocess.CompletedProcess:
        raise RuntimeError("no answer")


def test_an_alert_that_was_not_posted_is_sent_again_and_only_a_posted_one_is_ended(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Four faults hold while the first post of each fails, then while it works, and then end."""
    gcloud, _ = stand_ins(tmp_path, monkeypatch)
    report = watch.Reporter(tmp_path, False, "sami-devbox")
    state = watch.load_state(tmp_path / "none.json")
    bad = {"pressure_io_full_avg10": "9.4", "train_present": "yes", "train_gate_pid_alive": "no",
           **{f"train_proc_{name}": "yes" for name in watch.TRAIN_PROCESSES}, "train_proc_revert_watch": "no"}
    good = bad | {"pressure_io_full_avg10": "0.1", "train_gate_pid_alive": "yes", "train_proc_revert_watch": "yes"}

    def one_pass(facts: dict[str, str], at: float, works: bool) -> list[tuple[str, str, str]]:
        monkeypatch.setenv("STUB_GCLOUD_PUBLISH_EXIT", "0" if works else "1")
        before = len(published(gcloud))
        watch.check_box(facts, state, report, at, "sami-devbox", "fleet-alerts", "")
        watch.check_train(facts, state, report, at, "/srv/train", "fleet-alerts", "")
        return levels(gcloud)[before:] if works else []

    alerts = ["stall", "train-gate-gone", "train-proc-gone/revert_watch"]
    one_pass(bad, 1.0e9, works=False)
    one_pass(bad, 1.0e9 + 3600, works=False)
    one_pass(good, 1.0e9 + 3900, works=True)
    assert levels(gcloud)[-1][2] == "firing", "an alert that nobody saw has no end"
    one_pass(bad, 1.0e9 + 4200, works=False)
    assert one_pass(bad, 1.0e9 + 9000, works=True) == [(alert, "notification", "firing") for alert in alerts]
    assert one_pass(bad, 1.0e9 + 9300, works=True) == []
    one_pass(good, 1.0e9 + 9600, works=False)
    assert one_pass(good, 1.0e9 + 9900, works=True) == [(alert, "notification", "cleared") for alert in alerts]
    assert one_pass(good, 1.0e9 + 10200, works=True) == []


def test_a_box_that_is_down_is_told_again_until_posted_and_its_end_once(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gcloud, _ = stand_ins(tmp_path, monkeypatch)
    args = ["--state", str(tmp_path / "state.json"), "--chief", ""]
    monkeypatch.setattr(watch, "Remote", lambda *a, **k: SilentBox("", ""))
    for status in ("1", "1", "0", "0"):
        monkeypatch.setenv("STUB_GCLOUD_PUBLISH_EXIT", status)
        assert watch.main(args) == 1
    assert levels(gcloud) == [("box-down", "notification", "firing")] * 2, "the refused one, then the posted one"
    monkeypatch.setattr(watch, "Remote", lambda *a, **k: FakeBox(probe_text(), live_text(f"live {SESSION} 1")))
    for status in ("1", "0", "0"):
        monkeypatch.setenv("STUB_GCLOUD_PUBLISH_EXIT", status)
        assert watch.main(args) == 0
    assert levels(gcloud)[2:] == [("box-down", "notification", "cleared")] * 2


@pytest.mark.parametrize("kind, about, sent", [
    ("restart", SESSION, (f"restart/{SESSION}", "record", "firing")),
    ("after-sent", SESSION, (f"after-sent/{SESSION}", "record", "firing")),
    ("train-gate-back", "", ("train-gate-gone", "notification", "cleared")),
    ("train-proc-back", "snapshot_loop", ("train-proc-gone/snapshot_loop", "notification", "cleared")),
])
def test_a_report_is_a_record_and_the_end_of_a_train_alert_is_cleared(
        kind: str, about: str, sent: tuple[str, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gcloud, _ = stand_ins(tmp_path, monkeypatch)
    assert watch.Reporter(tmp_path, False, "sami-devbox").send(["fleet-alerts"], kind, "UTIL", about=about)
    assert levels(gcloud) == [sent]


def test_an_owner_given_as_a_session_id_hears_box_notices_over_envoy(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gcloud, record = stand_ins(tmp_path, monkeypatch)
    owner = "01a19999-0000-7000-8000-000000000001"
    monkeypatch.setenv("BOX_HEALTH_OWNER", owner)
    stalled_pass(tmp_path, monkeypatch)
    assert published(gcloud) == []
    assert record.read_text().splitlines() == [f"send --source envoy --message-file - {owner}"]
    assert not (tmp_path / "undelivered").exists()


def test_a_refusal_for_other_sessions_the_same_day_is_a_post_of_its_own(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A notice about several sessions keyed by its kind alone let the sink drop a later episode
    for other sessions that UTC day. Three episodes of the restart limit: one session, another,
    then the first again."""
    gcloud, record = stand_ins(tmp_path, monkeypatch)
    for name, session in (("first", SESSION), ("other", OTHER), ("first-again", SESSION)):
        directory = tmp_path / name
        directory.mkdir()
        limited = {"restarts": [{"at": time.time() - 60, "session": f"other-{i}"} for i in range(3)]}
        stalled_pass(directory, monkeypatch, state=limited, probe=probe_text().replace(SESSION, session),
                     live=live_text(f"live {session} 0"))
    limit = "devbox-offbox-watch/sami-devbox/refuse-limit"
    assert [post["notification"]["key"] for post in published(gcloud)] == [
        f"{limit}/{SESSION}", f"{limit}/{OTHER}", f"{limit}/{SESSION}"]
    assert not record.exists(), record.read_text()


def test_a_notice_about_several_sessions_names_their_set_in_any_order() -> None:
    third = "01a1b0b0-0000-7000-8000-000000000003"
    both = watch.session_set([SESSION, OTHER])
    assert both.startswith("2-sessions-"), both
    assert watch.session_set([OTHER, SESSION, OTHER]) == both
    assert watch.session_set([SESSION, third]) != both
    assert watch.session_set([SESSION]) == SESSION


@pytest.mark.parametrize("kind", ["report-only", "defer-budget"])
def test_a_notice_meant_for_every_pass_is_posted_every_pass(
        kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """report-only and defer-budget name what they hold back on every pass, by design; a key of the
    kind, or of the same sessions, would let the sink post only the first of the day."""
    gcloud, record = stand_ins(tmp_path, monkeypatch)
    if kind == "defer-budget":
        monkeypatch.setattr(watch, "budget_left", lambda run_started: 0)
    passes = (1798000000.0, 1798000300.0)
    for at in passes:
        monkeypatch.setattr(watch.time, "time", lambda at=at: at)
        stalled_pass(tmp_path, monkeypatch, probe=probe_text(),
                     extra=["--report-only"] if kind == "report-only" else [])
    stamps = [time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(at)) for at in passes]
    assert [post["notification"]["key"] for post in published(gcloud)] == [
        f"devbox-offbox-watch/sami-devbox/{kind}/run-{stamp}" for stamp in stamps]
    assert not record.exists(), record.read_text()


FAN = "01a263d1-aa38-73ee-b58a-08e23149d24b"
HOLDER = "01a23eca-35ba-70ea-88ae-91658b449b9e"
UNHELD = "role lead-infra has no live holder (unclaimed); its notice goes to superfan-cloud instead"


def roles(monkeypatch: pytest.MonkeyPatch, *records: str) -> None:
    """Envoy's role records, one `<role> <holder> <holder_state>` each; every other role is unclaimed."""
    monkeypatch.setenv("STUB_ENVOY_ROLES", "\n".join(records))


def flap_pass(directory: Path, monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    """One pass that will not restart SESSION, whose entry names ROLE, because it died again within
    30 minutes of its restart: a refusal that goes to the box's owner and to the entry's role."""
    entry = probe_text().replace("title=UTIL\n", f"title=UTIL\nrole={role}\n")
    stalled_pass(directory, monkeypatch, probe=entry,
                 state={"restarts": [], "sessions": {SESSION: {"last_restart": time.time() - 300}}})


def test_a_role_with_a_live_holder_hears_the_notice_itself(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    gcloud, record = stand_ins(tmp_path, monkeypatch)
    roles(monkeypatch, f"linux-baseline {HOLDER} live", f"superfan-cloud {FAN} live")
    flap_pass(tmp_path, monkeypatch, "linux-baseline")
    assert [post["notification"]["key"] for post in published(gcloud)] == [
        f"devbox-offbox-watch/sami-devbox/refuse-flap/{SESSION}"]
    assert record.read_text().splitlines() == [
        "role --json linux-baseline", f"send --source envoy --message-file - {HOLDER}"]
    out = capsys.readouterr().out
    assert f"send to notifications.role.linux-baseline confirmed: e1 to notifications.agent.{HOLDER}" in out
    assert "has no live holder" not in out
    assert not (tmp_path / "undelivered").exists()


def test_a_role_nobody_holds_sends_the_notice_to_superfan_cloud_and_says_so_once(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """On 2026-12-20 the registry's entries named 24 roles and no session held any of them, so the
    hub kept nothing of each notice for them. Now the cloud fan hears it, and the log names the
    unheld role, in one line, so its entry can be corrected."""
    gcloud, record = stand_ins(tmp_path, monkeypatch)
    roles(monkeypatch, f"superfan-cloud {FAN} live")
    flap_pass(tmp_path, monkeypatch, "lead-infra")
    assert [post["notification"]["key"] for post in published(gcloud)] == [
        f"devbox-offbox-watch/sami-devbox/refuse-flap/{SESSION}"]
    assert record.read_text().splitlines() == [
        "role --json lead-infra", "role --json superfan-cloud", f"send --source envoy --message-file - {FAN}"]
    out = capsys.readouterr().out
    assert [line.strip() for line in out.splitlines() if "has no live holder" in line] == [UNHELD]
    assert f"send to notifications.role.lead-infra confirmed: e1 to notifications.agent.{FAN}" in out
    assert not (tmp_path / "undelivered").exists()


def test_a_holder_that_is_not_live_is_no_holder(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """The fan watch's rule: a 200 names a live holder only when its holder_state is live."""
    _, record = stand_ins(tmp_path, monkeypatch)
    roles(monkeypatch, f"lead-infra {OTHER} unresponsive", f"superfan-cloud {FAN} live")
    assert watch.Reporter(tmp_path, False, "sami-devbox").send(
        ["notifications.role.lead-infra"], "restart", "RESTARTED UTIL")
    assert record.read_text().splitlines()[-1] == f"send --source envoy --message-file - {FAN}"
    assert (f"role lead-infra has no live holder (its holder {OTHER} is unresponsive); its notice goes to"
            f" superfan-cloud instead") in capsys.readouterr().out


def test_with_superfan_cloud_unheld_too_the_notice_is_kept_and_sent_to_nobody(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, record = stand_ins(tmp_path, monkeypatch)
    roles(monkeypatch)
    assert not watch.Reporter(tmp_path, False, "sami-devbox").send(
        ["notifications.role.lead-infra"], "restart", "RESTARTED UTIL")
    assert record.read_text().splitlines() == ["role --json lead-infra", "role --json superfan-cloud"]
    [kept] = (tmp_path / "undelivered").glob("*-restart.txt")
    assert ("notifications.role.lead-infra: role lead-infra has no live holder (unclaimed), and neither"
            " has superfan-cloud (unclaimed)") in kept.read_text()


def test_a_role_read_that_failed_is_no_absence_and_sends_to_nobody(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """A read the listener did not answer about the role says nothing of its holder, so the notice
    is not moved to the fallback: it is kept, as any undelivered notice is."""
    _, record = stand_ins(tmp_path, monkeypatch)
    roles(monkeypatch, f"superfan-cloud {FAN} live")
    monkeypatch.setenv("STUB_ENVOY_ROLE_REFUSAL", "500")
    assert not watch.Reporter(tmp_path, False, "sami-devbox").send(
        ["notifications.role.lead-infra"], "restart", "RESTARTED UTIL")
    assert record.read_text().splitlines() == ["role --json lead-infra"]
    out = capsys.readouterr().out
    assert "has no live holder" not in out
    assert "send to notifications.role.lead-infra failed: role lead-infra could not be read: exit 1:" in out
    assert len(list((tmp_path / "undelivered").glob("*-restart.txt"))) == 1


def test_a_session_that_two_targets_resolve_to_hears_the_notice_once(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, record = stand_ins(tmp_path, monkeypatch)
    roles(monkeypatch, f"superfan-cloud {FAN} live")
    assert watch.Reporter(tmp_path, False, "sami-devbox").send(
        ["notifications.role.lead-infra", "notifications.role.superfan-cloud"], "restart", "RESTARTED UTIL")
    assert [line for line in record.read_text().splitlines() if line.startswith("send ")] == [
        f"send --source envoy --message-file - {FAN}"]
    assert not (tmp_path / "undelivered").exists()
